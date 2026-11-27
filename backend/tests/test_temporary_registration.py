from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.area_access import Registration, approve_visitor
from backend.vehicle_registry import temporary


def fixture_form():
    return dict(area_id=7, owner_name='Fixture Visitor', plate_number='กข ๑๒๓๔', province='กรุงเทพมหานคร',
                vehicle_type='Car', vehicle_brand='Fixture', vehicle_color='White', unit_name='Fixture Co',
                visit_purpose='Meeting', contact_person='Fixture Host')


def test_visitor_validation_reuses_plate_rules_and_rejects_actor_fields():
    form = fixture_form()
    assert temporary.VisitorForm.model_validate(form).plate_number == 'กข1234'
    for overrides in ({'province': 'Invalid'}, {'plate_number': '1234'}, {'approved_by': 2}, {'valid_until': '2030-01-01'}):
        with pytest.raises(ValidationError):
            temporary.VisitorForm.model_validate(form | overrides)


def test_approval_uses_half_open_24_hours_from_approval():
    submitted = datetime(2026, 11, 27, tzinfo=timezone.utc)
    at = submitted + timedelta(hours=6)
    approved = approve_visitor(Registration('visitor', 'PENDING', submitted, submitted + timedelta(days=1)), at)
    assert approved.valid_from == at
    assert approved.valid_until == at + timedelta(hours=24)
    assert approved.effective_status(approved.valid_until - timedelta(microseconds=1)) == 'ACTIVE'
    assert approved.effective_status(approved.valid_until) == 'EXPIRED'
    assert approved.effective_status(approved.valid_until + timedelta(hours=1)) == 'EXPIRED'


def test_temporary_endpoints_require_trusted_identity_and_use_postgres():
    app = FastAPI()
    app.include_router(temporary.router)
    app.state.storage = SimpleNamespace(backend_name='sqlite')
    with TestClient(app) as client:
        assert client.get('/temporary', headers={'X-Remote-User': '7'}).status_code == 403
        assert client.post('/temporary', json=fixture_form()).status_code == 403
        app.dependency_overrides[temporary.actor] = lambda: 7
        assert client.get('/temporary').status_code == 503


def test_approval_audits_database_clock_and_blocks_self_approval(monkeypatch):
    at = datetime(2026, 11, 27, tzinfo=timezone.utc)
    calls = []
    pending = dict(area_id=7, registered_by=2, approval_status='PENDING', plate_number='กข1234',
                   province='กรุงเทพมหานคร', valid_from=at - timedelta(hours=1), valid_until=at + timedelta(hours=23))

    def execute(query, params=None):
        calls.append((query, params))
        row = pending if 'FOR UPDATE' in query else {'checked_at': at} if 'clock_timestamp' in query else None
        return SimpleNamespace(fetchone=lambda: row)

    monkeypatch.setattr(temporary, 'transaction', lambda *_, **__: nullcontext(SimpleNamespace(execute=execute)))
    app = FastAPI()
    app.include_router(temporary.router)
    app.dependency_overrides[temporary.actor] = lambda: 2
    with TestClient(app) as client:
        assert client.post('/temporary/41/approve', json={'reason': 'checked'}).status_code == 403
        assert len(calls) == 1
        app.dependency_overrides[temporary.actor] = lambda: 3
        assert client.post('/temporary/41/approve', json={'reason': 'checked'}).status_code == 200
    update = next(params for query, params in calls if query.lstrip().startswith('UPDATE'))
    assert update == (3, at, at, at + timedelta(hours=24), at, 41)
    assert 'INSERT INTO lpr.audit_logs' in calls[-1][0]

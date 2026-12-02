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


def test_temporary_endpoints_use_postgres_without_web_identity():
    app = FastAPI()
    app.include_router(temporary.router)
    app.state.storage = SimpleNamespace(backend_name='sqlite')

    with TestClient(app) as client:
        assert client.get('/temporary').json()['detail'] == 'temporary_registration_unavailable'
        assert client.get('/temporary/7').status_code == 503
        assert client.post('/temporary', json=fixture_form()).json()['detail'] == 'temporary_registration_unavailable'


def test_approval_audits_database_clock_without_actor_id(monkeypatch):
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
    with TestClient(app) as client:
        assert client.post('/temporary/41/approve', json={'reason': 'checked'}).status_code == 200
    update = next(params for query, params in calls if query.lstrip().startswith('UPDATE'))
    assert update == (at, at, at + timedelta(hours=24), at, 41)
    assert 'INSERT INTO lpr.audit_logs' in calls[-1][0]
    assert calls[-1][1][-1].obj == {'actor_source': 'WEB', 'reason': 'checked'}


def test_create_visitor_without_configured_actor(monkeypatch):
    class Cursor:
        def execute(self, query, params):
            if 'FROM lpr.areas' in query:
                self.row = (1,)
            elif 'INSERT INTO lpr.area_vehicle_registrations' in query:
                assert 'registered_by' not in query
                self.row = {'registration_id': 41, 'approval_status': 'PENDING'}
            else:
                self.row = None
            return self

        def fetchone(self):
            return self.row

    monkeypatch.setattr(temporary, 'transaction', lambda *_, **__: nullcontext(Cursor()))
    app = FastAPI()
    app.include_router(temporary.router)
    with TestClient(app) as client:
        result = client.post('/temporary', json=fixture_form())
        assert result.status_code == 201 and result.json()['approval_status'] == 'PENDING'


def test_area_map_saves_coordinates_and_returns_registration_area(monkeypatch, tmp_path):
    queries = []
    area = {'area_id': '7', 'area_name': 'Gate'}
    pin = area | {'latitude': 13.75, 'longitude': 100.5}

    def execute(query, params=None):
        queries.append((query, params))
        return SimpleNamespace(fetchone=lambda: area, fetchall=lambda: [area])

    monkeypatch.setattr(temporary, 'MAP_DIR', tmp_path / 'Map')
    monkeypatch.setattr(temporary, 'transaction', lambda *_, **__: nullcontext(SimpleNamespace(execute=execute)))
    app = FastAPI()
    app.include_router(temporary.router)
    with TestClient(app) as client:
        assert client.get('/temporary/area-map').json() == []
        assert client.post('/temporary/area-map', json={'name': 'Gate', 'latitude': 91, 'longitude': 100.5}).status_code == 422
        created = client.post('/temporary/area-map', json={'name': 'Gate', 'latitude': 13.75, 'longitude': 100.5})
        assert created.status_code == 201 and created.json() == pin
        moved = client.post('/temporary/area-map', json={'area_id': '7', 'latitude': 14, 'longitude': 100.5})
        assert moved.status_code == 201
        assert client.get('/temporary/area-map').json() == [pin | {'latitude': 14}]
    assert (tmp_path / 'Map' / 'pins.sqlite3').is_file()
    inserts = [params for query, params in queries if 'INSERT' in query]
    assert len(inserts) == 1 and inserts[0][0].startswith('AREA-IP-') and inserts[0][1:] == ('Gate',)
    assert all('latitude' not in query for query, _ in queries)

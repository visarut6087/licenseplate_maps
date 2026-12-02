from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import alerts
from backend.alert_engine import evaluate_event, record_event_alerts


def confirmed_event(**changes):
    return dict(id='fixture-event', source_id='fixture-camera-source', source_kind='camera',
                classification_class_id=0, classifier_confidence=.98, ocr_confidence=.96,
                validation_status='VALID', plate_number='กข1234', province='กรุงเทพมหานคร',
                province_status='VALID', vehicle_type='Car',
                registry={'status': 'NOT_REGISTERED'}) | changes


def test_alert_policy_excludes_mp4_and_unconfirmed_and_uses_access_result():
    assert not evaluate_event(confirmed_event(source_kind='video'), [(8, 'HIGH')], 'NOT_REGISTERED')
    assert not evaluate_event(confirmed_event(registration_status='PENDING'), [(8, 'HIGH')], 'NOT_REGISTERED')
    assert not evaluate_event(confirmed_event(ocr_confidence=None), [(8, 'HIGH')], 'NOT_REGISTERED')
    assert [a.kind for a in evaluate_event(confirmed_event(), [(8, 'HIGH')], 'AUTHORIZED')] == ['WATCHLIST_MATCH']
    assert not evaluate_event(confirmed_event(), access_status='REVIEW')
    assert not evaluate_event(confirmed_event(), access_status=None)
    assert [a.kind for a in evaluate_event(confirmed_event(), access_status='EXPIRED')] == ['EXPIRED_REGISTRATION']
    assert [a.kind for a in evaluate_event(confirmed_event(), access_status='REVOKED')] == ['REVOKED_REGISTRATION']
    assert [a.kind for a in evaluate_event(confirmed_event(), access_status='NOT_REGISTERED')] == [
        'UNAUTHORIZED_VEHICLE', 'UNREGISTERED_VEHICLE']
    conflict = confirmed_event(validation_status='REVIEW', validation_reason='VEHICLE_TYPE_CONFLICT')
    assert [a.kind for a in evaluate_event(conflict, [(8, 'HIGH')])] == ['OCR_CONFLICT']


def test_repository_scopes_watchlist_by_exact_plate_area_camera_and_event_time():
    calls = []
    seen = set()
    at = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def execute(query, values):
        calls.append((query, values))
        if 'FROM lpr.capture_sources' in query:
            return SimpleNamespace(fetchone=lambda: ('fixture-camera', 7))
        if 'FROM lpr.watchlists' in query:
            assert values == ('กข1234', 'กรุงเทพมหานคร', 'Car', 7, 'fixture-camera', at, at)
            return SimpleNamespace(fetchall=lambda: [(12, 'HIGH')])
        if 'INSERT INTO lpr.alert_events' in query:
            key = values[-3]
            existed = key in seen
            seen.add(key)
            return SimpleNamespace(fetchone=lambda: None if existed else (15,))
        return None

    db = SimpleNamespace(execute=execute)
    record_event_alerts(db, confirmed_event(), at, can_read_access=False)
    record_event_alerts(db, confirmed_event(), at, can_read_access=False)
    assert len(seen) == 1 and sum('INSERT INTO lpr.alert_actions' in query for query, _ in calls) == 1


def test_alerts_and_watchlists_check_schema_without_login():
    app = FastAPI()
    app.include_router(alerts.router)
    app.state.storage = SimpleNamespace(backend_name='postgresql', alerts_available=False)

    with TestClient(app) as client:
        assert client.get('/api/alerts').status_code == 503
        assert client.post('/api/alerts/1/resolve', json={'reason':'test'}).status_code == 503
        assert client.get('/api/alerts/summary').status_code == 503
        assert client.get('/api/watchlists').status_code == 503


def test_transition_updates_and_appends_history_without_login(monkeypatch):
    calls = []

    def execute(query, args):
        calls.append((query, args))
        return SimpleNamespace(fetchone=lambda: {'alert_status':'NEW'})

    monkeypatch.setattr(alerts, 'repository', lambda *_, **__: nullcontext(SimpleNamespace(execute=execute)))
    app = FastAPI()
    app.include_router(alerts.router)
    with TestClient(app) as client:
        assert client.post('/api/alerts/16/resolve', json={}).status_code == 422
        assert not calls
        assert client.post('/api/alerts/16/resolve', json={'reason':'verified'}).json()['alert_status'] == 'RESOLVED'
    assert 'FOR UPDATE' in calls[0][0] and calls[0][1] == (16,)
    assert 'INSERT INTO lpr.alert_actions' in calls[-1][0] and 'NULL' in calls[-1][0]

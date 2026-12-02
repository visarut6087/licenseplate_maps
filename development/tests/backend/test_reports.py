from datetime import date, datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import reports


@pytest.fixture
def app():
    application = FastAPI()
    application.include_router(reports.router)
    application.state.storage = SimpleNamespace(backend_name='sqlite')
    return application


def test_reports_filters_are_available_without_login(app):
    client = TestClient(app)
    path = '/api/analytics/v2/report'
    assert client.get(path, params={'area_id': 3, 'registry_status': 'REGISTERED'}).json()['detail'] == 'postgresql_unavailable'
    assert client.get(path, params={'start': 'ignored'}).status_code == 422
    assert client.post('/api/analytics/v2/export/csv', json={}).status_code == 503


def test_drilldown_without_login_still_validates_filters(app):
    from backend.detection_logs import router as logs_router

    app.include_router(logs_router)
    client = TestClient(app)
    path = '/api/detection-logs/report-events'
    assert client.get(path, params={'source_type': 'ALL'}).status_code == 422
    assert client.get(path, params={'bucket': '2026-02-02T00:00:00'}).status_code == 422
    assert client.get(path, params={'source_type': 'MP4', 'area_id': 2}).status_code == 503


def test_event_query_parameterizes_text_and_applies_source_and_areas():
    search = "camera'--"
    filters = reports.Filters(date_from=date(2026, 2, 2), date_to=date(2026, 2, 3),
                              area_id=2, camera_id=search, hour_from=6, hour_to=10)
    start, end = filters.dates()
    sql, args = reports.event_query(filters, start, end, 'MP4')
    assert "e.event_status='FINALIZED'" in sql
    assert 'e.detected_at >= %s' in sql and 'e.detected_at < %s' in sql
    assert 's.source_type=%s' in sql and 's.area_id=%s' in sql
    assert search not in sql
    assert args == ['MP4', start, end, search, 2, 6, 10]
    assert end.isoformat() == '2026-02-04T00:00:00+07:00'
    previous, previous_end = reports.comparison_bounds(start, end, 'month')
    assert previous.date() == date(2026, 1, 1)
    assert previous_end.date() == date(2026, 2, 1)


def test_export_protects_formulas_and_uses_multiple_sheets():
    data = [('IP_CAMERA', 'units', [{'unit': '=CMD()', 'events': 7,
                                     'generated': datetime(2026, 2, 2, tzinfo=timezone.utc)}]),
            ('MP4', 'units', [{'unit': 'ทดสอบ', 'events': 5}])]
    raw = reports.csv_report(data)
    assert raw.startswith(b'\xef\xbb\xbf')
    assert "'=CMD()" in raw.decode('utf-8-sig')
    assert 'ทดสอบ' in raw.decode('utf-8-sig')
    assert '2026-02-02T07:00:00+07:00' in raw.decode('utf-8-sig')
    with ZipFile(BytesIO(reports.xlsx_report(data))) as excel:
        assert 'xl/worksheets/sheet2.xml' in excel.namelist()
        assert b'<f>' not in excel.read('xl/worksheets/sheet1.xml')


def test_export_and_print_require_audit_before_returning_content(app, monkeypatch):
    stamp = datetime(2026, 2, 2, tzinfo=reports.BANGKOK)
    fake = {
        'filters': {}, 'timezone': 'Asia/Bangkok', 'as_of': stamp,
        'start': stamp, 'end_exclusive': stamp, 'comparison_start': stamp,
        'comparison_end_exclusive': stamp, 'current_period_incomplete': True,
        'sources': {'IP_CAMERA': {'traffic': {'status': 'AVAILABLE', 'tables': {'summary': [{'events': 3}]}}}},
        'not_collected': [], 'definitions': {},
    }
    monkeypatch.setattr(reports, 'read_report', lambda *args: fake)
    calls = []

    def audit(request, report, fmt):
        calls.append(fmt)
        if fmt == 'xlsx':
            raise HTTPException(503, 'analytics_audit_unavailable')

    monkeypatch.setattr(reports, 'audit_export', audit)
    client = TestClient(app)
    assert client.post('/api/analytics/v2/export/csv', json={}).headers['cache-control'] == 'no-store'
    assert client.post('/api/analytics/v2/export/print', json={}).json()['sources'] == fake['sources']
    assert client.post('/api/analytics/v2/export/xlsx', json={}).status_code == 503
    assert calls == ['csv', 'print', 'xlsx']

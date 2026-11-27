import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.vehicle_registry import config as settings_module
from backend.vehicle_registry import router as endpoint
from backend.vehicle_registry.client import CentralClient
from backend.vehicle_registry.config import CentralSettings
from backend.vehicle_registry.exceptions import ConfigurationError, RegistryBusy
from backend.vehicle_registry.schema import CentralPage


KEY = 'central-test-key'
BASE = 'https://milcoor.rtarf.mi.th/ords/ntsc/CHK'
ROOT = '/api/vehicle-registry'
JPEG = b'\xff\xd8\xff' + b'test jpeg'
PDF = b'%PDF-1.4\nfixture'


def vehicle(**updates):
    return dict(rg_id=40626, biog_name='Fixture registrant', biog_posname=None, biog_unitname='Fixture unit',
                rg_owner='011', rg_lnumber='กษ353', rg_province=10, rg_brand='Fixture make',
                rg_model='Fixture model', rg_color='Fixture color', rg_iv_mimetype='image/jpeg',
                has_vehicle_image='Y', has_license_file=True, has_tax_file=1,
                license_file_url='https://external.example/data?token=' + KEY) | updates


def payload(*items, offset=0, more=False, limit=25):
    return dict(items=list(items), hasMore=more, limit=limit, offset=offset, count=len(items),
                links=[{'href': BASE + '/private?key=' + KEY}])


class Upstream:
    def __init__(self):
        self.requests = []
        self.send = lambda request: httpx.Response(200, json=payload(vehicle()))

    def __call__(self, request):
        self.requests.append(request)
        assert request.method == 'GET'
        assert request.url.scheme == 'https' and request.url.host == 'milcoor.rtarf.mi.th'
        assert request.headers['x-fixture-key'] == KEY
        assert KEY not in str(request.url)
        return self.send(request)


@pytest.fixture
def config(monkeypatch, tmp_path):
    monkeypatch.setattr(settings_module, 'ENV_FILE', tmp_path / '.env')
    for name, value in {
        'VEHICLE_API_BASE_URL': BASE,
        'VEHICLE_API_ENABLED': 'true', 'VEHICLE_API_AUTH_TYPE': 'header',
        'VEHICLE_API_AUTH_HEADER': 'X-Fixture-Key', 'VEHICLE_API_KEY': KEY,
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def upstream(config, monkeypatch):
    stub = Upstream()
    monkeypatch.setattr(endpoint, 'CentralClient', lambda settings: CentralClient(settings, httpx.MockTransport(stub)))
    return stub


def app_client(*, authorized=True):
    app = FastAPI()
    app.include_router(endpoint.router)
    if authorized:
        app.dependency_overrides[endpoint.registry_access] = lambda: True
    return TestClient(app)


def test_registry_rejects_identity_headers_without_authenticated_session(upstream):
    with app_client(authorized=False) as client:
        response = client.get(ROOT + '/advanced-search', params={'search_type': 'name', 'q': 'Fixture'},
                              headers={'X-Remote-User': 'fixture', 'Authorization': 'Bearer fixture'})
    assert response.status_code == 403
    assert response.json()['detail'] == 'registry_access_required'


def test_schema_and_get_pagination(upstream):
    def response(request):
        assert request.url.path.endswith('/VP_CHK')
        assert request.url.params['RG_LNUMBER'] == 'กษ353'
        offset = int(request.url.params['offset'])
        records = {0: payload(vehicle(), vehicle(rg_id='040627'), more=True, limit=2),
                   2: payload(vehicle(rg_id=40628), offset=2, limit=2)}
        return httpx.Response(200, json=records[offset])
    upstream.send = response
    with app_client() as client:
        reply = client.get(ROOT + '/search', params={'plate': ' กษ353 '})
        assert reply.status_code == 200 and reply.headers['cache-control'] == 'no-store'
        first = reply.json()
        assert first['hasMore'] and first['count'] == len(first['items']) == 2
        record = first['items'][0]
        assert record['biog_name'] == record['registrant'] == 'Fixture registrant'
        assert record['biog_posname'] is None and record['rg_province'] == 10 and record['rg_owner'] == '011'
        assert record['rg_id'] == '40626' and first['items'][1]['rg_id'] == '040627'
        assert 'external.example' not in reply.text and 'links' not in first and KEY not in reply.text
        next_page = client.get(ROOT + '/search', params={'plate': 'กษ353', 'offset': 2}).json()
        assert next_page['items'][0]['rg_id'] == '40628' and not next_page['hasMore']
    with pytest.raises(ValidationError):
        CentralPage.model_validate({'items': [], 'hasMore': 'false'})


def test_search_removes_spaces_before_sending_plate_to_central(upstream):
    with app_client() as client:
        for plate in ('6 กล 453', '6กล453'):
            assert client.get(ROOT + '/search', params={'plate': plate}).status_code == 200
    assert [request.url.params['RG_LNUMBER'] for request in upstream.requests] == ['6กล453', '6กล453']


def test_anonymous_mode_only_sends_search_requests(config, monkeypatch):
    requests = []

    def send(request):
        requests.append(request)
        return httpx.Response(200, json=payload(vehicle(rg_lnumber='6กล453')))

    monkeypatch.setenv('VEHICLE_API_AUTH_TYPE', 'none')
    monkeypatch.setattr(endpoint, 'CentralClient', lambda settings: CentralClient(settings, httpx.MockTransport(send)))
    with app_client() as client:
        result = client.get(ROOT + '/search', params={'plate': '6 กล 453'})
        assert result.status_code == 200
        record = result.json()['items'][0]
        assert record['rg_lnumber'] == '6กล453' and record['registrant'] == 'Fixture registrant'
        assert record['documents_available'] is False
        assert client.get(ROOT + '/40626/image').json() == {'detail': 'registry_documents_not_configured'}
    request, = requests
    assert request.url.params['RG_LNUMBER'] == '6กล453'
    assert 'x-fixture-key' not in request.headers and 'authorization' not in request.headers


def test_requests_without_operator_code_and_legacy_detail_contract(upstream):
    query = {'plate': 'กษ353'}
    with app_client() as client:
        assert client.get(ROOT + '/40626/image').status_code == 404
        assert client.get(ROOT + '/ABC/image').status_code == 422
        invalid = client.get(ROOT + '/search', params={'plate': KEY, 'unexpected': KEY})
        assert invalid.status_code == 422 and invalid.json() == {'detail': 'invalid_request'}
        assert not upstream.requests
        result = client.post(ROOT + '/search', json=query).json()['items'][0]
        assert client.post(ROOT + '/detail', json={**query, 'reference': result['reference']}).json() == result
        assert client.post(ROOT + '/detail', json={**query, 'reference': 'a' * 64}).status_code == 404


def test_empty_and_missing_registration(upstream):
    with app_client() as client:
        upstream.send = lambda request: httpx.Response(200, json=payload())
        assert client.get(ROOT + '/search', params={'plate': 'กษ353'}).json()['items'] == []
        upstream.send = lambda request: httpx.Response(404)
        assert client.get(ROOT + '/search', params={'plate': 'กษ353'}).status_code == 404


def test_legacy_mapping_does_not_grant_access_to_documents(upstream, monkeypatch):
    monkeypatch.setenv('VEHICLE_REGISTRY_FIELD_MAP', '{"registrant":"OWNER","has_image":"PHOTO"}')
    upstream.send = lambda request: httpx.Response(200, json=payload({
        'RG_ID': 40626, 'RG_LNUMBER': 1234, 'OWNER': 'Legacy owner',
        'PHOTO': 'https://external.example/photo?key=' + KEY,
    }))
    with app_client() as client:
        result = client.post(ROOT + '/search', json={'plate': '1234'})
        record = result.json()['items'][0]
        assert record['plate'] == '1234' and record['rg_lnumber'] == 1234
        assert record['registrant'] == 'Legacy owner' and record['has_image'] is True
        assert KEY not in result.text
        assert client.get(ROOT + '/40626/image').status_code == 404
    assert len(upstream.requests) == 1


@pytest.mark.parametrize(('status', 'expected_status', 'code'), [
    (401, 502, 'central_unauthorized'), (403, 502, 'central_forbidden'), (404, 404, 'central_not_found'),
    (500, 502, 'central_unavailable'), (302, 502, 'central_unavailable'),
])
def test_upstream_http_error_does_not_expose_data_or_follow_redirect(upstream, status, expected_status, code):
    upstream.send = lambda request: httpx.Response(status, text=KEY, headers={'Location': 'https://external.example/'})
    with app_client() as client:
        response = client.get(ROOT + '/search', params={'plate': 'กษ353'})
        assert response.status_code == expected_status and response.json() == {'detail': code}
        assert len(upstream.requests) == 1


@pytest.mark.parametrize(('failure', 'status', 'code'), [
    (httpx.ReadTimeout(KEY), 504, 'timeout'), (httpx.ConnectError(KEY), 502, 'central_unavailable'),
])
def test_transport_error(upstream, failure, status, code):
    def fail(request):
        raise failure
    upstream.send = fail
    with app_client() as client:
        response = client.get(ROOT + '/search', params={'plate': 'กษ353'})
        assert response.status_code == status and response.json() == {'detail': code}


def test_invalid_json_and_safe_logs(upstream, caplog):
    upstream.send = lambda request: httpx.Response(200, content=KEY, headers={'Content-Type': 'application/json'})
    with caplog.at_level(logging.INFO), app_client() as client:
        response = client.get(ROOT + '/search', params={'plate': 'PRIVATE999'})
        assert response.status_code == 502 and response.json() == {'detail': 'invalid_response'}
    assert 'VEHICLE_API | SEARCH | invalid_response | 200' in caplog.text
    audit = ' '.join(record.getMessage() for record in caplog.records if record.name == 'uvicorn.error.vehicle_registry')
    assert 'PRIVATE999' not in audit and KEY not in caplog.text and 'VP_CHK' not in caplog.text
    message = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s %s %s %s %s',
                                ('client', 'GET', ROOT + '/search?plate=PRIVATE999', '1.1', 200), None)
    assert endpoint.redact_access_log(message) and 'PRIVATE999' not in message.getMessage()


@pytest.mark.parametrize(('kind', 'flag'), [('image', 'has_vehicle_image'), ('license', 'has_license_file'),
                                           ('tax', 'has_tax_file')])
def test_missing_document_does_not_call_upstream(upstream, kind, flag):
    upstream.send = lambda request: httpx.Response(200, json=payload(vehicle(**{flag: False})))
    with app_client() as client:
        assert client.get(ROOT + '/search', params={'plate': 'กษ353'}).status_code == 200
        assert client.get(f'{ROOT}/40626/{kind}').status_code == 404
    assert len(upstream.requests) == 1


@pytest.mark.parametrize(('kind', 'media', 'body', 'disposition'), [
    ('image', 'image/jpeg', JPEG, 'inline; filename="image.jpg"'),
    ('license', 'application/pdf', PDF, 'attachment; filename="license.pdf"'),
    ('tax', 'image/jpeg', JPEG, 'attachment; filename="tax.jpg"'),
])
def test_document_uses_fixed_origin_and_safe_file_response(upstream, kind, media, body, disposition):
    with app_client() as client:
        client.get(ROOT + '/search', params={'plate': 'กษ353'}).raise_for_status()
        upstream.send = lambda request: httpx.Response(200, content=body, headers={
            'Content-Type': media, 'Content-Disposition': 'attachment; filename="unsafe.html"',
        })
        with client.stream('GET', f'{ROOT}/40626/{kind}') as response:
            assert response.status_code == 200 and response.read() == body
            assert response.headers['content-type'] == media and response.headers['content-disposition'] == disposition
            assert response.headers['x-content-type-options'] == 'nosniff'
    assert upstream.requests[-1].url.path == f'/ords/ntsc/CHK/{kind}/40626'


class ChunkedContent(httpx.SyncByteStream):
    def __iter__(self):
        yield b'%PDF-1.4\n'
        yield b'0123456789' * 10


@pytest.mark.parametrize(('response', 'code'), [
    (lambda: httpx.Response(200, content=PDF, headers={'Content-Type': 'text/html'}), 'invalid_response'),
    (lambda: httpx.Response(200, content=b'<html>', headers={'Content-Type': 'application/pdf'}), 'invalid_response'),
    (lambda: httpx.Response(200, content=PDF, headers={
        'Content-Type': 'application/pdf', 'Content-Length': '5000',
    }), 'file_too_large'),
    (lambda: httpx.Response(200, stream=ChunkedContent(), headers={'Content-Type': 'application/pdf'}), 'file_too_large'),
])
def test_bad_files_are_never_streamed_to_caller(upstream, monkeypatch, response, code):
    monkeypatch.setenv('VEHICLE_API_MAX_FILE_BYTES', '50')
    with app_client() as client:
        client.get(ROOT + '/search', params={'plate': 'กษ353'}).raise_for_status()
        upstream.send = lambda request: response()
        assert client.get(ROOT + '/40626/license').json() == {'detail': code}


def test_dotenv_config_fails_closed(upstream, monkeypatch, tmp_path):
    for name in ('VEHICLE_API_KEY', 'VEHICLE_API_AUTH_TYPE'):
        monkeypatch.delenv(name)
    with app_client() as client:
        assert client.get(ROOT + '/search', params={'plate': 'กษ353'}).status_code == 503
    file = tmp_path / '.env'
    file.write_text(f'VEHICLE_API_KEY={KEY}\nVEHICLE_API_AUTH_TYPE=UNCONFIRMED\n', encoding='utf-8')
    with pytest.raises(ConfigurationError):
        CentralSettings.from_env()
    monkeypatch.setenv('VEHICLE_API_AUTH_TYPE', 'bearer')
    assert CentralSettings.from_env().header == 'Authorization'
    for name, value in (
        ('VEHICLE_API_VERIFY_SSL', 'false'), ('VEHICLE_API_BASE_URL', 'https://external.example'),
        ('VEHICLE_API_BASE_URL', BASE + '?key=fixture'), ('VEHICLE_API_BASE_URL', BASE.replace('https:', 'http:')),
    ):
        with monkeypatch.context() as variables:
            variables.setenv(name, value)
            with pytest.raises(ConfigurationError):
                CentralSettings.from_env()
    assert not upstream.requests


def test_concurrency_limit_and_reuse(config):
    settings = replace(CentralSettings.from_env(), max_concurrent=1)
    blocked, release = Event(), Event()
    def upstream(request):
        blocked.set()
        assert release.wait(5)
        return httpx.Response(200, json=payload(vehicle()))
    client = CentralClient(settings, httpx.MockTransport(upstream))
    try:
        with ThreadPoolExecutor(1) as executor:
            first = executor.submit(client.search, 'กษ353', 0)
            try:
                assert blocked.wait(5)
                with pytest.raises(RegistryBusy):
                    client.search('กษ353', 0)
            finally:
                release.set()
            assert first.result().count == client.search('กษ353', 0).count == 1
    finally:
        client.close()


def test_download_slot_is_held_until_the_stream_is_closed(config):
    settings = replace(CentralSettings.from_env(), max_concurrent=1)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=PDF, headers={'Content-Type': 'application/pdf'})
    )
    client = CentralClient(settings, transport)
    try:
        first = client.document('40626', 'license')
        try:
            with pytest.raises(RegistryBusy):
                client.document('40626', 'license')
            assert b''.join(first.chunks()) == PDF
        finally:
            first.close()
        retry = client.document('40626', 'license')
        try:
            assert b''.join(retry.chunks()) == PDF
        finally:
            retry.close()
    finally:
        client.close()


def test_frontend_only_calls_local_api():
    folder = Path(__file__).resolve().parents[2] / 'frontend' / 'vehicle-registry'
    scripts = ''.join(path.read_text(encoding='utf-8') for path in folder.glob('*.js'))
    assert '/api/vehicle-registry/' in scripts and "method: 'GET'" in scripts
    assert all(value not in scripts for value in (KEY, 'milcoor.rtarf.mi.th', 'VEHICLE_API_KEY',
                                                  'license_file_url', 'tax_file_url', 'Authorization'))

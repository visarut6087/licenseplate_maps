import json
import os
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import backend.app as module
from backend.sources import Source
from backend.storage import Storage


REGISTRY = '/api/camera-registry'


@pytest.fixture
def isolated_app(tmp_path, monkeypatch):
    root = tmp_path / 'results'
    monkeypatch.setattr(module, 'Storage', lambda: Storage(root))
    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')
    monkeypatch.setattr(module, 'CAMERA_CONFIGS', tmp_path / 'camera-configs')
    return module.app, root


def add_source(app, name, kind='camera'):
    # Insert a real Source object without opening a device or starting a capture worker.
    source = Source(name, 'rtsp://operator:test-secret@camera.invalid/live?token=test-token', kind)
    source.thread = SimpleNamespace(join=lambda timeout: None, is_alive=lambda: True)
    with app.state.manager.lock:
        app.state.manager.sources[source.id] = source
    return source


def test_registry_restarts_and_requires_explicit_rebind(isolated_app):
    app, root = isolated_app
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get(REGISTRY).json() == {'items': [], 'total': 0}
        source = add_source(app, 'Entrance')
        source.status = 'running'
        created = client.post(REGISTRY, json=dict(
            name=' Entrance ', source_id=source.id, latitude=0, longitude=180,
            location_label='Gate', notes='Facing inward',
        ))
        assert created.status_code == 201
        camera = created.json()
        assert camera['name'] == 'Entrance'
        assert camera['status'] == 'unknown'  # Capture opened, no decoded frame yet.
        source.frames = 1
        path = f"{REGISTRY}/{camera['id']}"
        assert client.get(path).json()['status'] == 'running'
        assert client.get(REGISTRY, params={'q': 'GATE'}).json()['total'] == 1
        assert client.get(REGISTRY, params={'offset': 1}).json()['items'] == []
        assert 'test-secret' not in client.get('/api/sources').text
        assert 'test-token' not in client.get(REGISTRY).text
        assert client.get('/api/results/cameras.sqlite3').status_code == 404
        with sqlite3.connect(root / 'index.sqlite3') as db:
            assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='cameras'").fetchone() is None

    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        same_name = add_source(app, 'Entrance')
        same_name.status = 'starting'
        restarted = client.get(path).json()
        assert restarted['source_id'] == source.id
        assert restarted['latitude'] == 0 and restarted['longitude'] == 180
        assert restarted['status'] == 'unknown' and restarted['source_present'] is False
        assert client.patch(path, json={'notes': 'Updated notes'}).status_code == 200
        updated = client.patch(path, json={'source_id': same_name.id}).json()
        assert updated['source_present'] is True and updated['status'] == 'starting'
        assert client.delete(path).status_code == 204
        assert client.get(path).status_code == 404
        assert client.delete(path).status_code == 404
        assert client.get('/api/sources').json()[0]['id'] == same_name.id
        assert not same_name.stop.is_set()
        assert client.post(REGISTRY, json={'name': 'entrance', 'source_id': same_name.id}).status_code == 201

    with sqlite3.connect(root / 'cameras.sqlite3') as db:
        assert db.execute('SELECT archived_at FROM cameras WHERE id=?', (camera['id'],)).fetchone()[0]


def test_registry_validation_conflicts_and_cors(isolated_app):
    app, _ = isolated_app
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        source = add_source(app, 'Gate')
        video = add_source(app, 'Test MP4', 'video')
        camera = client.post(REGISTRY, json={'name': 'Gate', 'source_id': source.id}).json()
        path = f"{REGISTRY}/{camera['id']}"
        for body in [{'name': 'gate'}, {'name': 'Other', 'source_id': source.id},
                     {'name': 'Video', 'source_id': video.id}, {'name': 'Gone', 'source_id': '0' * 32}]:
            assert client.post(REGISTRY, json=body).status_code == 409
        for body in [
            {'name': ' '}, {'name': None}, {'latitude': 12}, {'latitude': 91, 'longitude': 0},
            {'latitude': 0, 'longitude': -181}, {'latitude': '1', 'longitude': '2'},
            {'source_id': 'test-secret'}, {'url': source.uri}, {'description': source.uri},
        ]:
            response = client.patch(path, json=body)
            assert response.status_code == 422
            assert 'test-secret' not in response.text
        assert client.patch(path, json={'latitude': -90, 'longitude': -180}).status_code == 200
        assert client.patch(path, json={'latitude': None}).status_code == 422
        assert client.patch(path, json={'latitude': None, 'longitude': None}).json()['latitude'] is None
        assert client.options(path, headers={
            'Origin': 'http://127.0.0.1:5173', 'Access-Control-Request-Method': 'PATCH',
            'Access-Control-Request-Headers': 'Content-Type',
        }).status_code == 200


def test_registry_storage_failure_keeps_streaming_routes_available(isolated_app, tmp_path):
    app, _ = isolated_app
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        app.state.camera_registry.path = tmp_path / 'missing' / 'cameras.sqlite3'
        assert client.get(REGISTRY).status_code == 500
        assert client.get('/api/sources').json() == []
        assert client.get('/api/health').status_code == 200


def test_registry_reads_sixteen_sources_without_starting_workers(isolated_app):
    app, _ = isolated_app
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        sources = [add_source(app, f'Camera {i:02}') for i in range(16)]
        for source in sources:
            source.frames = 1
            source.status = 'running'
            assert client.post(REGISTRY, json={'name': source.name, 'source_id': source.id}).status_code == 201
        sources[3].status = 'reconnecting'
        sources[4].status = 'stopped'
        sources[5].status = 'error'
        page = client.get(REGISTRY, params={'limit': 6}).json()
        assert page['total'] == 16
        assert [item['status'] for item in page['items']] == [
            'running', 'running', 'running', 'reconnecting', 'stopped', 'error',
        ]
        assert [item['id'] for item in client.get('/api/sources').json()] == [source.id for source in sources]
        assert all(not source.stop.is_set() for source in sources)


@pytest.mark.parametrize('server_key', [True, pytest.param(False, marks=pytest.mark.skipif(
    os.name != 'nt', reason='Uses Windows DPAPI'))])
def test_camera_setup_json_and_restart(isolated_app, monkeypatch, tmp_path, server_key):
    app, _ = isolated_app
    if server_key:
        key = tmp_path / 'camera.key'
        key.write_bytes(os.urandom(32))
        monkeypatch.setenv('CAMERA_CREDENTIAL_KEY_FILE', str(key))
    else:
        monkeypatch.delenv('CAMERA_CREDENTIAL_KEY_FILE', raising=False)

    def start_source(manager, name, uri, kind):
        source = add_source(app, name, kind)
        source.uri = uri
        return source

    monkeypatch.setattr(module.Manager, 'add', start_source)
    body = dict(name='Entrance', url='rtsp://camera.invalid:554/live?token=private-value',
                username='test-user', password='test/secret@123', location_label='Gate',
                latitude=13.75, longitude=100.5)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        for field in body:
            invalid = client.post(f'{REGISTRY}/setup', json={key: value for key, value in body.items() if key != field})
            assert invalid.status_code == 422
            assert 'test/secret' not in invalid.text
        assert client.post(f'{REGISTRY}/setup', json={**body, 'url': 'rtsp://user:pass@camera.invalid'}).status_code == 422
        created = client.post(f'{REGISTRY}/setup', json=body)
        assert created.status_code == 201
        camera = created.json()
        assert camera['configured'] and camera['source_present']
        assert 'private-value' not in created.text
        camera_path = f"{REGISTRY}/{camera['id']}"
        path = tmp_path / 'camera-configs' / f"{camera['id']}.json"
        raw = path.read_text(encoding='utf-8')
        config = json.loads(raw)
        assert config['endpoint'] == 'rtsp://camera.invalid:554'
        assert config['location_label'] == 'Gate' and config['latitude'] == 13.75
        assert config['encrypted_connection'].startswith('aes256gcm:') is server_key
        assert not any(secret in raw for secret in ('test-user', 'test/secret', 'private-value'))
        assert client.patch(camera_path, json={'latitude': None, 'longitude': None}).status_code == 422
        assert client.patch(camera_path, json={'location_label': 'Front gate'}).status_code == 200
        assert json.loads(path.read_text(encoding='utf-8'))['location_label'] == 'Front gate'
        assert app.state.manager.sources[camera['source_id']].uri == (
            'rtsp://test-user:test%2Fsecret%40123@camera.invalid:554/live?token=private-value'
        )

    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        saved = client.get(f'{REGISTRY}/configured').json()
        assert len(saved) == 1 and saved[0]['id'] == camera['id'] and not saved[0]['source_present']
        changed = client.patch(camera_path, json={'connection': {
            'url': 'rtsp://camera.invalid:554/new', 'username': 'test-user', 'password': 'new-secret',
        }})
        assert changed.status_code == 200 and changed.json()['id'] == camera['id']
        assert 'new-secret' not in changed.text and 'new-secret' not in path.read_text(encoding='utf-8')
        first = client.post(f'{camera_path}/start').json()
        second = client.post(f'{camera_path}/start').json()
        assert first['source_id'] != camera['source_id']
        assert first['source_id'] == second['source_id']
        assert '/new' in app.state.manager.sources[first['source_id']].uri
        assert len(client.get('/api/sources').json()) == 1

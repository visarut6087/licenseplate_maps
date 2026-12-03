import csv
import codecs
import io
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import quote

import cv2
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import backend.app as app_module
import backend.sources as sources_module
import backend.storage as storage_module
from backend.history_csv import REGISTRY_CSV_FIELDS
from backend.ocr_postprocessing import postprocess_ocr
from backend.pipeline import parse_ocr
from backend.postgres_import import registry_rows, timestamp, validated_event
from backend.sources import Source
from backend.storage import Storage
from backend.vehicle_registry import config, event_lookup, router as router_module
from backend.vehicle_registry.client import CentralClient
from backend.vehicle_registry.event_lookup import EventRegistryLookup
from backend.vehicle_registry.schema import normalize_registry_plate
from backend.vehicle_registry.service import RegistryService


KEY = 'fixture-central-key'
BASE = 'https://milcoor.rtarf.mi.th/ords/ntsc/CHK'
EVENTS = '/api/vehicle-registry/events'
FIRST, SECOND, THIRD, FOURTH = 'กข111', 'กข222', 'กข333', 'กข444'
STATUS_LABELS = {
    'PENDING': 'กำลังตรวจสอบ', 'MATCHED': 'พบทะเบียน', 'NOT_REGISTERED': 'ไม่พบทะเบียน',
    'API_ERROR': 'เชื่อมต่อฐานข้อมูลไม่ได้', 'REVIEW': 'รอตรวจสอบข้อมูล', 'NOT_CHECKED': 'ยังไม่ได้ตรวจสอบ',
}
HISTORY = '/api/vehicle-registry'



def central_page(*items, more=False, offset=0, limit=25):
    return httpx.Response(200, json=dict(items=items, hasMore=more, limit=limit, offset=offset,
                                        count=len(items), links=[]))


def owner(plate, name='Fixture owner', rg_id=123):
    return dict(rg_id=rg_id, rg_lnumber=plate, biog_name=name, biog_unitname='Fixture unit',
                biog_posname='Fixture position', rg_brand='Fixture brand', rg_model='Fixture model',
                rg_color='Fixture color', rg_province='011', has_vehicle_image='Y', has_license_file='N')


def save(storage, plate, kind='video', source_id='video-a', detected_at='2026-11-20T12:00:00+07:00', **updates):
    data = dict(plate_number=plate, digits=plate[-3:], province='กรุงเทพมหานคร', vehicle_type='รถยนต์',
                classification_class_id=0, validation_status='VALID', ocr_confidence=.96) | updates
    source = SimpleNamespace(id=source_id, kind=kind, name=source_id)
    return storage.save(data, np.zeros((16, 16, 3), dtype=np.uint8), Image.new('RGB', (8, 8)), source,
                        detected_at)


class Upstream:
    def __init__(self):
        self.calls = []
        self.reply = lambda plate, offset: central_page(owner(plate))

    def __call__(self, request):
        assert request.method == 'GET' and request.url.path.endswith('/VP_CHK')
        assert request.headers['x-fixture-key'] == KEY
        plate, offset = request.url.params['RG_LNUMBER'], int(request.url.params['offset'])
        assert ('RG_LNUMBER=' + quote(plate)).encode('ascii') in request.url.query
        self.calls.append((plate, offset))
        return self.reply(plate, offset)


@pytest.fixture
def registry(monkeypatch, tmp_path):
    for name, value in {
        'VEHICLE_API_BASE_URL': BASE,
        'VEHICLE_API_ENABLED': 'true', 'VEHICLE_API_AUTH_TYPE': 'header',
        'VEHICLE_API_AUTH_HEADER': 'X-Fixture-Key', 'VEHICLE_API_KEY': KEY,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(config, 'ENV_FILE', tmp_path / '.env')
    storage = Storage(tmp_path / 'results')
    monkeypatch.setattr(app_module, 'Storage', lambda: storage)
    monkeypatch.setattr(app_module, 'UPLOADS', tmp_path / 'uploads')
    monkeypatch.setattr(app_module, 'CAMERA_CONFIGS', tmp_path / 'cameras')
    upstream = Upstream()
    monkeypatch.setattr(router_module, 'CentralClient',
                        lambda settings: CentralClient(settings, httpx.MockTransport(upstream)))
    return storage, upstream


def wait_for_result(client, events, statuses):
    params = [('event_id', event['id']) for event in events]
    until = monotonic() + 7
    while monotonic() < until:
        response = client.get(EVENTS, params=params)
        assert response.status_code == 200
        rows = {row['event_id']: row for row in response.json()}
        actual = [rows.get(event['id'], {}).get('registration_status') for event in events]
        if actual == statuses:
            for event, status in zip(events, statuses):
                row = rows[event['id']]
                pending_exact = (status == 'REVIEW' and row['registry_match_status'] == 'EXACT_MATCH'
                                 and row['registration_reason'] == 'OCR_CONSENSUS_PENDING')
                assert row['registration_status_display'] == (
                    'พบทะเบียน — รอยืนยัน OCR' if pending_exact else STATUS_LABELS[status])
            return rows
        sleep(.025)
    pytest.fail(f'Expected {statuses}, got {actual}')


def assert_final_snapshot(storage, event, status):
    with closing(storage.connect()) as db:
        saved, registry_status = db.execute('''SELECT e.payload, r.status FROM events e
            JOIN vehicle_event_registry r ON r.event_id=e.id WHERE e.id=?''', (event['id'],)).fetchone()
    payload = json.loads(saved)
    assert payload == json.loads((storage.root / payload['json_file']).read_text(encoding='utf-8'))
    assert payload['id'] == payload['event_id'] == event['id']
    assert payload['registry']['status'] == registry_status == status
    assert payload['registry']['status_display'] == STATUS_LABELS[status]
    return payload


def read_snapshot(path):
    content = path.read_bytes()
    assert content.startswith(codecs.BOM_UTF8)
    return list(csv.DictReader(io.StringIO(content.decode('utf-8-sig'), newline='')))


def assert_registry_csvs(storage, events):
    day = events[0]['detected_at'][:10]
    expected = {}
    with closing(storage.connect()) as db:
        for event in events:
            event_id = event['id']
            payload = json.loads(db.execute('SELECT payload FROM events WHERE id=?', (event_id,)).fetchone()[0])
            assert payload == json.loads((storage.root / payload['json_file']).read_text(encoding='utf-8'))
            registry = payload['registry']
            expected[event_id] = {
                'owner_name': registry.get('owner_name') or '',
                'unit_name': registry.get('unit_name') or '',
                'registry_status': registry['status'],
                'registry_status_display': registry['status_display'],
                'registry_checked_at': registry['checked_at'] or '',
                'rg_id': str(registry.get('rg_id') or ''),
                'registered_plate': str(registry.get('registered_plate') or ''),
            }
    for relative in ('all.csv', f'{day}.csv'):
        rows = read_snapshot(storage.root / relative)
        assert len(rows) == len(expected)
        assert {row['event_id']: {field: row[field] for field in REGISTRY_CSV_FIELDS} for row in rows} == expected


def test_lookup_for_each_event_with_exact_match_and_private_storage(registry):
    storage, upstream = registry
    upstream.reply = lambda plate, offset: (
        central_page(owner(FIRST + '9', 'Wrong record'), owner('กข 111', 'Video owner')) if plate == FIRST else
        central_page(owner(THIRD, 'Wrong camera')) if plate == FOURTH else
        central_page(owner(THIRD, f'Camera owner {upstream.calls.count((THIRD, 0))}')) if plate == THIRD else central_page()
    )
    historical = save(storage, FIRST)
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        events = [save(storage, FIRST), save(storage, SECOND), save(storage, THIRD, 'camera', 'camera-a'),
                  save(storage, FOURTH, 'camera', 'camera-b'), save(storage, THIRD, 'camera', 'camera-b'),
                  save(storage, '222', validation_status='VALID', ocr_confidence=.99),
                  historical]
        status = ['MATCHED', 'NOT_REGISTERED', 'MATCHED', 'NOT_REGISTERED', 'MATCHED', 'NOT_REGISTERED', 'NOT_CHECKED']
        rows = wait_for_result(client, events, status)
        for event, expected in zip(events[:-1], status):
            assert_final_snapshot(storage, event, expected)
        vehicle = assert_final_snapshot(storage, events[0], 'MATCHED')['registry']
        assert vehicle | {'checked_at': None} == dict(status='MATCHED', reason=None, checked_at=None,
            status_display='พบทะเบียน',
            rg_id='123', registered_plate='กข 111', owner_name='Video owner', position='Fixture position',
            unit_name='Fixture unit', brand='Fixture brand', model='Fixture model', color='Fixture color',
            province_code='011', rg_owner=None, has_vehicle_image=True, has_license_file=False, has_tax_file=None)
        assert vehicle['checked_at'].endswith('+07:00')
        for record in events:
            assert rows[record['id']]['source_id'] == record['source_id']
        assert rows[events[0]['id']]['owner']['biog_name'] == 'Video owner'
        assert rows[events[2]['id']]['owner']['biog_name'] == 'Camera owner 1'
        assert rows[events[4]['id']]['owner']['biog_name'] == 'Camera owner 2'
        assert rows[events[4]['id']]['owner']['rg_province'] == '011'
        assert rows[events[1]['id']]['owner'] is rows[events[3]['id']]['owner'] is None
        assert upstream.calls == [(FIRST, 0), (SECOND, 0), (THIRD, 0), (FOURTH, 0), (THIRD, 0), ('222', 0)]
        query = {'event_id': events[0]['id']}
        assert client.get(EVENTS, params=query).json()[0]['owner']['biog_name'] == 'Video owner'
        assert client.get(EVENTS, params={'event_id': '../invalid'}).status_code == 422
        assert client.get(EVENTS, params=query).headers['cache-control'] == 'no-store'
        detail = client.get('/api/detection-logs/' + events[0]['id']).json()
        assert detail['registry_snapshot']['owner']['biog_name'] == 'Video owner'
        for route in ('/api/events', '/api/results/' + events[0]['json_file'], '/api/export.csv'):
            body = client.get(route).text
            assert all(value not in body for value in ('Video owner', 'Camera owner', 'Fixture unit', KEY))
        assert len(client.get('/api/events').json()) == len(events)
    day = events[0]['detected_at'][:10]
    assert_registry_csvs(storage, events)
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        for route in ('/api/results/all.csv', f'/api/results/{day}.csv',
                      '/api/detection-logs/integrity', '/api/detection-logs/export/csv'):
            response = client.get(route)
            assert response.status_code == 200
            assert all(value not in response.text for value in ('Video owner', 'Camera owner', 'Fixture unit'))
            assert all(field not in response.text for field in REGISTRY_CSV_FIELDS)
        assert client.get('/api/detection-logs/' + events[0]['id']).status_code == 200
        assert wait_for_result(client, events[:1], ['MATCHED'])[events[0]['id']]['owner']['biog_name'] == 'Video owner'
        assert len(upstream.calls) == 6


def test_mp4_and_rtsp_look_up_plates_even_when_ocr_needs_review(registry):
    storage, upstream = registry
    inputs = iter([
        '6กล453\nกรุงเทพมหานคร', '6กล453\nกรุงเทพมหานคร',
        '1ขฐ\nกรุงเทพมหานคร\n9959', '1ขฐ\nกรุงเทพมหานคร\n9959',
        '1ขฐ\nข้อความที่ไม่ใช่จังหวัด\n9959', '1ขฐ\nกรุงเทพมหานคร\n9959',
    ])
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        manager = app_module.app.state.manager
        manager.pipeline = SimpleNamespace(recognize=lambda _crop, vision: parse_ocr(next(inputs), vision))
        video, camera = Source('video', 'video.mp4', 'video'), Source('camera', 'rtsp://example.invalid', 'camera')
        for source, class_id, track_id, frame_number in [
            (video, 0, 1, 1), (video, 0, 1, 2), (camera, 1, 1, 1), (camera, 1, 1, 2),
            (camera, 1, 2, 3), (camera, 0, 3, 4),
        ]:
            source.ocr_started()
            vision = dict(vehicle_type='model-label', classification_class_id=class_id, classification_confidence=.95,
                          track_id=track_id, frame_number=frame_number)
            manager.ocr_jobs.put((source, np.zeros((16, 16, 3), dtype=np.uint8), Image.new('RGB', (8, 8)),
                                  vision, '2026-11-20T12:00:00+07:00', None, 0, frozenset({track_id})))
        manager.ocr_jobs.join()
        until = monotonic() + 7
        while len(storage.list()) < 4 and monotonic() < until:
            sleep(.025)
        events = sorted(storage.list(), key=lambda event: (event['source_kind'] != 'video', event['frame_number']))
        assert len(events) == 4 and all(event['id'] == event['event_id'] for event in events)
        assert [event['source_kind'] for event in events] == ['video', 'camera', 'camera', 'camera']
        assert [event['province_status'] for event in events[-2:]] == ['UNKNOWN', 'VALID']
        assert events[-1]['validation_reason'] == 'VEHICLE_TYPE_CONFLICT'
        rows = wait_for_result(client, events, ['MATCHED'] * 4)
        assert rows[events[0]['id']]['owner']['rg_lnumber'] == '6กล453'
        assert rows[events[1]['id']]['owner']['rg_lnumber'] == '1ขฐ9959'
    assert upstream.calls == [('6กล453', 0), ('1ขฐ9959', 0), ('1ขฐ9959', 0), ('1ขฐ9959', 0)]


def submit_consensus_frame(manager, source, plate, frame_number):
    manager.pipeline = SimpleNamespace(ocr_error=None, recognize=lambda _crop, vision: parse_ocr(
        f'{plate}\nกรุงเทพมหานคร', vision
    ))
    source.ocr_started()
    manager.ocr_jobs.put((source, np.zeros((16, 16, 3), dtype=np.uint8), Image.new('RGB', (8, 8)),
        dict(vehicle_type='model-label', classification_class_id=0, classification_confidence=.96,
             track_id=1, frame_number=frame_number), '2026-11-20T12:00:00+07:00', None, 0, frozenset({1})))
    manager.ocr_jobs.join()
    assert source.error is None


def test_one_lookup_before_consensus_promotes_same_event_without_exposing_owner(registry):
    storage, upstream = registry
    upstream.reply = lambda *_: central_page(owner('๖กล๔๕๓\u200b'))
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        manager = app_module.app.state.manager
        source = Source('fixture', 'fixture.mp4', 'video')
        submit_consensus_frame(manager, source, '๖กล๔๕๓\u200b', 1)
        event, = storage.list(include_pending=True)
        row = wait_for_result(client, [event], ['REVIEW'])[event['id']]
        assert row['verification_pending'] and row['ocr_consensus_status'] == 'PENDING'
        assert row['registry_match_status'] == 'EXACT_MATCH' and row['owner'] is None
        assert not client.get('/api/detection-logs', params={'scope': 'passed'}).json()['items']
        assert not storage.list() and not read_snapshot(storage.root / 'all.csv')
        assert client.get('/api/results/' + event['json_file']).status_code == 404
        submit_consensus_frame(manager, source, '6 กล 453', 2)
        final = wait_for_result(client, [event], ['MATCHED'])[event['id']]
        assert final['owner']['biog_name'] == 'Fixture owner'
        record = assert_final_snapshot(storage, event, 'MATCHED')
        assert record['ocr_consensus_status'] == 'CONFIRMED' and record['ocr_consensus_frames'] == [1, 2]
        assert record['frame_number'] == 1 and record['ocr_confirmation_frame'] == 2
        assert '๖กล๔๕๓' in record['raw_plate_number']
    assert upstream.calls == [('6กล453', 0)]
    assert_registry_csvs(storage, [event])


def test_changed_plate_rejects_old_owner_even_when_first_lookup_returns_late(registry):
    storage, upstream = registry
    started, release = Event(), Event()

    def response(plate, offset):
        if plate == FIRST:
            started.set()
            assert release.wait(7)
            return central_page(owner(plate, 'Old owner'))
        return central_page(owner(plate, 'New owner'))

    upstream.reply = response
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        manager = app_module.app.state.manager
        source = Source('fixture', 'rtsp://example.invalid', 'camera')
        submit_consensus_frame(manager, source, FIRST, 1)
        try:
            assert started.wait(5)
            submit_consensus_frame(manager, source, SECOND, 2)
            submit_consensus_frame(manager, source, SECOND, 3)
            second, first = storage.list(include_pending=True)
        finally:
            release.set()
        rows = wait_for_result(client, [first, second], ['REVIEW', 'MATCHED'])
        assert rows[first['id']]['owner'] is None
        assert rows[first['id']]['registration_reason'] == 'OCR_IDENTITY_CHANGED'
        assert rows[second['id']]['owner']['biog_name'] == 'New owner'
        assert assert_final_snapshot(storage, first, 'REVIEW')['registry']['owner_name'] is None
    assert_registry_csvs(storage, [first, second])
    assert upstream.calls == [(FIRST, 0), (SECOND, 0)]


def test_exact_match_recovers_after_restart_without_promoting_ocr_verification(registry):
    storage, upstream = registry
    central = CentralClient(config.CentralSettings.from_env(), httpx.MockTransport(upstream))
    try:
        worker = storage.registry_lookup = EventRegistryLookup(storage, RegistryService(central))
        event = save(storage, FIRST, ocr_confidence=None, track_id=1, frame_number=1)
        assert worker.process_one()
        assert worker.event_results([event['id']])[0]['verification_pending']
        assert not storage.list()
        reopened = Storage(storage.root)
        second = reopened.registry_lookup = EventRegistryLookup(reopened, RegistryService(central))
        with closing(reopened.connect()) as db, db:
            db.execute('UPDATE vehicle_event_registry SET verification_deadline=0 WHERE event_id=?', (event['id'],))
        assert second.process_one()
        row = second.event_results([event['id']])[0]
        assert row['registration_status'] == 'MATCHED' and row['owner'] and not row['verification_pending']
        assert row['ocr_consensus_status'] == 'UNCONFIRMED'
        assert_registry_csvs(reopened, [event])
    finally:
        central.close()
    assert upstream.calls == [(FIRST, 0)]


def test_conflicting_official_province_does_not_block_unique_plate_match(registry):
    storage, upstream = registry
    upstream.reply = lambda plate, _: central_page(owner(plate) | {'rg_province': 'จังหวัดเชียงใหม่'})
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        event = save(storage, FIRST)
        result = wait_for_result(client, [event], ['MATCHED'])[event['id']]
        assert result['owner']['rg_province'] == 'จังหวัดเชียงใหม่'
        assert assert_final_snapshot(storage, event, 'MATCHED')['province'] == 'กรุงเทพมหานคร'
    assert_registry_csvs(storage, [event])


@pytest.mark.parametrize(('raw', 'class_id', 'confidence', 'central', 'kind', 'source', 'status'), [
    ('1กก\nกรุงเทพมหานคร\n123', 1, .60, None, 'Motorcycle', 'OCR_PATTERN', 'NOT_REGISTERED'),
    ('1กก123', 1, .60, {'vehicle_type': 'Car'}, 'Car', 'CENTRAL', 'MATCHED'),
    ('กษ353\nกรุงเทพมหานคร', 0, .96, {'vehicle_type': 'รถจักรยานยนต์'}, 'Motorcycle', 'CENTRAL', 'MATCHED'),
    ('1กก123', 1, .60, {'rg_model': 'Motorcycle'}, 'Unknown', None, 'MATCHED'),
])
def test_vehicle_type_uses_central_then_local_evidence(registry, raw, class_id, confidence,
                                                      central, kind, source, status):
    storage, upstream = registry
    ocr = postprocess_ocr(parse_ocr(raw, dict(vehicle_type='model-label', classification_class_id=class_id,
                                             classification_confidence=confidence, ocr_confidence=.96)))
    plate = ocr.pop('plate_number')
    upstream.reply = lambda search, _: central_page(owner(search) | central) if central is not None else central_page()
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        event = save(storage, plate, **ocr)
        wait_for_result(client, [event], [status])
        saved = assert_final_snapshot(storage, event, status)
        assert saved['vehicle_type'] == kind and saved['vehicle_type_source'] == source
        assert saved['classifier_vehicle_type'] == ocr['classifier_vehicle_type']
        assert saved['local_vehicle_type'] == ocr['vehicle_type']
        assert saved['raw_ocr'] == raw and saved['validation_status'] == ocr['validation_status']
        sql_event = validated_event(saved['id'], saved, saved['order'], timestamp(saved['detected_at']))
        assert sql_event['vehicle_type'] == kind and sql_event['metadata'].obj['vehicle_type_source'] == source
        sql_registry, _ = registry_rows(saved['id'], saved)
        if status == 'MATCHED':
            assert sql_registry['owner_name'] == 'Fixture owner'
        item, = client.get('/api/detection-logs').json()['items']
        assert item['vehicle_type'] == kind
    assert upstream.calls == [(plate, 0)]


@pytest.mark.parametrize('frame_count', [1, 4])
def test_mp4_eof_does_not_wait_for_or_cancel_registry(registry, monkeypatch, tmp_path, frame_count):
    storage, upstream = registry
    started, release = Event(), Event()
    monkeypatch.setattr(sources_module, 'INTERVAL', .01)
    video_path = str(tmp_path / 'fixture.mp4')
    writer = cv2.VideoWriter(video_path, cv2.VideoWriter_fourcc(*'mp4v'), 20, (32, 32))
    assert writer.isOpened()
    for _ in range(frame_count):
        writer.write(np.zeros((32, 32, 3), dtype=np.uint8))
    writer.release()

    def response(plate, offset):
        started.set()
        assert release.wait(8)
        return central_page(owner(plate))

    upstream.reply = response
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        manager = app_module.app.state.manager
        vision = dict(box=[2, 2, 16, 16], vehicle_type='model-label', classification_class_id=0,
                      classification_confidence=.96)
        manager.pipeline = SimpleNamespace(vision_error=None, ocr_error=None,
            detect=lambda frame: [(vision, Image.new('RGB', (14, 14)))],
            recognize=lambda crop, result: parse_ocr('6กล453\nกรุงเทพมหานคร', result))
        source = manager.add('fixture', video_path, 'video')
        try:
            assert started.wait(6), source.error
            until = monotonic() + 5
            while source.status != 'finished' and monotonic() < until:
                sleep(.025)
            assert source.status == 'finished', source.error
            events = client.get('/api/events', params={'source_id': source.id}).json()
            event, = [event for event in events if event['registration_status'] == 'PENDING']
            assert manager.remove(source.id)
        finally:
            release.set()
        result = wait_for_result(client, [event], ['MATCHED'])[event['id']]
        assert result['owner']
        if frame_count == 1:
            assert result['ocr_consensus_status'] == 'UNCONFIRMED'
        stored = storage.list()
        assert len(stored) == 1 and stored[0]['registry']['status'] == 'MATCHED'
    assert_registry_csvs(storage, [event])
    assert upstream.calls == [('6กล453', 0)]


def test_registry_normalization_preserves_all_plate_components():
    for raw, wanted in [
        ('6 กล 453', '6กล453'), ('๖กล๔๕๓', '6กล453'), ('6กล453\u200b', '6กล453'),
        ('6กล453\n\t\r', '6กล453'), ('๑ขฐ๙๙๕๙', '1ขฐ9959'), ('1ขฐ 9959', '1ขฐ9959'),
        ('1ขฐ#9959', '1ขฐ#9959'),
    ]:
        assert normalize_registry_plate(raw) == wanted


def test_advanced_registry_search_and_scoped_history(registry):
    storage, upstream = registry
    older_source = Source('Older source', 'rtsp://example.invalid', 'camera')
    newer_source = Source('Newer source', 'rtsp://example.invalid', 'camera')
    for source in (older_source, newer_source):
        source.thread = SimpleNamespace(join=lambda timeout: None)
    vehicle_plate = '6กล453'

    def recorded(name, source_id, stamp, province='กรุงเทพมหานคร', rg_id='17', status='MATCHED', kind='camera'):
        event = save(storage, vehicle_plate, kind, source_id, detected_at=stamp, province=province)
        snapshot = dict(status=status, reason=None, checked_at=stamp, rg_id=rg_id,
                        owner_name=name, unit_name='Fixture unit', registered_plate=vehicle_plate)
        with closing(storage.connect()) as db, db:
            storage.finalize(db, event, snapshot)
        return event

    older = recorded('Previous registrant', older_source.id, '2026-11-20T15:00:00+00:00')
    newer = recorded('Previous registrant', newer_source.id, '2026-11-20T18:00:00+00:00')
    other = recorded('Other province', newer_source.id, '2026-11-20T16:00:00+00:00', 'เชียงใหม่', rg_id='19')
    unknown = recorded('Unconfirmed owner', newer_source.id, '2026-11-20T16:30:00+00:00',
                       rg_id=None, status='NOT_REGISTERED')
    recorded('Previous registrant', 'mp4-fixture', '2026-11-20T16:45:00+00:00', kind='video')
    upstream.reply = lambda *_: central_page(owner(vehicle_plate, 'Current registrant', 17)
                                              | {'rg_province': 'กรุงเทพมหานคร'})
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        manager = app_module.app.state.manager
        manager.sources.update({source.id: source for source in (older_source, newer_source)})
        cameras = '/api/camera-registry'
        response = client.post(cameras, json={'name': 'Fixture camera', 'location_label': 'Fixture location',
                                             'source_id': older_source.id})
        assert response.status_code == 201, response.text
        camera_id = response.json()['id']
        assert client.patch(f'{cameras}/{camera_id}', json={'source_id': newer_source.id}).status_code == 200

        def search(kind, query, **params):
            return client.get(HISTORY + '/advanced-search', params={'search_type':kind, 'q':query, **params})

        assert search('name', 'registrant').status_code == 200
        assert search('name', "x' OR 1=1--").json()['items'] == []
        named, = search('name', 'previous').json()['items']
        assert named['detections'] == 3 and named['registrant'] == 'Previous registrant'
        assert search('unit', 'FIXTURE', limit=1).json()['hasMore']
        assert search('unit', 'FIXTURE', limit=1, offset=1).json()['count'] == 1
        cameras = search('camera', camera_id).json()['items']
        assert len(cameras) == 2
        registered = next(row for row in cameras if row['registrant'] == 'Previous registrant')
        assert registered['detections'] == 2
        assert all(row['status'] == 'MATCHED' for row in cameras)
        assert not upstream.calls
        central, = search('plate', '๖ กล ๔๕๓').json()['items']
        assert central['registrant'] == 'Current registrant' and central['detections'] == 3
        detail = client.get(HISTORY + '/vehicle-detail', params={'reference':central['reference'], 'limit':1}).json()
        assert detail['central']['registrant'] == 'Current registrant'
        history = detail['history']
        assert history['total'] == 3 and history['items'][0]['event_id'] == newer['id']
        assert history['items'][0]['detected_at'] == '2026-11-21T01:00:00+07:00'
        assert history['items'][0]['location'] == 'Fixture location'
        assert history['items'][0]['recorded_registrant'] == 'Previous registrant'
        local = client.get('/api/detection-logs/' + unknown['id']).json()
        assert local['event_id'] == unknown['id'] and local['registry_status'] == 'NOT_REGISTERED'
        params = {'reference': central['reference']}
        path = f'{HISTORY}/history-evidence/{newer["id"]}/'
        assert client.get(path + 'full', params=params).content == (
            storage.root / newer['full_image']).read_bytes()
        assert client.get(path + 'crop', params=params).content == (
            storage.root / newer['crop_image']).read_bytes()
        assert client.get(f'{HISTORY}/history-evidence/{other["id"]}/full', params=params).status_code == 404
        (storage.root / newer['crop_image']).unlink()
        assert client.get(path + 'crop', params=params).status_code == 404
        upstream.reply = lambda *_: central_page(owner(vehicle_plate, 'New vehicle', 999))
        central_only, = search('plate', vehicle_plate).json()['items']
        assert central_only['detections'] == 0
        detail = client.get(HISTORY + '/vehicle-detail', params={'reference':central_only['reference']}).json()
        assert detail['history']['total'] == 0 and detail['central']['registrant'] == 'New vehicle'
        upstream.reply = lambda *_: (_ for _ in ()).throw(httpx.ReadTimeout('fixture timeout'))
        assert search('plate', vehicle_plate).status_code == 504
        detail = client.get(HISTORY + '/vehicle-detail', params=params).json()
        assert detail['central_issue'] == 'timeout' and detail['history']['total'] == 3
    assert not any(plate != vehicle_plate for plate, _ in upstream.calls)


def test_advanced_registry_keeps_local_access_and_evidence_reference_validation(registry):
    evidence_url = HISTORY + '/history-evidence/example/full'
    reference = {'reference': 'a' * 32}
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        params = {'search_type': 'name', 'q': 'fixture'}
        assert client.get(HISTORY + '/advanced-search', params=params).status_code == 200
        assert client.get(HISTORY + '/advanced-search', params=params, headers={'Origin': 'https://outside.invalid'}).status_code == 403
        response = client.get(evidence_url, params=reference)
        assert response.status_code == 404 and response.json()['detail'] == 'record_changed'
        assert client.get(evidence_url, params=reference, headers={'Origin': 'https://outside.invalid'}).status_code == 403
    with TestClient(app_module.app, base_url='http://localhost', client=('192.0.2.12', 50000)) as client:
        assert client.get(HISTORY + '/advanced-search', params=params).status_code == 403
        assert client.get(HISTORY + '/vehicle-detail', params={'reference': 'a' * 32}).status_code == 403
        assert client.get(evidence_url, params=reference).status_code == 403


def test_late_response_stays_with_original_event_while_the_queue_grows(registry, caplog):
    storage, upstream = registry
    caplog.set_level('INFO', logger='uvicorn.error.detection')
    started, release = Event(), Event()
    def response(plate, offset):
        if plate == FIRST:
            started.set()
            assert release.wait(5)
        return central_page(owner(plate, name='Owner ' + plate))
    upstream.reply = response
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        first = save(storage, FIRST, 'camera', 'camera-a')
        try:
            assert started.wait(5)
            new = save(storage, SECOND, 'camera', 'camera-a')
            other = save(storage, THIRD, 'camera', 'camera-b')
            pending = wait_for_result(client, [first, new, other], ['PENDING'] * 3)
            assert all(row['owner'] is None and row['checked_at'] is None for row in pending.values())
            recent = client.get('/api/events', params={'source_id': 'camera-a'}).json()
            assert [(item['id'], item['order'], item['registration_status']) for item in recent] == [
                (new['id'], new['order'], 'PENDING'), (first['id'], first['order'], 'PENDING'),
            ]
            page = client.get('/api/detection-logs', params={'scope': 'passed'}).json()
            assert not page['items']
            assert client.get('/api/detection-logs/revision').json()['sequence'] == 0
            assert client.get('/api/detection-logs/' + first['id']).status_code == 404
            assert client.get('/api/detection-logs/' + first['id'] + '/evidence/full').status_code == 200
            assert client.get('/api/results/' + first['full_image']).status_code == 200
            assert client.get('/api/results/' + first['json_file']).status_code == 404
            for route in ('/api/export.csv', '/api/detection-logs/export/csv'):
                content = client.get(route).text
                assert all(event['id'] not in content for event in (first, new, other))
            day = first['detected_at'][:10]
            assert not read_snapshot(storage.root / 'all.csv')
            assert not (storage.root / f'{day}.csv').exists()
            assert not (storage.root / first['json_file']).exists()
            assert (storage.root / first['full_image']).is_file()
            with closing(storage.connect()) as db, db:
                storage.registry_lookup.enqueue(db, first)
        finally:
            release.set()
        records = wait_for_result(client, [first, new, other], ['MATCHED'] * 3)
        assert records[first['id']]['owner']['rg_lnumber'] == FIRST
        assert records[new['id']]['owner']['rg_lnumber'] == SECOND
        assert records[other['id']]['owner']['rg_lnumber'] == THIRD
        assert len(storage.list()) == 3
        page = client.get('/api/detection-logs', params={'scope': 'passed'}).json()
        assert [(item['id'], item['order'], item['registration_status']) for item in page['items']] == [
            (other['id'], other['order'], 'MATCHED'), (new['id'], new['order'], 'MATCHED'),
            (first['id'], first['order'], 'MATCHED'),
        ]
        assert page['items'][0]['registry_snapshot']['owner']['biog_name'] == 'Owner ' + THIRD
        assert assert_final_snapshot(storage, first, 'MATCHED')['order'] == first['order']
    assert upstream.calls == [(FIRST, 0), (SECOND, 0), (THIRD, 0)]
    assert_registry_csvs(storage, [first, new, other])
    log_text = '\n'.join(record.getMessage() for record in caplog.records)
    assert all(message in log_text for message in ('Event queued', 'Lookup started', 'Lookup completed',
                                                   'Final event saved', first['id'], 'camera-a'))
    assert all(value not in log_text for value in (KEY, 'Owner ' + FIRST, 'Fixture unit'))


def test_multiple_matches_on_later_page_do_not_confirm_owner(registry):
    storage, upstream = registry
    upstream.reply = lambda plate, offset: (central_page(owner(plate), more=True, limit=1) if offset == 0
                                             else central_page(owner(plate, 'Another owner', 456), offset=1))
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        event = save(storage, FIRST)
        record = wait_for_result(client, [event], ['REVIEW'])[event['id']]
        assert record['registration_reason'] == 'AMBIGUOUS_REGISTRY' and record['owner'] is None
    assert upstream.calls == [(FIRST, 0), (FIRST, 1)]
    assert_registry_csvs(storage, [event])


def test_manual_and_automatic_agree_on_formatting_and_configured_owner_projection(registry, monkeypatch, caplog):
    storage, upstream = registry
    monkeypatch.setenv('VEHICLE_REGISTRY_FIELD_MAP', '{"registrant":"owner_label","organization":"unit_label"}')
    caplog.set_level('INFO', logger='uvicorn.error.vehicle_registry')
    caplog.set_level('DEBUG', logger='uvicorn.error.detection')
    upstream.reply = lambda *_: httpx.Response(200, json={
        'items': [{'RG_ID': 17, 'RG_LNUMBER': '๖\u200bกล ๔๕๓', 'BIOG_NAME': None, 'BIOG_UNITNAME': None,
                   'OWNER_LABEL': 'Mock operator', 'UNIT_LABEL': None}], 'count': 1, 'hasMore': False,
    })
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        manual = client.get('/api/vehicle-registry/search', params={'plate': ' ๖\u200bกล\n๔๕๓ '})
        assert manual.status_code == 200
        row, = manual.json()['items']
        assert row['registrant'] == 'Mock operator' and row['organization'] is None
        event = save(storage, '6กล453')
        result = wait_for_result(client, [event], ['MATCHED'])[event['id']]
        assert result['owner']['biog_name'] == row['registrant']
        assert result['owner']['biog_unitname'] == row['organization']
        assert result['owner']['rg_id'] == str(row['rg_id'])
    assert upstream.calls == [('6กล453', 0)] * 2
    assert_registry_csvs(storage, [event])
    logs = '\n'.join(record.getMessage() for record in caplog.records)
    for stage in ('REGISTRY_ELIGIBILITY', 'REGISTRY_QUEUE', 'REGISTRY_REQUEST', 'REGISTRY_RESPONSE',
                  'REGISTRY_MATCH', 'CSV_SYNC', 'EVENT_API'):
        assert any(stage in line and event['id'] in line for line in logs.splitlines()), stage
    assert not any(secret in logs for secret in ('Mock operator', KEY, '6กล453'))


@pytest.mark.parametrize('response', [
    {'items': [], 'count': 4, 'hasMore': False},
    {'items': [owner(FIRST)], 'count': 1, 'hasMore': True},
    {'items': [{'rg_id': 17, 'biog_name': 'Fixture owner'}], 'count': 1, 'hasMore': False},
])
def test_unverifiable_response_is_not_negative_result(registry, response):
    storage, upstream = registry
    upstream.reply = lambda *_: httpx.Response(200, json=response)
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        event = save(storage, FIRST)
        assert wait_for_result(client, [event], ['API_ERROR'])[event['id']]['registration_reason'] == 'invalid_response'
    assert_registry_csvs(storage, [event])


def test_negative_result_can_be_checked_again_and_next_event_does_not_reuse_it(registry):
    storage, upstream = registry
    upstream.reply = lambda *_: central_page()
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        first = save(storage, FIRST)
        wait_for_result(client, [first], ['NOT_REGISTERED'])
        upstream.reply = lambda plate, _: central_page(owner(plate))
        second = save(storage, FIRST, 'camera', 'camera-b')
        wait_for_result(client, [second], ['MATCHED'])
        assert client.post(f'{EVENTS}/{first["id"]}/retry').status_code == 202
        wait_for_result(client, [first], ['MATCHED'])
    assert upstream.calls == [(FIRST, 0)] * 3
    assert_registry_csvs(storage, [first, second])


def test_unexpected_lookup_failure_does_not_stop_worker(registry):
    storage, upstream = registry

    def response(plate, offset):
        if plate == FIRST:
            raise RuntimeError('fixture secret')
        return central_page(owner(plate))

    upstream.reply = response
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        events = [save(storage, FIRST), save(storage, SECOND)]
        rows = wait_for_result(client, events, ['API_ERROR', 'MATCHED'])
        assert rows[events[0]['id']]['registration_reason'] == 'lookup_failed'
        assert app_module.app.state.vehicle_event_lookup.thread.is_alive()
    assert_registry_csvs(storage, events)


def test_durable_queue_keeps_eligible_events_beyond_the_previous_capacity(registry, monkeypatch):
    storage, upstream = registry
    monkeypatch.setattr(EventRegistryLookup, 'start', lambda self: None)
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        events = [dict(id=f'queued-{index}', source_id='camera-a', plate_number=FIRST, digits='111',
                       province='กรุงเทพมหานคร', vehicle_type='Car', classification_class_id=0,
                       validation_status='VALID', ocr_confidence=.96, detected_at='2026-11-20T12:00:00+07:00')
                  for index in range(65)]
        for event in events:
            with closing(storage.connect()) as db, db:
                assert storage.registry_lookup.enqueue(db, event)
        wait_for_result(client, events, ['PENDING'] * len(events))
        assert not storage.list()
        assert not read_snapshot(storage.root / 'all.csv')
    assert not upstream.calls


@pytest.mark.parametrize(('upstream_status', 'attempts', 'reason'), [
    (401, 1, 'central_unauthorized'), (403, 1, 'central_forbidden'),
    (500, 2, 'central_unavailable'), ('timeout', 2, 'timeout'),
])
def test_only_transient_errors_are_retried(registry, upstream_status, attempts, reason):
    storage, upstream = registry
    def response(plate, offset):
        if upstream_status == 'timeout':
            raise httpx.ReadTimeout('fixture secret')
        return httpx.Response(upstream_status)
    upstream.reply = response
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        event = save(storage, FIRST)
        record = wait_for_result(client, [event], ['API_ERROR'])[event['id']]
        assert record['registration_reason'] == reason and record['owner'] is None
        assert assert_final_snapshot(storage, event, 'API_ERROR')['registry']['checked_at']
    assert len(upstream.calls) == attempts
    assert_registry_csvs(storage, [event])


def test_timeout_retry_keeps_event_pending_until_the_last_attempt_fails(registry):
    storage, upstream = registry
    retry_started, release = Event(), Event()

    def timeout(plate, offset):
        if len(upstream.calls) == 2:
            retry_started.set()
            assert release.wait(5)
        raise httpx.ReadTimeout('fixture timeout')

    upstream.reply = timeout
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        event = save(storage, FIRST)
        try:
            assert retry_started.wait(5)
            wait_for_result(client, [event], ['PENDING'])
            assert not storage.list()
            assert not read_snapshot(storage.root / 'all.csv')
            assert not (storage.root / event['json_file']).exists()
        finally:
            release.set()
        result = wait_for_result(client, [event], ['API_ERROR'])[event['id']]
        assert result['registration_reason'] == 'timeout'
    assert_registry_csvs(storage, [event])
    assert upstream.calls == [(FIRST, 0), (FIRST, 0)]


def test_jobs_are_claimed_once_across_workers_and_resume_after_backoff(registry, monkeypatch):
    storage, upstream = registry
    monkeypatch.setattr(event_lookup, 'RETRY_DELAY', 0)
    central = CentralClient(config.CentralSettings.from_env(), httpx.MockTransport(upstream))
    service = RegistryService(central)
    worker_a, worker_b = EventRegistryLookup(storage, service), EventRegistryLookup(storage, service)
    storage.registry_lookup = worker_a
    queued = save(storage, FIRST)
    started, release = Event(), Event()
    def response(plate, offset):
        if len(upstream.calls) == 1:
            started.set()
            assert release.wait(5)
            return httpx.Response(500)
        return central_page(owner(plate))
    upstream.reply = response
    try:
        with ThreadPoolExecutor(1) as executor:
            job = executor.submit(worker_a.process_one)
            try:
                assert started.wait(5)
                assert not worker_b.process_one()
            finally:
                release.set()
            assert job.result()
        assert worker_b.event_results([queued['id']])[0]['registration_status'] == 'MATCHED'
        assert upstream.calls == [(FIRST, 0), (FIRST, 0)]
    finally:
        central.close()


def test_unconfirmed_central_config_reports_error_and_keeps_event(registry, monkeypatch):
    storage, upstream = registry
    monkeypatch.setenv('VEHICLE_API_AUTH_TYPE', 'UNCONFIRMED')
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        event = save(storage, FIRST, 'camera', 'camera-a')
        result = wait_for_result(client, [event], ['API_ERROR'])[event['id']]
        assert result['registration_reason'] == 'registry_not_configured'
        assert client.get('/api/detection-logs/' + event['id']).status_code == 200
    with (storage.root / 'all.csv').open(encoding='utf-8-sig', newline='') as handle:
        assert next(csv.DictReader(handle))['event_id'] == event['id']
    assert not upstream.calls


def test_restart_recovers_staged_evidence_and_original_event_id(registry, monkeypatch):
    storage, upstream = registry
    with monkeypatch.context() as previous_process:
        previous_process.setattr(EventRegistryLookup, 'start', lambda self: None)
        with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
            event = save(storage, FIRST, 'camera', 'camera-a')
            wait_for_result(client, [event], ['PENDING'])
            assert not storage.list()
            assert (storage.root / event['crop_image']).is_file()
            assert not (storage.root / event['json_file']).exists()
            # An interrupted process can leave a claim behind, which the new worker reuses after expiry.
            with closing(storage.connect()) as db, db:
                db.execute("UPDATE vehicle_event_registry SET claim='old-worker', claimed_until=1 WHERE event_id=?",
                           (event['id'],))
    assert not upstream.calls

    reopened = Storage(storage.root)
    monkeypatch.setattr(app_module, 'Storage', lambda: reopened)
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        wait_for_result(client, [event], ['MATCHED'])
        final = assert_final_snapshot(reopened, event, 'MATCHED')
        assert final['registry']['owner_name'] == 'Fixture owner'
        assert final['order'] == event['order']
        assert len(reopened.list()) == 1
    assert upstream.calls == [(FIRST, 0)]


def test_opening_legacy_pending_queue_assigns_unique_visible_order(registry, monkeypatch):
    storage, upstream = registry
    monkeypatch.setattr(EventRegistryLookup, 'start', lambda self: None)
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)):
        old = save(storage, FIRST)
        new = save(storage, SECOND)
        with closing(storage.connect()) as db, db:
            db.execute("""UPDATE vehicle_event_registry SET
                pending_payload=json_remove(pending_payload, '$.order', '$.registration_status')""")
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        second, first = client.get('/api/events').json()
        assert (first['id'], second['id']) == (old['id'], new['id'])
        assert 0 < first['order'] < second['order']
        assert first['registration_status'] == second['registration_status'] == 'PENDING'
        assert storage.registry_lookup.process_one()
        assert assert_final_snapshot(storage, first, 'MATCHED')['order'] == first['order']
    assert upstream.calls == [(FIRST, 0)]


def test_explicit_retry_updates_json_and_database_without_adding_an_event(registry):
    storage, upstream = registry
    upstream.reply = lambda plate, offset: httpx.Response(403)
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        event = save(storage, FIRST)
        wait_for_result(client, [event], ['API_ERROR'])
        sequence = assert_final_snapshot(storage, event, 'API_ERROR')['order']
        until = monotonic() + 5
        path = storage.root / 'all.csv'
        while not (rows := read_snapshot(path)) and monotonic() < until:
            sleep(.025)
        assert rows[0]['registry_status'] == 'API_ERROR'
        upstream.reply = lambda plate, offset: central_page(owner(plate))
        retry = client.post(f'{EVENTS}/{event["id"]}/retry')
        assert retry.status_code == 202
        wait_for_result(client, [event], ['MATCHED'])
        assert assert_final_snapshot(storage, event, 'MATCHED')['order'] == sequence
        assert len(storage.list()) == 1
        assert client.post(f'{EVENTS}/{event["id"]}/retry').status_code == 409
    assert_registry_csvs(storage, [event])
    assert upstream.calls == [(FIRST, 0), (FIRST, 0)]


def test_failed_atomic_csv_replace_is_retried_without_another_lookup(registry, monkeypatch):
    storage, upstream = registry
    snapshot = storage.root / 'all.csv'
    original = snapshot.read_bytes()
    failed, release = Event(), Event()
    replace = type(snapshot).replace

    def locked(path, target):
        if target == snapshot and not release.is_set():
            failed.set()
            raise PermissionError('simulated locked CSV')
        return replace(path, target)

    monkeypatch.setattr(type(snapshot), 'replace', locked)
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        event = save(storage, FIRST)
        assert failed.wait(5)
        assert snapshot.read_bytes() == original
        release.set()
        until = monotonic() + 5
        while not read_snapshot(snapshot) and monotonic() < until:
            sleep(.025)
        assert_registry_csvs(storage, [event])
    assert not list(storage.root.rglob('*.tmp'))
    assert upstream.calls == [(FIRST, 0)]


def test_separate_storage_writers_serialize_csv_without_locking_event_database(registry, monkeypatch):
    storage, _ = registry
    other = Storage(storage.root)
    entered, release, second_writer = Event(), Event(), Event()
    write_snapshot = storage_module.write_snapshot

    def hold_first(path, *args):
        if path.name == 'all.csv':
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
            else:
                second_writer.set()
        return write_snapshot(path, *args)

    monkeypatch.setattr(storage_module, 'write_snapshot', hold_first)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(save, storage, FIRST)
        try:
            assert entered.wait(5)
            second = pool.submit(save, other, SECOND)
            until = monotonic() + 4
            while len(storage.list()) < 2 and monotonic() < until:
                sleep(.025)
            assert len(storage.list()) == 2
            assert not second_writer.is_set()
        finally:
            release.set()
        assert_registry_csvs(storage, [first.result(), second.result()])


def test_storage_retry_after_file_replacement_reuses_the_pending_event(registry, monkeypatch):
    storage, upstream = registry
    central = CentralClient(config.CentralSettings.from_env(), httpx.MockTransport(upstream))
    worker = storage.registry_lookup = EventRegistryLookup(storage, RegistryService(central))
    event = save(storage, FIRST)
    finalize = storage.finalize

    def interrupt_after_write(*args):
        finalize(*args)
        raise OSError('simulated interruption before SQLite commit')

    try:
        with monkeypatch.context() as interrupted:
            interrupted.setattr(storage, 'finalize', interrupt_after_write)
            with pytest.raises(OSError, match='simulated interruption'):
                worker.process_one()
        assert storage.list() == []
        assert storage.is_pending(event['id'])
        with closing(storage.connect()) as db, db:
            db.execute('UPDATE vehicle_event_registry SET claimed_until=0 WHERE event_id=?', (event['id'],))
        assert worker.process_one()
        assert not worker.process_one()
        assert_final_snapshot(storage, event, 'MATCHED')
        assert upstream.calls == [(FIRST, 0)]
    finally:
        central.close()


def test_registry_uses_detection_day_across_bangkok_midnight(registry):
    storage, upstream = registry
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        first = save(storage, FIRST, detected_at='2026-11-20T16:59:59+00:00')
        second = save(storage, SECOND, detected_at='2026-11-20T17:00:00+00:00')
        wait_for_result(client, [first, second], ['MATCHED', 'MATCHED'])
        response = client.get('/api/export.csv', params={'day': '2026-11-21'})
        assert [row['id'] for row in csv.DictReader(io.StringIO(response.content.decode('utf-8-sig')))] == [second['id']]
    all_rows = read_snapshot(storage.root / 'all.csv')
    assert read_snapshot(storage.root / '2026-11-20.csv') == all_rows[:1]
    assert read_snapshot(storage.root / '2026-11-21.csv') == all_rows[1:]
    assert [row['event_id'] for row in all_rows] == [first['id'], second['id']]
    assert upstream.calls == [(FIRST, 0), (SECOND, 0)]


def test_disabled_registry_keeps_confirmed_event_without_network(registry, monkeypatch):
    storage, upstream = registry
    monkeypatch.setenv('VEHICLE_API_ENABLED', 'false')
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        event = save(storage, FIRST)
        wait_for_result(client, [event], ['NOT_CHECKED'])
        assert assert_final_snapshot(storage, event, 'NOT_CHECKED')['registry']['checked_at'] is None
    assert not upstream.calls


def test_nonlocal_clients_and_web_origins_cannot_read_events_or_evidence(registry):
    with TestClient(app_module.app, base_url='http://localhost', client=('192.0.2.30', 50000)) as remote:
        for route in ('/api/events', '/api/detection-logs', '/api/results/all.csv', EVENTS):
            assert remote.get(route).status_code == 403
    with TestClient(app_module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as local:
        assert local.get('/api/events', headers={'Host': 'untrusted.example'}).status_code == 403
        assert local.get('/api/events', headers={'Origin': 'https://untrusted.example'}).status_code == 403
        assert local.get('/api/events', headers={'Origin': 'http://127.0.0.1:5173'}).status_code == 200
        assert local.get('/api/results/all.csv', headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
        assert local.get('/api/results/all.csv', headers={
            'Sec-Fetch-Site': 'cross-site', 'Referer': 'http://localhost:5173/',
        }).status_code == 200

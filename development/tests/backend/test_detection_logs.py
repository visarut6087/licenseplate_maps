import csv
import io
import json
from concurrent.futures import ThreadPoolExecutor
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import backend.app as module
from backend.history_csv import BACKUP_DIR, audit_history
from backend.storage import Storage


LOGS = '/api/detection-logs'


def jpeg_fixture(label):
    output = io.BytesIO()
    Image.new('RGB', (len(label), 3), (100, 100, 100)).save(output, format='JPEG')
    return output.getvalue()


def insert_event(db, event_id, day='2026-11-20', source='cam-1', **overrides):
    event = {
        'id': event_id, 'plate_number': 'กท0012', 'source_name': 'Entrance', 'source_id': source,
        'source_kind': 'camera', 'province': 'กรุงเทพมหานคร', 'vehicle_type': 'รถยนต์',
        'detected_at': day + 'T09:30:00+07:00', 'raw_text': 'OCR รุ่นทดสอบ',
        **overrides,
    }
    db.execute('INSERT INTO events(id, day, source, payload) VALUES (?, ?, ?, ?)',
               (event_id, day, source, json.dumps(event)))


@pytest.fixture
def logs_client(tmp_path, monkeypatch):
    storage = Storage(tmp_path / 'results')
    monkeypatch.setattr(module, 'Storage', lambda: storage)
    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')
    with storage.connect() as db:
        insert_event(db, 'legacy', day='2026-11-18', plate_number='01', full_image='legacy/full.jpg')
        insert_event(db, 'review', validation_status='review', validation_reason='Needs review',
                     full_image='review/full.jpg', crop_image='review/crop.jpg', detector_probability=.92)
        insert_event(db, 'invalid', source='file-1', source_kind='video', source_name='Test MP4',
                     vehicle_type='รถจักรยานยนต์', validation_status='INVALID', media_seconds=45.25,
                     crop_image='../outside.jpg')
        insert_event(db, 'valid', validation_status='VALID', source_name='Entrance rtsp://user:secret@test/cam')
        for index in range(105):
            insert_event(db, f'older-{index}')
    for name, image in [('legacy/full.jpg', b'legacy'), ('review/full.jpg', b'full-review'), ('review/crop.jpg', b'crop-review')]:
        path = storage.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(jpeg_fixture(image))
    (tmp_path / 'outside.jpg').write_bytes(b'outside')
    with TestClient(module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        yield client, storage


def test_search_full_history_filters_and_counts(logs_client):
    client, _ = logs_client
    first = client.get(LOGS, params={'limit': 2}).json()
    assert first['total'] == 109
    assert first['counts'] == {'VALID': 1, 'INVALID': 1, 'REVIEW': 1, 'NOT_EVALUATED': 106}
    assert [event['id'] for event in first['items']] == ['older-104', 'older-103']
    last = client.get(LOGS, params={'limit': 2, 'offset': 108}).json()['items']
    assert [event['id'] for event in last] == ['legacy']
    assert client.get(LOGS, params={'q': '01', 'date_to': '2026-11-18'}).json()['total'] == 1
    for query in ['กรุงเทพมหานคร', 'test MP4']:
        found = client.get(LOGS, params={
            'q': query, 'source_id': 'file-1', 'vehicle_type': 'รถจักรยานยนต์',
            'status': 'INVALID', 'date_from': '2026-11-20', 'date_to': '2026-11-20',
        }).json()
        assert found['total'] == found['counts']['INVALID'] == 1
    assert client.get(LOGS, params={'q': "%' OR 1=1 --"}).json()['total'] == 0
    assert client.get(LOGS, params={'date_from': '2026-11-20', 'date_to': '2026-11-18'}).status_code == 422
    assert {source['id'] for source in client.get(LOGS + '/filters').json()['sources']} == {'cam-1', 'file-1'}


def test_detail_evidence_path_and_validation(logs_client):
    client, _ = logs_client
    review = client.get(LOGS + '/review').json()
    assert review['validation_status'] == 'REVIEW' and review['validation_reason'] == 'Needs review'
    assert review['raw_text'] == 'OCR รุ่นทดสอบ' and review['detector_probability'] == .92
    assert client.get(LOGS + '/review/evidence/full').content == jpeg_fixture(b'full-review')
    assert client.get(LOGS + '/review/evidence/crop').content == jpeg_fixture(b'crop-review')
    invalid = client.get(LOGS + '/invalid').json()
    assert (invalid['media_seconds'], invalid['source_kind'], invalid['source_id']) == (45.25, 'video', 'file-1')
    assert client.get(LOGS + '/invalid/evidence/crop').status_code == 404
    assert client.get(LOGS + '/legacy/evidence/crop').status_code == 404
    assert client.get(LOGS + '/legacy').json()['validation_status'] == 'NOT_EVALUATED'
    assert client.get(LOGS + '/missing').status_code == 404
    assert 'secret' not in client.get(LOGS + '/valid').text


def test_scope_accepts_central_match_with_registrant_name(logs_client):
    client, storage = logs_client
    with storage.connect() as db:
        for event_id, status, name in (
            ('named', 'MATCHED', 'ผู้ลงทะเบียน ตัวอย่าง'),
            ('unnamed', 'MATCHED', '  '),
            ('ambiguous', 'REVIEW', 'ผู้ลงทะเบียน ตัวอย่าง'),
        ):
            insert_event(db, event_id, source='central-scope', validation_status='REVIEW',
                         validation_reason='NO_CLASSIFICATION', registry={'status': status, 'owner_name': name})

    query = {'source_id': 'central-scope'}
    passed = client.get(LOGS, params=query | {'scope': 'passed', 'status': 'VALID'}).json()
    assert passed['total'] == passed['counts']['VALID'] == 1
    event, = passed['items']
    assert (event['id'], event['display_status'], event['acceptance_source']) == ('named', 'VALID', 'CENTRAL')
    assert event['validation_status'] == 'REVIEW'
    detail = client.get(LOGS + '/named').json()
    assert detail['acceptance_source'] == 'CENTRAL' and detail['validation_reason'] == 'NO_CLASSIFICATION'

    review = client.get(LOGS, params=query | {'scope': 'review', 'status': 'REVIEW'}).json()
    assert {event['id'] for event in review['items']} == {'unnamed', 'ambiguous'}
    response = client.get(LOGS + '/export/csv', params=query | {'scope': 'passed'})
    row, = csv.DictReader(io.StringIO(response.content.decode('utf-8-sig')))
    assert (row['id'], row['validation_status'], row['display_status']) == ('named', 'REVIEW', 'VALID')


def test_ocr_scopes_share_threshold_with_pagination_and_export(logs_client, monkeypatch):
    from backend import ocr_logging
    monkeypatch.setattr(ocr_logging, 'OCR_DISPLAY_THRESHOLD', .90)

    client, storage = logs_client
    valid = dict(validation_status='VALID', plate_number='กข1234', classification_class_id=0)
    fixtures = {
        'above': valid | {'ocr_confidence': .94},
        'boundary': valid | {'ocr_confidence': .90},
        'below': valid | {'ocr_confidence': .8999},
        'invalid-ocr': valid | {'ocr_confidence': .99, 'validation_status': 'INVALID',
                                'validation_reason': 'INVALID_CHARACTERS', 'plate_number': 'กข★1234'},
        'unscored': valid | {'detector_probability': .99, 'classification_confidence': .99},
        'non-numeric': valid | {'ocr_confidence': '0.98'},
        'boolean': valid | {'ocr_confidence': True},
        'out-of-range': valid | {'ocr_confidence': 1.01},
        'conflict': valid | {'ocr_confidence': .97, 'validation_status': 'REVIEW',
                             'validation_reason': 'CLASSIFIER_FORMAT_CONFLICT'},
        'conflict-marked-valid': valid | {'ocr_confidence': .97, 'classifier_predicted_type': 'Car',
                                          'verified_vehicle_type': 'Motorcycle'},
        'missing-province': valid | {'ocr_confidence': .98, 'province': ''},
        'unknown-province': valid | {'ocr_confidence': .98, 'province': 'กข'},
        'incomplete-plate': valid | {'ocr_confidence': .98, 'plate_number': '1234'},
    }
    with storage.connect() as db:
        for event_id, data in fixtures.items():
            insert_event(db, event_id, source='ocr-scope', **data)

    query = {'source_id': 'ocr-scope'}
    passed = client.get(LOGS, params=query | {'scope': 'passed', 'limit': 1}).json()
    assert passed['ocr_display_threshold'] == .90 and passed['total'] == 2
    assert [event['id'] for event in passed['items']] == ['boundary']
    assert [event['id'] for event in client.get(LOGS, params=query | {
        'scope': 'passed', 'limit': 1, 'offset': 1, 'through': passed['through'],
    }).json()['items']] == ['above']

    history = client.get(LOGS, params=query | {'scope': 'review'}).json()
    items = {event['id']: event for event in history['items']}
    assert set(items) == fixtures.keys() - {'above', 'boundary'}
    assert items['below']['ocr_display_reason'] == 'OCR_CONFIDENCE_BELOW_THRESHOLD'
    assert items['invalid-ocr']['ocr_display_reason'] == 'INVALID_CHARACTERS'
    for event_id in ('conflict', 'conflict-marked-valid'):
        assert items[event_id]['ocr_display_reason'] == 'CLASSIFIER_FORMAT_CONFLICT'
    for event_id in ('unscored', 'boolean', 'non-numeric', 'out-of-range'):
        assert items[event_id]['ocr_confidence_status'] == 'UNAVAILABLE'
        assert items[event_id]['ocr_confidence'] is None
    assert client.get(LOGS, params=query | {'scope': 'all'}).json()['total'] == len(fixtures)
    assert client.get(LOGS + '/unscored').json()['raw_text'] == 'OCR รุ่นทดสอบ'
    report = client.get(LOGS + '/export/csv', params=query | {'scope': 'passed'})
    rows = list(csv.DictReader(io.StringIO(report.content.decode('utf-8-sig'))))
    assert [row['id'] for row in rows] == ['boundary', 'above']
    monkeypatch.setattr(ocr_logging, 'OCR_DISPLAY_THRESHOLD', .92)
    assert client.get(LOGS, params=query | {'scope': 'passed'}).json()['total'] == 1


def test_filtered_downloads_and_concurrent_write(logs_client):
    client, storage = logs_client
    params = {'status': 'REVIEW', 'q': 'entrance'}
    csv_file = client.get(LOGS + '/export/csv', params=params)
    rows = list(csv.DictReader(io.StringIO(csv_file.content.decode('utf-8-sig'))))
    assert [(row['id'], row['validation_status']) for row in rows] == [('review', 'REVIEW')]
    xlsx = client.get(LOGS + '/export/xlsx', params=params)
    assert xlsx.status_code == 200
    with ZipFile(io.BytesIO(xlsx.content)) as book:
        sheet = book.read('xl/worksheets/sheet1.xml')
        assert b'>REVIEW<' in sheet and b'>review<' in sheet and b'>invalid<' not in sheet
    assert 'validation_status' not in client.get('/api/export.csv').text.splitlines()[0]

    with storage.connect() as db, ThreadPoolExecutor(max_workers=1) as pool:
        insert_event(db, 'pending', validation_status='REVIEW')
        before = pool.submit(client.get, LOGS, params=params).result(timeout=5)
        assert before.json()['total'] == 1
        db.commit()
        after = pool.submit(client.get, LOGS, params=params).result(timeout=5)
        assert after.json()['total'] == 2


def test_fallback_orphans_and_pinned_revision(logs_client):
    client, storage = logs_client
    first = client.get(LOGS).json()
    legacy_folder = storage.root / '2026-11-20' / 'legacy-file'
    legacy_folder.mkdir(parents=True)
    (legacy_folder / 'ocr.json').write_text(json.dumps({
        'id': 'legacy-file', 'raw_text': 'saved JSON', 'plate_number': 'from file',
        'validation_status': 'VALID', 'crop_image': '2026-11-20/legacy-file/crop.jpg',
    }), encoding='utf-8')
    (legacy_folder / 'crop.jpg').write_bytes(jpeg_fixture(b'legacy crop'))
    with storage.connect() as db:
        insert_event(db, 'legacy-file', raw_text=None, plate_number='from SQLite')
    detail = client.get(LOGS + '/legacy-file').json()
    assert detail['raw_text'] == 'saved JSON'
    assert detail['plate_number'] == 'from SQLite'
    assert detail['validation_status'] == 'NOT_EVALUATED'
    assert client.get(LOGS + '/legacy-file/evidence/crop').content == jpeg_fixture(b'legacy crop')

    orphan_id = 'a' * 32
    orphan = storage.root / '2026-11-20' / orphan_id
    orphan.mkdir()
    (orphan / 'full.jpg').write_bytes(b'orphan preview')
    assert client.get(LOGS + '/orphans').json()['items'] == [
        {'event_id': orphan_id, 'day': '2026-11-20', 'files': ['full.jpg']}
    ]
    assert client.get(LOGS + '/' + orphan_id).status_code == 404
    assert client.get(LOGS + '/revision').json()['sequence'] == first['through'] + 1
    pinned = client.get(LOGS, params={'through': first['through']}).json()
    assert pinned['total'] == first['total'] and pinned['items'] == first['items']


def test_wal_allows_ocr_writer_to_commit_during_history_snapshot(logs_client):
    client, storage = logs_client
    count = client.get(LOGS).json()['total']
    with storage.connect() as reader, storage.connect() as writer:
        reader.execute('BEGIN')
        assert reader.execute('SELECT count(*) FROM events').fetchone()[0] == count
        writer.execute('PRAGMA busy_timeout=200')
        insert_event(writer, 'while-reading')
        writer.commit()
        assert reader.execute('SELECT count(*) FROM events').fetchone()[0] == count
    assert client.get(LOGS).json()['total'] == count + 1


def test_csv_history_fallback_integrity_and_original_files(tmp_path, monkeypatch):
    root = tmp_path / 'results'
    today = root / '2026-11-20'
    evidence = today / 'csv-only'
    evidence.mkdir(parents=True)

    def event(event_id, order, plate):
        return dict(id=event_id, order=order, detected_at='2026-11-20T09:30:00+07:00',
                    plate_number=plate, source_id='cam-1', source_name='Entrance', province='กรุงเทพมหานคร')

    def write(path, fields, rows):
        with path.open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)

    match = event('matches-index', 1, 'CSV old value')
    fallback = event('csv-only', 2, 'CSV older plate')
    daily = event('daily-only', 3, 'Daily older plate')
    write(root / 'all.csv', Storage.fields, [match, fallback])
    write(today / 'plates.csv', Storage.fields, [fallback, daily])
    write(root / 'summary.csv', Storage.summary_fields, [
        dict(zip(Storage.summary_fields, ('#2 | 2026-11-20T09:30:00+07:00',
                                         'CSV older plate | กรุงเทพมหานคร', 'รถยนต์', 'Entrance')))
    ])
    (evidence / 'crop.jpg').write_bytes(jpeg_fixture(b'csv crop'))
    (evidence / 'full.jpg').write_bytes(jpeg_fixture(b'csv full'))
    (evidence / 'ocr.json').write_text(json.dumps({'id': 'csv-only', 'raw_text': 'Original OCR JSON'}), encoding='utf-8')
    files = {path: path.read_bytes() for path in root.rglob('*.csv')}
    storage = Storage(root)
    backup = root / BACKUP_DIR
    assert all((backup / path.relative_to(root)).read_bytes() == original for path, original in files.items())
    assert not (root / 'summary.csv').exists() and not (today / 'plates.csv').exists()
    monkeypatch.setattr(module, 'Storage', lambda: storage)
    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')

    with TestClient(module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get(LOGS).json()['total'] == 3
        with storage.connect() as db:
            insert_event(db, 'matches-index', plate_number='SQLite current plate')
        page_one = client.get(LOGS, params={'q': 'older', 'limit': 1}).json()
        assert page_one['total'] == 2
        assert page_one['items'][0]['id'] == 'daily-only'
        page_two = client.get(LOGS, params={'q': 'older', 'limit': 1, 'offset': 1,
                                           'through': page_one['through'], 'indexed_through': page_one['indexed_through']}).json()
        assert page_two['items'][0]['id'] == 'csv-only'
        assert client.get(LOGS + '/matches-index').json()['plate_number'] == 'SQLite current plate'
        assert client.get(LOGS + '/csv-only').json()['history_origin'] == 'csv'
        assert client.get(LOGS + '/csv-only').json()['raw_text'] == 'Original OCR JSON'
        assert client.get(LOGS + '/csv-only/evidence/crop').content == jpeg_fixture(b'csv crop')
        assert client.get(LOGS + '/csv-only/evidence/full').content == jpeg_fixture(b'csv full')
        audit = client.get(LOGS + '/integrity').json()
        assert audit['preview_columns'] == Storage.summary_fields and not audit['preview_rows']
        assert any(issue['kind'] == 'SQLITE_ONLY' and issue['event_id'] == 'matches-index' for issue in audit['issues'])
        evidence_audit = client.get(LOGS + '/integrity', params={'include_evidence': True})
        assert evidence_audit.status_code == 200
        assert evidence_audit.json()['evidence_integrity']['findings']['LEGACY_ONLY'] == 1
        assert client.get('/api/results/' + BACKUP_DIR + '/all.csv').status_code == 404
        exported = client.get(LOGS + '/export/csv', params={'q': 'older'}).content.decode('utf-8-sig')
        assert [row['id'] for row in csv.DictReader(io.StringIO(exported))] == ['daily-only', 'csv-only']

    with storage.connect() as db:
        assert db.execute('SELECT count(*) FROM events').fetchone()[0] == 1
    storage.export_csv('2026-11-20')
    assert not audit_history(storage)['issues']
    assert all((backup / path.relative_to(root)).read_bytes() == original for path, original in files.items())
    report = json.loads((backup / 'migration-report.json').read_text(encoding='utf-8'))
    assert report['sources']['all.csv']['unmatched'] == 2
    assert report['sources']['2026-11-20/plates.csv']['unmatched'] == 2

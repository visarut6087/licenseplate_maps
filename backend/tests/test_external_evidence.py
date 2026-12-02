import csv
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import app as module
from backend.camera_registry import Registry
from backend.image_storage import ImageUploadWorker, StorageAPIError, UploadedImage, UploadSettings, relative_object_path
from backend.storage_backfill import queue_selected, read_selection
from backend.postgres_migration import dry_run
from backend.postgres_preflight import connect_options, preflight
from backend.storage import Storage


class MockImageStorage:
    def __init__(self, abort_after_first_write=False):
        self.files = {}
        self.calls = []
        self.abort_after_first_write = abort_after_first_write
        self.offline = False

    def upload(self, path, content, *, idempotency_key, timeout):
        self.calls.append(idempotency_key)
        self.files.setdefault(idempotency_key, content)
        if self.abort_after_first_write:
            self.abort_after_first_write = False
            raise TimeoutError('mock upload acknowledgement lost')
        return UploadedImage(path, idempotency_key)

    def download(self, image, *, max_bytes, timeout):
        if self.offline:
            raise TimeoutError('mock download unavailable')
        return self.files[image.file_id]


def save(storage, event_id='record-1'):
    source = SimpleNamespace(id='capture-1', name='Mock camera', kind='camera')
    event = dict(validation_status='VALID', plate_number='กข1234', province='กรุงเทพมหานคร',
                 vehicle_type='Car', classification_class_id=0, ocr_confidence=.95)
    return storage.save(event, np.zeros((32, 48, 3), dtype=np.uint8), Image.new('RGB', (12, 5)),
                        source, '2026-11-25T20:00:00+00:00', event_id=event_id)


def test_restart_retry_idempotency_proxy_and_csv(tmp_path, monkeypatch):
    root = tmp_path / 'results'
    storage = Storage(root)
    event = save(storage)
    assert save(storage) == event
    assert storage.image_queue.counts() == {'PENDING': 2}
    assert event['registration_status'] == 'NOT_CHECKED'
    adapter = MockImageStorage(abort_after_first_write=True)
    settings = UploadSettings()
    worker = ImageUploadWorker(storage.image_queue, adapter, settings)
    assert worker.process_one()
    with closing(storage.connect()) as db, db:
        status, error, attempts = db.execute(
            "SELECT status,error_code,attempts FROM local_image_queue WHERE kind='crop'").fetchone()
        assert (status, error, attempts) == ('PENDING', 'TIMEOUT', 1)
        db.execute("UPDATE local_image_queue SET retry_at=0 WHERE kind='crop'")

    storage = Storage(root)
    storage.image_worker = ImageUploadWorker(storage.image_queue, adapter, settings)
    assert storage.image_worker.process_one()
    assert storage.image_worker.process_one()
    assert not storage.image_worker.process_one()
    assert adapter.calls[0] == adapter.calls[1]
    assert len(adapter.files) == 2
    assert storage.image_queue.counts() == {'COMPLETED': 2}
    for kind, folder in (('full', 'full_images'), ('crop', 'plate_crops')):
        path, file_id, *_ = storage.image_queue.completed(event['id'], kind)
        assert path == f'licenseplate_maps/detection/{folder}/2026-11-26/{event["id"]}.jpg'
        assert file_id in adapter.files
        assert (root / event[kind + '_image']).exists()
    for name in ('all.csv', '2026-11-26.csv'):
        with (root / name).open(encoding='utf-8-sig', newline='') as handle:
            [row] = list(csv.DictReader(handle))
        assert row['event_id'] == event['id']
        assert row['full_upload_status'] == row['crop_upload_status'] == 'COMPLETED'

    monkeypatch.setattr(module, 'Storage', lambda: storage)
    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')
    with TestClient(module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        [visible] = client.get('/api/events').json()
        assert 'full_image' not in visible and 'json_file' not in visible
        path = visible['full_image_url']
        response = client.get(path)
        assert response.content == (root / event['full_image']).read_bytes()
        assert response.headers['Content-Type'] == 'image/jpeg'
        assert response.headers['X-Evidence-Source'] == 'storage'
        assert response.headers['Cache-Control'] == 'no-store'
        assert client.get(path, headers={'Origin': 'https://example.org'}).status_code == 403
        adapter.offline = True
        assert client.get(path).headers['X-Evidence-Source'] == 'local'
        (root / event['full_image']).unlink()
        assert client.get(path).status_code == 503
        adapter.offline = False
        assert client.get(path).content == response.content
        references = {kind: storage.image_queue.completed(event['id'], kind) for kind in ('full', 'crop')}
        storage.remote_image_reference = lambda event_id, kind: references.get(kind) if event_id == event['id'] else None
        with closing(storage.connect()) as db, db:
            db.execute('UPDATE local_image_queue SET object_path=NULL, file_id=NULL WHERE event_id=?', (event['id'],))
        (root / event['crop_image']).unlink()
        for kind in ('full', 'crop'):
            remote = client.get(path.rsplit('/', 1)[0] + '/' + kind)
            assert remote.headers['X-Evidence-Source'] == 'storage'
            assert remote.content == adapter.files[references[kind][1]]


def test_reservations_recover_expired_jobs_and_review_path(tmp_path):
    storage = Storage(tmp_path)
    event = save(storage)
    with closing(storage.connect()) as db, db:
        db.execute("UPDATE events SET payload=json_set(payload,'$.validation_status','REVIEW')")
    adapter = MockImageStorage()
    first = ImageUploadWorker(storage.image_queue, adapter, UploadSettings())
    second = ImageUploadWorker(storage.image_queue, adapter, UploadSettings())
    with ThreadPoolExecutor(max_workers=2) as pool:
        reservations = list(pool.map(lambda worker: worker.claim(), (first, second)))
    assert {job[1] for job, _ in reservations} == {'crop', 'full'}
    assert first.claim()[0] is None
    with closing(storage.connect()) as db, db:
        db.execute("UPDATE local_image_queue SET lease_until=0")
    assert second.process_one() and second.process_one()
    assert all(f'/review/{folder}/' in storage.image_queue.completed(event['id'], kind)[0]
               for kind, folder in (('full', 'full_images'), ('crop', 'plate_crops')))


def test_rejected_receipt_fails_without_discarding_evidence(tmp_path):
    storage = Storage(tmp_path)
    event = save(storage)

    class CorruptStorage(MockImageStorage):
        def download(self, image, *, max_bytes, timeout):
            return b'<html>unexpected response</html>'

    worker = ImageUploadWorker(storage.image_queue, CorruptStorage(), UploadSettings(max_retries=0))
    assert worker.process_one()
    assert storage.image_queue.completed(event['id'], 'crop') is None
    assert storage.list()[0]['crop_upload_status'] == 'FAILED'
    assert (tmp_path / event['crop_image']).exists()
    assert not (tmp_path / 'outside').exists()
    with pytest.raises(ValueError, match='Invalid event ID'):
        save(storage, '../outside')


def test_upload_restart_reconciles_unknown_writes_and_reuses_known_receipts(tmp_path):
    storage = Storage(tmp_path)
    save(storage)

    class RecoverableStorage(MockImageStorage):
        requires_upload_reconciliation = True

        def download(self, image, *, max_bytes, timeout):
            if getattr(self, 'verification_offline', False):
                raise TimeoutError()
            return super().download(image, max_bytes=max_bytes, timeout=timeout)

    adapter = RecoverableStorage()
    worker = ImageUploadWorker(storage.image_queue, adapter, UploadSettings())
    job, lease = worker.claim()
    assert job[1] == 'crop'
    assert worker.checkpoint(job[0], job[1], lease, error='UPLOAD_IN_FLIGHT')
    with closing(storage.connect()) as db, db:
        db.execute('UPDATE local_image_queue SET lease_until=0')

    restarted = ImageUploadWorker(storage.image_queue, adapter, UploadSettings())
    assert restarted.process_one()
    assert not adapter.calls
    adapter.verification_offline = True
    assert restarted.process_one()
    with closing(storage.connect()) as db, db:
        assert db.execute("SELECT status,error_code FROM local_image_queue WHERE kind='crop'").fetchone() == (
            'FAILED', 'UPLOAD_RECONCILIATION_REQUIRED')
        status, file_id = db.execute("SELECT status,file_id FROM local_image_queue WHERE kind='full'").fetchone()
        assert status == 'PENDING' and file_id
        db.execute("UPDATE local_image_queue SET retry_at=0 WHERE kind='full'")
    adapter.verification_offline = False
    assert restarted.process_one()
    assert len(adapter.calls) == 1
    assert storage.image_queue.counts() == {'COMPLETED': 1, 'FAILED': 1}
    assert storage.image_queue.reconciliation_count() == 1


def test_enabling_real_worker_keeps_preexisting_evidence_unqueued(tmp_path):
    storage = Storage(tmp_path)
    save(storage, 'historical-record')
    adapter = MockImageStorage()
    storage.image_worker = ImageUploadWorker(storage.image_queue, adapter, UploadSettings(), only_eligible=True)
    save(storage, 'new-record')
    assert storage.image_worker.process_one()
    assert storage.image_worker.process_one()
    assert not storage.image_worker.process_one()
    assert len(adapter.calls) == 2 and all('new-record.jpg' in call for call in adapter.calls)
    assert storage.image_queue.counts() == {'PENDING': 2, 'COMPLETED': 2}


def test_manifest_enables_only_selected_verified_historical_images(tmp_path):
    storage = Storage(tmp_path)
    event = save(storage, 'selected-record')
    save(storage, 'unselected-record')
    rows = []
    references = {}
    for kind in ('full', 'crop'):
        relative = event[kind + '_image']
        data = (tmp_path / relative).read_bytes()
        path = relative_object_path(event, kind)
        digest = hashlib.sha256(data).hexdigest()
        rows.append(dict(event_id=event['id'], image_type=kind.upper(), storage_path=path,
                         bytes=len(data), sha256=digest))
        references[(event['id'], kind.upper())] = (path, relative, len(data), digest, 'PENDING')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps(dict(version=1, storage_root='licenseplate_maps', images=rows)), encoding='utf-8')
    selection = read_selection(manifest, 'licenseplate_maps')
    wrong = dict(selection)
    key = (event['id'], 'FULL')
    wrong[key] = wrong[key] | {'sha256': '0' * 64}
    with pytest.raises(StorageAPIError, match='DIFFERS_FROM_POSTGRESQL'):
        queue_selected(tmp_path, wrong, references)
    with closing(storage.connect()) as db:
        assert db.execute('SELECT sum(upload_eligible) FROM local_image_queue').fetchone() == (0,)
    assert queue_selected(tmp_path, selection, references) == (2, 0)
    assert queue_selected(tmp_path, selection, references) == (0, 2)
    adapter = MockImageStorage()
    storage.image_worker = ImageUploadWorker(storage.image_queue, adapter, UploadSettings(), only_eligible=True)
    assert storage.image_worker.process_one() and storage.image_worker.process_one()
    assert not storage.image_worker.process_one()
    assert all('/selected-record.jpg' in call for call in adapter.calls)


def test_event_and_queue_rollback_together_and_retry_keeps_id(tmp_path, monkeypatch):
    storage = Storage(tmp_path)
    stage = storage.image_queue.stage

    def fail_after_staging(*args):
        stage(*args)
        raise OSError('mock disk failure')

    with monkeypatch.context() as mocked:
        mocked.setattr(storage.image_queue, 'stage', fail_after_staging)
        with pytest.raises(OSError):
            save(storage)
    assert storage.list() == []
    assert storage.image_queue.counts() == {}
    assert (tmp_path / '2026-11-26' / 'record-1' / 'full.jpg').is_file()
    event = save(storage)
    assert event['id'] == 'record-1'
    assert len(storage.list()) == 1
    assert storage.image_queue.counts() == {'PENDING': 2}


def test_postgres_preflight_requires_verified_tls_and_scoped_role():
    env = {'DB_HOST': 'db.test', 'DB_NAME': 'licenseplate', 'DB_PASSWORD': 'example', 'DB_SSLROOTCERT': 'ca.pem'}
    options, minimum, maximum = connect_options(env)
    assert options['user'] == 'lpr_backend'
    assert options['sslmode'] == 'verify-full'
    assert 'default_transaction_read_only=on' in options['options']
    assert (minimum, maximum) == (1, 5)
    assert preflight({}) == {'status': 'DATABASE_NOT_CONFIGURED'}
    for overrides in ({'DB_SSLMODE': 'disable'}, {'DB_USER': 'postgres'}, {'DB_SCHEMA': 'public'}):
        assert preflight(env | overrides) == {'status': 'UNSAFE_DATABASE_CONFIGURATION'}


def test_migration_reports_source_without_touching_it(tmp_path):
    storage = Storage(tmp_path)
    save(storage)
    cameras = Registry(tmp_path / 'cameras.sqlite3', SimpleNamespace(), tmp_path / 'configs')
    with cameras.connect():
        pass
    files = [tmp_path / name for name in ('index.sqlite3', 'cameras.sqlite3', 'all.csv')]
    before = [path.read_bytes() for path in files]
    result = dry_run(tmp_path)
    assert result['counts']['distinct_events'] == result['evidence']['full_found'] == result['evidence']['crop_found'] == 1
    assert result['registry_statuses'] == {'NOT_CHECKED': 1}
    assert result['issues'] == {}
    detailed = dry_run(tmp_path, include_manifest=True)
    assert detailed['classifications'] == {'LEGACY_ONLY': 1}
    [entry] = detailed['manifest']
    assert entry['event_id'] == 'record-1'
    assert set(entry['images']) == {'full', 'crop'}
    assert all(image['status'] == 'PRESENT' and len(image['sha256']) == 64 for image in entry['images'].values())
    assert detailed['evidence']['estimated_legacy_upload_bytes'] == sum(
        image['bytes'] for image in entry['images'].values())
    assert [path.read_bytes() for path in files] == before


def test_integrity_separates_legacy_and_reports_remote_metadata_anomalies(tmp_path, monkeypatch):
    from backend import integrity

    storage = Storage(tmp_path)
    save(storage)
    cameras = Registry(tmp_path / 'cameras.sqlite3', SimpleNamespace(), tmp_path / 'configs')
    with cameras.connect():
        pass
    monkeypatch.setattr(integrity, 'inspect_postgres', lambda _: (
        {'record-1'}, {'unrelated'}, [
            ('record-1', 'full', 'path', None, 123, 'wrong-hash', 'COMPLETED'),
        ],
    ))
    report = integrity.inspect_integrity(tmp_path, {'DB_ENGINE': 'postgresql'})
    assert report['postgresql'] == 'VERIFIED'
    assert report['pending_image_uploads'] == 0
    assert report['findings']['LEGACY_ONLY'] == 1
    assert report['findings']['HASH_MISMATCH'] == 1
    assert report['findings']['MISSING_REMOTE_IMAGE'] == 1
    assert report['findings']['ORPHAN_RECORD'] == 1

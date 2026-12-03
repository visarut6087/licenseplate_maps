import sqlite3
from contextlib import nullcontext
from hashlib import sha256
from threading import Event
from types import SimpleNamespace

from backend.image_storage import StorageAPIError
from backend.postgres_runtime import (PostgresStorage, configure_event_outbox, enqueue_triggers,
                                      projection, required_runtime_grants)
from backend.storage import Storage
from backend.vehicle_registry.event_lookup import EventRegistryLookup


def test_staging_trigger_keeps_only_latest_committed_revision():
    with sqlite3.connect(':memory:') as local:
        local.executescript("""
            CREATE TABLE events(id TEXT PRIMARY KEY, payload TEXT);
            CREATE TABLE postgres_outbox(kind TEXT, item_id TEXT, revision TEXT, retry_at REAL DEFAULT 0,
                PRIMARY KEY(kind,item_id));
        """ + '\n'.join(enqueue_triggers('events', 'id')))
        local.execute("INSERT INTO events VALUES ('event-1','pending')")
        old_revision = local.execute('SELECT revision FROM postgres_outbox').fetchone()[0]
        local.commit()
        local.execute("UPDATE events SET payload='final' WHERE id='event-1'")
        new_revision = local.execute('SELECT revision FROM postgres_outbox').fetchone()[0]
        assert old_revision != new_revision
        assert local.execute('DELETE FROM postgres_outbox WHERE revision=?', (old_revision,)).rowcount == 0
        local.rollback()
        assert local.execute('SELECT revision FROM postgres_outbox').fetchall() == [(old_revision,)]


def test_postgres_cutover_keeps_existing_local_events_out_of_sync_queue():
    with sqlite3.connect(':memory:') as local:
        local.executescript("""
            CREATE TABLE events(id TEXT PRIMARY KEY, payload TEXT);
            CREATE TABLE vehicle_event_registry(event_id TEXT PRIMARY KEY, pending_payload TEXT);
            INSERT INTO events VALUES ('legacy', 'original');
        """)
        configure_event_outbox(local)
        local.execute("UPDATE events SET payload='updated' WHERE id='legacy'")
        local.execute("INSERT INTO vehicle_event_registry VALUES ('legacy', 'pending')")
        local.execute("INSERT INTO events VALUES ('new', 'original')")
        assert local.execute('SELECT item_id FROM postgres_outbox').fetchall() == [('new',)]
        local.commit()
        configure_event_outbox(local)
        local.execute("DELETE FROM postgres_outbox WHERE item_id='new'")
        local.execute("UPDATE events SET payload='updated' WHERE id='new'")
        assert local.execute('SELECT item_id FROM postgres_outbox').fetchall() == [('new',)]
        assert local.execute('SELECT event_id FROM postgres_local_history').fetchall() == [('legacy',)]


def test_postgresql_projection_keeps_event_and_evidence_contract():
    event = dict(event_id='event-1', event_no=19, detected_at='2026-11-27T10:00:00+07:00',
                 source_id='source-1', plate_number='AA1234', province=None, track_id='2',
                 vehicle_type='Car', classifier_vehicle_type='Car', classifier_confidence=.91,
                 ocr_confidence=.9, validation_status='VALID', validation_reason=None, province_status=None,
                 ocr_structure_type='Car', media_seconds=6, detection_confidence=.95, province_similarity=None,
                 consensus_status='CONFIRMED', raw_ocr='raw OCR', normalized_ocr='{"plate_number": "AA1234"}',
                 metadata={'ocr_confirmation': 'OCR_CONFIDENCE'})
    registry = {'registry_status': 'MATCHED', 'rg_id': 22, 'owner_name': 'Fixture Owner'}
    source = {'source_name': 'Fixture MP4', 'source_type': 'MP4', 'camera_id': None}
    image = {'local_staging_path': '2026-11-27/event-1/full.jpg', 'upload_status': 'PENDING',
             'storage_file_id': 'internal-only-fixture'}
    result = projection((event, registry, source, None, image, None))
    assert (result['id'], result['order'], result['source_kind']) == ('event-1', 19, 'video')
    assert result['track_id'] == 2
    assert result['normalized_ocr'] == {'plate_number': 'AA1234'}
    assert result['registry']['rg_id'] == '22'
    assert result['registry']['owner_name'] == 'Fixture Owner'
    assert result['full_image'] == image['local_staging_path']
    assert result['full_upload_status'] == 'PENDING'
    assert 'internal-only-fixture' not in str(result)
    visitor = {'registration_no': 'VIS-fixture', 'name': 'Visitor Fixture', 'access_status': 'AUTHORIZED'}
    combined = projection((event, registry, source, None, image, None, visitor))
    assert combined['visitor_registration'] == visitor
    assert combined['registry']['owner_name'] == 'Fixture Owner'


def test_runtime_grants_require_update_only_for_written_relations():
    report = {'status': 'INSPECTED', 'public_write_risk': False, 'missing_relations': [],
              'lpr_usage': True, 'sequence_usage': [('plate_events_event_no_seq', True)],
              'relations': [('plate_events', 'r', True, True, False), ('cameras', 'r', True, True, False),
                            ('users', 'r', False, False, False)]}
    assert required_runtime_grants(report) == ['GRANT UPDATE ON TABLE lpr.plate_events TO lpr_backend;']


def test_pending_postgresql_lookup_never_returns_unverified_owner():
    event = {'id': 'fixture', 'source_id': 'camera-1', 'registration_status': 'PENDING',
             'registry': {'status': 'PENDING', 'reason': None}, 'ocr_consensus_status': 'PENDING',
             'pending_lookup_status': 'MATCHED', 'pending_lookup_checked_at': '2026-11-27T10:00:00+07:00'}
    lookup = EventRegistryLookup.__new__(EventRegistryLookup)
    lookup.storage = SimpleNamespace(backend_name='postgresql', records=lambda **_: [event])
    [result] = lookup.event_results(['fixture'])
    assert result['registration_status'] == 'REVIEW'
    assert result['verification_pending'] and result['owner'] is None


def test_retention_keeps_backup_until_postgres_and_remote_agree(tmp_path):
    storage = Storage(tmp_path)
    content = b'\xff\xd8\xfffixture\xff\xd9'
    local_image = tmp_path / 'full.jpg'
    local_image.write_bytes(content)
    digest = sha256(content).hexdigest()
    with storage.connect() as db:
        db.execute("""INSERT INTO local_image_queue(event_id,kind,local_path,file_size,sha256,status,file_id)
            VALUES ('event-a','full','full.jpg',?,?,'COMPLETED','file-a')""", (len(content), digest))
    row = ('event-a', 'full', 'full.jpg', 'file-a', len(content), digest, 'detection/full_images/full.jpg')
    expired = []

    def execute(query, params):
        assert 'uploaded_at <=' in query and params == (15,)
        return SimpleNamespace(fetchall=lambda: expired)

    def unavailable(*_):
        raise StorageAPIError('fixture offline')

    runtime = SimpleNamespace(root=tmp_path, connect=storage.connect, stop=Event(),
                              pool=SimpleNamespace(connection=lambda: nullcontext(SimpleNamespace(execute=execute))),
                              image_worker=SimpleNamespace(read_remote=unavailable))
    PostgresStorage.prune_staged_images(runtime)
    assert local_image.exists()
    expired.append(row)
    PostgresStorage.prune_staged_images(runtime)
    assert local_image.exists()
    runtime.image_worker.read_remote = lambda *_: content
    PostgresStorage.prune_staged_images(runtime)
    assert not local_image.exists()
    with storage.connect() as db:
        assert db.execute('SELECT staging_pruned FROM local_image_queue').fetchone() == (1,)

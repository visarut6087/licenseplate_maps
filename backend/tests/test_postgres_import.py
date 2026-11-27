import hashlib
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from backend import postgres_import as migration
from backend.camera_registry import Registry
from backend.storage import Storage


def test_source_snapshot_preserves_event_evidence_and_selected_attempt(tmp_path):
    cameras = Registry(tmp_path / 'cameras.sqlite3', SimpleNamespace(), tmp_path / 'configs')
    with cameras.connect():
        pass
    storage = Storage(tmp_path)
    source = SimpleNamespace(id='mp4-source', kind='video', name='Fixture MP4')
    stamp = '2026-11-25T20:00:00+00:00'
    data = dict(validation_status='VALID', vehicle_type='Car', plate_number='XY1234', ocr_consensus_status='CONFIRMED')
    attempt_id = storage.record_ocr_attempt(data, source, stamp, 0, 0)
    event = storage.save(data | {'ocr_attempt_id': attempt_id}, np.zeros((8, 8, 3), dtype=np.uint8),
                         Image.new('RGB', (8, 8)), source, stamp, event_id='event-id')

    rows = migration.source_snapshot(tmp_path)
    captured = rows['capture_sources'][('mp4-source',)]
    assert captured['source_type'] == 'MP4' and captured['camera_id'] is None
    assert rows['plate_events'][('event-id',)]['metadata'].obj['legacy_sequence'] == event['order']
    assert rows['vehicle_event_registry'][('event-id',)]['registry_status'] == event['registry']['status']
    evidence = rows['event_images'][('event-id', 'FULL')]
    assert '/full_images/2026-11-26/event-id.jpg' in evidence['storage_path']
    assert evidence['sha256'] == hashlib.sha256((tmp_path / event['full_image']).read_bytes()).hexdigest()
    attempt = rows['ocr_attempts'][(attempt_id,)]
    assert (attempt['source_id'], attempt['event_id'], attempt['selected_for_event']) == ('mp4-source', 'event-id', True)


def test_matched_registry_mapping_preserves_snapshot_without_promoting_review():
    owner = {'rg_id': '17', 'registered_plate': 'XY1234', 'checked_at': '2026-11-26T00:00:00Z',
             'owner_name': 'Fixture Owner', 'status': 'MATCHED'}
    result, master = migration.registry_rows('test-id', {'registry': owner, 'plate_number': 'XY1234'})
    assert result['rg_id'] == master['rg_id'] == 17
    assert result['owner_name'] == master['owner_name'] == 'Fixture Owner'
    result, master = migration.registry_rows('test-id', {'registry': owner | {'status': 'REVIEW'}})
    assert master is None and 'rg_id' not in result and 'owner_name' not in result


def test_apply_hits_permission_gate_before_opening_a_write_transaction(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, 'source_snapshot', lambda _: {table: {} for table in migration.KEYS})
    opened = []

    class ReadConnection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def connect(**kwargs):
        opened.append(kwargs)
        return ReadConnection()

    report = {
        'status': 'INSPECTED', 'public_write_risk': False, 'lpr_usage': False, 'missing_relations': [],
        'columns': [], 'sequence_usage': [('plate_events_event_no_seq', False)],
        'relations': [('plate_events', 'r', False, False, False), ('users', 'r', False, False, False)],
    }
    monkeypatch.setattr(migration, 'connect', connect)
    monkeypatch.setattr(migration, 'inspect', lambda _: report)
    env = dict(DB_HOST='fixture', DB_NAME='licenseplate', DB_PASSWORD='sample', DB_SSLROOTCERT='fixture.pem')
    result = migration.run(tmp_path, env, apply=True)
    assert result['status'] == 'IMPORT_BLOCKED_BY_PERMISSIONS'
    assert len(opened) == 1 and 'default_transaction_read_only=on' in opened[0]['options']
    assert any('ON TABLE lpr.plate_events' in grant for grant in result['missing_grants'])
    assert not any('lpr.users' in grant or 'public.' in grant for grant in result['missing_grants'])


def test_rerun_validates_same_identity_and_refuses_conflicting_event():
    row = dict(event_id='test-id', source_id='source', plate_number='XY1234', province=None,
               detected_at=migration.timestamp('2026-11-26T00:00:00Z'), event_status='FINALIZED')
    tables = {table: {} for table in migration.KEYS}
    tables['plate_events'][('test-id',)] = row

    class ExistingEvent:
        def __init__(self, identity):
            self.identity = identity

        def execute(self, statement, parameters):
            description = statement.as_string()
            assert '"lpr"."plate_events"' in description
            if description.startswith('INSERT'):
                assert 'ON CONFLICT ("event_id") DO NOTHING' in description
                return SimpleNamespace(rowcount=0)
            return SimpleNamespace(fetchone=lambda: self.identity)

    stored = tuple(row[field] for field in migration.VERIFY['plate_events'])
    assert migration.insert_rows(ExistingEvent(stored), tables)['plate_events'] == {'inserted': 0, 'verified': 1}
    with pytest.raises(migration.ImportBlocked, match='DESTINATION_IDENTITY_CONFLICT'):
        migration.insert_rows(ExistingEvent(('other-source', *stored[1:])), tables)

"""Audit the existing SQLite history before mapping it to the verified PostgreSQL schema."""

import argparse
import csv
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from pathlib import Path

from .config import RESULTS
from .history_csv import DAY, EVENT_ID, bangkok_day
from .image_storage import evidence_path, read_jpeg, valid_local_jpeg

REGISTRY_STATUSES = {'PENDING', 'MATCHED', 'NOT_REGISTERED', 'API_ERROR', 'REVIEW', 'NOT_CHECKED'}


@contextmanager
def read_source(path):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db


def source_schema(db):
    return {name: [row[0] for row in db.execute('SELECT name FROM pragma_table_info(?)', (name,))]
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def snapshot_map(cameras, schema, issues):
    by_source = defaultdict(set)
    if 'cameras' not in schema:
        issues['missing_camera_table'] += 1
        return set(), by_source
    rows = cameras.execute('SELECT id, source_id FROM cameras').fetchall()
    camera_ids = {camera for camera, _ in rows}
    if 'camera_source_history' in schema:
        rows.extend(cameras.execute('SELECT camera_id, source_id FROM camera_source_history'))
    for camera, source in rows:
        if camera not in camera_ids:
            issues['orphan_camera_source'] += 1
        if source:
            by_source[source].add(camera)
    return camera_ids, by_source


def compare_csv(root, events, issues):
    report = {}
    for path in sorted(root.glob('*.csv')):
        if path.name != 'all.csv' and not DAY.fullmatch(path.stem):
            continue
        if path.is_symlink():
            issues['unsafe_csv_reference'] += 1
            continue
        expected = {key for key, value in events.items() if path.name == 'all.csv' or value['day'] == path.stem}
        seen = set()
        counts = Counter()
        with path.open(encoding='utf-8-sig', newline='') as handle:
            for row in csv.DictReader(handle):
                counts['rows'] += 1
                event_id = row.get('event_id') or row.get('id')
                counts['missing_ids'] += int(not event_id)
                if event_id in seen:
                    counts['duplicate_ids'] += 1
                if not event_id:
                    continue
                seen.add(event_id)
                event = events.get(event_id)
                if event and row.get('registry_status') and row['registry_status'] != event['registry_status']:
                    counts['registry_status_mismatches'] += 1
                if event:
                    for kind in ('full', 'crop'):
                        relative = row.get(kind + '_image_path') or row.get(kind + '_path') or row.get(kind + '_image')
                        if relative and relative != event.get(kind + '_image'):
                            counts['evidence_reference_mismatches'] += 1
        counts['missing_indexed_events'] = len(expected - seen)
        counts['unmatched_csv_events'] = len(seen - expected)
        report[path.name] = dict(counts)
    if 'all.csv' not in report:
        issues['missing_all_csv'] += 1
    for day in {event['day'] for event in events.values()}:
        if day + '.csv' not in report:
            issues['missing_daily_csv'] += 1
    return report


def dry_run(root, *, include_manifest=False):
    issues = Counter()
    evidence = Counter()
    registry_statuses = Counter()
    events = {}
    source_ids = set()
    sequence_ids = set()
    manifest = []
    image_references = set()
    camera_file = root / 'cameras.sqlite3'
    camera_source = read_source(camera_file) if camera_file.exists() else closing(sqlite3.connect(':memory:'))
    with camera_source as cameras, read_source(root / 'index.sqlite3') as db:
        camera_schema, event_schema = source_schema(cameras), source_schema(db)
        camera_ids, sources = snapshot_map(cameras, camera_schema, issues)
        outbox_ids = ({row[0] for row in db.execute("SELECT item_id FROM postgres_outbox WHERE kind='event'")}
                      if 'postgres_outbox' in event_schema else set())
        local_history = ({row[0] for row in db.execute('SELECT event_id FROM postgres_local_history')}
                         if 'postgres_local_history' in event_schema else None)
        expired_backups = (set(db.execute("""SELECT event_id, kind, local_path FROM local_image_queue
            WHERE staging_pruned=1 AND status='COMPLETED'"""))
                           if 'staging_pruned' in event_schema.get('local_image_queue', ()) else set())
        for conn in (cameras, db):
            if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                issues['sqlite_integrity_failure'] += 1
        registry = {}
        if 'vehicle_event_registry' in event_schema:
            pending_field = 'pending_payload' in event_schema['vehicle_event_registry']
            registry = dict(db.execute('SELECT event_id, status FROM vehicle_event_registry'))
            pending = (dict(db.execute('SELECT event_id, pending_payload FROM vehicle_event_registry '
                                       "WHERE status='PENDING' AND pending_payload IS NOT NULL"))
                       if pending_field else {})
        else:
            pending = {}
        indexed_rows = db.execute('SELECT sequence,id,day,source,payload FROM events').fetchall()
        staged_rows = [(None, key, None, None, value) for key, value in pending.items()]
        for sequence, key, day, source, payload in indexed_rows + staged_rows:
            if key in events:
                issues['duplicate_event_id'] += 1
                continue
            try:
                if not isinstance(key, str) or not EVENT_ID.fullmatch(key):
                    raise ValueError
                event = json.loads(payload)
                detected_day = bangkok_day(event['detected_at'])
            except (TypeError, KeyError, ValueError):
                issues['invalid_event'] += 1
                continue
            order = sequence if sequence is not None else event.get('order')
            if type(order) is not int or order in sequence_ids:
                issues['invalid_or_duplicate_sequence'] += 1
            else:
                sequence_ids.add(order)
            source = source or event.get('source_id')
            if source:
                source_ids.add(source)
            else:
                issues['missing_event_source'] += 1
            if event.get('id') != key or (day and day != detected_day) or event.get('source_id') != source:
                issues['event_identity_mismatch'] += 1
            camera = event.get('camera_id')
            if camera and camera not in camera_ids:
                issues['unknown_camera_id'] += 1
            if not camera and len(sources.get(source, ())) > 1:
                issues['ambiguous_camera_id'] += 1
            if not camera and len(sources.get(source, ())) == 1:
                camera = next(iter(sources[source]))
            classification = ('PENDING_SYNC' if key in outbox_ids else
                              'LEGACY_ONLY' if local_history is None or key in local_history else
                              'PENDING_SYNC' if key in pending else
                              'POSTGRESQL_TRACKED')
            entry = dict(event_id=key, source_id=source, camera_id=camera,
                         classification=classification, images={})
            snapshot = event.get('registry')
            recorded = (snapshot.get('status') if isinstance(snapshot, dict) else None) or event.get('registration_status')
            status = recorded or registry.get(key) or 'NOT_CHECKED'
            registry_statuses[status if status in REGISTRY_STATUSES else 'UNMAPPED'] += 1
            issues['invalid_registry_status'] += int(status not in REGISTRY_STATUSES)
            if recorded and key in registry and recorded != registry[key]:
                issues['registry_status_mismatch'] += 1
            for kind in ('full', 'crop'):
                relative = event.get(kind + '_image')
                evidence[kind + '_references'] += bool(relative)
                target = evidence_path(root, relative, '.jpg')
                if target is None and (key, kind, relative) in expired_backups:
                    evidence['expired_local_backups'] += 1
                    entry['images'][kind] = {'status': 'LOCAL_BACKUP_EXPIRED'}
                elif target is None:
                    issues[f'missing_{kind}_evidence'] += 1
                    entry['images'][kind] = {'status': 'MISSING_LOCAL_IMAGE'}
                else:
                    evidence[kind + '_found'] += 1
                    if target in image_references:
                        issues['duplicate_image_reference'] += 1
                    image_references.add(target)
                    if include_manifest:
                        try:
                            content = read_jpeg(target)
                        except (OSError, ValueError):
                            issues[f'invalid_{kind}_evidence'] += 1
                            entry['images'][kind] = {'status': 'INVALID_LOCAL_IMAGE'}
                        else:
                            entry['images'][kind] = dict(status='PRESENT', path=relative, bytes=len(content),
                                                        sha256=hashlib.sha256(content).hexdigest())
                            if classification == 'LEGACY_ONLY':
                                evidence['estimated_legacy_upload_bytes'] += len(content)
                    elif not valid_local_jpeg(target):
                        issues[f'invalid_{kind}_evidence'] += 1
            if include_manifest:
                manifest.append(entry)
            companion = evidence_path(root, event.get('json_file'), '.json')
            if companion:
                evidence['json_found'] += 1
                try:
                    if json.loads(companion.read_text(encoding='utf-8-sig')).get('id') != key:
                        issues['json_event_id_mismatch'] += 1
                except (OSError, AttributeError, ValueError):
                    issues['invalid_companion_json'] += 1
            elif key not in pending:
                issues['missing_companion_json'] += 1
            if key not in pending:
                events[key] = dict(day=detected_day, registry_status=status,
                                   full_image=event.get('full_image'), crop_image=event.get('crop_image'))
            else:
                events[key] = None
    csv_report = compare_csv(root, {key: event for key, event in events.items() if event}, issues)
    report = dict(status='DRY_RUN', destination='NOT_VERIFIED', schema={'index': event_schema, 'cameras': camera_schema},
                counts=dict(indexed=len(indexed_rows), pending=len(staged_rows), distinct_events=len(events),
                            registry_rows=len(registry), orphan_registry_rows=len(registry.keys() - events.keys()),
                            cameras=len(camera_ids), capture_sources=len(source_ids)),
                registry_statuses=dict(registry_statuses), evidence=dict(evidence), csv=csv_report,
                issues={key: count for key, count in issues.items() if count})
    if include_manifest:
        report['manifest'] = manifest
        report['classifications'] = dict(Counter(entry['classification'] for entry in manifest))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', required=True)
    parser.add_argument('--results', type=Path, default=RESULTS)
    parser.add_argument('--include-manifest', action='store_true',
                        help='Include local event mappings and JPEG hashes in the JSON report.')
    args = parser.parse_args()
    try:
        print(json.dumps(dry_run(args.results, include_manifest=args.include_manifest), indent=2, ensure_ascii=True))
    except (OSError, sqlite3.Error, csv.Error, UnicodeError):
        parser.exit(1, 'Could not read the SQLite or CSV source snapshots.\n')

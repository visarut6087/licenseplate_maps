"""Read existing CSV snapshots without making them part of the event database."""

import csv
import io
import json
import math
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

from .registry_status import registry_status_display


EVENT_ID = re.compile(r'[A-Za-z0-9_-]{1,100}')
DAY = re.compile(r'\d{4}-\d{2}-\d{2}')
SUMMARY_FIELDS = ('ลำดับ / เวลา', 'ทะเบียน / จังหวัด', 'ประเภทรถ', 'แหล่งภาพ')
EVENT_FIELDS = ('order', 'id', 'detected_at', 'source_id', 'source_name', 'plate_number', 'digits',
                'province', 'vehicle_type', 'vehicle_probability', 'media_seconds', 'full_image', 'crop_image', 'json_file')
REGISTRY_CSV_FIELDS = ('owner_name', 'unit_name', 'registry_status', 'registry_status_display', 'registry_checked_at',
                       'rg_id', 'registered_plate')
REGISTRY_SUMMARY_FIELDS = ('ชื่อ-สกุล', 'หน่วยงาน')
SUMMARY_EVENT_ID = 'event_id'
BACKUP_DIR = '.csv-legacy'
BANGKOK = ZoneInfo('Asia/Bangkok')
UNIFIED_FIELDS = (
    'order', 'detected_at', 'plate_number', 'province', 'vehicle_type', 'owner_name', 'unit_name',
    'registry_status', 'registry_status_display', 'source_name', 'event_id', 'source_id', 'track_id', 'classifier_vehicle_type',
    'classifier_confidence', 'ocr_structure_type', 'ocr_confidence', 'validation_status', 'validation_reason',
    'province_status', 'registry_checked_at', 'rg_id', 'registered_plate', 'media_seconds', 'full_path', 'crop_path', 'json_path',
    'characters', 'digits', 'vehicle_probability', 'source_kind', 'frame_number', 'ocr_confirmation',
    'ocr_confidence_status', 'validation_rule', 'detector_probability', 'ocr_attempt_id',
    'ocr_consensus_status', 'registry_match_status', 'registry_verification_reason',
    'camera_name', 'area_name', 'access_status', 'registration_id',
    'full_image_path', 'crop_image_path', 'full_upload_status', 'crop_upload_status',
)
ALIASES = {'event_id': 'id', 'full_path': 'full_image', 'crop_path': 'crop_image', 'json_path': 'json_file',
           'full_image_path': 'full_image', 'crop_image_path': 'crop_image'}
PRIVATE_FIELDS = (*REGISTRY_CSV_FIELDS, *REGISTRY_SUMMARY_FIELDS)
NUMERIC_FIELDS = ('vehicle_probability', 'media_seconds', 'classifier_confidence', 'ocr_confidence',
                  'detector_probability', 'track_id', 'frame_number')
EMPTY_SCHEMA = 'CREATE TABLE events(sequence INTEGER PRIMARY KEY, id TEXT UNIQUE, day TEXT, source TEXT, payload TEXT)'


def bangkok_day(timestamp):
    value = datetime.fromisoformat(timestamp)
    return (value.astimezone(BANGKOK) if value.tzinfo else value).date().isoformat()


def csv_cell(value):
    if isinstance(value, str) and (value.startswith(('\t', '\r', '\n'))
                                   or value.lstrip().startswith(('=', '+', '-', '@'))):
        return "'" + value
    return value


def unified_row(event, event_id, sequence, extras=None):
    row = {field: event.get(ALIASES.get(field, field)) for field in UNIFIED_FIELDS}
    registry = event.get('registry') or {}
    if not isinstance(registry, dict):
        registry = {}
    status = registry.get('status') or event.get('registration_status') or 'NOT_CHECKED'
    row.update(event_id=event_id, order=sequence, registry_status=status,
               registration_id=event.get('registration_id'),
               registry_status_display=registry_status_display(status, registry.get('reason'), registry.get('match_status')),
               registry_match_status=registry.get('match_status'),
               registry_verification_reason=registry.get('reason'),
               registry_checked_at=registry.get('checked_at'), rg_id=registry.get('rg_id') if status == 'MATCHED' else None,
               registered_plate=registry.get('registered_plate') if status == 'MATCHED' else None,
               owner_name=registry.get('owner_name') if status == 'MATCHED' else None,
               unit_name=registry.get('unit_name') if status == 'MATCHED' else None)
    return {field: csv_cell(value) for field, value in ((extras or {}) | row).items()}


def csv_without_registry(content):
    rows = csv.reader(io.StringIO(content.decode('utf-8-sig'), newline=''))
    fields = next(rows, [])
    private_fields = PRIVATE_FIELDS
    if {'event_id', 'full_path', 'json_path'}.issubset(fields):
        public = {field for field in UNIFIED_FIELDS
                  if ALIASES.get(field, field) in EVENT_FIELDS and field not in ('full_image_path', 'crop_image_path')}
        private_fields = tuple(field for field in fields if field not in public)
    if set(SUMMARY_FIELDS).issubset(fields):
        private_fields += (SUMMARY_EVENT_ID,)
    if not any(field in private_fields for field in fields):
        return content
    columns = [index for index, field in enumerate(fields) if field not in private_fields]
    result = io.StringIO(newline='')
    writer = csv.writer(result)
    writer.writerow([fields[index] for index in columns])
    writer.writerows([row[index] if index < len(row) else '' for index in columns] for row in rows)
    return result.getvalue().encode('utf-8-sig')


def event_from_csv(row):
    event_id = row.get('event_id') or row.get('id') or ''
    timestamp = row.get('detected_at') or ''
    try:
        order = int(row.get('order') or '')
        day = bangkok_day(timestamp)
    except ValueError:
        return None
    if not EVENT_ID.fullmatch(event_id) or not 0 < order <= 9_223_372_036_854_775_807:
        return None
    result = {ALIASES.get(key, key): value for key, value in row.items()
              if key in (*EVENT_FIELDS, *UNIFIED_FIELDS) and key not in PRIVATE_FIELDS and value}
    for numeric in NUMERIC_FIELDS:
        if numeric in result:
            try:
                value = float(result.pop(numeric))
                if math.isfinite(value):
                    result[numeric] = value
            except ValueError:
                pass
    result['order'] = order
    result['id'] = event_id
    return day, result


def csv_files(root, *, include_legacy=False):
    root = root.resolve()
    files = [root / 'all.csv', *sorted(path for path in root.glob('*.csv') if DAY.fullmatch(path.stem))]
    if include_legacy:
        for parent in (root / BACKUP_DIR, root):
            if parent != root:
                files.append(parent / 'all.csv')
                files.extend(sorted(path for path in parent.glob('*.csv') if DAY.fullmatch(path.stem)))
            files.extend(sorted(path for path in parent.glob('*/plates.csv') if DAY.fullmatch(path.parent.name)))
    identities = []
    for path in files:
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            info = path.stat()
            identities.append((path, info.st_mtime_ns, info.st_size, path.relative_to(root).as_posix()))
        except OSError:
            continue
    return tuple(identities)


@lru_cache(maxsize=3)
def read_catalog(identities):
    records, files, issues = {}, {}, []
    for path, _, _, label in identities:
        try:
            with path.open(encoding='utf-8-sig', newline='') as handle:
                rows = csv.DictReader(handle)
                fields = set(rows.fieldnames or ())
                if not ({'order', 'detected_at'} <= fields and {'id', 'event_id'} & fields):
                    issues.append({'file': label, 'kind': 'UNSUPPORTED_HEADER'})
                    continue
                entries = files[label] = {}
                for line, row in enumerate(rows, start=2):
                    parsed = event_from_csv(row)
                    if parsed is None:
                        issues.append({'file': label, 'kind': 'UNVERIFIED_IDENTITY', 'line': line})
                        continue
                    day, event = parsed
                    partition = path.parent.name if path.name == 'plates.csv' else path.stem
                    if DAY.fullmatch(partition) and partition != day and not label.startswith(BACKUP_DIR + '/'):
                        issues.append({'file': label, 'kind': 'DATE_MISMATCH', 'event_id': event['id']})
                        continue
                    event_id = event['id']
                    if event_id in entries:
                        issues.append({'file': label, 'kind': 'DUPLICATE_CSV_ID', 'event_id': event_id})
                        continue
                    entries[event_id] = (day, event, row)
                    if event_id not in records:
                        records[event_id] = (day, event)
                    else:
                        preferred_day, preferred = records[event_id]
                        differences = changed_fields(preferred, event, compare_missing=False)
                        if differences:
                            issues.append({'file': label, 'kind': 'CSV_CONFLICT', 'event_id': event_id, 'fields': differences})
                        if preferred_day == day:
                            records[event_id] = (day, event | preferred)
        except (OSError, UnicodeError, csv.Error):
            issues.append({'file': label, 'kind': 'CSV_UNREADABLE'})
    return records, files, issues


def changed_fields(primary, secondary, compare_missing=True):
    def value(data, key):
        item = data.get(key)
        if item is None or item == '':
            return ''
        return str(float(item)) if key in ('vehicle_probability', 'media_seconds') and isinstance(item, (float, int)) else str(item)
    return [key for key in dict.fromkeys((*EVENT_FIELDS, *NUMERIC_FIELDS)) if key != 'id'
            and (compare_missing or (value(primary, key) and value(secondary, key)))
            and value(primary, key) != value(secondary, key)]


def read_index(storage, *, include_pending=False, event_id=None):
    if storage.backend_name == 'postgresql':
        return storage.history_index(include_pending=include_pending, event_id=event_id), True
    path = (storage.root / 'index.sqlite3').resolve()
    db = None
    try:
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
        db.execute('SELECT sequence,id,day,source,payload FROM events LIMIT 1').fetchone()
        return db, True
    except sqlite3.DatabaseError:
        if db is not None:
            db.close()
        db = sqlite3.connect(':memory:')
        db.execute(EMPTY_SCHEMA)
        return db, False


def merge_payload(indexed, fallback):
    primary = json.loads(indexed)
    if not isinstance(primary, dict):
        return fallback
    return json.dumps(json.loads(fallback) | {key: value for key, value in primary.items() if value not in (None, '')},
                      ensure_ascii=False)


def live_event_query(db, include_pending):
    query = 'SELECT sequence, id, day, source, payload FROM main.events'
    if include_pending and any(row[1] == 'pending_payload'
                               for row in db.execute('PRAGMA main.table_info(vehicle_event_registry)')):
        db.create_function('bangkok_day', 1, bangkok_day, deterministic=True)
        query += """
            UNION ALL
            SELECT json_extract(r.pending_payload, '$.order'), r.event_id,
                bangkok_day(json_extract(r.pending_payload, '$.detected_at')),
                json_extract(r.pending_payload, '$.source_id'), r.pending_payload
            FROM main.vehicle_event_registry r
            WHERE r.status='PENDING' AND json_valid(r.pending_payload)
              AND NOT EXISTS (SELECT 1 FROM main.events e WHERE e.id=r.event_id)
        """
    return query


@contextmanager
def history_connection(storage, event_id=None, *, include_pending=False):
    postgres = storage.backend_name == 'postgresql'
    records = {} if postgres else read_catalog(csv_files(storage.root, include_legacy=True))[0]
    selected = records.values() if event_id is None else [records[event_id]] if event_id in records else []
    db, _ = read_index(storage, include_pending=include_pending, event_id=event_id)
    with closing(db):
        db.create_function('merge_csv_payload', 2, merge_payload, deterministic=True)
        db.execute('CREATE TEMP TABLE csv_history(id TEXT PRIMARY KEY, sequence INTEGER, day TEXT, source TEXT, payload TEXT)')
        db.executemany('INSERT INTO csv_history VALUES (?,?,?,?,?)', (
            (event['id'], event['order'], day, event.get('source_id'), json.dumps(event, ensure_ascii=False))
            for day, event in selected
        ))
        db.execute(f"""CREATE TEMP VIEW indexed_events AS {live_event_query(db, include_pending)}""")
        origin = 'postgresql' if postgres else 'sqlite'
        db.execute(f"""CREATE TEMP VIEW log_events AS
            SELECT e.sequence, e.id, e.day, COALESCE(NULLIF(e.source,''), c.source) AS source,
                CASE WHEN NOT json_valid(e.payload) THEN COALESCE(c.payload, '{{}}')
                     WHEN c.id IS NULL THEN e.payload
                     ELSE merge_csv_payload(e.payload, c.payload) END AS payload,
                CASE WHEN c.id IS NOT NULL AND NOT json_valid(e.payload) THEN 'csv' ELSE '{origin}' END AS history_origin
            FROM indexed_events e LEFT JOIN csv_history c ON c.id=e.id
            UNION ALL
            SELECT c.sequence, c.id, c.day, c.source, c.payload, 'csv'
            FROM csv_history c WHERE NOT EXISTS (SELECT 1 FROM indexed_events e WHERE e.id=c.id)""")
        db.commit()
        yield db


def audit_history(storage):
    identities = csv_files(storage.root)
    _, files, catalog_issues = read_catalog(identities)
    issues = list(catalog_issues)
    existing = {identity[3] for identity in identities}
    indexed = {}
    db, available = read_index(storage)
    with closing(db):
        extras = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='csv_legacy_values'").fetchone():
            extras = dict(db.execute('SELECT event_id, fields FROM csv_legacy_values'))
        for sequence, event_id, day, source, payload in db.execute('SELECT sequence,id,day,source,payload FROM events'):
            try:
                event = json.loads(payload)
                row = unified_row(event, event_id, sequence, json.loads(extras.get(event_id, '{}')))
                indexed[event_id] = (bangkok_day(event['detected_at']), row)
            except (ValueError, AttributeError, TypeError, KeyError):
                issues.append({'file': 'index.sqlite3', 'kind': 'INVALID_PAYLOAD', 'event_id': event_id})
    expected = {'all.csv', *(f'{day}.csv' for day, _ in indexed.values())}
    issues.extend({'file': label, 'kind': 'MISSING_FILE'} for label in sorted(expected - existing))
    for label, entries in files.items():
        for event_id, (_, _, raw) in entries.items():
            if available and event_id not in indexed:
                issues.append({'file': label, 'kind': 'CSV_ONLY', 'event_id': event_id})
                continue
            if not available:
                continue
            canonical = indexed[event_id][1]
            fields = [key for key, value in canonical.items() if key not in raw or raw[key] != csv_string(value)]
            if fields:
                issues.append({'file': label, 'kind': 'FIELD_MISMATCH', 'event_id': event_id, 'fields': fields})
        scoped_day = None if label == 'all.csv' else label.removesuffix('.csv')
        for event_id, (day, _) in indexed.items():
            if (scoped_day is None or day == scoped_day) and event_id not in entries:
                issues.append({'file': label, 'kind': 'SQLITE_ONLY', 'event_id': event_id})

    all_rows = files.get('all.csv', {})
    daily_rows = {}
    for label, entries in files.items():
        if label != 'all.csv':
            daily_rows.update(entries)
    for event_id in all_rows.keys() | daily_rows.keys():
        if all_rows.get(event_id) != daily_rows.get(event_id):
            issues.append({'file': 'all.csv', 'kind': 'PARTITION_MISMATCH', 'event_id': event_id})
    preview = [(f"#{event['order']} | {event.get('detected_at', '')}",
                f"{event.get('plate_number', '')} | {event.get('province') or 'ไม่ทราบจังหวัด'}",
                event.get('vehicle_type', ''), event.get('source_name', ''))
               for _, event, _ in list(all_rows.values())[:10]]
    return {'sqlite_available': available, 'issues': issues[:100], 'issue_count': len(issues),
            'preview_columns': SUMMARY_FIELDS, 'preview_rows': preview}


def csv_string(value):
    return '' if value is None else str(value)

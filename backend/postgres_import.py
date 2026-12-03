"""Validate and import existing SQLite detection history into the deployed lpr schema."""

import argparse
import hashlib
import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from psycopg import Error, connect, sql
from psycopg.types.json import Jsonb

from .config import RESULTS, deployment_env
from .history_csv import BANGKOK, EVENT_ID
from .image_storage import evidence_path, read_jpeg, relative_object_path
from .ocr_logging import display_reason
from .postgres_migration import REGISTRY_STATUSES, dry_run, read_source
from .postgres_preflight import connect_options, inspect


KEYS = {
    'cameras': ('camera_id',),
    'capture_sources': ('source_id',),
    'registered_plates': ('rg_id',),
    'plate_events': ('event_id',),
    'vehicle_event_registry': ('event_id',),
    'event_images': ('event_id', 'image_type'),
    'ocr_attempts': ('attempt_id',),
}
VERIFY = {
    'capture_sources': ('source_type', 'camera_id'),
    'plate_events': ('source_id', 'plate_number', 'province', 'detected_at', 'event_status'),
    'vehicle_event_registry': ('registry_status', 'rg_id', 'registered_plate', 'checked_at', 'owner_name', 'unit_name'),
    'event_images': ('storage_path', 'local_staging_path', 'sha256'),
    'ocr_attempts': ('source_id', 'event_id', 'detected_at', 'selected_for_event'),
}
VEHICLE_TYPES = {'Car', 'Motorcycle', 'Unknown'}
VALIDATION = {'VALID', 'INVALID', 'REVIEW', 'NOT_EVALUATED'}
CONSENSUS = {'CONFIRMED', 'CONFLICT', 'UNAVAILABLE', 'NOT_REQUIRED'}
OCR_METADATA = (
    'box', 'characters', 'digits', 'frame_number', 'classification_class_id', 'classification_confidence',
    'classification_candidates', 'classification_reason', 'classifier_predicted_type', 'classifier_vehicle_label',
    'ocr_confirmation', 'ocr_consensus_frames', 'ocr_confirmation_confidence', 'ocr_confirmation_frame',
    'ocr_verification_reason', 'ocr_attempt_id', 'ocr_ambiguous', 'ocr_confidence_status', 'raw_plate_number',
    'raw_text', 'plate_display', 'province_display', 'province_match_method', 'validation_rule',
    'source_type', 'vehicle_type_display', 'vehicle_type_source', 'verified_vehicle_type',
    'local_vehicle_type', 'local_vehicle_type_source', 'ocr_validation_vehicle_type',
)


class ImportBlocked(Exception):
    pass


def timestamp(value):
    result = datetime.fromisoformat(value)
    return result if result.tzinfo else result.replace(tzinfo=BANGKOK)


def text_ocr(value):
    return value if value is None or isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def consensus(record):
    status = record.get('ocr_consensus_status')
    # The local queue's UNCONFIRMED does not distinguish conflicting frames from a missing result.
    return status if status in CONSENSUS else 'UNAVAILABLE'


def validated_event(event_id, record, sequence, event_time):
    metadata = {key: record[key] for key in OCR_METADATA if key in record}
    metadata['legacy_sequence'] = sequence
    return {key: record.get(key) for key in (
        'source_id', 'plate_number', 'province', 'classifier_vehicle_type', 'classifier_confidence',
        'ocr_confidence', 'ocr_structure_type', 'province_status', 'validation_reason', 'media_seconds',
    )} | dict(
        event_id=event_id, detected_at=event_time, metadata=Jsonb(metadata),
        track_id=text_ocr(record.get('track_id')), raw_ocr=text_ocr(record.get('raw_ocr')),
        normalized_ocr=text_ocr(record.get('normalized_ocr')), detection_confidence=record.get('detector_probability'),
        province_similarity=record.get('province_match_score'), vehicle_type=record.get('vehicle_type') or 'Unknown',
        validation_status=record.get('validation_status') or 'NOT_EVALUATED',
        consensus_status=consensus(record), ocr_display_reason=display_reason(record),
        event_status='FINALIZED', finalized_at=event_time,
    )


def registry_rows(event_id, event, *, allow_pending=False):
    owner = event.get('registry') or {}
    status = owner.get('status') or event.get('registration_status') or 'NOT_CHECKED'
    checked = timestamp(owner['checked_at']) if owner.get('checked_at') else None
    if (status not in REGISTRY_STATUSES or (status == 'PENDING' and not allow_pending)
            or (status in ('MATCHED', 'NOT_REGISTERED') and not checked)):
        raise ImportBlocked('REGISTRY_RESULT_INCOMPLETE')
    result = dict(event_id=event_id, registry_status=status, requested_plate=event.get('plate_number'),
                  match_status=owner.get('match_status'), verification_reason=owner.get('reason'), checked_at=checked)
    if status != 'MATCHED':
        return result, None
    if not owner.get('registered_plate') or not str(owner.get('rg_id', '')).isdigit():
        raise ImportBlocked('MATCHED_REGISTRY_IDENTITY_INCOMPLETE')
    details = {key: owner.get(key) for key in ('province_code', 'owner_name', 'unit_name')}
    details.update(owner_position=owner.get('position'), vehicle_brand=owner.get('brand'),
                   vehicle_model=owner.get('model'), vehicle_color=owner.get('color'), rg_id=int(owner['rg_id']))
    result.update(details, registered_plate=owner['registered_plate'])
    registration = dict(details, plate_number=owner['registered_plate'], province_name=event.get('province'),
                        vehicle_type=event.get('vehicle_type'), last_checked_at=checked)
    return result, registration


def source_snapshot(root):
    readiness = dry_run(root)
    if (readiness['issues'] or readiness['counts']['pending'] or readiness['counts']['orphan_registry_rows']
            or any(value for file in readiness['csv'].values() for key, value in file.items() if key != 'rows')):
        raise ImportBlocked('SOURCE_AUDIT_FAILED')
    tables = {table: {} for table in KEYS}

    def add(table, row):
        key = tuple(row[column] for column in KEYS[table])
        if key in tables[table]:
            raise ImportBlocked('DUPLICATE_SOURCE_IDENTITY')
        tables[table][key] = row

    camera_sources = defaultdict(set)
    with read_source(root / 'cameras.sqlite3') as cameras:
        cameras.row_factory = sqlite3.Row
        for camera in cameras.execute('SELECT * FROM cameras'):
            add('cameras', dict(camera_id=camera['id'], camera_name=camera['name'], location_name=camera['location_label'],
                                latitude=camera['latitude'], longitude=camera['longitude'], is_active=not camera['archived_at'],
                                created_at=timestamp(camera['created_at']), updated_at=timestamp(camera['updated_at'])))
            if camera['source_id']:
                camera_sources[camera['source_id']].add(camera['id'])
        for camera_id, source_id in cameras.execute('SELECT camera_id, source_id FROM camera_source_history'):
            camera_sources[source_id].add(camera_id)
    selected_attempts = {}
    with read_source(root / 'index.sqlite3') as db:
        for sequence, event_id, payload in db.execute('SELECT sequence,id,payload FROM events ORDER BY sequence'):
            event = json.loads(payload)
            event_time = timestamp(event['detected_at'])
            event_row = validated_event(event_id, event, sequence, event_time)
            if event_row['vehicle_type'] not in VEHICLE_TYPES or event_row['validation_status'] not in VALIDATION:
                raise ImportBlocked('EVENT_VALUE_OUTSIDE_TARGET_CONSTRAINT')
            source_id, kind = event['source_id'], event.get('source_kind')
            if not source_id or kind not in ('video', 'camera'):
                raise ImportBlocked('EVENT_SOURCE_UNMAPPED')
            source_type = 'MP4' if kind == 'video' else 'IP_CAMERA'
            camera_id = None
            if kind == 'camera':
                candidates = camera_sources[source_id]
                camera_id = event.get('camera_id') or (next(iter(candidates)) if len(candidates) == 1 else None)
            source = tables['capture_sources'].setdefault((source_id,), dict(
                source_id=source_id, source_name=event.get('source_name') or source_id, camera_id=camera_id,
                source_type=source_type, source_status='STOPPED', started_at=event_time,
            ))
            if source['source_type'] != source_type or source['camera_id'] != camera_id:
                raise ImportBlocked('SOURCE_IDENTITY_CONFLICT')
            source['started_at'] = min(source['started_at'], event_time)
            add('plate_events', event_row)
            result, registration = registry_rows(event_id, event)
            if result['checked_at']:
                event_row['finalized_at'] = max(event_time, result['checked_at'])
            if registration:
                key = (registration['rg_id'],)
                prior = tables['registered_plates'].get(key)
                if prior is None or registration['last_checked_at'] >= prior['last_checked_at']:
                    tables['registered_plates'][key] = registration
            add('vehicle_event_registry', result)
            for kind in ('full', 'crop'):
                relative = event[kind + '_image']
                image = evidence_path(root, relative, '.jpg')
                if image is None:
                    raise ImportBlocked('MISSING_LOCAL_EVIDENCE')
                data = read_jpeg(image)
                status = event.get(kind + '_upload_status')
                if status == 'COMPLETED':
                    raise ImportBlocked('COMPLETED_UPLOAD_REQUIRES_VERIFIED_RECEIPT')
                add('event_images', dict(event_id=event_id, image_type=kind.upper(),
                                         storage_path=relative_object_path(event, kind), local_staging_path=relative,
                                         upload_status='FAILED' if status == 'FAILED' else 'PENDING',
                                         file_size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
            if attempt_id := event.get('ocr_attempt_id'):
                if attempt_id in selected_attempts:
                    raise ImportBlocked('OCR_ATTEMPT_LINK_CONFLICT')
                selected_attempts[attempt_id] = (event_id, source_id)

    for file in root.glob('*/ocr_attempts.jsonl'):
        if file.is_symlink() or file.resolve() != root.resolve() / file.parent.name / file.name:
            raise ImportBlocked('UNSAFE_ATTEMPT_PATH')
        with file.open(encoding='utf-8-sig') as handle:
            for line in handle:
                attempt = json.loads(line)
                attempt_id, source_id = attempt['attempt_id'], attempt['source_id']
                if not EVENT_ID.fullmatch(attempt_id) or (source_id,) not in tables['capture_sources']:
                    raise ImportBlocked('OCR_ATTEMPT_IDENTITY_UNMAPPED')
                event_id, expected_source = selected_attempts.pop(attempt_id, (None, source_id))
                if expected_source != source_id or (event_id and attempt.get('stale')):
                    raise ImportBlocked('OCR_ATTEMPT_LINK_CONFLICT')
                detected_at = timestamp(attempt['detected_at'])
                source = tables['capture_sources'][(source_id,)]
                source['started_at'] = min(source['started_at'], detected_at)
                add('ocr_attempts', {key: attempt.get(key) for key in (
                    'plate_number', 'province', 'vehicle_type', 'classifier_confidence',
                    'ocr_confidence', 'validation_status', 'validation_reason',
                )} | dict(attempt_id=attempt_id, source_id=source_id, event_id=event_id, detected_at=detected_at,
                          track_id=text_ocr(attempt.get('track_id')), raw_ocr=text_ocr(attempt.get('raw_ocr')),
                          normalized_ocr=text_ocr(attempt.get('normalized_ocr')), consensus_status=consensus(attempt),
                          selected_for_event=bool(event_id)))
    if selected_attempts:
        raise ImportBlocked('MISSING_SELECTED_OCR_ATTEMPT')
    if len(tables['plate_events']) != readiness['counts']['indexed']:
        raise ImportBlocked('SOURCE_CHANGED_DURING_AUDIT')
    return tables


def required_import_grants(report):
    if report['status'] != 'INSPECTED' or report['public_write_risk'] or report['missing_relations']:
        raise ImportBlocked('UNVERIFIED_OR_UNSAFE_DESTINATION')
    grants = [] if report['lpr_usage'] else ['GRANT USAGE ON SCHEMA lpr TO lpr_backend;']
    for name, _, read, insert, _ in report['relations']:
        if name not in KEYS:
            continue
        missing = [privilege for privilege, allowed in (('SELECT', read), ('INSERT', insert)) if not allowed]
        if missing:
            grants.append(f"GRANT {', '.join(missing)} ON TABLE lpr.{name} TO lpr_backend;")
    if not dict(report['sequence_usage']).get('plate_events_event_no_seq'):
        grants.append('GRANT USAGE ON SEQUENCE lpr.plate_events_event_no_seq TO lpr_backend;')
    return grants


def insert_rows(db, tables):
    counts = {}
    for table, keys in KEYS.items():
        inserted = 0
        relation = sql.Identifier('lpr', table)
        for key, row in tables[table].items():
            statement = sql.SQL('INSERT INTO {} ({}) VALUES ({}) ON CONFLICT ({}) DO NOTHING').format(
                relation, sql.SQL(', ').join(map(sql.Identifier, row)),
                sql.SQL(', ').join(sql.Placeholder() for _ in row),
                sql.SQL(', ').join(map(sql.Identifier, keys)),
            )
            inserted += db.execute(statement, tuple(row.values())).rowcount
            if fields := VERIFY.get(table):
                check = sql.SQL('SELECT {} FROM {} WHERE {}').format(
                    sql.SQL(', ').join(map(sql.Identifier, fields)), relation,
                    sql.SQL(' AND ').join(sql.SQL('{} = %s').format(sql.Identifier(name)) for name in keys),
                )
                found = db.execute(check, key).fetchone()
                if found != tuple(row.get(field) for field in fields):
                    raise ImportBlocked('DESTINATION_IDENTITY_CONFLICT_' + table.upper())
        counts[table] = dict(inserted=inserted, verified=len(tables[table]))
    return counts


def source_signature(root):
    paths = set(root.glob('*.csv')) | set(root.glob('*/ocr_attempts.jsonl'))
    paths.update(root / (name + suffix) for name in ('index.sqlite3', 'cameras.sqlite3') for suffix in ('', '-wal'))
    signature = {}
    for path in paths:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        if path.name.endswith('-wal') and stat.st_size <= 32:
            # A read-only connection can create an empty SQLite WAL without changing rows.
            continue
        signature[path] = (stat.st_size, stat.st_mtime_ns)
    return signature


def run(root, env, *, apply=False):
    signature = source_signature(root) if apply else None
    tables = source_snapshot(root)
    report = {'source_counts': {table: len(rows) for table, rows in tables.items()}}
    options, *_ = connect_options(env)
    with connect(**options) as db:
        destination = inspect(db)
        grants = required_import_grants(destination)
        columns = defaultdict(set)
        for table, column, *_ in destination['columns']:
            columns[table].add(column)
        if any(set(row) - columns[table] for table, rows in tables.items() for row in rows.values()):
            raise ImportBlocked('DESTINATION_COLUMNS_MISMATCH')
        report['missing_grants'] = grants
        if grants or not apply:
            return report | {'status': 'IMPORT_BLOCKED_BY_PERMISSIONS' if grants else 'IMPORT_DRY_RUN'}
    # Use a fresh transaction for explicit imports. The application remains in its current mode.
    with connect(**options) as db:
        db.execute('SET TRANSACTION READ WRITE')
        if required_import_grants(inspect(db)):
            raise ImportBlocked('IMPORT_PERMISSIONS_CHANGED')
        if signature != source_signature(root):
            raise ImportBlocked('SOURCE_CHANGED_BEFORE_IMPORT')
        report['destination'] = insert_rows(db, tables)
        if signature != source_signature(root):
            raise ImportBlocked('SOURCE_CHANGED_DURING_IMPORT')
    return report | {'status': 'IMPORTED'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=RESULTS)
    parser.add_argument('--apply', action='store_true', help='Explicitly commit the verified history import.')
    args = parser.parse_args()
    try:
        result = run(args.results, deployment_env(), apply=args.apply)
    except ImportBlocked as error:
        result = {'status': str(error)}
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, Error) as error:
        result = {'status': 'IMPORT_FAILED', 'error': type(error).__name__}
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['status'] in ('IMPORT_DRY_RUN', 'IMPORTED') else 1)

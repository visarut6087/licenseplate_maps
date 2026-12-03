"""PostgreSQL event storage with the local worker queues as a durable outbox."""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from threading import Event, Thread
from time import time

from fastapi import HTTPException
from psycopg import Error, sql
from psycopg_pool import ConnectionPool

from .config import RESULTS
from .alert_engine import record_event_alerts
from .area_access import record_postgres_access
from .history_csv import EMPTY_SCHEMA, bangkok_day, live_event_query
from .image_storage import StorageAPIError, UploadedImage, checked_jpeg, evidence_path, read_jpeg, relative_object_path
from .postgres_import import (KEYS, ImportBlocked, consensus, registry_rows, required_import_grants,
                              text_ocr, timestamp, validated_event)
from .postgres_preflight import connect_options, inspect
from .storage import Storage

log = logging.getLogger(__name__)
EVIDENCE_RETENTION_DAYS = 15
REGISTRY_METADATA_FIELDS = ('rg_owner', 'has_vehicle_image', 'has_license_file', 'has_tax_file', 'central_vehicle_type')
WRITABLE = {'capture_sources', 'registered_plates', 'plate_events', 'vehicle_event_registry',
            'event_images', 'ocr_attempts'}
EVENTS = """
    SELECT to_jsonb(e), to_jsonb(r), to_jsonb(s), to_jsonb(c), to_jsonb(f), to_jsonb(p)
      FROM lpr.plate_events e
      LEFT JOIN lpr.vehicle_event_registry r ON r.event_id=e.event_id
      LEFT JOIN lpr.capture_sources s ON s.source_id=e.source_id
      LEFT JOIN lpr.cameras c ON c.camera_id=s.camera_id
      LEFT JOIN lpr.event_images f ON f.event_id=e.event_id AND f.image_type='FULL'
      LEFT JOIN lpr.event_images p ON p.event_id=e.event_id AND p.image_type='CROP'
"""
VISITOR_EVENTS = EVENTS.replace('to_jsonb(p)', """to_jsonb(p),
    (SELECT jsonb_build_object('registration_no', v.registration_no, 'name', v.owner_name,
             'organization', v.unit_name, 'valid_until', v.valid_until, 'access_status', a.access_status)
       FROM lpr.area_access_logs a
       JOIN lpr.area_vehicle_registrations v ON v.registration_id=a.registration_id AND v.area_id=a.area_id
      WHERE a.event_id=e.event_id AND v.registration_type='VISITOR'
      ORDER BY a.access_log_id DESC LIMIT 1)""", 1)


def required_runtime_grants(report):
    grants = required_import_grants(report)
    grants.extend(f'GRANT UPDATE ON TABLE lpr.{name} TO lpr_backend;'
                  for name, _, _, _, update in report['relations'] if name in WRITABLE and not update)
    return grants


def upsert(db, table, row, *, update=False, where=None):
    columns = sql.SQL(', ').join(map(sql.Identifier, row))
    values = sql.SQL(', ').join(sql.Placeholder() for _ in row)
    keys = sql.SQL(', ').join(map(sql.Identifier, KEYS[table]))
    action = sql.SQL('DO NOTHING')
    if update:
        changes = sql.SQL(', ').join(
            sql.SQL('{0}=EXCLUDED.{0}').format(sql.Identifier(name)) for name in row if name not in KEYS[table]
        )
        action = sql.SQL('DO UPDATE SET {}').format(changes)
        if where is not None:
            action += sql.SQL(' WHERE ') + where
    query = sql.SQL('INSERT INTO {} AS target ({}) VALUES ({}) ON CONFLICT ({}) {}').format(
        sql.Identifier('lpr', table), columns, values, keys, action,
    )
    return db.execute(query, tuple(row.values())).rowcount


def projection(row):
    event, registry, source, camera, full, crop, *visitor = row
    images = {'full': full or {}, 'crop': crop or {}}
    stamp = event['detected_at']
    event_id = event['event_id']
    record = dict(event['metadata'] or {})
    record.pop('visitor_registration', None)
    if visitor and visitor[0]:
        record['visitor_registration'] = visitor[0]
    track_id = event['track_id']
    if isinstance(track_id, str) and track_id.isascii() and track_id.isdigit():
        track_id = int(track_id)
    record.update({key: event[key] for key in (
        'source_id', 'plate_number', 'province', 'vehicle_type', 'ocr_confidence', 'classifier_confidence',
        'classifier_vehicle_type', 'validation_status', 'validation_reason', 'province_status',
        'ocr_structure_type', 'media_seconds',
    )})
    record.update(id=event_id, event_id=event_id, order=event['event_no'], detected_at=stamp,
                  track_id=track_id, detector_probability=event['detection_confidence'],
                  province_match_score=event['province_similarity'],
                  ocr_consensus_status=event['consensus_status'], raw_text=record.get('raw_text', event['raw_ocr']),
                  raw_ocr=event['raw_ocr'])
    try:
        normalized = json.loads(event['normalized_ocr'] or 'null')
    except (ValueError, TypeError):
        normalized = None
    if isinstance(normalized, dict):
        record['normalized_ocr'] = normalized
    if source:
        record.update(source_name=source['source_name'], source_type=record.get('source_type') or source['source_type'],
                      source_kind='video' if source['source_type'] == 'MP4' else 'camera',
                      camera_id=source['camera_id'])
    if camera:
        record['camera_name'] = camera['camera_name']
    registry = registry or {}
    rg_id = registry.get('rg_id')
    record['registration_status'] = registry.get('registry_status') or 'NOT_CHECKED'
    record['registry'] = {key: registry.get(key) for key in (
        'registered_plate', 'province_code', 'owner_name', 'unit_name', 'checked_at', 'match_status',
    )} | dict(rg_id=str(rg_id) if rg_id is not None else None,
              status=record['registration_status'], reason=registry.get('verification_reason'),
              position=registry.get('owner_position'), brand=registry.get('vehicle_brand'),
              model=registry.get('vehicle_model'), color=registry.get('vehicle_color'))
    registry_metadata = record.pop('registry_metadata', None)
    if record['registration_status'] == 'MATCHED' and isinstance(registry_metadata, dict):
        record['registry'].update({key: registry_metadata.get(key) for key in REGISTRY_METADATA_FIELDS})
    for kind, image in images.items():
        record[kind + '_image'] = image.get('local_staging_path')
        record[kind + '_upload_status'] = image.get('upload_status')
    return record


def source_row(event):
    return dict(source_id=event['source_id'], source_name=event.get('source_name') or event['source_id'],
                source_type='MP4' if event.get('source_kind') == 'video' else 'IP_CAMERA',
                started_at=timestamp(event['detected_at']))


def save_source(db, record, camera):
    source = source_row(record)
    if camera:
        upsert(db, 'cameras', camera)
        source['camera_id'] = camera['camera_id']
    upsert(db, 'capture_sources', source)
    if camera:
        db.execute("""UPDATE lpr.capture_sources SET camera_id=%s
            WHERE source_id=%s AND source_type='IP_CAMERA' AND camera_id IS NULL""",
                   (camera['camera_id'], source['source_id']))


def save_attempt(db, record, camera=None):
    save_source(db, record, camera)
    attempt = {key: record.get(key) for key in (
        'attempt_id', 'source_id', 'plate_number', 'province', 'vehicle_type', 'classifier_confidence',
        'ocr_confidence', 'validation_status', 'validation_reason',
    )}
    attempt.update(track_id=text_ocr(record.get('track_id')), raw_ocr=text_ocr(record.get('raw_ocr')),
                   normalized_ocr=text_ocr(record.get('normalized_ocr')), consensus_status=consensus(record),
                   detected_at=timestamp(record['detected_at']))
    upsert(db, 'ocr_attempts', attempt)


def save_event(db, record, images, *, pending, camera=None, pending_lookup=None):
    event_id = record['id']
    if pending and db.execute("SELECT event_status FROM lpr.plate_events WHERE event_id=%s", (event_id,)).fetchone() == ('FINALIZED',):
        return
    event_time = timestamp(record['detected_at'])
    save_source(db, record, camera)
    registry, registration = registry_rows(event_id, record, allow_pending=True)
    for key in ('rg_id', 'registered_plate', 'province_code', 'owner_name', 'owner_position', 'unit_name',
                'vehicle_brand', 'vehicle_model', 'vehicle_color'):
        registry.setdefault(key, None)
    if registration:
        upsert(db, 'registered_plates', registration, update=True,
               where=sql.SQL('EXCLUDED.last_checked_at >= target.last_checked_at'))
    event = validated_event(event_id, record, record['order'], event_time)
    if registry['registry_status'] == 'MATCHED':
        event['metadata'].obj['registry_metadata'] = {
            key: record['registry'].get(key) for key in REGISTRY_METADATA_FIELDS}
    if pending:
        event.update(event_status='PENDING', consensus_status='PENDING', finalized_at=None)
        if pending_lookup:
            lookup_status, _, _, checked_at = pending_lookup
            event['metadata'].obj['pending_lookup_status'] = lookup_status
            event['metadata'].obj['pending_lookup_checked_at'] = checked_at
    elif registry['checked_at']:
        event['finalized_at'] = max(event_time, registry['checked_at'])
    if not upsert(db, 'plate_events', event, update=True, where=sql.SQL(
            'target.detected_at=EXCLUDED.detected_at AND target.source_id IS NOT DISTINCT FROM EXCLUDED.source_id')):
        raise ImportBlocked('DESTINATION_EVENT_IDENTITY_CONFLICT')
    upsert(db, 'vehicle_event_registry', registry, update=True)
    for kind, local_path, size, digest, status, attempts, error, retry, lease, file_id in images:
        image = dict(event_id=event_id, image_type=kind.upper(), storage_path=relative_object_path(record, kind),
                     local_staging_path=local_path, file_size_bytes=size, sha256=digest, upload_status=status,
                     upload_attempts=attempts, last_error_code=error, storage_file_id=file_id,
                     next_retry_at=datetime.fromtimestamp(retry, timezone.utc) if retry else None,
                     lease_expires_at=datetime.fromtimestamp(lease, timezone.utc) if lease else None)
        image['uploaded_at'] = (db.execute('SELECT uploaded_at FROM lpr.event_images WHERE event_id=%s AND image_type=%s',
                                           (event_id, kind.upper())).fetchone() or (None,))[0]
        if status == 'COMPLETED' and not image['uploaded_at']:
            image['uploaded_at'] = datetime.now(timezone.utc)
        upsert(db, 'event_images', image, update=True)
    if record.get('ocr_attempt_id') and not db.execute("""
        UPDATE lpr.ocr_attempts SET event_id=%s, selected_for_event=true, consensus_status=%s
        WHERE attempt_id=%s AND source_id=%s AND (event_id IS NULL OR event_id=%s)
    """, (event_id, event['consensus_status'], record['ocr_attempt_id'], record['source_id'], event_id)).rowcount:
        raise ImportBlocked('MISSING_OR_CONFLICTING_OCR_ATTEMPT')


def enqueue_triggers(table, key, *, where=''):
    # Called only with fixed local table and column names.
    return (f"""
        CREATE TRIGGER IF NOT EXISTS postgres_{table}_{operation.lower()} AFTER {operation} ON {table}
        {where}
        BEGIN
            INSERT INTO postgres_outbox(kind, item_id, revision)
            VALUES ('event', NEW.{key}, lower(hex(randomblob(16))))
            ON CONFLICT(kind, item_id) DO UPDATE SET revision=excluded.revision, retry_at=0;
        END;
    """ for operation in ('INSERT', 'UPDATE'))


def configure_event_outbox(db):
    db.execute('BEGIN IMMEDIATE')
    db.execute("""CREATE TABLE IF NOT EXISTS postgres_outbox (
        kind TEXT NOT NULL, item_id TEXT NOT NULL, payload TEXT, revision TEXT NOT NULL DEFAULT 'initial',
        retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(kind,item_id))""")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='postgres_local_history'").fetchone():
        db.execute('CREATE TABLE postgres_local_history (event_id TEXT PRIMARY KEY)')
        db.execute("""INSERT INTO postgres_local_history
            SELECT e.id FROM events e WHERE NOT EXISTS (
                SELECT 1 FROM postgres_outbox o WHERE o.kind='event' AND o.item_id=e.id)""")
    for table, key, condition in (
        ('events', 'id', ''),
        ('vehicle_event_registry', 'event_id', 'NEW.pending_payload IS NOT NULL AND '),
    ):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        where = f"""WHEN {condition}NOT EXISTS (
            SELECT 1 FROM postgres_local_history WHERE event_id=NEW.{key})"""
        for operation in ('insert', 'update'):
            db.execute(f'DROP TRIGGER IF EXISTS postgres_{table}_{operation}')
        # Execute each complete trigger individually to keep the upgrade transactional.
        for statement in enqueue_triggers(table, key, where=where):
            db.execute(statement)


class PostgresStorage(Storage):
    backend_name = 'postgresql'

    def __init__(self, env, root=RESULTS):
        options, minimum, maximum = connect_options(env)
        self.pool = ConnectionPool(kwargs=options, min_size=minimum, max_size=maximum, open=False,
                                   timeout=options['connect_timeout'] + 1)
        self.stop = Event()
        self.worker = Thread(target=self.run, name='postgresql-outbox', daemon=True)
        self.retention_worker = Thread(target=self.run_retention, name='evidence-retention', daemon=True)
        try:
            self.pool.open()
            with self.pool.connection() as db:
                report = inspect(db)
                if required_runtime_grants(report):
                    raise ImportBlocked('POSTGRESQL_RUNTIME_PERMISSIONS_REQUIRED')
                grants = {name: (read, insert) for name, _, read, insert, _ in report['relations']}
                self.visitor_history_available = (grants.get('area_vehicle_registrations', (False, False))[0]
                                                  and grants.get('area_access_logs', (False, False))[0])
                self.area_access_available = (
                    grants.get('area_vehicle_registrations', (False, False))[0]
                    and all(grants.get('area_access_logs', (False, False)))
                    and dict(report['sequence_usage']).get('area_access_logs_access_log_id_seq', False))
                self.alerts_available = (
                    env.get('ALERTS_ENABLED', 'false').lower() == 'true'
                    and grants.get('watchlists', (False, False))[0]
                    and all(grants.get('alert_events', (False, False)))
                    and grants.get('alert_actions', (False, False))[1]
                    and all(dict(report['sequence_usage']).get(sequence, False) for sequence in
                            ('alert_events_alert_id_seq', 'alert_actions_action_id_seq')))
            super().__init__(root)
            with closing(self.connect()) as local, local:
                configure_event_outbox(local)
        except BaseException:
            self.pool.close()
            raise

    def start(self):
        with closing(self.connect()) as db, db:
            configure_event_outbox(db)
            db.execute("""INSERT OR IGNORE INTO postgres_outbox(kind, item_id)
                          SELECT 'event',r.event_id FROM vehicle_event_registry r
                          WHERE r.pending_payload IS NOT NULL AND NOT EXISTS (
                              SELECT 1 FROM postgres_local_history h WHERE h.event_id=r.event_id)""")
        self.worker.start()
        if self.image_worker:
            self.retention_worker.start()

    def close(self):
        self.stop.set()
        if self.worker.is_alive():
            self.worker.join()
        if self.retention_worker.is_alive():
            self.retention_worker.join()
        self.pool.close()

    def save_ocr_attempt(self, record, source):
        payload = record | {'source_name': source.name, 'source_kind': source.kind}
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO postgres_outbox(kind,item_id,payload) VALUES ('attempt',?,?)",
                       (record['attempt_id'], json.dumps(payload, ensure_ascii=False)))
        super().save_ocr_attempt(record, source)

    def refresh_exports(self, day=None, *, event_id=None):
        # Export only after the PostgreSQL transaction has committed.
        return

    def log_finalized(self, record, started):
        log.debug('Finalized event staged for PostgreSQL event_id=%s', record['id'])

    def retry_exports(self):
        with self.lock:
            days = tuple(self.failed_exports)
        for day in days:
            super().refresh_exports(day)

    def pending_sync(self):
        with closing(self.connect()) as db:
            return db.execute('SELECT count(*) FROM postgres_outbox').fetchone()[0]

    def ready(self):
        try:
            with self.pool.connection(timeout=1) as db:
                return db.execute('SELECT 1').fetchone() == (1,)
        except Error:
            return False

    def revision(self):
        try:
            with self.pool.connection() as db:
                return db.execute("""SELECT COALESCE(MAX(event_no),0) FROM lpr.plate_events
                    WHERE event_status='FINALIZED'""").fetchone()[0]
        except Error as error:
            raise HTTPException(503, 'postgresql_unavailable') from error

    def camera_for(self, record):
        path = self.root / 'cameras.sqlite3'
        if record.get('source_kind') != 'camera' or not path.is_file():
            return None
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as catalog:
            names = {row[0] for row in catalog.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'cameras', 'camera_source_history'}.issubset(names):
                return None
            rows = catalog.execute("""SELECT c.id,c.name,c.location_label,c.latitude,c.longitude,c.archived_at
                FROM cameras c JOIN camera_source_history h ON h.camera_id=c.id
                WHERE h.source_id=? LIMIT 2""", (record['source_id'],)).fetchall()
        if len(rows) == 1:
            camera_id, name, location, latitude, longitude, archived_at = rows[0]
            return dict(camera_id=camera_id, camera_name=name, location_name=location, latitude=latitude,
                        longitude=longitude, is_active=not archived_at)
        return None

    def run(self):
        super().refresh_exports()
        while not self.stop.is_set():
            try:
                if self.process_one():
                    continue
                self.retry_exports()
            except (OSError, sqlite3.Error, HTTPException):
                log.warning('PostgreSQL outbox or CSV export is temporarily unavailable')
            self.stop.wait(1)

    def run_retention(self):
        while not self.stop.is_set():
            try:
                self.prune_staged_images()
            except (OSError, sqlite3.Error):
                log.warning('Local evidence retention is temporarily unavailable')
            self.stop.wait(3600)

    def remote_image_reference(self, event_id, kind):
        with self.pool.connection() as db:
            return db.execute("""SELECT storage_path, storage_file_id::text, file_size_bytes, sha256
                FROM lpr.event_images WHERE event_id=%s AND image_type=%s
                  AND upload_status='COMPLETED' AND storage_file_id IS NOT NULL""",
                              (event_id, kind.upper())).fetchone()

    def prune_staged_images(self):
        try:
            with self.pool.connection() as db:
                expired = db.execute("""SELECT event_id, lower(image_type::text), local_staging_path,
                    storage_file_id::text, file_size_bytes, sha256, storage_path
                    FROM lpr.event_images WHERE upload_status='COMPLETED' AND storage_file_id IS NOT NULL
                    AND uploaded_at <= now() - %s * interval '24 hours'""", (EVIDENCE_RETENTION_DAYS,)).fetchall()
        except Error:
            log.warning('Local evidence retention skipped because PostgreSQL is unavailable')
            return
        for event_id, kind, relative, file_id, size, digest, path in expired:
            if self.stop.is_set():
                break
            with closing(self.connect()) as local, local:
                matches = local.execute("""SELECT 1 FROM local_image_queue
                    WHERE event_id=? AND kind=? AND local_path=? AND file_id=? AND file_size=? AND sha256=?
                      AND status='COMPLETED' AND staging_pruned=0""",
                                        (event_id, kind, relative, file_id, size, digest)).fetchone()
                if not matches:
                    continue
                target = evidence_path(self.root, relative, '.jpg')
                if target:
                    try:
                        checked_jpeg(read_jpeg(target), size, digest)
                        self.image_worker.read_remote(UploadedImage(path, file_id), size, digest)
                        target.unlink(missing_ok=True)
                    except (OSError, ValueError, StorageAPIError):
                        log.warning('Local evidence retention could not remove a staged image')
                        continue
                local.execute("""UPDATE local_image_queue SET staging_pruned=1, object_path=NULL
                    WHERE event_id=? AND kind=? AND file_id=? AND status='COMPLETED'""",
                              (event_id, kind, file_id))

    def process_one(self):
        with closing(self.connect()) as local:
            job = local.execute("""SELECT kind,item_id FROM postgres_outbox WHERE retry_at<=?
                                   ORDER BY kind,rowid LIMIT 1""", (time(),)).fetchone()
        if job is None:
            return False
        kind, item_id = job
        revision = None
        day = None
        try:
            with self.pool.connection() as db:
                db.execute('SET TRANSACTION READ WRITE')
                db.execute('SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s,0))',
                           (kind + ':' + item_id,))
                with closing(self.connect()) as local:
                    local.execute('BEGIN')
                    current = local.execute('SELECT revision,payload FROM postgres_outbox WHERE kind=? AND item_id=?',
                                            job).fetchone()
                    if current is None:
                        return True
                    revision, payload = current
                    if kind == 'event':
                        record = local.execute('SELECT payload FROM (' + live_event_query(local, True) + ') WHERE id=?',
                                               (item_id,)).fetchone()
                        if record is None:
                            raise ImportBlocked('MISSING_STAGED_EVENT')
                        record = json.loads(record[0])
                        images = local.execute("""SELECT kind,local_path,file_size,sha256,status,attempts,error_code,
                            retry_at,lease_until,file_id FROM local_image_queue WHERE event_id=?""", (item_id,)).fetchall()
                        pending = record.get('registration_status') == 'PENDING'
                        pending_lookup = None
                        if pending:
                            result = local.execute('SELECT lookup_result FROM vehicle_event_registry WHERE event_id=?',
                                                   (item_id,)).fetchone()
                            if result and result[0]:
                                pending_lookup = json.loads(result[0])
                if kind == 'attempt':
                    attempt = json.loads(payload)
                    save_attempt(db, attempt, self.camera_for(attempt))
                else:
                    check_camera_event = ((self.area_access_available or self.alerts_available)
                                          and not pending and record.get('source_kind') == 'camera')
                    if check_camera_event:
                        check_camera_event = not db.execute("""SELECT 1 FROM lpr.plate_events
                            WHERE event_id=%s AND event_status='FINALIZED'""", (item_id,)).fetchone()
                    save_event(db, record, images, pending=pending, camera=self.camera_for(record),
                               pending_lookup=pending_lookup)
                    if not pending:
                        day = bangkok_day(record['detected_at'])
                        if check_camera_event and self.area_access_available:
                            record_postgres_access(db, record, timestamp(record['detected_at']))
                        if check_camera_event and self.alerts_available:
                            record_event_alerts(db, record, timestamp(record['detected_at']),
                                                can_read_access=self.visitor_history_available)
        except (Error, OSError, sqlite3.Error, ValueError, ImportBlocked, TypeError, KeyError) as error:
            log.warning('PostgreSQL sync delayed (%s)', type(error).__name__)
            with closing(self.connect()) as local, local:
                local.execute('UPDATE postgres_outbox SET retry_at=? WHERE kind=? AND item_id=? AND (? IS NULL OR revision=?)',
                              (time() + 5, *job, revision, revision))
            return True
        with closing(self.connect()) as local, local:
            removed = local.execute('DELETE FROM postgres_outbox WHERE kind=? AND item_id=? AND revision=?',
                                    (*job, revision)).rowcount
            if removed and kind == 'event':
                local.execute("""UPDATE local_image_queue SET object_path=NULL
                    WHERE event_id=? AND status='COMPLETED'""", (item_id,))
        if day:
            super().refresh_exports(day, event_id=item_id)
        return True

    def records(self, *, event_ids=None, source=None, day=None, include_pending=False, limit=None,
                include_visitor=False):
        predicates, params = [], []
        if not include_pending:
            predicates.append("e.event_status='FINALIZED'")
        if event_ids is not None:
            predicates.append('e.event_id=ANY(%s)')
            params.append(list(event_ids))
        if source:
            predicates.append('e.source_id=%s')
            params.append(source)
        if day:
            predicates.append("(e.detected_at AT TIME ZONE 'Asia/Bangkok')::date=%s")
            params.append(day)
        query = VISITOR_EVENTS if include_visitor and self.visitor_history_available else EVENTS
        query += ' WHERE ' + ' AND '.join(predicates) if predicates else ''
        query += ' ORDER BY e.event_no ' + ('DESC' if limit is not None else 'ASC')
        if limit is not None:
            query += ' LIMIT %s'
            params.append(limit)
        try:
            with self.pool.connection() as db:
                return [projection(row) for row in db.execute(query, params)]
        except Error as error:
            raise HTTPException(503, 'postgresql_unavailable') from error

    def list(self, source=None, limit=100, *, include_pending=False):
        return self.records(source=source, limit=limit, include_pending=include_pending)

    def export_rows(self, day=None):
        return self.records(day=day)

    def snapshot_rows(self, db):
        extras = dict(db.execute('SELECT event_id,fields FROM csv_legacy_values'))
        try:
            records = self.export_rows()
        except HTTPException as error:
            raise OSError('PostgreSQL snapshot unavailable') from error
        remote_ids = {event['id'] for event in records}
        for row in db.execute("""SELECT e.sequence, e.id, e.day, e.payload, c.fields
            FROM postgres_local_history h JOIN events e ON e.id=h.event_id
            LEFT JOIN csv_legacy_values c ON c.event_id=e.id ORDER BY e.sequence"""):
            if row[1] not in remote_ids:
                yield row
        for event in records:
            yield (event['order'], event['id'], bangkok_day(event['detected_at']), json.dumps(event, ensure_ascii=False),
                   extras.get(event['id']))

    def history_index(self, *, include_pending=False, event_id=None):
        records = self.records(include_pending=include_pending, event_ids=[event_id] if event_id else None,
                               include_visitor=True)
        index = sqlite3.connect(':memory:')
        try:
            index.execute(EMPTY_SCHEMA)
            index.executemany('INSERT INTO events VALUES (?,?,?,?,?)', (
                (event['order'], event['id'], bangkok_day(event['detected_at']), event['source_id'],
                 json.dumps(event, ensure_ascii=False)) for event in records
            ))
            index.commit()
            return index
        except BaseException:
            index.close()
            raise

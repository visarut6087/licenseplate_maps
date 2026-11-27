import csv
import io
import json
import logging
import math
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import csv_migration
from .config import RESULTS
from .history_csv import (
    DAY, EVENT_FIELDS, EVENT_ID, SUMMARY_FIELDS, UNIFIED_FIELDS, bangkok_day, csv_cell, live_event_query, unified_row,
)
from .image_storage import ImageQueue, checked_jpeg
from .ocr_logging import display_reason, lifecycle_log
from .registry_status import registry_status_display

log = logging.getLogger(__name__)


def write_snapshot(path, content):
    if path.is_symlink():
        raise OSError('Snapshot is a symbolic link')
    temp = None
    try:
        with NamedTemporaryFile(mode='wb', dir=path.parent,
                                prefix=f'.{path.name}.', suffix='.tmp', delete=False) as handle:
            temp = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


class Storage:
    fields = list(EVENT_FIELDS)
    summary_fields = list(SUMMARY_FIELDS)
    backend_name = 'sqlite'

    def __init__(self, root=RESULTS):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == 'posix' and self.root.stat().st_mode & 0o077:
            self.root.chmod(self.root.stat().st_mode & 0o700)
        self.lock = threading.RLock()
        self.failed_exports = {}
        self.registry_lookup = None
        self.image_worker = None
        with self.connect() as db:
            # History and export readers can keep their snapshots while OCR commits.
            db.execute('PRAGMA journal_mode=WAL').fetchone()
            db.execute('CREATE TABLE IF NOT EXISTS events (sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, day TEXT, source TEXT, payload TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS csv_migration (id INTEGER PRIMARY KEY, report TEXT NOT NULL, complete INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS csv_legacy_values (event_id TEXT PRIMARY KEY, fields TEXT NOT NULL)')
        self.image_queue = ImageQueue(self)
        self.refresh_exports()

    def connect(self):
        return sqlite3.connect(self.root / 'index.sqlite3', timeout=30)

    def record_ocr_attempt(self, data, source, stamp, media_seconds, generation, stale=False):
        attempt_id = uuid4().hex
        record = dict(data, attempt_id=attempt_id, source_id=source.id, detected_at=stamp,
                      media_seconds=media_seconds, source_generation=generation, stale=stale)
        self.save_ocr_attempt(record, source)
        return attempt_id

    def save_ocr_attempt(self, record, source):
        folder = self.root / record['detected_at'][:10]
        with self.lock:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (folder / 'ocr_attempts.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')

    def save(self, data, full, crop, source, detected_at=None, media_seconds=None, *, event_id=None):
        import cv2
        stamp = detected_at or datetime.now(ZoneInfo('Asia/Bangkok')).isoformat(timespec='milliseconds')
        day = bangkok_day(stamp)
        event_id = event_id or uuid4().hex
        if not EVENT_ID.fullmatch(event_id):
            raise ValueError('Invalid event ID')
        success, encoded = cv2.imencode('.jpg', full)
        if not success:
            raise OSError('Cannot encode full image')
        crop_buffer = io.BytesIO()
        crop.save(crop_buffer, format='JPEG', quality=95)
        images = {'full': encoded.tobytes(), 'crop': crop_buffer.getvalue()}
        relative = f'{day}/{event_id}'
        folder = self.root / relative
        record = dict(data, id=event_id, detected_at=stamp, source_id=source.id, source_name=source.name, source_kind=getattr(source, 'kind', 'camera'),
                      media_seconds=media_seconds, full_image=f'{relative}/full.jpg',
                      crop_image=f'{relative}/crop.jpg', json_file=f'{relative}/ocr.json')
        record['event_id'] = event_id
        for kind, image in images.items():
            try:
                checked_jpeg(image)
            except ValueError:
                record[kind + '_upload_status'] = 'FAILED'
            else:
                record[kind + '_upload_status'] = 'PENDING'
        started = monotonic()
        with self.lock:
            with closing(self.connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                query = live_event_query(db, include_pending=True)
                existing = db.execute(f'SELECT payload FROM ({query}) WHERE id=?', (event_id,)).fetchone()
                if existing:
                    return json.loads(existing[0])
                folder.parent.mkdir(mode=0o700, exist_ok=True)
                folder.mkdir(mode=0o700, exist_ok=True)
                if folder.resolve() != self.root.resolve() / relative:
                    raise OSError('Evidence directory is a symbolic link')
                for kind, image in images.items():
                    write_snapshot(folder / f'{kind}.jpg', image)
                if self.registry_lookup is not None:
                    pending = self.registry_lookup.enqueue(db, record)
                else:
                    pending = False
                    reason = display_reason(record)
                    self.finalize(db, record, {'status': 'REVIEW' if reason else 'NOT_CHECKED',
                                               'reason': reason, 'checked_at': None})
                self.image_queue.stage(db, record, images)
        if pending:
            return dict(record, registration_status='PENDING')
        self.log_finalized(record, started)
        self.refresh_exports(day, event_id=event_id)
        return record

    @staticmethod
    def reserve_order(db, event):
        cursor = db.execute('INSERT INTO events(id, day, source, payload) VALUES (?, ?, ?, ?)',
                            (event['id'], bangkok_day(event['detected_at']), event['source_id'], '{}'))
        event['order'] = cursor.lastrowid
        # Keep the AUTOINCREMENT reservation while the event lives in the durable lookup queue.
        db.execute('DELETE FROM events WHERE sequence=?', (event['order'],))

    def finalize(self, db, record, registry):
        """Write the final snapshot while the caller holds the SQLite write transaction."""
        event_id = record['id']
        for kind, status in db.execute('SELECT kind,status FROM local_image_queue WHERE event_id=?', (event_id,)):
            record[f'{kind}_upload_status'] = status
        if 'order' in record:
            db.execute('INSERT INTO events(sequence, id, day, source, payload) VALUES (?, ?, ?, ?, ?) '
                       'ON CONFLICT(id) DO NOTHING',
                       (record['order'], event_id, bangkok_day(record['detected_at']), record['source_id'], '{}'))
        else:
            cur = db.execute('INSERT INTO events(id, day, source, payload) VALUES (?, ?, ?, ?)',
                             (event_id, bangkok_day(record['detected_at']), record['source_id'], '{}'))
            record['order'] = cur.lastrowid
        registry = registry | {'status_display': registry_status_display(
            registry['status'], registry.get('reason'), registry.get('match_status'))}
        record.update(registry=registry, registration_status=registry['status'])
        target = self.root / record['json_file']
        write_snapshot(target, json.dumps(record, ensure_ascii=False, indent=2).encode('utf-8'))
        db.execute('UPDATE events SET payload=? WHERE id=?', (json.dumps(record, ensure_ascii=False), event_id))

    @staticmethod
    def log_finalized(record, started):
        registry = record['registry']
        lifecycle_log.info('[STORAGE] Final event saved event=%s source=%s status=%s reason=%s elapsed_ms=%.1f',
                           record['id'], record['source_id'], registry['status'], registry['reason'],
                           (monotonic() - started) * 1000)

    def refresh_exports(self, day=None, *, event_id=None):
        try:
            self.export_csv(day)
        except (OSError, sqlite3.Error, UnicodeError, csv.Error, ValueError, TypeError, KeyError):
            # The event is committed. A failed CSV snapshot must not trigger a second event.
            with self.lock:
                if day not in self.failed_exports:
                    log.warning('CSV snapshot export failed for %s; will retry', day or 'all days')
                events = self.failed_exports.setdefault(day, set())
                if event_id:
                    events.add(event_id)
            if event_id:
                lifecycle_log.warning('[CSV_SYNC] event_id=%s status=RETRY_SCHEDULED', event_id)
        else:
            with self.lock:
                events = self.failed_exports.pop(day, set())
            if event_id:
                events.add(event_id)
            for synced_id in events:
                lifecycle_log.info('[CSV_SYNC] event_id=%s status=SUCCESS', synced_id)

    def retry_exports(self):
        with self.lock:
            days = tuple(self.failed_exports)
        for day in days:
            self.refresh_exports(day)

    def is_pending(self, event_id):
        with closing(self.connect()) as db:
            return db.execute('''SELECT 1 FROM vehicle_event_registry
                WHERE event_id=? AND pending_payload IS NOT NULL''', (event_id,)).fetchone() is not None

    def pending_event_count(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT count(*) FROM vehicle_event_registry WHERE status='PENDING'").fetchone()[0]

    def list(self, source=None, limit=100, *, include_pending=False):
        with closing(self.connect()) as db:
            query = f'SELECT payload FROM ({live_event_query(db, include_pending)})'
            if source:
                query += ' WHERE source=?'
            rows = db.execute(query + ' ORDER BY sequence DESC LIMIT ?', (source, limit) if source else (limit,))
            return [json.loads(r[0]) for r in rows]

    def export_rows(self, day=None):
        with closing(self.connect()) as db:
            rows = db.execute('SELECT payload FROM events' + (' WHERE day=?' if day else '') + ' ORDER BY sequence', (day,) if day else ())
            yield from (json.loads(row[0]) for row in rows)

    def csv_text(self, day=None, *, rows=None, fields=None):
        buf = io.StringIO(newline='')
        writer = csv.DictWriter(buf, fieldnames=fields or self.fields, extrasaction='ignore')
        writer.writeheader()
        if rows is None:
            rows = ({key: csv_cell(value) for key, value in row.items()} for row in self.export_rows(day))
        writer.writerows(rows)
        return buf.getvalue()

    def xlsx_bytes(self, day=None, *, rows=None, fields=None):
        from xlsxwriter import Workbook

        output = io.BytesIO()
        fields = fields or self.fields
        rows = self.export_rows(day) if rows is None else rows
        sheet_capacity = 1_048_575  # Reserve one Excel row for column headers.
        widths = dict(detected_at=34, id=34, source_id=34, full_image=40, crop_image=40, json_file=40)
        with Workbook(output, {'constant_memory': True}) as workbook:
            header = workbook.add_format({'bold': True, 'bg_color': '#172630', 'font_color': '#FFFFFF'})

            def add_sheet(number):
                sheet = workbook.add_worksheet('Plates' if number == 1 else f'Plates {number}')
                for index, field in enumerate(fields):
                    sheet.set_column(index, index, widths.get(field, max(16, len(field) + 4)))
                sheet.write_row(0, 0, fields, header)
                sheet.freeze_panes(1, 0)
                return sheet

            sheet = add_sheet(1)
            row_number = 0
            for index, event in enumerate(rows):
                page, offset = divmod(index, sheet_capacity)
                if index and not offset:
                    sheet.autofilter(0, 0, row_number, len(fields) - 1)
                    sheet = add_sheet(page + 1)
                row_number = offset + 1
                for column, field in enumerate(fields):
                    value = event.get(field)
                    if type(value) in (int, float) and math.isfinite(value):
                        sheet.write_number(row_number, column, value)
                    elif value is not None:
                        sheet.write_string(row_number, column, str(value))
            sheet.autofilter(0, 0, row_number, len(fields) - 1)
        return output.getvalue()

    def export_csv(self, day=None):
        # A separate SQLite lock coordinates processes without locking event writes during export.
        with closing(sqlite3.connect(self.root / '.csv-export.sqlite3', timeout=30)) as lock, lock:
            lock.execute('BEGIN IMMEDIATE')
            root = self.root.resolve()
            with closing(self.connect()) as db, db:
                report, migrated = csv_migration.prepare(db, root, write_snapshot)
                db.commit()
                events = self.snapshot_rows(db)
                rows, daily = [], {}
                for sequence, event_id, event_day, payload, extras in events:
                    event = json.loads(payload)
                    row = unified_row(event, event_id, sequence, json.loads(extras) if extras else None)
                    rows.append(row)
                    if DAY.fullmatch(event_day) and (day is None or not migrated or day == event_day):
                        daily.setdefault(event_day, []).append(row)
            fields = [*UNIFIED_FIELDS, *(field for field in report['extra_columns'] if field not in UNIFIED_FIELDS)]
            snapshots = {'all.csv': rows, **{f'{key}.csv': entries for key, entries in daily.items()}}
            failed = False
            for name, entries in snapshots.items():
                path = root / name
                content = self.csv_text(rows=entries, fields=fields).encode('utf-8-sig')
                try:
                    write_snapshot(path, content)
                    if not migrated and path.read_bytes() != content:
                        raise OSError('Migrated CSV could not be verified')
                except (OSError, UnicodeError, csv.Error):
                    failed = True
            if failed:
                raise OSError('One or more CSV snapshots could not be written')
            if not migrated:
                if sum(map(len, daily.values())) != len(rows):
                    raise OSError('Migrated event counts differ')
                with closing(self.connect()) as db, db:
                    csv_migration.finish(db, root, report, len(rows), write_snapshot)

    def snapshot_rows(self, db):
        return db.execute('''SELECT e.sequence, e.id, e.day, e.payload, c.fields FROM events e
            LEFT JOIN csv_legacy_values c ON e.id=c.event_id ORDER BY e.sequence''')

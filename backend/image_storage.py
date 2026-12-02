"""Durable local evidence queue. Remote transport is supplied by a verified adapter."""

import hashlib
import json
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from random import uniform
from threading import Event, Thread
from time import time
from typing import Protocol
from uuid import uuid4

from .history_csv import EVENT_ID, bangkok_day
from .ocr_logging import display_reason

MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_ACTIVE_UPLOADS = 4
IMAGE_TYPES = {'full': 'full_images', 'crop': 'plate_crops'}
log = logging.getLogger(__name__)


class StorageAPIError(Exception):
    pass


class StorageUploadUncertain(StorageAPIError):
    pass


@dataclass(frozen=True)
class UploadedImage:
    path: str
    file_id: str


class ImageAdapter(Protocol):
    """Use bounded I/O and honor the supplied timeout for each call."""

    def upload(self, path: str, content: bytes, *, idempotency_key: str, timeout: float) -> UploadedImage: ...

    def download(self, image: UploadedImage, *, max_bytes: int, timeout: float) -> bytes: ...


@dataclass(frozen=True)
class UploadSettings:
    root: str = 'licenseplate_maps'
    timeout: int = 30
    max_retries: int = 3

    @classmethod
    def from_env(cls, env):
        root = env.get('LOG_IMAGE_UPLOADS_ROOT', 'licenseplate_maps')
        try:
            timeout = int(env.get('LOG_IMAGE_UPLOADS_TIMEOUT', '30'))
            retries = int(env.get('LOG_IMAGE_UPLOADS_MAX_RETRIES', '3'))
        except (TypeError, ValueError):
            raise ValueError('INVALID_IMAGE_UPLOAD_CONFIGURATION') from None
        if (not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', root or '') or not 1 <= timeout <= 120
                or not 0 <= retries <= 10 or (env.get('LOG_IMAGE_UPLOADS_VERIFY_SSL', 'true') or '').lower() != 'true'):
            raise ValueError('INVALID_IMAGE_UPLOAD_CONFIGURATION')
        return cls(root, timeout, retries)


def evidence_path(root, relative, suffix):
    if not isinstance(relative, str) or not relative or any(char in relative for char in '\\:\x00'):
        return None
    if any(part in ('', '.', '..') for part in relative.split('/')):
        return None
    try:
        root = root.resolve()
        target = (root / relative).resolve()
        if target == root / relative and target.suffix.lower() == suffix and target.is_file():
            return target
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def read_jpeg(path):
    with path.open('rb') as handle:
        return checked_jpeg(handle.read(MAX_IMAGE_BYTES + 1))


def valid_local_jpeg(path):
    with path.open('rb') as handle:
        size = handle.seek(0, 2)
        if not 5 <= size <= MAX_IMAGE_BYTES:
            return False
        handle.seek(0)
        magic = handle.read(3)
        handle.seek(-2, 2)
        return magic == b'\xff\xd8\xff' and handle.read(2) == b'\xff\xd9'


def checked_jpeg(content, size=None, digest=None):
    if (not isinstance(content, bytes) or not 5 <= len(content) <= MAX_IMAGE_BYTES
            or not content.startswith(b'\xff\xd8\xff') or not content.endswith(b'\xff\xd9')
            or (size is not None and (len(content) != size or hashlib.sha256(content).hexdigest() != digest))):
        raise ValueError('INVALID_IMAGE')
    return content


def relative_object_path(event, kind):
    event_id = event['id']
    if not EVENT_ID.fullmatch(event_id):
        raise ValueError('INVALID_EVENT_ID')
    category = 'review' if display_reason(event) else 'detection'
    return f"{category}/{IMAGE_TYPES[kind]}/{bangkok_day(event['detected_at'])}/{event_id}.jpg"


class ImageQueue:
    def __init__(self, storage):
        self.storage = storage
        with closing(storage.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS local_image_queue (
                    event_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('full', 'crop')),
                    local_path TEXT NOT NULL, file_size INTEGER NOT NULL, sha256 TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING', 'UPLOADING', 'COMPLETED', 'FAILED')),
                    attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                    lease_until REAL NOT NULL DEFAULT 0, lease TEXT, error_code TEXT,
                    object_path TEXT, file_id TEXT, upload_eligible INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (event_id, kind)
                );
                CREATE INDEX IF NOT EXISTS local_image_queue_ready
                ON local_image_queue(status, retry_at, lease_until);
            """)
            db.execute('BEGIN IMMEDIATE')
            if not any(row[1] == 'upload_eligible' for row in db.execute('PRAGMA table_info(local_image_queue)')):
                db.execute('ALTER TABLE local_image_queue ADD COLUMN upload_eligible INTEGER NOT NULL DEFAULT 0')
            if not any(row[1] == 'staging_pruned' for row in db.execute('PRAGMA table_info(local_image_queue)')):
                db.execute('ALTER TABLE local_image_queue ADD COLUMN staging_pruned INTEGER NOT NULL DEFAULT 0')

    def stage(self, db, event, images):
        worker = self.storage.image_worker
        eligible = int(worker is not None and worker.only_eligible)
        db.executemany("""INSERT INTO local_image_queue
            (event_id, kind, local_path, file_size, sha256, status, error_code, upload_eligible)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(event_id, kind) DO NOTHING""",
                       [(event['id'], kind, event[kind + '_image'], len(data), hashlib.sha256(data).hexdigest(),
                         event[kind + '_upload_status'],
                         'INVALID_LOCAL_EVIDENCE' if event[kind + '_upload_status'] == 'FAILED' else None, eligible)
                        for kind, data in images.items()])

    def counts(self):
        with closing(self.storage.connect()) as db:
            return dict(db.execute('SELECT status, count(*) FROM local_image_queue GROUP BY status'))

    def completed(self, event_id, kind):
        with closing(self.storage.connect()) as db:
            return db.execute("""
                SELECT object_path, file_id, file_size, sha256 FROM local_image_queue
                WHERE event_id=? AND kind=? AND status='COMPLETED'""", (event_id, kind)).fetchone()

    def reconciliation_count(self):
        with closing(self.storage.connect()) as db:
            return db.execute("""SELECT count(*) FROM local_image_queue
                WHERE status='FAILED' AND error_code='UPLOAD_RECONCILIATION_REQUIRED'""").fetchone()[0]


class ImageUploadWorker:
    def __init__(self, queue, adapter: ImageAdapter, settings: UploadSettings, *, only_eligible=False):
        self.queue = queue
        self.storage = queue.storage
        self.adapter = adapter
        self.settings = settings
        self.only_eligible = only_eligible
        self.stop = Event()
        self.thread = Thread(target=self.run, name='image-upload', daemon=True)

    def run(self):
        while not self.stop.is_set():
            try:
                if self.process_one():
                    continue
            except Exception:
                log.warning('Image queue processing failed')
            self.stop.wait(0.5)

    def claim(self):
        now, lease = time(), uuid4().hex
        with closing(self.storage.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute("""SELECT count(*) FROM local_image_queue
                WHERE status='UPLOADING' AND lease_until>?""", (now,)).fetchone()[0]
            if active >= MAX_ACTIVE_UPLOADS:
                return None, lease
            # The final OCR result decides the folder. Claim only finalized events.
            job = db.execute("""
                SELECT q.event_id, q.kind, q.local_path, q.file_size, q.sha256, q.attempts, e.payload,
                       q.object_path, q.file_id, q.error_code
                FROM local_image_queue q JOIN events e ON e.id=q.event_id
                WHERE (?=0 OR q.upload_eligible=1) AND
                   ((q.status='PENDING' AND q.retry_at<=?) OR (q.status='UPLOADING' AND q.lease_until<=?))
                ORDER BY e.sequence, q.kind LIMIT 1
            """, (self.only_eligible, now, now)).fetchone()
            if job:
                self.change_status(db, job[0], job[1], 'UPLOADING')
                # Each adapter call has its own timeout.
                db.execute("""UPDATE local_image_queue SET lease=?, lease_until=?
                    WHERE event_id=? AND kind=?""", (lease, now + 2 * self.settings.timeout + 15, *job[:2]))
        return job, lease

    @staticmethod
    def change_status(db, event_id, kind, status):
        db.execute('UPDATE local_image_queue SET status=? WHERE event_id=? AND kind=?',
                   (status, event_id, kind))
        db.execute('UPDATE events SET payload=json_set(payload, ?, ?) WHERE id=?',
                   (f'$.{kind}_upload_status', status, event_id))

    def process_one(self):
        job, lease = self.claim()
        if job is None:
            return False
        event_id, kind, relative, size, digest, attempts, payload, prior_path, prior_id, prior_error = job
        event = json.loads(payload)
        retry_at, error = 0, None
        uploaded = UploadedImage(prior_path, prior_id) if prior_path and prior_id else None
        try:
            path = relative_object_path(event, kind)
            target = evidence_path(self.storage.root, relative, '.jpg')
            if target is None:
                raise ValueError('MISSING_STAGING')
            content = checked_jpeg(read_jpeg(target), size, digest)
        except (OSError, ValueError, KeyError):
            status, error = 'FAILED', 'INVALID_LOCAL_EVIDENCE'
        else:
            object_path = f'{self.settings.root}/{path}'
            try:
                if uploaded is None and prior_error == 'UPLOAD_IN_FLIGHT':
                    raise StorageUploadUncertain()
                receipt = uploaded
                if receipt is None:
                    if getattr(self.adapter, 'requires_upload_reconciliation', False):
                        if not self.checkpoint(event_id, kind, lease, error='UPLOAD_IN_FLIGHT'):
                            return True
                    receipt = self.adapter.upload(object_path, content,
                                                  idempotency_key=f'{object_path}:{digest}', timeout=self.settings.timeout)
                if (not isinstance(receipt, UploadedImage) or receipt.path != object_path
                        or not isinstance(receipt.file_id, str) or not 0 < len(receipt.file_id) <= 512):
                    raise StorageUploadUncertain()
                uploaded = receipt
                if not self.checkpoint(event_id, kind, lease, receipt=receipt):
                    return True
                self.read_remote(receipt, size, digest)
                status = 'COMPLETED'
            except StorageUploadUncertain:
                error, status = 'UPLOAD_RECONCILIATION_REQUIRED', 'FAILED'
            except sqlite3.Error:
                # Leave the durable checkpoint intact for the next lease holder.
                raise
            except Exception as exc:
                code = str(exc) if isinstance(exc, StorageAPIError) else ''
                permanent = code in {'STORAGE_HTTP_400', 'STORAGE_HTTP_401', 'STORAGE_HTTP_403',
                                     'STORAGE_HTTP_409', 'STORAGE_HTTP_413', 'STORAGE_HTTP_422',
                                     'STORAGE_TLS_FAILED', 'INVALID_STORAGE_APPLICATION',
                                     'STORAGE_APPLICATION_PERMISSIONS_REQUIRED'}
                error = code if permanent else ('TIMEOUT' if isinstance(exc, TimeoutError)
                                                else 'UPLOAD_OR_VERIFICATION_FAILED')
                status = 'PENDING' if not permanent and attempts < self.settings.max_retries else 'FAILED'
                if status == 'PENDING':
                    retry_at = time() + min(2 ** attempts * uniform(0.8, 1.2), 300)
        with closing(self.storage.connect()) as db, db:
            updated = db.execute("""
                UPDATE local_image_queue SET attempts=attempts+1, retry_at=?, lease=NULL, lease_until=0,
                    error_code=?, object_path=?, file_id=? WHERE event_id=? AND kind=? AND lease=?
            """, (retry_at, error, uploaded.path if uploaded else None, uploaded.file_id if uploaded else None,
                  event_id, kind, lease)).rowcount
            if updated:
                self.change_status(db, event_id, kind, status)
        if updated:
            self.storage.refresh_exports(bangkok_day(event['detected_at']), event_id=event_id)
        return True

    def checkpoint(self, event_id, kind, lease, *, receipt=None, error=None):
        with closing(self.storage.connect()) as db, db:
            return db.execute("""UPDATE local_image_queue SET error_code=?, object_path=?, file_id=?
                WHERE event_id=? AND kind=? AND lease=?""",
                              (error, receipt.path if receipt else None, receipt.file_id if receipt else None,
                               event_id, kind, lease)).rowcount == 1

    def read_remote(self, image, size, digest):
        content = self.adapter.download(image, max_bytes=MAX_IMAGE_BYTES, timeout=self.settings.timeout)
        return checked_jpeg(content, size, digest)

    def download(self, event_id, kind):
        reference = getattr(self.storage, 'remote_image_reference', None)
        row = reference(event_id, kind) if reference else None
        if row is None:
            row = self.queue.completed(event_id, kind)
        if row is not None:
            path, file_id, size, digest = row
            if path and file_id:
                return self.read_remote(UploadedImage(path, file_id), size, digest)

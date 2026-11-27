"""Queue an explicitly selected set of existing PostgreSQL evidence images."""

import hashlib
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from psycopg import Error, connect

from .config import RESULTS
from .history_csv import EVENT_ID
from .image_storage import ImageQueue, StorageAPIError, evidence_path, read_jpeg, relative_object_path
from .postgres_preflight import connect_options

MAX_MANIFEST_BYTES = 1024 * 1024


def read_selection(path, root):
    with path.open('rb') as handle:
        content = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(content) > MAX_MANIFEST_BYTES:
        raise StorageAPIError('STORAGE_MANIFEST_TOO_LARGE')
    manifest = json.loads(content)
    if not isinstance(manifest, dict) or manifest.get('version') != 1 or manifest.get('storage_root') != root:
        raise StorageAPIError('INVALID_STORAGE_MANIFEST')
    rows = manifest.get('images')
    if not isinstance(rows, list) or not rows:
        raise StorageAPIError('EMPTY_STORAGE_MANIFEST')
    selected = {}
    for row in rows:
        event_id, kind = row['event_id'], row['image_type']
        if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id) or kind not in ('FULL', 'CROP'):
            raise StorageAPIError('INVALID_STORAGE_MANIFEST_ITEM')
        key = (event_id, kind)
        if key in selected:
            raise StorageAPIError('DUPLICATE_STORAGE_MANIFEST_ITEM')
        selected[key] = row
    return selected


def queue_selected(root, selected, references):
    rows = []
    skipped = 0
    for key, requested in selected.items():
        reference = references.get(key)
        if reference is None:
            raise StorageAPIError('STORAGE_MANIFEST_EVENT_NOT_FOUND')
        path, relative, size, digest, state = reference
        if (requested['storage_path'], requested['bytes'], requested['sha256']) != (path, size, digest):
            raise StorageAPIError('STORAGE_MANIFEST_DIFFERS_FROM_POSTGRESQL')
        if state == 'COMPLETED':
            skipped += 1
            continue
        source = evidence_path(root, relative, '.jpg')
        if source is None:
            raise StorageAPIError('STORAGE_STAGING_IMAGE_MISSING')
        data = read_jpeg(source)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise StorageAPIError('STORAGE_STAGING_CHECKSUM_MISMATCH')
        rows.append((*key, path, relative, size, digest))
    if not rows:
        return 0, skipped

    path = root / 'index.sqlite3'
    if not path.is_file():
        raise StorageAPIError('STORAGE_STAGING_DATABASE_MISSING')
    storage = SimpleNamespace(connect=lambda: sqlite3.connect(path, timeout=15))
    ImageQueue(storage)
    queued = 0
    with closing(storage.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for event_id, kind, path, relative, size, digest in rows:
            saved = db.execute('SELECT payload FROM events WHERE id=?', (event_id,)).fetchone()
            if (saved is None or relative_object_path(json.loads(saved[0]), kind.lower()) != path):
                raise StorageAPIError('STORAGE_STAGING_EVENT_MISMATCH')
            current = db.execute('SELECT local_path,file_size,sha256 FROM local_image_queue WHERE event_id=? AND kind=?',
                                 (event_id, kind.lower())).fetchone()
            if current is not None and current != (relative, size, digest):
                raise StorageAPIError('STORAGE_STAGING_QUEUE_MISMATCH')
            changed = db.execute("""
                INSERT INTO local_image_queue
                  (event_id,kind,local_path,file_size,sha256,upload_eligible)
                VALUES (?,?,?,?,?,1)
                ON CONFLICT(event_id,kind) DO UPDATE
                   SET upload_eligible=1, status='PENDING', attempts=0, retry_at=0, error_code=NULL
                 WHERE (local_image_queue.status='PENDING' AND local_image_queue.upload_eligible=0)
                    OR local_image_queue.status='FAILED'
            """, (event_id, kind.lower(), relative, size, digest)).rowcount
            queued += changed
            skipped += int(not changed)
    return queued, skipped


def queue_manifest(path, env, settings, *, root=RESULTS):
    try:
        selected = read_selection(path, settings.root)
        options, *_ = connect_options(env)
        event_ids = sorted({event_id for event_id, _ in selected})
        with connect(**options) as db:
            rows = db.execute("""
                SELECT i.event_id,i.image_type,i.storage_path,i.local_staging_path,
                       i.file_size_bytes,i.sha256,i.upload_status
                  FROM lpr.event_images i JOIN lpr.plate_events e USING(event_id)
                 WHERE i.event_id=ANY(%s) AND e.event_status='FINALIZED'
            """, (event_ids,)).fetchall()
        return queue_selected(root, selected, {(event_id, kind): tuple(fields) for event_id, kind, *fields in rows})
    except (OSError, ValueError, TypeError, KeyError, Error, sqlite3.Error) as error:
        raise StorageAPIError('STORAGE_MANIFEST_QUEUE_REJECTED_' + type(error).__name__) from None

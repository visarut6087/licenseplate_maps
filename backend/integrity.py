"""Read-only checks for event metadata, local evidence, and selected remote files."""

import argparse
import csv
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from psycopg import Error, connect

from .config import RESULTS, deployment_env
from .image_storage import (MAX_IMAGE_BYTES, StorageAPIError, UploadedImage, UploadSettings,
                            checked_jpeg)
from .postgres_migration import dry_run, read_source, source_schema
from .postgres_preflight import connect_options
from .storage_api import MinioStorageAdapter


def inspect_postgres(env):
    options, _, _ = connect_options(env)
    with connect(**options) as db:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        events = {row[0] for row in db.execute('SELECT event_id::text FROM lpr.plate_events')}
        registry = {row[0] for row in db.execute('SELECT event_id::text FROM lpr.vehicle_event_registry')}
        images = db.execute("""SELECT event_id::text, lower(image_type::text), storage_path,
            storage_file_id::text, file_size_bytes, sha256, upload_status::text
            FROM lpr.event_images ORDER BY event_id, image_type""").fetchall()
    return events, registry, images


def inspect_integrity(root, env, *, remote_limit=0):
    local = dry_run(root, include_manifest=True)
    findings = Counter()
    events = {entry['event_id']: entry for entry in local['manifest']}
    with read_source(root / 'index.sqlite3') as db:
        schema = source_schema(db)
        eligible = 'upload_eligible' if 'upload_eligible' in schema.get('local_image_queue', ()) else '0'
        queue = (db.execute(f'SELECT event_id, kind, status, sha256, file_size, {eligible} FROM local_image_queue').fetchall()
                 if 'local_image_queue' in schema else [])
        pending = (db.execute('SELECT count(*) FROM postgres_outbox').fetchone()[0]
                   if 'postgres_outbox' in schema else 0)
        findings['ORPHAN_RECORD'] += len(db.execute('PRAGMA foreign_key_check').fetchall())

    findings['LEGACY_ONLY'] = local['classifications'].get('LEGACY_ONLY', 0)
    findings['PENDING_SYNC'] = pending
    findings['ORPHAN_RECORD'] += local['counts']['orphan_registry_rows']
    for event_id, kind, _, digest, size, _ in queue:
        if event_id not in events:
            findings['ORPHAN_RECORD'] += 1
            continue
        image = events[event_id]['images'].get(kind)
        if image and image['status'] == 'LOCAL_BACKUP_EXPIRED':
            continue
        if not image or image['status'] != 'PRESENT':
            findings['MISSING_LOCAL_IMAGE'] += 1
        elif (image['sha256'], image['bytes']) != (digest, size):
            findings['HASH_MISMATCH'] += 1

    report = dict(local=local['counts'], local_issues=local['issues'],
                  pending_image_uploads=sum(bool(eligible) and status in ('PENDING', 'UPLOADING')
                                            for _, _, status, _, _, eligible in queue),
                  postgresql='NOT_TESTED', remote_checked=0, findings=findings)
    if env.get('DB_ENGINE') != 'postgresql':
        report['postgresql'] = 'DISABLED'
        return report
    try:
        remote_events, registry, images = inspect_postgres(env)
    except (Error, ValueError):
        report['postgresql'] = 'UNAVAILABLE'
        return report

    report['postgresql'] = 'VERIFIED'
    findings['ORPHAN_RECORD'] += len(registry - remote_events)
    seen = set()
    files = set()
    candidates = []
    for event_id, kind, path, file_id, size, digest, status in images:
        if event_id not in remote_events:
            findings['ORPHAN_RECORD'] += 1
        reference = (event_id, kind)
        if reference in seen or (file_id and file_id in files):
            findings['DUPLICATE_REFERENCE'] += 1
        seen.add(reference)
        if file_id:
            files.add(file_id)
        local_image = events.get(event_id, {}).get('images', {}).get(kind)
        if local_image and local_image['status'] == 'PRESENT' and (size, digest) != (
                local_image['bytes'], local_image['sha256']):
            findings['HASH_MISMATCH'] += 1
        if status == 'COMPLETED':
            if file_id:
                candidates.append((UploadedImage(path, file_id), size, digest))
            else:
                findings['MISSING_REMOTE_IMAGE'] += 1

    if remote_limit and candidates:
        try:
            settings = UploadSettings.from_env(env)
            adapter = MinioStorageAdapter(env, settings)
        except (ValueError, StorageAPIError):
            findings['NEEDS_REVIEW'] += 1
            return report
        with closing(adapter):
            for image, size, digest in candidates[:remote_limit]:
                report['remote_checked'] += 1
                try:
                    content = adapter.download(image, max_bytes=MAX_IMAGE_BYTES, timeout=settings.timeout)
                    checked_jpeg(content, size, digest)
                except ValueError:
                    findings['HASH_MISMATCH'] += 1
                except (StorageAPIError, TimeoutError) as error:
                    findings['MISSING_REMOTE_IMAGE' if str(error) == 'STORAGE_HTTP_404' else 'NEEDS_REVIEW'] += 1
                else:
                    findings['CONSISTENT'] += 1
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=RESULTS)
    parser.add_argument('--remote-limit', type=int, choices=range(21), default=0,
                        metavar='0..20', help='Download and verify up to this many completed image files.')
    args = parser.parse_args()
    try:
        report = inspect_integrity(args.results, deployment_env(), remote_limit=args.remote_limit)
    except (OSError, ValueError, sqlite3.Error, csv.Error):
        parser.exit(1, 'Could not inspect local evidence.\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()

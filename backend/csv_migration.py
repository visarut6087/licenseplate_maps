"""Back up and reconcile legacy CSVs before publishing the unified snapshots."""

import csv
import json
import re

from .history_csv import (
    ALIASES, BACKUP_DIR, DAY, REGISTRY_SUMMARY_FIELDS, SUMMARY_FIELDS,
    bangkok_day, csv_string, unified_row,
)


def legacy_files(root):
    return [root / 'all.csv', root / 'summary.csv',
            *sorted(path for path in root.glob('*.csv') if DAY.fullmatch(path.stem)), *sorted(
        path for path in root.glob('*/plates.csv') if DAY.fullmatch(path.parent.name)
    )]


def safe_path(path, root):
    return not path.is_symlink() and path.resolve().is_relative_to(root)


def prepare(db, root, atomic_write):
    state = db.execute('SELECT report, complete FROM csv_migration WHERE id=1').fetchone()
    if state:
        return json.loads(state[0]), bool(state[1])

    backup = root / BACKUP_DIR
    if not safe_path(backup, root):
        raise OSError('Unsafe CSV backup path')
    indexed, orders, days = {}, {}, []
    issues, sources, extra_columns, extras = [], {}, set(), {}
    for sequence, event_id, day, payload in db.execute('SELECT sequence,id,day,payload FROM events'):
        event = json.loads(payload)
        timestamp = event['detected_at']
        partition = bangkok_day(timestamp)
        if partition != day:
            days.append((partition, event_id))
        indexed[event_id] = unified_row(event, event_id, sequence)
        orders[(str(sequence), timestamp)] = event_id
        check_evidence(root, event_id, event, issues)

    for original in legacy_files(root):
        relative = original.relative_to(root)
        copied = backup / relative
        if not safe_path(original, root) or not safe_path(copied, root):
            raise OSError('Unsafe legacy CSV path')
        if not copied.exists() and original.is_file():
            copied.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write(copied, original.read_bytes())
        if not copied.is_file():
            continue
        label = relative.as_posix()
        inspect_legacy(copied, label, indexed, orders, issues, sources, extra_columns, extras)

    report = {'sqlite_events_before': len(indexed), 'sources': sources, 'extra_columns': sorted(extra_columns),
              'issues': issues}
    db.executemany('UPDATE events SET day=? WHERE id=?', days)
    db.executemany('INSERT INTO csv_legacy_values VALUES (?,?)',
                   ((event_id, json.dumps(fields, ensure_ascii=False)) for event_id, fields in extras.items()))
    db.execute('INSERT INTO csv_migration VALUES (1,?,0)', (json.dumps(report, ensure_ascii=False),))
    return report, False


def check_evidence(root, event_id, event, issues):
    for field in ('full_image', 'crop_image', 'json_file'):
        if not event.get(field):
            continue
        path = root / event[field]
        if not safe_path(path, root) or not path.is_file():
            issues.append({'kind': 'MISSING_EVIDENCE', 'event_id': event_id, 'field': field})
        elif field == 'json_file':
            try:
                saved = json.loads(path.read_text(encoding='utf-8-sig'))
                if (saved.get('event_id', saved.get('id')) != event_id
                        or saved.get('registry') != event.get('registry')):
                    issues.append({'kind': 'JSON_MISMATCH', 'event_id': event_id})
            except (OSError, UnicodeError, ValueError, AttributeError):
                issues.append({'kind': 'JSON_UNREADABLE', 'event_id': event_id})


def inspect_legacy(path, label, indexed, orders, issues, sources, extra_columns, extras):
    counts = sources[label] = {'rows': 0, 'matched': 0, 'duplicates': 0, 'unmatched': 0}
    seen = set()
    summary = path.name == 'summary.csv'
    aliases = {old: new for new, old in ALIASES.items()}
    aliases.update(zip(REGISTRY_SUMMARY_FIELDS, ('owner_name', 'unit_name')))
    try:
        with path.open(encoding='utf-8-sig', newline='') as handle:
            reader = csv.DictReader(handle)
            fields = reader.fieldnames or ()
            counts['header'] = list(fields)
            usable = set(SUMMARY_FIELDS).issubset(fields) if summary else (
                {'order', 'detected_at'} <= set(fields) and bool({'event_id', 'id'} & set(fields)))
            if not usable or len(set(fields)) != len(fields):
                issues.append({'kind': 'UNSUPPORTED_HEADER', 'file': label})
                return
            for line, row in enumerate(reader, 2):
                counts['rows'] += 1
                event_id = row.get('event_id') or row.get('id')
                if summary and not event_id:
                    order, sep, stamp = (row.get(SUMMARY_FIELDS[0]) or '').partition(' | ')
                    if sep:
                        event_id = orders.get((order.removeprefix('#'), stamp))
                        if event_id:
                            wanted = indexed[event_id]
                            expected_plate = f"{wanted['plate_number'] or ''} | {wanted['province'] or 'ไม่ทราบจังหวัด'}"
                            if row.get(SUMMARY_FIELDS[1]) != expected_plate:
                                event_id = None
                if event_id and event_id in seen:
                    counts['duplicates'] += 1
                    issues.append({'kind': 'DUPLICATE_CSV_ID', 'file': label, 'line': line, 'event_id': event_id})
                    continue
                if not event_id or event_id not in indexed or None in row or None in row.values():
                    counts['unmatched'] += 1
                    issues.append({'kind': 'UNMATCHED_ROW', 'file': label, 'line': line, 'event_id': event_id})
                    continue
                counts['matched'] += 1
                seen.add(event_id)
                reference = indexed[event_id]
                differences = []
                for field, value in row.items():
                    key = aliases.get(field, field)
                    if key in reference:
                        if value != csv_string(reference[key]):
                            differences.append(key)
                    elif field not in SUMMARY_FIELDS and not re.search(r'password|secret|credential|api.?key|token|authorization',
                                                                      field, re.IGNORECASE):
                        extra_columns.add(field)
                        archive = extras.setdefault(event_id, {})
                        if value:
                            if archive.setdefault(field, value) != value:
                                differences.append(field)
                if differences:
                    issues.append({'kind': 'CSV_SQLITE_DIFFERENCE', 'file': label, 'line': line,
                                   'event_id': event_id, 'fields': differences})
    except (OSError, UnicodeError, csv.Error):
        issues.append({'kind': 'CSV_UNREADABLE', 'file': label})


def finish(db, root, report, count, atomic_write):
    backup = root / BACKUP_DIR
    report['unified_events_after'] = count
    if backup.is_dir():
        removable = []
        for original in legacy_files(root)[1:]:
            if original.name not in ('summary.csv', 'plates.csv') or not original.exists():
                continue
            copy = backup / original.relative_to(root)
            if safe_path(original, root) and copy.is_file() and original.read_bytes() == copy.read_bytes():
                removable.append(original)
            else:
                report['issues'].append({'kind': 'LEGACY_SOURCE_CHANGED', 'file': original.relative_to(root).as_posix()})
        atomic_write(backup / 'migration-report.json', json.dumps(report, ensure_ascii=False, indent=2).encode('utf-8'))
        for original in removable:
            original.unlink()
    db.execute('UPDATE csv_migration SET report=?, complete=1 WHERE id=1', (json.dumps(report, ensure_ascii=False),))

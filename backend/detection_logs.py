"""Read-only event history backed by the existing event database."""

import csv
import json
import re
import sqlite3
from contextlib import closing
from datetime import date
from urllib.parse import quote
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from . import ocr_logging
from .config import deployment_env
from .history_csv import EVENT_ID, audit_history, history_connection, live_event_query, read_index
from .image_storage import evidence_path as saved_path, valid_local_jpeg
from .integrity import inspect_integrity
from .ocr_logging import display_reason, ocr_confidence
from .registry_status import registry_status_display
from .reports import EventFilters, report_events
from .vehicle_registry.event_lookup import OWNER_FIELDS


router = APIRouter(prefix='/api/detection-logs', tags=['Detection logs'])
Status = Literal['VALID', 'INVALID', 'REVIEW', 'NOT_EVALUATED']
SOURCE = "COALESCE(NULLIF(source, ''), json_extract(payload, '$.source_id'))"
VEHICLE = "COALESCE(NULLIF(trim(json_extract(payload, '$.vehicle_type')), ''), 'Unknown')"
STATUS = "CASE upper(trim(json_extract(payload, '$.validation_status'))) " \
         "WHEN 'VALID' THEN 'VALID' WHEN 'INVALID' THEN 'INVALID' WHEN 'REVIEW' THEN 'REVIEW' ELSE 'NOT_EVALUATED' END"
DISPLAY_STATUS = f"CASE WHEN central_owner_match(payload) THEN 'VALID' ELSE {STATUS} END"
URL = re.compile(r"(?:rtsps?|https?)://[^\s<>]+", re.IGNORECASE)
LIST_FIELDS = (
    'detected_at', 'source_name', 'source_kind', 'plate_number', 'digits', 'province', 'vehicle_type', 'ocr_confirmation',
    'crop_image', 'vehicle_probability', 'classification_confidence', 'classifier_predicted_type', 'verified_vehicle_type',
    'plate_display', 'province_display', 'province_status', 'vehicle_type_display', 'ocr_structure_type',
    'registration_status', 'ocr_consensus_status', 'full_upload_status', 'crop_upload_status',
    'camera_id', 'camera_name', 'area_name', 'access_status', 'classifier_confidence',
)
DETAIL_FIELDS = LIST_FIELDS + (
    'detector_probability', 'media_seconds', 'validation_reason', 'validation_rule', 'raw_text',
    'full_image', 'json_file', 'vehicle_type_source', 'classification_class_id', 'track_id', 'characters',
    'ocr_consensus_frames', 'frame_number', 'ocr_attempt_id', 'raw_plate_number', 'ocr_confirmation_frame',
    'raw_ocr', 'province_match_method', 'province_match_score', 'classifier_vehicle_type',
    'classifier_vehicle_label',
    'classification_reason', 'classification_candidates', 'system_timestamp', 'camera_timestamp', 'camera_timestamp_verified', 'source_type',
)
EXPORT_EXTRA = ['source_kind', 'camera_id', 'detector_probability', 'classification_confidence',
                'vehicle_type_source', 'classification_class_id', 'classification_reason',
                'validation_status', 'validation_reason', 'validation_rule', 'display_status', 'acceptance_source', 'history_origin',
                'ocr_confidence', 'ocr_confidence_status', 'ocr_display_reason', 'track_id',
                'characters', 'ocr_confirmation', 'ocr_consensus_frames', 'province_status',
                'province_match_method', 'province_match_score', 'classifier_vehicle_type',
                'classifier_confidence', 'ocr_structure_type', 'vehicle_type_display']
MAX_SEQUENCE = 9_223_372_036_854_775_807


class LogFilters(BaseModel):
    scope: Literal['passed', 'review', 'all'] = 'all'
    q: str = Field('', max_length=160)
    source_id: str = Field('', max_length=100)
    vehicle_type: str = Field('', max_length=100)
    status: Status | None = None
    date_from: date | None = None
    date_to: date | None = None


class LogPage(LogFilters):
    limit: int = Field(25, ge=1, le=100)
    offset: int = Field(0, ge=0, le=MAX_SEQUENCE)
    through: int | None = Field(None, ge=0, le=MAX_SEQUENCE)
    indexed_through: int | None = Field(None, ge=0, le=MAX_SEQUENCE)


def filter_sql(filters):
    if filters.date_from and filters.date_to and filters.date_from > filters.date_to:
        raise HTTPException(422, 'Start date must not be after end date.')
    predicates, params = [], []
    if filters.scope != 'all':
        condition = 'IS NULL' if filters.scope == 'passed' else 'IS NOT NULL'
        predicates.append(f'log_review_reason(payload) {condition}')
    if query := filters.q.strip():
        predicates.append('(' + ' OR '.join(
            f"instr(lower(coalesce(json_extract(payload, '$.{key}'), '')), lower(?)) > 0"
            for key in ('plate_number', 'province', 'source_name')) + ')')
        params.extend([query] * 3)
    for column, operator, value in (
        (SOURCE, '=', filters.source_id), (VEHICLE, '=', filters.vehicle_type), (DISPLAY_STATUS, '=', filters.status),
        ('day', '>=', filters.date_from), ('day', '<=', filters.date_to),
    ):
        if value:
            predicates.append(f'{column} {operator} ?')
            params.append(value.isoformat() if isinstance(value, date) else value)
    return ' WHERE ' + ' AND '.join(predicates) if predicates else '', params


def redact(value):
    return URL.sub('[URL redacted]', value) if isinstance(value, str) else value


def decode_payload(payload):
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def central_owner_match(event):
    registry = event.get('registry')
    if not isinstance(registry, dict) or registry.get('status') != 'MATCHED':
        return False
    name = registry.get('owner_name')
    return isinstance(name, str) and bool(name.strip())


def log_review_reason(event):
    return None if central_owner_match(event) else display_reason(event)


def register_log_filters(db):
    db.create_function('central_owner_match', 1, lambda payload: central_owner_match(decode_payload(payload)),
                       deterministic=True)
    db.create_function('log_review_reason', 1, lambda payload: log_review_reason(decode_payload(payload)),
                       deterministic=True)


def event_data(row, detail=False, supplemental=None):
    sequence, event_id, source_id, status, payload, _, origin = row
    data = decode_payload(payload)
    # The event index determines list membership. Evidence can supplement display fields.
    confidence, reason = ocr_confidence(data), display_reason(data)
    central_match = central_owner_match(data)
    acceptance_source = 'OCR' if reason is None else None
    if acceptance_source is None and central_match:
        acceptance_source = 'CENTRAL'
    if supplemental:
        data = supplemental | {key: value for key, value in data.items() if value is not None and value != ''}
    fields = DETAIL_FIELDS if detail else LIST_FIELDS
    result = {key: redact(data[key]) for key in fields if key in data}
    visitor = data.get('visitor_registration')
    if isinstance(visitor, dict):
        result['visitor_registration'] = {key: redact(visitor.get(key)) for key in (
            'registration_no', 'name', 'organization', 'valid_until', 'access_status')}
    registry = data.get('registry')
    if isinstance(registry, dict):
        result['registration_reason'] = redact(registry.get('reason'))
    registry = registry if isinstance(registry, dict) else {}
    registry_status = registry.get('status') or data.get('registration_status') or 'NOT_CHECKED'
    match_status = registry.get('match_status')
    result['registry_snapshot'] = {
        'registration_status': registry_status,
        'registration_status_display': registry_status_display(registry_status, registry.get('reason'), match_status),
        'ocr_consensus_status': data.get('ocr_consensus_status'),
        'owner': ({key: redact(registry.get(field)) for key, field in OWNER_FIELDS.items()}
                  if registry_status == 'MATCHED' else None),
    }
    if detail and isinstance(data.get('normalized_ocr'), dict):
        result['normalized_ocr'] = {key: redact(value) for key, value in ocr_logging.normalized_ocr(data['normalized_ocr']).items()
                                    if value is None or isinstance(value, str)}
    result.update(id=event_id, order=sequence, source_id=redact(source_id or data.get('source_id')),
                  validation_status=status, display_status='VALID' if central_match else status,
                  acceptance_source=acceptance_source,
                  history_origin=origin, ocr_confidence=confidence,
                  ocr_confidence_status='UNAVAILABLE' if confidence is None else 'AVAILABLE',
                  ocr_display_reason=redact(reason))
    return result


def select_events():
    return f'SELECT sequence, id, {SOURCE}, {STATUS}, payload, day, history_origin FROM log_events'


def public_event(event):
    result = dict(event)
    event_id = result.get('id') or result.get('event_id') or ''
    result.update(event_id=event_id, event_no=result.get('order'),
                  registry_status=result.get('registration_status') or 'NOT_CHECKED',
                  consensus_status=result.get('ocr_consensus_status'))
    for kind in ('full', 'crop'):
        relative = result.pop(kind + '_image', None)
        if EVENT_ID.fullmatch(event_id) and (relative or result.get(kind + '_upload_status') == 'COMPLETED'):
            result[kind + '_image_url'] = '/api/detection-logs/' + quote(event_id, safe='') + '/evidence/' + kind
    result.pop('json_file', None)
    return result


def find_event(storage, event_id, image_field=None, *, include_pending=True):
    with history_connection(storage, event_id, include_pending=include_pending) as db:
        row = db.execute(select_events() + ' WHERE id=?', (event_id,)).fetchone()
    if row is None:
        raise HTTPException(404, 'Event not found.')
    event = event_data(row, detail=True)
    if image_field and event.get(image_field):
        return event
    folder = f'{row[-2]}/{event_id}'
    json_relative = event.get('json_file') or folder + '/ocr.json'
    json_path = (None if event.get('registration_status') == 'PENDING'
                 else saved_path(storage.root, json_relative, '.json'))
    if json_path:
        try:
            with json_path.open(encoding='utf-8-sig') as companion:
                supplemental = json.loads(companion.read(1_048_576))
            if isinstance(supplemental, dict) and supplemental.get('id') == event_id:
                event = event_data(row, detail=True, supplemental=supplemental)
                event.setdefault('json_file', json_relative)
        except (OSError, ValueError):
            pass
    for key, filename in [('full_image', 'full.jpg'), ('crop_image', 'crop.jpg')]:
        relative = folder + '/' + filename
        if not event.get(key) and saved_path(storage.root, relative, '.jpg'):
            event[key] = relative
    return event


@router.get('')
def search(request: Request, filters: Annotated[LogPage, Query()]):
    where, params = filter_sql(filters)
    storage = request.app.state.storage
    with history_connection(storage) as db:
        register_log_filters(db)
        db.execute('BEGIN')
        indexed = db.execute('SELECT COALESCE(MAX(sequence), 0) FROM indexed_events').fetchone()[0]
        csv_revision = db.execute('SELECT COALESCE(MAX(sequence), 0) FROM csv_history').fetchone()[0]
        revision = max(indexed, csv_revision)
        through = revision if filters.through is None else filters.through
        where += (' AND ' if where else ' WHERE ') + 'sequence <= ?'
        params.append(through)
        if filters.indexed_through is not None:
            where += " AND (history_origin='csv' OR sequence <= ?)"
            params.append(filters.indexed_through)
        counts = dict.fromkeys(('VALID', 'INVALID', 'REVIEW', 'NOT_EVALUATED'), 0)
        counts.update(db.execute(f'SELECT {DISPLAY_STATUS} AS validation, count(*) FROM log_events{where} GROUP BY validation', params))
        rows = db.execute(select_events() + where + ' ORDER BY sequence DESC, id DESC LIMIT ? OFFSET ?',
                          (*params, filters.limit, filters.offset))
        return dict(items=[public_event(event_data(row)) for row in rows], total=sum(counts.values()), counts=counts, through=through,
                    ocr_display_threshold=ocr_logging.OCR_DISPLAY_THRESHOLD,
                    indexed_through=indexed if filters.indexed_through is None else filters.indexed_through)


@router.get('/revision')
def revision(request: Request):
    storage = request.app.state.storage
    if storage.backend_name == 'postgresql':
        return {'sequence': storage.revision()}
    db, _ = read_index(storage)
    with closing(db):
        query = live_event_query(db, include_pending=False)
        return {'sequence': db.execute(f'SELECT COALESCE(MAX(sequence), 0) FROM ({query})').fetchone()[0]}


@router.get('/integrity')
def integrity(request: Request, include_evidence: bool = False):
    storage = request.app.state.storage
    report = audit_history(storage)
    report['preview_rows'] = [[redact(value) for value in row] for row in report['preview_rows']]
    if include_evidence:
        try:
            report['evidence_integrity'] = inspect_integrity(storage.root, deployment_env())
        except (OSError, ValueError, sqlite3.Error, csv.Error):
            report['evidence_integrity'] = {'postgresql': 'NOT_TESTED', 'findings': {'NEEDS_REVIEW': 1}}
    return report


@router.get('/orphans')
def orphans(request: Request, limit: int = Query(100, ge=1, le=1000)):
    storage = request.app.state.storage
    root = storage.root.resolve()
    found = []
    db, _ = read_index(storage, include_pending=True)
    with closing(db):
        for day in root.iterdir():
            if day.is_symlink() or not day.is_dir() or not day.resolve().is_relative_to(root) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day.name):
                continue
            for folder in day.iterdir():
                if folder.is_symlink() or not folder.is_dir() or not folder.resolve().is_relative_to(root) or not re.fullmatch(r'[a-f0-9]{32}', folder.name):
                    continue
                files = [name for name in ('ocr.json', 'full.jpg', 'crop.jpg') if (folder / name).is_file()]
                if not files or db.execute('SELECT 1 FROM events WHERE id=?', (folder.name,)).fetchone() or storage.is_pending(folder.name):
                    continue
                if len(found) == limit:
                    return {'items': found, 'truncated': True}
                found.append({'event_id': folder.name, 'day': day.name, 'files': files})
    return {'items': found, 'truncated': False}


@router.get('/filters')
def filter_options(request: Request):
    with history_connection(request.app.state.storage) as db:
        sources = db.execute(f"""SELECT {SOURCE}, MAX(sequence), json_extract(payload, '$.source_name')
            FROM log_events WHERE {SOURCE} IS NOT NULL GROUP BY {SOURCE} ORDER BY 3, 1""")
        cameras = [dict(id=redact(source_id), name=redact(name or source_id)) for source_id, _, name in sources]
        vehicles = [row[0] for row in db.execute(f'SELECT DISTINCT {VEHICLE} FROM log_events ORDER BY 1') if row[0]]
    return dict(sources=cameras, vehicle_types=[redact(value) for value in vehicles])


def filtered_rows(storage, where, params, csv_safe):
    with history_connection(storage) as db:
        register_log_filters(db)
        for row in db.execute(select_events() + where + ' ORDER BY sequence DESC, id DESC', params):
            event = event_data(row, detail=True)
            if csv_safe:
                for key, value in event.items():
                    if isinstance(value, str) and (value.startswith(('\t', '\r', '\n')) or value.lstrip().startswith(('=', '+', '-', '@'))):
                        event[key] = "'" + value
            yield event


@router.get('/export/{format}')
def export(request: Request, format: Literal['csv', 'xlsx'], filters: Annotated[LogFilters, Query()]):
    storage = request.app.state.storage
    where, params = filter_sql(filters)
    rows = filtered_rows(storage, where, params, csv_safe=format == 'csv')
    fields = storage.fields + EXPORT_EXTRA
    if format == 'csv':
        content = '\ufeff' + storage.csv_text(rows=rows, fields=fields)
        mime = 'text/csv; charset=utf-8'
    else:
        content = storage.xlsx_bytes(rows=rows, fields=fields)
        mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    return Response(content, media_type=mime, headers={
        'Content-Disposition': f'attachment; filename="detection-logs.{format}"', 'Cache-Control': 'no-store',
    })


@router.get('/report-events')
def reports_detail(request: Request, filters: Annotated[EventFilters, Query()]):
    return report_events(request, filters)


@router.get('/{event_id}')
def detail(request: Request, event_id: str):
    return public_event(find_event(request.app.state.storage, event_id, include_pending=False))


@router.get('/{event_id}/evidence/{kind}')
def evidence(request: Request, event_id: str, kind: Literal['full', 'crop']):
    storage = request.app.state.storage
    field = kind + '_image'
    relative = find_event(storage, event_id, field).get(field)
    return evidence_response(storage, event_id, kind, relative)


def evidence_response(storage, event_id, kind, relative):
    headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
    remote_unavailable = False
    worker = getattr(storage, 'image_worker', None)
    if worker:
        try:
            content = worker.download(event_id, kind)
        except Exception:
            remote_unavailable = True
        else:
            if content is not None:
                return Response(content, media_type='image/jpeg', headers=headers | {'X-Evidence-Source': 'storage'})
    target = saved_path(storage.root, relative, '.jpg')
    if target:
        try:
            if valid_local_jpeg(target):
                return FileResponse(target, media_type='image/jpeg', headers=headers | {'X-Evidence-Source': 'local'})
        except OSError:
            pass
    if remote_unavailable:
        raise HTTPException(503, 'evidence_unavailable')
    raise HTTPException(404, 'evidence_not_found')

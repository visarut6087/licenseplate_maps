"""Operator-scoped search and evidence links using the recorded detection identities."""

import json
import re
from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from secrets import token_urlsafe
from threading import Lock
from time import monotonic

from fastapi import HTTPException

from ..detection_logs import redact
from ..history_csv import BANGKOK, live_event_query
from ..registry_status import registry_status_display
from ..thai_plate import PROVINCES, normalized
from .schema import ID_PATTERN, SearchRequest, normalize_registry_plate

def province_key(value):
    return normalized(value).removeprefix('จังหวัด') if isinstance(value, str) else ''


@dataclass(frozen=True)
class Selection:
    plate: str
    rg_id: str | None
    province: str = ''
    event_id: str | None = None
    central_offset: int | None = None


class SelectionReferences:
    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def issue(self, selection):
        token = token_urlsafe(24)
        now = monotonic()
        with self.lock:
            while self.entries and (len(self.entries) >= 2048 or next(iter(self.entries.values()))[0] <= now):
                self.entries.popitem(last=False)
            self.entries[token] = (now + 300, selection)
        return token

    def get(self, token):
        with self.lock:
            expires, selection = self.entries.get(token, (0, None))
        if monotonic() >= expires:
            raise HTTPException(404, 'record_changed')
        return selection


@contextmanager
def events_connection(storage, *, include_pending=False):
    connection = (storage.history_index(include_pending=include_pending)
                  if storage.backend_name == 'postgresql' else storage.connect())
    with closing(connection) as db:
        db.create_function('plate_key', 1, lambda value: normalize_registry_plate(str(value or '')), deterministic=True)
        db.create_function('province_key', 1, province_key, deterministic=True)
        db.create_function('fold', 1, lambda value: str(value or '').casefold(), deterministic=True)
        source = live_event_query(db, include_pending)
        db.execute(f"""CREATE TEMP VIEW registry_history AS
            SELECT sequence,id,day,source,payload FROM ({source}) WHERE json_valid(payload)""")
        db.execute('BEGIN')
        yield db


PLATE = "plate_key(json_extract(payload,'$.plate_number'))"
PROVINCE = "province_key(json_extract(payload,'$.province'))"
RG_ID = "CAST(json_extract(payload,'$.registry.rg_id') AS TEXT)"
VERIFIED = ("json_extract(payload,'$.registry.status')='MATCHED' "
            "AND coalesce(json_extract(payload,'$.ocr_consensus_status'),'CONFIRMED')='CONFIRMED'")


def selection_for_event(event_id, event):
    registry = event.get('registry') or {}
    rg_id = str(registry.get('rg_id') or '')
    verified = (registry.get('status') == 'MATCHED' and event.get('ocr_consensus_status', 'CONFIRMED') == 'CONFIRMED'
                and re.fullmatch(ID_PATTERN, rg_id))
    return Selection(normalize_registry_plate(event.get('plate_number') or ''), rg_id if verified else None,
                     province_key(event.get('province')), event_id)


def camera_sources(registry, camera_id):
    with registry.connect() as db:
        registry.find(db, camera_id)
        return [row[0] for row in db.execute('''SELECT source_id FROM camera_source_history
            GROUP BY source_id HAVING count(*)=1 AND min(camera_id)=?''', (camera_id,))]


def local_search(db, cameras, kind, query, limit, offset, references):
    if kind == 'camera':
        sources = camera_sources(cameras, query)
        where = "(json_extract(payload,'$.camera_id')=? OR (json_extract(payload,'$.camera_id') IS NULL"
        where += f" AND source IN ({','.join('?' for _ in sources)})))"
        where += " AND coalesce(json_extract(payload,'$.source_kind'),'camera')='camera'"
        where += f" AND {VERIFIED}"
        params = (query, *sources)
    else:
        field = {'name': 'owner_name', 'unit': 'unit_name'}[kind]
        where = f"{VERIFIED} AND instr(fold(json_extract(payload,'$.registry.{field}')),?)>0"
        params = (query.casefold(),)
    groups = f"""WITH candidates AS (
        SELECT id, sequence, payload, CASE WHEN {VERIFIED} AND {RG_ID} IS NOT NULL AND {PROVINCE}!=''
            THEN json_array({RG_ID}, {PLATE}, {PROVINCE}) ELSE id END as subject
        FROM registry_history WHERE {where}
    ), ranked AS (
        SELECT *, row_number() OVER (PARTITION BY subject ORDER BY sequence DESC) AS rank,
            count(*) OVER (PARTITION BY subject) AS detections FROM candidates
    )"""
    total = db.execute(groups + ' SELECT count(*) FROM ranked WHERE rank=1', params).fetchone()[0]
    rows = db.execute(groups + ' SELECT id,payload,detections FROM ranked WHERE rank=1 ORDER BY sequence DESC LIMIT ? OFFSET ?',
                      (*params, limit, offset)).fetchall()
    items = []
    for event_id, payload, detections in rows:
        event = json.loads(payload)
        selection = selection_for_event(event_id, event)
        snapshot = event.get('registry') or {}
        status = snapshot.get('status') or event.get('registration_status') or 'NOT_CHECKED'
        items.append(dict(reference=references.issue(selection), plate=event.get('plate_number'),
                          province=event.get('province'), registrant=snapshot.get('owner_name') if selection.rg_id else None,
                          organization=snapshot.get('unit_name') if selection.rg_id else None, status=status,
                          status_display=registry_status_display(status, snapshot.get('reason'), snapshot.get('match_status')),
                          detections=detections))
    return dict(items=items, total=total, count=len(items), limit=limit, offset=offset,
                hasMore=offset + len(items) < total, source='sqlite')


def history_where(db, selection):
    anchor = f'id=? AND {PLATE}=? AND {PROVINCE}=?'
    anchor_params = (selection.event_id, selection.plate, selection.province)
    if not selection.rg_id or not selection.plate or (selection.event_id and not selection.province):
        return anchor, anchor_params, 'REVIEW'
    where = f'{VERIFIED} AND {RG_ID}=? AND {PLATE}=?'
    params = (selection.rg_id, selection.plate)
    if selection.province:
        return where + f' AND {PROVINCE}=?', (*params, selection.province), 'LINKED'
    provinces = db.execute(f"SELECT DISTINCT {PROVINCE} FROM registry_history WHERE {where} LIMIT 2",
                           params).fetchall()
    if len(provinces) == 1 and provinces[0][0]:
        return where + f' AND {PROVINCE}=?', (*params, provinces[0][0]), 'LINKED'
    return anchor, anchor_params, 'REVIEW' if provinces else 'NO_HISTORY'


def central_selection(record, offset):
    plate = normalize_registry_plate(str(record.rg_lnumber or ''))
    province = province_key(record.rg_province)
    return Selection(plate, str(record.rg_id) if record.rg_id else None,
                     province if province in PROVINCES else '', central_offset=offset)


def current_registration(service, selection):
    if not selection.rg_id or not selection.plate:
        return None
    page = selection.central_offset or 0
    # For a saved event the registration may be on a subsequent Central page.
    match = None
    for _ in range(1 if selection.central_offset is not None else 10):
        result = service.search(SearchRequest(plate=selection.plate, offset=page))
        candidates = [record for record in result.items if (
            str(record.rg_id) == selection.rg_id and normalize_registry_plate(str(record.rg_lnumber or '')) == selection.plate
            and (not selection.province or province_key(record.rg_province) not in PROVINCES
                 or province_key(record.rg_province) == selection.province)
        )]
        if len(candidates) > 1 or (match and candidates):
            return None
        if candidates:
            match = candidates[0]
        if selection.central_offset is not None or not result.hasMore:
            return match
        page += result.limit
    return None


def history_page(db, cameras, selection, limit, offset):
    where, params, linkage = history_where(db, selection)
    total = db.execute(f'SELECT count(*) FROM registry_history WHERE {where}', params).fetchone()[0]
    rows = db.execute(f'SELECT id,sequence,source,payload FROM registry_history WHERE {where} '
                      "ORDER BY julianday(json_extract(payload,'$.detected_at')) DESC, sequence DESC LIMIT ? OFFSET ?",
                      (*params, limit, offset)).fetchall()
    items = []
    for event_id, sequence, source_id, payload in rows:
        event = json.loads(payload)
        snapshot = event.get('registry') if selection_for_event(event_id, event).rg_id else None
        timestamp = datetime.fromisoformat(event['detected_at'])
        timestamp = timestamp.astimezone(BANGKOK) if timestamp.tzinfo else timestamp.replace(tzinfo=BANGKOK)
        location = None
        source_name = redact(event.get('source_name'))
        if event.get('source_kind') != 'video':
            with cameras.connect() as camera_db:
                if event.get('camera_id'):
                    row = camera_db.execute('SELECT location_label,name FROM cameras WHERE id=?', (event['camera_id'],)).fetchone()
                else:
                    row = camera_db.execute('''SELECT c.location_label,c.name FROM camera_source_history h
                        JOIN cameras c ON c.id=h.camera_id WHERE h.source_id=?
                        GROUP BY h.source_id HAVING count(*)=1''', (source_id,)).fetchone()
                if row:
                    location, source_name = redact(row[0]), source_name or redact(row[1])
        items.append(dict(event_id=event_id, order=sequence, detected_at=timestamp.isoformat(),
                          source_name=source_name, source_kind=event.get('source_kind'),
                          recorded_registrant=snapshot.get('owner_name') if snapshot else None,
                          recorded_organization=snapshot.get('unit_name') if snapshot else None,
                          location=location, media_seconds=event.get('media_seconds') if event.get('source_kind') == 'video' else None))
    return dict(items=items, linkage=linkage, total=total, offset=offset, limit=limit)


def evidence_reference(db, selection, event_id, kind):
    where, params, _ = history_where(db, selection)
    row = db.execute(f'SELECT day,payload FROM registry_history WHERE ({where}) AND id=?',
                     (*params, event_id)).fetchone()
    if row:
        day, payload = row
        relative = json.loads(payload).get(f'{kind}_image') or f'{day}/{event_id}/{kind}.jpg'
        if isinstance(relative, str) and relative.split('/') == [day, event_id, f'{kind}.jpg']:
            return relative
    raise HTTPException(404, 'evidence_not_found')

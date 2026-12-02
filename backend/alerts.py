"""Read and manage persisted alerts and watchlists."""

from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from psycopg import Error
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, model_validator

from .thai_plate import CAR, MOTORCYCLE, PROVINCES, normalized
from .detection_logs import evidence_response, find_event

router = APIRouter(tags=['Alerts & Watchlist'])
ID = Annotated[int, Path(gt=0, le=2**63-1)]
Severity = Literal['LOW', 'MEDIUM', 'HIGH']
Status = Literal['NEW', 'ACKNOWLEDGED', 'INVESTIGATING', 'RESOLVED', 'FALSE_POSITIVE', 'DISMISSED']
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
TRANSITIONS = {
    'NEW': {'ACKNOWLEDGED', 'INVESTIGATING', 'RESOLVED', 'DISMISSED', 'FALSE_POSITIVE'},
    'ACKNOWLEDGED': {'INVESTIGATING', 'RESOLVED', 'DISMISSED', 'FALSE_POSITIVE'},
    'INVESTIGATING': {'RESOLVED', 'DISMISSED', 'FALSE_POSITIVE'},
}
FALSE_POSITIVE_REASONS = {
    'OCR_ERROR', 'INCORRECT_PLATE_MATCH', 'INCORRECT_PROVINCE', 'INCORRECT_AREA',
    'EXPIRED_WATCHLIST', 'DUPLICATE_ALERT', 'RULE_ERROR', 'OTHER',
}
ACTION_TARGETS = {'acknowledge':'ACKNOWLEDGED', 'investigate':'INVESTIGATING', 'resolve':'RESOLVED',
                  'dismiss':'DISMISSED', 'false-positive':'FALSE_POSITIVE'}


class Watchlist(BaseModel):
    model_config = ConfigDict(extra='forbid')
    plate_number: Text
    province: Text
    vehicle_type: Literal['Car', 'Motorcycle'] | None = None
    category: Literal['VEHICLE_OF_INTEREST', 'ACCESS_REVIEW', 'ADMINISTRATIVE_REVIEW', 'OTHER']
    priority: Severity
    reason: Text
    valid_from: AwareDatetime
    valid_until: AwareDatetime | None = None
    area_id: Annotated[int, Query(gt=0, le=2**63-1)] | None = None
    camera_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None
    reference_no: Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)] | None = None

    @model_validator(mode='after')
    def validate_registration(self):
        self.plate_number = normalized(self.plate_number)
        patterns = (CAR,) if self.vehicle_type == 'Car' else (MOTORCYCLE,) if self.vehicle_type == 'Motorcycle' else (CAR, MOTORCYCLE)
        if self.province not in PROVINCES or not any(pattern.fullmatch(self.plate_number) for pattern in patterns):
            raise ValueError('invalid_plate_or_province')
        if self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError('invalid_period')
        return self


class Action(BaseModel):
    model_config = ConfigDict(extra='forbid')
    reason: Text | None = None


@contextmanager
def repository(request, *, write=False):
    storage = request.app.state.storage
    if storage.backend_name != 'postgresql' or not getattr(storage, 'alerts_available', False):
        raise HTTPException(503, 'alerts_unavailable')
    try:
        with storage.pool.connection() as connection:
            connection.execute('SET TRANSACTION READ WRITE' if write else 'SET TRANSACTION READ ONLY')
            with connection.cursor(row_factory=dict_row) as db:
                yield db
    except Error as error:
        if error.sqlstate == '23503':
            raise HTTPException(422, 'invalid_alert_reference') from None
        raise HTTPException(503, 'alerts_unavailable') from None


@router.get('/api/alerts/summary')
def summary(request: Request):
    with repository(request) as db:
        return db.execute("""SELECT count(*) FILTER (WHERE alert_status='NEW') AS new,
            count(*) FILTER (WHERE alert_status='NEW' AND severity='HIGH') AS high,
            coalesce(max(alert_id),0) AS revision
            FROM lpr.alert_events""").fetchone()


@router.get('/api/alerts')
def alerts(request: Request, severity: Severity | None = None, status: Status | None = None,
           limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0, le=100000)):
    with repository(request) as db:
        rows = db.execute("""SELECT a.alert_id::text, a.event_id, a.alert_type, a.severity, a.alert_status,
            a.camera_id, a.area_id, a.reason_code, a.last_detected_at, e.plate_number, e.province
            FROM lpr.alert_events a LEFT JOIN lpr.plate_events e USING (event_id)
            WHERE (%s::text IS NULL OR a.severity=%s)
              AND (%s::text IS NULL OR a.alert_status=%s)
            ORDER BY a.alert_id DESC LIMIT %s OFFSET %s""",
                          (severity, severity, status, status, limit + 1, offset)).fetchall()
    return {'items': rows[:limit], 'has_more': len(rows) > limit}


@router.get('/api/alerts/{alert_id}/actions')
def actions(request: Request, alert_id: ID):
    with repository(request) as db:
        return db.execute("""SELECT h.action_type, h.previous_status, h.new_status,
            h.action_reason, h.performed_by, h.performed_at
            FROM lpr.alert_actions h JOIN lpr.alert_events a USING (alert_id)
            WHERE h.alert_id=%s
            ORDER BY h.action_id DESC LIMIT 100""", (alert_id,)).fetchall()


@router.get('/api/alerts/{alert_id}')
def alert_detail(request: Request, alert_id: ID):
    with repository(request) as db:
        row = db.execute("""SELECT a.alert_id::text, a.event_id, a.alert_type, a.severity, a.alert_status,
            a.camera_id, a.area_id, a.reason_code, a.last_detected_at,
            e.plate_number,e.province,e.vehicle_type,e.validation_status,e.consensus_status
            FROM lpr.alert_events a LEFT JOIN lpr.plate_events e USING (event_id)
            WHERE a.alert_id=%s""",
                         (alert_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'alert_not_found')
        row['allowed_actions'] = [action for action, target in ACTION_TARGETS.items()
                                  if target in TRANSITIONS.get(row['alert_status'], ())]
        if row['event_id']:
            row['evidence'] = {kind: f'/api/alerts/{alert_id}/evidence/{kind}' for kind in ('full', 'crop')}
    return row


@router.get('/api/alerts/{alert_id}/evidence/{kind}')
def alert_evidence(request: Request, alert_id: ID, kind: Literal['full', 'crop']):
    alert = alert_detail(request, alert_id)
    if not alert['event_id']:
        raise HTTPException(404, 'evidence_not_found')
    storage = request.app.state.storage
    field = kind + '_image'
    event = find_event(storage, alert['event_id'], field, include_pending=False)
    return evidence_response(storage, alert['event_id'], kind, event.get(field))


@router.post('/api/alerts/{alert_id}/{action}')
def transition(request: Request, alert_id: ID, body: Action,
               action: Literal['acknowledge','investigate','resolve','dismiss','false-positive']):
    target = ACTION_TARGETS[action]
    if ((target in {'RESOLVED', 'DISMISSED'} and not body.reason)
            or (target == 'FALSE_POSITIVE' and body.reason not in FALSE_POSITIVE_REASONS)):
        raise HTTPException(422, 'alert_reason_required')
    with repository(request, write=True) as db:
        row = db.execute("""SELECT alert_status FROM lpr.alert_events
            WHERE alert_id=%s FOR UPDATE""",
                         (alert_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'alert_not_found')
        previous = row['alert_status']
        if target not in TRANSITIONS.get(previous, ()):
            raise HTTPException(409, 'invalid_alert_transition')
        db.execute("""UPDATE lpr.alert_events SET alert_status=%s,updated_at=clock_timestamp(),
            acknowledged_by=CASE WHEN %s='ACKNOWLEDGED' THEN NULL ELSE acknowledged_by END,
            acknowledged_at=CASE WHEN %s='ACKNOWLEDGED' THEN clock_timestamp() ELSE acknowledged_at END,
            resolved_by=CASE WHEN %s IN ('RESOLVED','DISMISSED','FALSE_POSITIVE') THEN NULL ELSE resolved_by END,
            resolved_at=CASE WHEN %s IN ('RESOLVED','DISMISSED','FALSE_POSITIVE') THEN clock_timestamp() ELSE resolved_at END
            WHERE alert_id=%s""", (target,target,target,target,alert_id))
        db.execute("""INSERT INTO lpr.alert_actions
            (alert_id,action_type,previous_status,new_status,action_reason,performed_by,metadata)
            VALUES (%s,%s,%s,%s,%s,NULL,%s)""",
                   (alert_id, target, previous, target, body.reason, Jsonb({'actor_source': 'WEB'})))
    return {'alert_id': str(alert_id), 'alert_status': target}


@router.get('/api/watchlists')
def watchlists(request: Request, limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0, le=100000)):
    with repository(request) as db:
        rows = db.execute("""SELECT watchlist_id::text,plate_number,province,vehicle_type,category,priority,
            reason,reference_no,area_id,camera_id,valid_from,valid_until,
            CASE WHEN NOT is_active THEN 'INACTIVE' WHEN valid_from>now() THEN 'SCHEDULED'
                 WHEN valid_until<=now() THEN 'EXPIRED' ELSE 'ACTIVE' END AS status
            FROM lpr.watchlists
            ORDER BY watchlist_id DESC LIMIT %s OFFSET %s""", (limit+1, offset)).fetchall()
    return {'items': rows[:limit], 'has_more': len(rows) > limit}


def watchlist_area(db, body):
    area_id = body.area_id
    if body.camera_id:
        camera = db.execute('SELECT area_id FROM lpr.cameras WHERE camera_id=%s AND is_active',
                            (body.camera_id,)).fetchone()
        if not camera or (area_id is not None and camera['area_id'] != area_id):
            raise HTTPException(422, 'invalid_alert_reference')
        area_id = camera['area_id']
    return area_id


def write_watchlist(request, body, entry_id=None):
    with repository(request, write=True) as db:
        area_id = watchlist_area(db, body)
        db.execute('SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s,0))',
                   (f'watchlist:{body.plate_number}:{body.province}',))
        if entry_id is not None:
            existing = db.execute("""SELECT watchlist_id FROM lpr.watchlists WHERE watchlist_id=%s FOR UPDATE""", (entry_id,)).fetchone()
            if not existing:
                raise HTTPException(404, 'watchlist_not_found')
        conflict = db.execute("""SELECT 1 FROM lpr.watchlists
            WHERE is_active AND plate_number=%s AND province=%s
              AND (%s::bigint IS NULL OR watchlist_id<>%s)
              AND (vehicle_type IS NULL OR %s::text IS NULL OR vehicle_type=%s)
              AND (area_id IS NULL OR %s::bigint IS NULL OR area_id=%s)
              AND (camera_id IS NULL OR %s::text IS NULL OR camera_id=%s)
              AND tstzrange(valid_from,valid_until,'[)') && tstzrange(%s,%s,'[)') LIMIT 1""",
                              (body.plate_number, body.province, entry_id, entry_id, body.vehicle_type,
                               body.vehicle_type, area_id, area_id, body.camera_id, body.camera_id,
                               body.valid_from, body.valid_until)).fetchone()
        if conflict:
            raise HTTPException(409, 'overlapping_watchlist_entry')
        values = (body.plate_number, body.province, body.vehicle_type, body.category, body.priority,
                  body.reason, body.reference_no, area_id, body.camera_id, body.valid_from, body.valid_until)
        if entry_id is None:
            entry_id = db.execute("""INSERT INTO lpr.watchlists
                (plate_number,province,vehicle_type,category,priority,reason,reference_no,area_id,camera_id,
                 valid_from,valid_until,created_by,updated_by)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,NULL)
                RETURNING watchlist_id""", values).fetchone()['watchlist_id']
            action = 'WATCHLIST_CREATED'
        else:
            db.execute("""UPDATE lpr.watchlists SET
                (plate_number,province,vehicle_type,category,priority,reason,reference_no,area_id,camera_id,
                 valid_from,valid_until,updated_by)
                = (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL),
                updated_at=clock_timestamp() WHERE watchlist_id=%s""", (*values, entry_id))
            action = 'WATCHLIST_UPDATED'
        audit_watchlist(db, action, entry_id, body.reason)
    return {'watchlist_id': str(entry_id)}


def audit_watchlist(db, action, entry_id, reason):
    db.execute("""INSERT INTO lpr.audit_logs (user_id,action,resource_type,resource_id,result_status,details)
        VALUES (NULL,%s,'WATCHLIST',%s,'SUCCESS',%s)""", (action, str(entry_id), Jsonb({'actor_source': 'WEB', 'reason': reason})))


@router.post('/api/watchlists', status_code=201)
def create_watchlist(request: Request, body: Watchlist):
    return write_watchlist(request, body)


@router.put('/api/watchlists/{watchlist_id}')
def replace_watchlist(request: Request, watchlist_id: ID, body: Watchlist):
    return write_watchlist(request, body, watchlist_id)


@router.post('/api/watchlists/{watchlist_id}/deactivate')
def deactivate_watchlist(request: Request, watchlist_id: ID, body: Action):
    if not body.reason:
        raise HTTPException(422, 'alert_reason_required')
    with repository(request, write=True) as db:
        changed = db.execute("""UPDATE lpr.watchlists SET is_active=false,deactivated_at=clock_timestamp(),
            deactivation_reason=%s,updated_by=NULL,updated_at=clock_timestamp()
            WHERE watchlist_id=%s AND is_active RETURNING watchlist_id""",
                             (body.reason, watchlist_id)).fetchone()
        if not changed:
            raise HTTPException(404, 'active_watchlist_not_found')
        audit_watchlist(db, 'WATCHLIST_DEACTIVATED', watchlist_id, body.reason)
    return {'watchlist_id': str(watchlist_id), 'status': 'INACTIVE'}

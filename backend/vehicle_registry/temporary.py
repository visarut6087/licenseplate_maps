"""Temporary visitor registration behind the deployment's external access controls."""

from contextlib import contextmanager
from datetime import timezone
import sqlite3
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from psycopg import Error
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..area_access import Registration, approve_visitor, transition_allowed
from ..config import MAP_DIR
from ..map_pins import load_pins, save_pin
from ..thai_plate import CAR, MOTORCYCLE, PROVINCES, normalized

router = APIRouter(prefix='/temporary')
RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class VisitorForm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    area_id: Annotated[int, Query(gt=0, le=2**63-1)]
    owner_name: RequiredText
    plate_number: RequiredText
    province: RequiredText
    vehicle_type: Literal['Car', 'Motorcycle']
    vehicle_brand: RequiredText
    vehicle_model: OptionalText = ''
    vehicle_color: RequiredText
    unit_name: RequiredText
    visit_purpose: RequiredText
    contact_person: RequiredText
    note: OptionalText = ''

    @model_validator(mode='after')
    def validate_plate(self):
        self.plate_number = normalized(self.plate_number)
        pattern = CAR if self.vehicle_type == 'Car' else MOTORCYCLE
        if self.province not in PROVINCES or not pattern.fullmatch(self.plate_number):
            raise ValueError('invalid_plate_or_province')
        return self


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    reason: RequiredText


class AreaPin(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: RequiredText | None = None
    area_id: int | None = Field(default=None, gt=0, le=2**63-1)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)

    @model_validator(mode='after')
    def require_area_reference(self):
        if (self.area_id is None) == (self.name is None):
            raise ValueError('choose_existing_area_or_new_name')
        return self


@contextmanager
def transaction(request, *, write=False):
    storage = request.app.state.storage
    if storage.backend_name != 'postgresql':
        raise HTTPException(503, 'temporary_registration_unavailable')
    try:
        with storage.pool.connection() as db:
            db.execute('SET TRANSACTION READ WRITE' if write else 'SET TRANSACTION READ ONLY')
            with db.cursor(row_factory=dict_row) as cursor:
                yield cursor
    except Error as error:
        if error.sqlstate == '42501':
            code = 'temporary_registration_permissions_unavailable'
        elif (error.diag.table_name == 'area_vehicle_registrations'
              and (error.diag.column_name == 'registered_by' or error.diag.constraint_name in (
                  'area_vehicle_registrations_check1', 'area_vehicle_registrations_check3'))):
            code = 'temporary_registration_schema_update_required'
        else:
            code = 'temporary_registration_unavailable'
        raise HTTPException(503, code) from None


@router.get('')
def listing(request: Request, response: Response, q: str = Query('', max_length=160),
            area_id: int | None = Query(None, gt=0, le=2**63-1),
            status: Literal['PENDING_APPROVAL', 'ACTIVE', 'EXPIRED', 'REJECTED', 'REVOKED'] | None = None,
            limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0, le=100000)):
    with transaction(request) as db:
        areas = db.execute("""SELECT area_id::text, area_name FROM lpr.areas
            WHERE is_active ORDER BY area_name""").fetchall()
        db.execute("""SELECT v.registration_id::text, v.registration_no, v.plate_number, v.province,
            v.owner_name, v.area_id::text, v.area_name, v.valid_from, v.valid_until, v.effective_status,
            v.registration_source
            FROM lpr.v_area_registrations v WHERE v.registration_type='VISITOR'
              AND (%s::bigint IS NULL OR v.area_id=%s)
              AND (%s::text IS NULL OR v.effective_status=%s)
              AND (strpos(lower(v.owner_name), lower(%s))>0 OR strpos(v.plate_number,nullif(%s,''))>0
                   OR strpos(lower(v.registration_no), lower(%s))>0)
            ORDER BY v.created_at DESC, v.registration_id DESC LIMIT %s OFFSET %s""",
                   (area_id, area_id, status, status, q, normalized(q), q, limit + 1, offset))
        rows = db.fetchall()
        summary = db.execute("""SELECT
            count(*) FILTER (WHERE (v.created_at AT TIME ZONE 'Asia/Bangkok')::date =
                (now() AT TIME ZONE 'Asia/Bangkok')::date) AS today,
            count(*) FILTER (WHERE v.effective_status='PENDING_APPROVAL') AS pending,
            count(*) FILTER (WHERE v.effective_status='ACTIVE') AS active,
            count(*) FILTER (WHERE v.effective_status='EXPIRED') AS expired,
            count(*) FILTER (WHERE v.effective_status='REVOKED') AS revoked
            FROM lpr.v_area_registrations v WHERE v.registration_type='VISITOR'
            AND (%s::bigint IS NULL OR v.area_id=%s)""", (area_id, area_id)).fetchone()
    response.headers['Cache-Control'] = 'no-store'
    return {'areas': areas, 'provinces': sorted(PROVINCES), 'items': rows[:limit], 'has_more': len(rows) > limit,
            'summary': summary}


def audit(db, registration_id, action, details):
    db.execute("""INSERT INTO lpr.audit_logs (user_id,action,resource_type,resource_id,result_status,details)
        VALUES (NULL,%s,'AREA_VISITOR_REGISTRATION',%s,'SUCCESS',%s)""",
               (action, str(registration_id), Jsonb({'actor_source': 'WEB', **details})))


@router.get('/area-map')
def area_map(request: Request):
    with transaction(request) as db:
        areas = db.execute('SELECT area_id::text, area_name FROM lpr.areas WHERE is_active ORDER BY area_name').fetchall()
    try:
        pins = load_pins(MAP_DIR)
    except (OSError, sqlite3.Error):
        raise HTTPException(503, 'map_storage_unavailable') from None
    return [area | pins[area['area_id']] for area in areas if area['area_id'] in pins]


@router.post('/area-map', status_code=201)
def create_area_pin(request: Request, pin: AreaPin):
    with transaction(request, write=pin.area_id is None) as db:
        if pin.area_id is not None:
            area = db.execute('SELECT area_id::text, area_name FROM lpr.areas WHERE area_id=%s AND is_active',
                              (pin.area_id,)).fetchone()
            if area is None:
                raise HTTPException(404, 'temporary_registration_area_inactive')
        else:
            area = db.execute("""INSERT INTO lpr.areas (area_code, area_name)
                VALUES (%s,%s) RETURNING area_id::text, area_name""",
                              ('AREA-IP-' + uuid4().hex, pin.name)).fetchone()
        try:
            save_pin(MAP_DIR, area['area_id'], pin.latitude, pin.longitude)
        except (OSError, sqlite3.Error):
            raise HTTPException(503, 'map_storage_unavailable') from None
    return area | {'latitude': pin.latitude, 'longitude': pin.longitude}


@router.get('/{registration_id}')
def detail(request: Request, response: Response, registration_id: Annotated[int, Path(gt=0, le=2**63-1)]):
    with transaction(request) as db:
        item = db.execute("""SELECT v.registration_id::text, v.registration_no, v.plate_number, v.province,
            v.vehicle_type,v.vehicle_brand,v.vehicle_model,v.vehicle_color,v.owner_name,v.unit_name,
            v.area_id::text,v.area_name,v.visit_purpose,v.contact_person,v.note,v.registration_type,v.registration_source,
            v.valid_from,v.valid_until,v.effective_status
            FROM lpr.v_area_registrations v
            WHERE v.registration_id=%s AND v.registration_type='VISITOR'""", (registration_id,)).fetchone()
    if item is None:
        raise HTTPException(404, 'temporary_registration_not_found')
    response.headers['Cache-Control'] = 'no-store'
    return item


@router.post('', status_code=201)
def create(request: Request, form: VisitorForm):
    with transaction(request, write=True) as db:
        db.execute('SELECT 1 FROM lpr.areas WHERE area_id=%s AND is_active', (form.area_id,))
        if not db.fetchone():
            raise HTTPException(422, 'temporary_registration_area_inactive')
        db.execute('SELECT pg_advisory_xact_lock(%s::bigint)', (form.area_id,))
        db.execute("""SELECT 1 FROM lpr.area_vehicle_registrations WHERE area_id=%s AND plate_number=%s
            AND province=%s AND (approval_status='PENDING' OR (approval_status='APPROVED'
                AND (valid_until IS NULL OR valid_until>now()))) LIMIT 1""",
                   (form.area_id, form.plate_number, form.province))
        if db.fetchone():
            raise HTTPException(409, 'overlapping_registration')
        row = db.execute("""INSERT INTO lpr.area_vehicle_registrations
            (registration_no,area_id,plate_number,province,vehicle_type,vehicle_brand,vehicle_model,
             vehicle_color,owner_name,unit_name,visit_purpose,contact_person,note,registration_type,
             registration_source,valid_from,valid_until,approval_status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'VISITOR','WEB',now(),
                    now()+interval '24 hours','PENDING')
            RETURNING registration_id,registration_no,approval_status""",
            ('VIS-' + uuid4().hex, form.area_id, form.plate_number, form.province, form.vehicle_type,
             form.vehicle_brand, form.vehicle_model or None, form.vehicle_color, form.owner_name, form.unit_name,
             form.visit_purpose, form.contact_person, form.note or None)).fetchone()
        audit(db, row['registration_id'], 'REGISTER', {})
    return row


@router.post('/{registration_id}/{action}')
def decide(request: Request, registration_id: Annotated[int, Path(gt=0, le=2**63-1)],
           action: Literal['approve', 'reject', 'revoke'],
           body: Decision):
    target = {'approve': 'APPROVED', 'reject': 'REJECTED', 'revoke': 'REVOKED'}[action]
    with transaction(request, write=True) as db:
        row = db.execute("""SELECT r.* FROM lpr.area_vehicle_registrations r
            WHERE r.registration_id=%s AND r.registration_type='VISITOR' AND r.registration_source='WEB'
            FOR UPDATE OF r""", (registration_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'temporary_registration_not_found')
        if not transition_allowed(row['approval_status'], target):
            raise HTTPException(409, 'invalid_registration_transition')
        db.execute('SELECT pg_advisory_xact_lock(%s::bigint)', (row['area_id'],))
        at = db.execute('SELECT clock_timestamp() AS checked_at').fetchone()['checked_at'].astimezone(timezone.utc)
        if target == 'APPROVED':
            period = approve_visitor(Registration(str(registration_id), row['approval_status'],
                                                  row['valid_from'], row['valid_until']), at)
            conflict = db.execute("""SELECT 1 FROM lpr.area_vehicle_registrations WHERE area_id=%s AND plate_number=%s
                AND province=%s AND approval_status='APPROVED' AND valid_from<%s
                AND (valid_until IS NULL OR valid_until>%s) LIMIT 1""",
                       (row['area_id'], row['plate_number'], row['province'], period.valid_until, period.valid_from)).fetchone()
            if conflict:
                raise HTTPException(409, 'overlapping_registration')
            db.execute("""UPDATE lpr.area_vehicle_registrations SET approval_status='APPROVED',
                approved_by=NULL,approved_at=%s,valid_from=%s,valid_until=%s,updated_at=%s WHERE registration_id=%s""",
                       (at, period.valid_from, period.valid_until, at, registration_id))
        elif target == 'REVOKED':
            db.execute("""UPDATE lpr.area_vehicle_registrations SET approval_status='REVOKED',
                revoked_by=NULL,revoked_at=%s,revoke_reason=%s,updated_at=%s WHERE registration_id=%s""",
                       (at, body.reason, at, registration_id))
        else:
            db.execute("""UPDATE lpr.area_vehicle_registrations SET approval_status='REJECTED', updated_at=%s
                WHERE registration_id=%s""", (at, registration_id))
        audit(db, registration_id, target, {'reason': body.reason})
    return {'registration_id': registration_id, 'approval_status': target}

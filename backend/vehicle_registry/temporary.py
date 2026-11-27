"""Authenticated temporary visitor registration using the existing PostgreSQL schema."""

from contextlib import contextmanager
from datetime import timezone
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from psycopg import Error
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from ..area_access import Registration, approve_visitor, transition_allowed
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


def actor(request: Request):
    user = request.scope.get('user')
    auth = request.scope.get('auth')
    if not getattr(user, 'is_authenticated', False) or 'area_registration:manage' not in getattr(auth, 'scopes', ()):
        raise HTTPException(403, 'temporary_registration_access_required')
    try:
        value = int(user.identity)
        if not 0 < value < 2**63:
            raise ValueError
    except (AttributeError, NotImplementedError, TypeError, ValueError):
        raise HTTPException(403, 'temporary_registration_access_required') from None
    return value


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
        code = 'temporary_registration_permissions_unavailable' if error.sqlstate == '42501' else 'temporary_registration_unavailable'
        raise HTTPException(503, code) from None


@router.get('')
def listing(request: Request, response: Response, user_id: Annotated[int, Depends(actor)], q: str = Query('', max_length=160),
            area_id: int | None = Query(None, gt=0, le=2**63-1),
            status: Literal['PENDING_APPROVAL', 'ACTIVE', 'EXPIRED', 'REJECTED', 'REVOKED'] | None = None,
            limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0, le=100000)):
    with transaction(request) as db:
        areas = db.execute("""SELECT a.area_id::text, a.area_name, p.can_register, p.can_approve FROM lpr.areas a
            JOIN lpr.user_area_permissions p USING (area_id) WHERE p.user_id=%s AND p.can_view
            AND a.is_active ORDER BY a.area_name""", (user_id,)).fetchall()
        db.execute("""SELECT v.registration_id::text, v.registration_no, v.plate_number, v.province,
            v.owner_name, v.area_id::text, v.area_name, v.valid_from, v.valid_until, v.effective_status, p.can_register,
            p.can_approve AND v.registered_by <> p.user_id AS can_approve, p.can_approve AS can_revoke
            FROM lpr.v_area_registrations v JOIN lpr.user_area_permissions p USING (area_id)
            WHERE p.user_id=%s AND p.can_view AND v.registration_type='VISITOR'
              AND (%s::bigint IS NULL OR v.area_id=%s)
              AND (%s::text IS NULL OR v.effective_status=%s)
              AND (strpos(lower(v.owner_name), lower(%s))>0 OR strpos(v.plate_number,nullif(%s,''))>0
                   OR strpos(lower(v.registration_no), lower(%s))>0)
            ORDER BY v.created_at DESC, v.registration_id DESC LIMIT %s OFFSET %s""",
                   (user_id, area_id, area_id, status, status, q, normalized(q), q, limit + 1, offset))
        rows = db.fetchall()
        summary = db.execute("""SELECT
            count(*) FILTER (WHERE (v.created_at AT TIME ZONE 'Asia/Bangkok')::date =
                (now() AT TIME ZONE 'Asia/Bangkok')::date) AS today,
            count(*) FILTER (WHERE v.effective_status='PENDING_APPROVAL') AS pending,
            count(*) FILTER (WHERE v.effective_status='ACTIVE') AS active,
            count(*) FILTER (WHERE v.effective_status='EXPIRED') AS expired,
            count(*) FILTER (WHERE v.effective_status='REVOKED') AS revoked
            FROM lpr.v_area_registrations v JOIN lpr.user_area_permissions p USING (area_id)
            WHERE p.user_id=%s AND p.can_view AND v.registration_type='VISITOR'
            AND (%s::bigint IS NULL OR v.area_id=%s)""", (user_id, area_id, area_id)).fetchone()
    response.headers['Cache-Control'] = 'no-store'
    return {'areas': areas, 'provinces': sorted(PROVINCES), 'items': rows[:limit], 'has_more': len(rows) > limit,
            'summary': summary}


def audit(db, actor_id, registration_id, action, details):
    db.execute("""INSERT INTO lpr.audit_logs (user_id,action,resource_type,resource_id,result_status,details)
        VALUES (%s,%s,'AREA_VISITOR_REGISTRATION',%s,'SUCCESS',%s)""",
               (actor_id, action, str(registration_id), Jsonb(details)))


@router.get('/{registration_id}')
def detail(request: Request, response: Response, registration_id: Annotated[int, Path(gt=0, le=2**63-1)],
           user_id: Annotated[int, Depends(actor)]):
    with transaction(request) as db:
        item = db.execute("""SELECT v.registration_id::text, v.registration_no, v.plate_number, v.province,
            v.vehicle_type,v.vehicle_brand,v.vehicle_model,v.vehicle_color,v.owner_name,v.unit_name,
            v.area_id::text,v.area_name,v.visit_purpose,v.contact_person,v.note,v.registration_type,v.registration_source,
            v.valid_from,v.valid_until,v.effective_status
            FROM lpr.v_area_registrations v JOIN lpr.user_area_permissions p USING (area_id)
            WHERE v.registration_id=%s AND p.user_id=%s AND p.can_view AND v.registration_type='VISITOR'""",
                          (registration_id, user_id)).fetchone()
    if item is None:
        raise HTTPException(404, 'temporary_registration_not_found')
    response.headers['Cache-Control'] = 'no-store'
    return item


@router.post('', status_code=201)
def create(request: Request, form: VisitorForm, user_id: Annotated[int, Depends(actor)]):
    with transaction(request, write=True) as db:
        db.execute("""SELECT 1 FROM lpr.areas a JOIN lpr.user_area_permissions p USING (area_id)
            WHERE p.user_id=%s AND a.area_id=%s AND a.is_active AND p.can_register""", (user_id, form.area_id))
        if not db.fetchone():
            raise HTTPException(403, 'temporary_registration_access_required')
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
             registration_source,valid_from,valid_until,approval_status,registered_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'VISITOR','WEB',now(),
                    now()+interval '24 hours','PENDING',%s)
            RETURNING registration_id,registration_no,approval_status""",
            ('VIS-' + uuid4().hex, form.area_id, form.plate_number, form.province, form.vehicle_type,
             form.vehicle_brand, form.vehicle_model or None, form.vehicle_color, form.owner_name, form.unit_name,
             form.visit_purpose, form.contact_person, form.note or None, user_id)).fetchone()
        audit(db, user_id, row['registration_id'], 'REGISTER', {})
    return row


@router.post('/{registration_id}/{action}')
def decide(request: Request, registration_id: Annotated[int, Path(gt=0, le=2**63-1)],
           action: Literal['approve', 'reject', 'revoke'],
           body: Decision, user_id: Annotated[int, Depends(actor)]):
    target = {'approve': 'APPROVED', 'reject': 'REJECTED', 'revoke': 'REVOKED'}[action]
    with transaction(request, write=True) as db:
        row = db.execute("""SELECT r.* FROM lpr.area_vehicle_registrations r
            JOIN lpr.user_area_permissions p USING (area_id)
            WHERE p.user_id=%s AND p.can_approve AND r.registration_id=%s AND r.registration_type='VISITOR'
            FOR UPDATE OF r""", (user_id, registration_id)).fetchone()
        if not row or (target in ('APPROVED', 'REJECTED') and user_id == row['registered_by']):
            raise HTTPException(403, 'temporary_registration_access_required')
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
                approved_by=%s,approved_at=%s,valid_from=%s,valid_until=%s,updated_at=%s WHERE registration_id=%s""",
                       (user_id, at, period.valid_from, period.valid_until, at, registration_id))
        elif target == 'REVOKED':
            db.execute("""UPDATE lpr.area_vehicle_registrations SET approval_status='REVOKED',
                revoked_by=%s,revoked_at=%s,revoke_reason=%s,updated_at=%s WHERE registration_id=%s""",
                       (user_id, at, body.reason, at, registration_id))
        else:
            db.execute("""UPDATE lpr.area_vehicle_registrations SET approval_status='REJECTED', updated_at=%s
                WHERE registration_id=%s""", (at, registration_id))
        audit(db, user_id, registration_id, target, {'reason': body.reason})
    return {'registration_id': registration_id, 'approval_status': target}

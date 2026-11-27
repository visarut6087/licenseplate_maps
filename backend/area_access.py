"""Area registration policy shared by approval and camera access checks."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import ContextManager, Protocol

from .thai_plate import PROVINCES, normalized


def require_aware(value: datetime):
    if value.utcoffset() is None:
        raise ValueError('timezone_required')


@dataclass(frozen=True)
class Registration:
    registration_id: str
    status: str
    valid_from: datetime
    valid_until: datetime | None = None

    def __post_init__(self):
        require_aware(self.valid_from)
        if self.status not in ('PENDING', 'APPROVED', 'REJECTED', 'REVOKED'):
            raise ValueError('invalid_registration_status')
        if self.valid_until is not None:
            require_aware(self.valid_until)
            if self.valid_until <= self.valid_from:
                raise ValueError('invalid_registration_period')

    def effective_status(self, at: datetime):
        require_aware(at)
        if self.status != 'APPROVED':
            return self.status
        if at < self.valid_from:
            return 'NOT_YET_VALID'
        if self.valid_until is not None and at >= self.valid_until:
            return 'EXPIRED'
        return 'ACTIVE'


def transition_allowed(current: str, target: str):
    return (current, target) in {
        ('PENDING', 'APPROVED'), ('PENDING', 'REJECTED'), ('APPROVED', 'REVOKED'),
    }


def approve_visitor(period: Registration, at: datetime):
    if not transition_allowed(period.status, 'APPROVED'):
        raise ValueError('invalid_registration_transition')
    require_aware(at)
    return replace(period, status='APPROVED', valid_from=at, valid_until=at + timedelta(hours=24))


def overlaps(first: Registration, second: Registration):
    return ((first.valid_until is None or second.valid_from < first.valid_until)
            and (second.valid_until is None or first.valid_from < second.valid_until))


def verify_access(source_type: str, direction: str, *, verified_plate: bool, verified_province: bool,
                  area_id: str | None, detected_at: datetime, registrations: list[Registration]):
    """Evaluate candidates already matched to the exact plate, province and area."""
    if source_type != 'IP_CAMERA' or direction not in ('ENTRY', 'EXIT') or not area_id:
        return None
    require_aware(detected_at)
    if not (verified_plate and verified_province):
        return 'REVIEW', None
    if not registrations:
        return 'NOT_REGISTERED', None
    statuses = [(registration.effective_status(detected_at), registration) for registration in registrations]
    active = [registration for status, registration in statuses if status == 'ACTIVE']
    if len(active) > 1:
        return 'REVIEW', None
    if active:
        return 'AUTHORIZED', active[0].registration_id
    status, candidate = max(statuses, key=lambda item: (item[1].valid_from, item[1].registration_id))
    return ('PENDING_APPROVAL' if status == 'PENDING' else status), candidate.registration_id


def record_postgres_access(db, event, detected_at):
    if event.get('source_kind') != 'camera':
        return
    mapping = db.execute("""SELECT coalesce(s.area_id,c.area_id), c.camera_id, c.camera_direction
        FROM lpr.capture_sources s JOIN lpr.cameras c ON c.camera_id=s.camera_id
        WHERE s.source_id=%s AND s.source_type='IP_CAMERA' AND c.is_active""",
                         (event['source_id'],)).fetchone()
    if not mapping:
        return
    area_id, camera_id, direction = mapping
    if area_id is None or direction not in ('ENTRY', 'EXIT'):
        return
    if db.execute('SELECT 1 FROM lpr.area_access_logs WHERE event_id=%s LIMIT 1',
                  (event['id'],)).fetchone():
        return
    plate = normalized(event.get('plate_number'))
    province = event.get('province')
    vehicle = event.get('vehicle_type')
    plate_verified = bool(plate and vehicle in ('Car', 'Motorcycle')
                          and event.get('validation_status') == 'VALID'
                          and event.get('ocr_consensus_status') == 'CONFIRMED')
    province_verified = event.get('province_status') == 'VALID' and province in PROVINCES
    registrations = []
    if plate_verified and province_verified:
        rows = db.execute("""SELECT registration_id,
            CASE WHEN revoked_at>%s THEN 'APPROVED'
                 WHEN approved_at>%s OR (approval_status='REJECTED' AND updated_at>%s) THEN 'PENDING'
                 ELSE approval_status END,
            valid_from, valid_until
            FROM lpr.area_vehicle_registrations WHERE area_id=%s AND plate_number=%s
                AND province=%s AND vehicle_type=%s AND created_at<=%s""",
                          (detected_at, detected_at, detected_at, area_id, plate, province, vehicle, detected_at))
        registrations = [Registration(str(key), status, start, end) for key, status, start, end in rows]
    decision = verify_access('IP_CAMERA', direction, verified_plate=plate_verified,
                             verified_province=province_verified, area_id=str(area_id),
                             detected_at=detected_at, registrations=registrations)
    status, registration_id = decision
    db.execute("""INSERT INTO lpr.area_access_logs
        (event_id,registration_id,area_id,camera_id,direction,access_status,decision_reason,detected_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (event_id,area_id) DO NOTHING""",
               (event['id'], int(registration_id) if registration_id else None, area_id, camera_id, direction,
                status, 'OCR_NOT_VERIFIED' if status == 'REVIEW' and not (plate_verified and province_verified)
                else status, detected_at))


@dataclass(frozen=True)
class AreaRegistration:
    period: Registration
    area_id: str
    plate: str
    province: str
    kind: str

    def __post_init__(self):
        if not all(value.strip() for value in (self.area_id, self.plate, self.province)):
            raise ValueError('registration_identity_required')
        if self.kind not in ('PERSONNEL', 'PERMANENT', 'VISITOR', 'CONTRACTOR', 'TEMPORARY'):
            raise ValueError('invalid_registration_type')


@dataclass(frozen=True)
class CaptureSnapshot:
    source_type: str
    camera_id: str | None
    area_id: str | None
    direction: str


class AreaTransaction(Protocol):
    def can_manage(self, actor_id: str, area_id: str) -> bool: ...
    def registration(self, registration_id: str) -> AreaRegistration: ...
    def matching_registrations(self, area_id: str, plate: str, province: str) -> list[AreaRegistration]: ...
    def insert_registration(self, record: AreaRegistration, actor_id: str) -> None: ...
    def update_registration(self, record: AreaRegistration, actor_id: str) -> None: ...
    def audit(self, registration_id: str, actor_id: str, action: str, reason: str, at: datetime) -> None: ...
    def record_access(self, event_id: str, snapshot: CaptureSnapshot, status: str,
                      registration_id: str | None, detected_at: datetime) -> None: ...


class AreaRepository(Protocol):
    def transaction(self) -> ContextManager[AreaTransaction]:
        """Provide atomic writes and serialize competing changes to overlapping registrations."""
        ...


class AreaAccessService:
    def __init__(self, repository: AreaRepository):
        self.repository = repository

    def register(self, record: AreaRegistration, *, actor_id: str, at: datetime):
        require_aware(at)
        if record.period.status != 'PENDING':
            raise ValueError('pending_registration_required')
        with self.repository.transaction() as tx:
            if not actor_id or not tx.can_manage(actor_id, record.area_id):
                raise PermissionError('area_access_required')
            candidates = tx.matching_registrations(record.area_id, record.plate, record.province)
            if any(candidate.period.status in ('PENDING', 'APPROVED') and overlaps(candidate.period, record.period)
                   for candidate in candidates):
                raise ValueError('overlapping_registration')
            tx.insert_registration(record, actor_id)
            tx.audit(record.period.registration_id, actor_id, 'REGISTER', '', at)
        return record

    def change_status(self, registration_id: str, target: str, *, actor_id: str, reason: str, at: datetime):
        require_aware(at)
        with self.repository.transaction() as tx:
            record = tx.registration(registration_id)
            if not actor_id or not tx.can_manage(actor_id, record.area_id):
                raise PermissionError('area_access_required')
            if not reason.strip() or not transition_allowed(record.period.status, target):
                raise ValueError('invalid_registration_transition')
            updated = replace(record, period=replace(record.period, status=target))
            tx.update_registration(updated, actor_id)
            tx.audit(registration_id, actor_id, target, reason, at)
        return updated

    def check_event(self, event_id: str, snapshot: CaptureSnapshot, *, plate: str, province: str,
                    plate_verified: bool, province_verified: bool, detected_at: datetime):
        if (snapshot.source_type != 'IP_CAMERA' or not snapshot.camera_id or not snapshot.area_id
                or snapshot.direction not in ('ENTRY', 'EXIT')):
            return None
        require_aware(detected_at)
        plate_verified = plate_verified and bool(plate.strip())
        province_verified = province_verified and bool(province.strip())
        with self.repository.transaction() as tx:
            candidates = (tx.matching_registrations(snapshot.area_id, plate, province)
                          if plate_verified and province_verified else [])
            status, registration_id = verify_access(
                snapshot.source_type, snapshot.direction, verified_plate=plate_verified,
                verified_province=province_verified, area_id=snapshot.area_id, detected_at=detected_at,
                registrations=[record.period for record in candidates])
            tx.record_access(event_id, snapshot, status, registration_id, detected_at)
        return status

"""Evaluate finalized, operational events without making calls to external services."""

from dataclasses import dataclass

from .ocr_logging import confirmation_reason
from .thai_plate import normalized

CONFLICTS = {
    'OCR_CONSENSUS_CONFLICT', 'VEHICLE_TYPE_CONFLICT', 'PROVINCE_CONFLICT',
    'AMBIGUOUS_OCR', 'CLASSIFIER_FORMAT_CONFLICT', 'VEHICLE_PLATE_FORMAT_MISMATCH',
}
ACCESS_ALERTS = {
    'EXPIRED': 'EXPIRED_REGISTRATION',
    'REVOKED': 'REVOKED_REGISTRATION',
    'NOT_REGISTERED': 'UNAUTHORIZED_VEHICLE',
    'NOT_YET_VALID': 'UNAUTHORIZED_VEHICLE',
    'PENDING_APPROVAL': 'UNAUTHORIZED_VEHICLE',
    'REJECTED': 'UNAUTHORIZED_VEHICLE',
}


@dataclass(frozen=True)
class AlertCandidate:
    kind: str
    severity: str
    reason: str
    watchlist_id: int | None = None


def evaluate_event(event, watchlist=(), access_status=None):
    if event.get('source_kind') != 'camera' or event.get('registration_status') == 'PENDING':
        return []
    verification = confirmation_reason(event)
    registry = event.get('registry') or {}
    conflict = next((reason for reason in (
        registry.get('reason'), event.get('ocr_verification_reason'), verification,
    ) if reason in CONFLICTS), None)
    alerts = [AlertCandidate('OCR_CONFLICT', 'LOW', conflict)] if conflict else []
    if verification or conflict:
        return alerts
    alerts.extend(AlertCandidate('WATCHLIST_MATCH', priority, 'EXACT_WATCHLIST_MATCH', entry_id)
                  for entry_id, priority in watchlist)
    if access_status in ACCESS_ALERTS:
        alerts.append(AlertCandidate(ACCESS_ALERTS[access_status], 'MEDIUM', access_status))
    if access_status == 'NOT_REGISTERED' and registry.get('status') == 'NOT_REGISTERED':
        alerts.append(AlertCandidate('UNREGISTERED_VEHICLE', 'MEDIUM', 'CENTRAL_AND_LOCAL_NOT_REGISTERED'))
    return alerts


def record_event_alerts(db, event, detected_at, *, can_read_access):
    if event.get('source_kind') != 'camera':
        return
    source = db.execute("""SELECT camera_id, area_id FROM lpr.capture_sources
        WHERE source_id=%s AND source_type='IP_CAMERA'""", (event['source_id'],)).fetchone()
    if source is None:
        return
    camera_id, area_id = source
    access = None
    if can_read_access:
        access = db.execute("""SELECT access_status, area_id, camera_id, registration_id
            FROM lpr.area_access_logs WHERE event_id=%s ORDER BY access_log_id DESC LIMIT 1""",
                            (event['id'],)).fetchone()
    if access:
        access_status, area_id, camera_id, registration_id = access
    else:
        access_status, registration_id = None, None
    matches = []
    if confirmation_reason(event) is None:
        matches = db.execute("""SELECT watchlist_id, priority FROM lpr.watchlists
            WHERE is_active AND plate_number=%s AND province=%s
              AND (vehicle_type IS NULL OR vehicle_type=%s)
              AND (area_id IS NULL OR area_id=%s) AND (camera_id IS NULL OR camera_id=%s)
              AND valid_from<=%s AND (valid_until IS NULL OR valid_until>%s)
            ORDER BY watchlist_id""", (normalized(event.get('plate_number')), event.get('province'),
                                       event.get('ocr_validation_vehicle_type',
                                                 event.get('local_vehicle_type', event.get('vehicle_type'))),
                                       area_id, camera_id, detected_at, detected_at)).fetchall()
    for alert in evaluate_event(event, matches, access_status):
        deduplication_key = f"event:{event['id']}:{alert.kind}:{alert.watchlist_id or 0}"
        inserted = db.execute("""INSERT INTO lpr.alert_events
            (event_id,watchlist_id,alert_type,severity,source_id,camera_id,area_id,registration_id,
             reason_code,message,deduplication_key,first_detected_at,last_detected_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (deduplication_key) DO NOTHING RETURNING alert_id""",
                              (event['id'], alert.watchlist_id, alert.kind, alert.severity, event['source_id'],
                               camera_id, area_id, registration_id, alert.reason, alert.reason,
                               deduplication_key, detected_at, detected_at)).fetchone()
        if inserted:
            db.execute("""INSERT INTO lpr.alert_actions (alert_id,action_type,new_status)
                VALUES (%s,'CREATED','NEW')""", (inserted[0],))

"""Aggregate finalized PostgreSQL detection events by Bangkok calendar periods."""

from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from psycopg import Error

BANGKOK = ZoneInfo('Asia/Bangkok')
Period = Literal['hour', 'day', 'week', 'month']
Source = Literal['IP_CAMERA', 'MP4']
router = APIRouter(prefix='/api/analytics', tags=['Analytics'])


def period_bounds(first: date, last: date):
    if first > last or (last - first).days > 365 or last == date.max:
        raise HTTPException(422, 'invalid_analytics_date_range')
    return (datetime.combine(first, time.min, BANGKOK),
            datetime.combine(last + timedelta(days=1), time.min, BANGKOK))


def aggregate(storage, first: date, last: date, period: Period, source: Source):
    start, end = period_bounds(first, last)
    if storage.backend_name != 'postgresql':
        raise HTTPException(503, 'postgresql_unavailable')
    try:
        with storage.pool.connection() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            rows = db.execute("""
                SELECT date_trunc(%s, e.detected_at AT TIME ZONE 'Asia/Bangkok') AS bucket,
                       e.vehicle_type, e.validation_status,
                       coalesce(r.registry_status, 'NOT_CHECKED'), s.camera_id, s.area_id,
                       count(*)
                FROM lpr.plate_events e
                JOIN lpr.capture_sources s ON s.source_id=e.source_id
                LEFT JOIN lpr.vehicle_event_registry r ON r.event_id=e.event_id
                WHERE e.detected_at >= %s AND e.detected_at < %s
                  AND e.event_status='FINALIZED' AND s.source_type=%s
                GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 1, 2, 3, 4, 5, 6
            """, (period, start, end, source)).fetchall()
            total, unique_plates = db.execute("""
                SELECT count(*), count(DISTINCT (e.plate_number, e.province))
                    FILTER (WHERE nullif(e.plate_number, '') IS NOT NULL)
                FROM lpr.plate_events e JOIN lpr.capture_sources s ON s.source_id=e.source_id
                WHERE e.detected_at >= %s AND e.detected_at < %s
                  AND e.event_status='FINALIZED' AND s.source_type=%s
            """, (start, end, source)).fetchone()
    except Error:
        raise HTTPException(503, 'postgresql_unavailable') from None
    return dict(source_type=source, timezone='Asia/Bangkok', period=period,
                events=total, unique_plates=unique_plates, items=[
                    dict(bucket=bucket.replace(tzinfo=BANGKOK), vehicle_type=vehicle_type,
                         validation_status=validation, registry_status=registry, camera_id=camera,
                         area_id=area, events=count)
                    for bucket, vehicle_type, validation, registry, camera, area, count in rows
                ])


@router.get('/traffic')
def traffic(request: Request, date_from: date | None = None, date_to: date | None = None,
            period: Period = 'day', source_type: Source = 'IP_CAMERA'):
    today = datetime.now(BANGKOK).date()
    return aggregate(request.app.state.storage, date_from or date_to or today,
                     date_to or date_from or today, period, source_type)

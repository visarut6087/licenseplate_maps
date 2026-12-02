"""Aggregated reports over the existing PostgreSQL event store."""

import csv
import io
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

import xlsxwriter
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg import Error
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field

from .analytics import BANGKOK, period_bounds
from .postgres_runtime import EVIDENCE_RETENTION_DAYS

router = APIRouter(prefix='/api/analytics/v2', tags=['Reports & Analytics'])
Label = Annotated[str, Field(min_length=1, max_length=100)]
Identifier = Annotated[int, Field(gt=0, lt=2**63)]
SOURCES = ('IP_CAMERA', 'MP4')
TEMPLATES = {
    'overview': ('traffic', 'cameras', 'registry', 'visitors', 'ocr', 'alerts', 'storage'),
    'executive': ('traffic', 'registry', 'visitors'),
    'traffic': ('traffic', 'cameras'),
    'cameras': ('cameras',),
    'ocr': ('ocr',),
    'registry': ('registry',),
    'visitors': ('visitors',),
    'alerts': ('alerts',),
    'storage': ('storage',),
}


class Filters(BaseModel):
    model_config = ConfigDict(extra='forbid')

    date_from: date | None = None
    date_to: date | None = None
    hour_from: int = Field(default=0, ge=0, le=23)
    hour_to: int = Field(default=24, ge=1, le=24)
    period: Literal['hour', 'day', 'week', 'month', 'year'] = 'day'
    comparison: Literal['equal', 'week', 'month', 'year'] = 'equal'
    source_type: Literal['IP_CAMERA', 'MP4', 'ALL'] = 'IP_CAMERA'
    camera_id: Label | None = None
    area_id: Identifier | None = None
    province: Label | None = None
    vehicle_type: Label | None = None
    validation_status: Literal['VALID', 'INVALID', 'REVIEW'] | None = None
    registry_status: Label | None = None
    access_status: Label | None = None
    alert_type: Label | None = None
    alert_severity: Label | None = None
    template: Literal['overview', 'executive', 'traffic', 'cameras', 'ocr', 'registry',
                      'visitors', 'alerts', 'storage'] = 'overview'

    def dates(self):
        today = datetime.now(BANGKOK).date()
        start, end = period_bounds(self.date_from or self.date_to or today,
                                   self.date_to or self.date_from or today)
        if (self.hour_from >= self.hour_to or start.year < 2
                or self.comparison == 'equal' and start.date() - date.min < end - start):
            raise HTTPException(422, 'invalid_analytics_date_range')
        return start, end


def event_query(filters, start, end, source, *, use_detection_dates=True):
    conditions = [
        "e.event_status='FINALIZED'",
        's.source_type=%s',
    ]
    args = [source]
    if use_detection_dates:
        conditions.extend(('e.detected_at >= %s', 'e.detected_at < %s'))
        args.extend((start, end))
    for column, value in (
        ('s.camera_id', filters.camera_id), ('s.area_id', filters.area_id),
        ('e.province', filters.province), ('e.vehicle_type::text', filters.vehicle_type),
        ('e.validation_status::text', filters.validation_status),
    ):
        if value is not None:
            conditions.append(column + '=%s')
            args.append(value)
    if filters.province:
        conditions.append("e.province_status='VALID'")
    if (filters.hour_from, filters.hour_to) != (0, 24):
        conditions.append("extract(hour FROM e.detected_at AT TIME ZONE 'Asia/Bangkok') >= %s")
        conditions.append("extract(hour FROM e.detected_at AT TIME ZONE 'Asia/Bangkok') < %s")
        args.extend((filters.hour_from, filters.hour_to))
    if filters.registry_status:
        conditions.append("""coalesce((SELECT r.registry_status::text FROM lpr.vehicle_event_registry r
                                        WHERE r.event_id=e.event_id), 'NOT_CHECKED')=%s""")
        args.append(filters.registry_status)
    return """WITH eligible AS (
        SELECT e.event_id,e.detected_at,e.plate_number,e.province,e.province_status,
               e.validation_status,e.consensus_status,e.vehicle_type,e.validation_reason,
               e.detection_confidence,e.classifier_confidence,e.ocr_confidence,
               e.classifier_vehicle_type,s.camera_id,s.area_id
        FROM lpr.plate_events e JOIN lpr.capture_sources s ON s.source_id=e.source_id
        WHERE """ + ' AND '.join(conditions) + ') ', args


CONFIRMED = "validation_status='VALID' AND consensus_status='CONFIRMED'"
TOTALS = f"""count(*) AS events,
    count(*) FILTER (WHERE {CONFIRMED}) AS confirmed,
    count(*) FILTER (WHERE validation_status='REVIEW') AS review,
    count(*) FILTER (WHERE validation_status='INVALID') AS invalid,
    count(DISTINCT (plate_number,province)) FILTER (
        WHERE {CONFIRMED} AND province_status='VALID'
        AND nullif(btrim(plate_number),'') IS NOT NULL
        AND nullif(btrim(province),'') IS NOT NULL) AS unique_plates"""


def select(db, sql, args=()):
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(sql, args).fetchall()


def traffic(query, previous, period):
    summary = f"""SELECT {TOTALS},min(detected_at) AS first_event_at,
                  max(detected_at) AS last_event_at FROM eligible"""
    current, prior = query(summary), previous(summary)
    delta = current[0]['events'] - prior[0]['events']
    return {
        'summary': current,
        'previous': prior,
        'change': [{'events_change': delta, 'percent_change': round(100 * delta / prior[0]['events'], 2)
                    if prior[0]['events'] else None}],
        'timeline': query(f"""SELECT date_trunc(%s,detected_at AT TIME ZONE 'Asia/Bangkok')
                              AT TIME ZONE 'Asia/Bangkok' AS bucket,{TOTALS}
                              FROM eligible GROUP BY 1 ORDER BY 1""", [period]),
        'heatmap': query("""SELECT extract(isodow FROM ts)::int AS weekday,
            extract(hour FROM ts)::int AS hour,count(*) AS events
            FROM (SELECT detected_at AT TIME ZONE 'Asia/Bangkok' AS ts FROM eligible) t
            GROUP BY 1,2 ORDER BY 1,2"""),
        'vehicle_types': query("""SELECT coalesce(vehicle_type::text,'UNKNOWN') AS vehicle_type,
                                  count(*) AS events FROM eligible GROUP BY 1 ORDER BY 2 DESC,1"""),
    }


def camera_stats(query):
    grouping = """count(*) AS events,count(*) FILTER (WHERE validation_status='VALID') AS valid,
        count(*) FILTER (WHERE validation_status='INVALID') AS invalid,
        count(*) FILTER (WHERE validation_status='REVIEW') AS review,
        round(100.0*count(*) FILTER (WHERE validation_status='VALID') / count(*),2) AS valid_pct"""
    return {
        'by_camera': query(f'SELECT camera_id,{grouping} FROM eligible GROUP BY 1 ORDER BY 2 DESC,1'),
        'by_area': query(f'SELECT area_id::text AS area_id,{grouping} FROM eligible GROUP BY 1 ORDER BY 2 DESC,1'),
    }


def camera_history(db, filters, start, end):
    where = """source_type='IP_CAMERA' AND component_type='CAMERA'
        AND sampled_at >= %s AND sampled_at < %s
        AND (%s::text IS NULL OR camera_id=%s) AND (%s::bigint IS NULL OR area_id=%s)
        AND extract(hour FROM sampled_at AT TIME ZONE 'Asia/Bangkok') >= %s
        AND extract(hour FROM sampled_at AT TIME ZONE 'Asia/Bangkok') < %s"""
    args = [start, end, filters.camera_id, filters.camera_id,
            filters.area_id, filters.area_id, filters.hour_from, filters.hour_to]
    return {
        'fps_history': select(db, """SELECT date_trunc(%s,sampled_at AT TIME ZONE 'Asia/Bangkok')
            AT TIME ZONE 'Asia/Bangkok' AS bucket,camera_id,
            round(sum(value*sample_count) FILTER (WHERE quality='OBSERVED') /
                  nullif(sum(sample_count) FILTER (WHERE quality='OBSERVED'),0),2) AS fps,
            count(*) FILTER (WHERE quality <> 'OBSERVED') AS incomplete_samples
            FROM lpr.analytics_metric_samples WHERE """ + where +
            """ AND metric_name='CAMERA_FPS' GROUP BY 1,2 ORDER BY 1,2""", [filters.period, *args]),
        'camera_connectivity_history': select(db, """SELECT date_trunc(%s,sampled_at AT TIME ZONE 'Asia/Bangkok')
            AT TIME ZONE 'Asia/Bangkok' AS bucket,camera_id,
            count(*) FILTER (WHERE quality='OBSERVED' AND value=1) AS online_transitions,
            count(*) FILTER (WHERE quality='OBSERVED' AND value=0) AS offline_transitions,
            count(*) FILTER (WHERE quality <> 'OBSERVED') AS incomplete_samples
            FROM lpr.analytics_metric_samples WHERE """ + where +
            """ AND metric_name='CAMERA_ONLINE' GROUP BY 1,2 ORDER BY 1,2""", [filters.period, *args]),
    }


def registry_stats(query):
    return {
        'registry_status': query("""SELECT coalesce(r.registry_status::text,'NOT_CHECKED') AS status,
            count(*) AS events FROM eligible e LEFT JOIN lpr.vehicle_event_registry r USING(event_id)
            GROUP BY 1 ORDER BY 2 DESC,1"""),
        'province': query("""SELECT coalesce(province_status::text,'UNKNOWN') AS status,
            CASE WHEN province_status='VALID' THEN nullif(province,'') END AS province,
            count(*) AS events FROM eligible GROUP BY 1,2 ORDER BY 3 DESC,1,2"""),
        'registry_outcomes': query("""SELECT r.http_status,count(*) AS events,
            sum(r.attempt_count) AS recorded_attempts FROM eligible e
            JOIN lpr.vehicle_event_registry r USING(event_id)
            WHERE r.http_status IS NOT NULL GROUP BY 1 ORDER BY 1"""),
        'units': query("""SELECT r.unit_name AS unit,count(*) AS events
            FROM eligible e JOIN lpr.vehicle_event_registry r USING(event_id)
            WHERE nullif(btrim(r.unit_name),'') IS NOT NULL
            GROUP BY 1 HAVING count(*) >= 5 ORDER BY 2 DESC,1"""),
    }


def ocr_stats(query, period):
    return {
        'validation': query("""SELECT validation_status,count(*) AS events FROM eligible GROUP BY 1 ORDER BY 1"""),
        'consensus': query("""SELECT consensus_status,count(*) AS events,
            round(100.0*count(*) / nullif(sum(count(*)) OVER (),0),2) AS percent
            FROM eligible GROUP BY 1 ORDER BY 1"""),
        'conflicts': query("""SELECT province_status,
            CASE WHEN classifier_vehicle_type IS NOT NULL AND vehicle_type IS NOT NULL
                 THEN classifier_vehicle_type::text <> vehicle_type::text END AS classifier_disagreement,
            count(*) AS events FROM eligible GROUP BY 1,2 ORDER BY 1,2"""),
        'attempts': query("""SELECT count(*) AS events,count(*) FILTER (WHERE attempts>0) AS observed_events,
            sum(attempts) AS observed_attempts,round(avg(attempts) FILTER (WHERE attempts>0),2) AS mean_observed
            FROM (SELECT e.event_id,count(a.event_id) AS attempts FROM eligible e
                  LEFT JOIN lpr.ocr_attempts a USING(event_id) GROUP BY 1) t"""),
        'attempt_outcomes': query("""SELECT a.validation_status,a.consensus_status,count(*) AS attempts
            FROM eligible e JOIN lpr.ocr_attempts a USING(event_id) GROUP BY 1,2 ORDER BY 1,2"""),
        'validation_reasons': query("""SELECT validation_status,
            CASE WHEN validation_reason ~ '^[A-Z0-9_]{1,80}$' THEN validation_reason END AS reason_code,
            count(*) AS events FROM eligible WHERE validation_status IN ('INVALID','REVIEW')
            GROUP BY 1,2 ORDER BY 3 DESC,1,2"""),
        'error_breakdown': query("""SELECT dimension,category,count(*) AS events
            FROM eligible e CROSS JOIN LATERAL (VALUES
                ('camera',camera_id),('area',area_id::text),('vehicle_type',vehicle_type::text)
            ) dim(dimension,category)
            WHERE validation_status IN ('INVALID','REVIEW') AND category IS NOT NULL
            GROUP BY 1,2 ORDER BY 1,3 DESC,2"""),
        'error_trend': query("""SELECT date_trunc(%s,detected_at AT TIME ZONE 'Asia/Bangkok')
            AT TIME ZONE 'Asia/Bangkok' AS bucket,validation_status,count(*) AS events
            FROM eligible WHERE validation_status IN ('INVALID','REVIEW') GROUP BY 1,2 ORDER BY 1,2""", [period]),
        'confidence': query("""SELECT metric,
            CASE WHEN score BETWEEN 0 AND 1 THEN least(9,floor(score*10)::int)*10 END AS bucket_percent,
            count(*) AS events FROM eligible
            CROSS JOIN LATERAL (VALUES ('Detection',detection_confidence),
              ('Classifier',classifier_confidence),('OCR',ocr_confidence)) c(metric,score)
            GROUP BY 1,2 ORDER BY 1,2"""),
    }


def storage_stats(query, uploads, start, end):
    return {
        'image_status': query("""SELECT i.image_type,i.upload_status,count(*) AS images,
            count(*) FILTER (WHERE i.file_size_bytes IS NOT NULL) AS sized_images,
            sum(i.file_size_bytes) AS bytes,
            count(*) FILTER (WHERE i.sha256 ~ '^[0-9a-fA-F]{64}$') AS sha256_recorded
            FROM eligible e JOIN lpr.event_images i USING(event_id) GROUP BY 1,2 ORDER BY 1,2"""),
        'upload_completion': query("""SELECT count(*) AS tracked,
            count(*) FILTER (WHERE upload_status='COMPLETED') AS completed,
            count(*) FILTER (WHERE upload_status='FAILED') AS failed,
            round(100.0 * count(*) FILTER (WHERE upload_status='COMPLETED') /
              nullif(count(*) FILTER (WHERE upload_status IN ('COMPLETED','FAILED')),0),2) AS completed_pct_terminal
            FROM eligible e JOIN lpr.event_images USING(event_id)"""),
        'growth': uploads("""SELECT date_trunc(g.granularity,i.uploaded_at AT TIME ZONE 'Asia/Bangkok')
            AT TIME ZONE 'Asia/Bangkok' AS bucket,g.granularity,count(*) AS uploads,
            sum(i.file_size_bytes) AS bytes
            FROM eligible e JOIN lpr.event_images i USING(event_id)
            CROSS JOIN (VALUES ('day'),('month')) g(granularity)
            WHERE i.upload_status='COMPLETED' AND i.uploaded_at >= %s AND i.uploaded_at < %s
            GROUP BY 1,2 ORDER BY 1,2""", [start, end]),
        'forecast': uploads("""SELECT lookback_days, count(day) AS observed_days, forecast_days,
            CASE WHEN count(day)=lookback_days AND bool_and(fully_sized)
                 THEN round(avg(bytes),2) END AS average_daily_bytes,
            CASE WHEN count(day)=lookback_days AND bool_and(fully_sized)
                 THEN round(avg(bytes)*forecast_days) END AS projected_added_bytes
            FROM (VALUES (7),(30)) w(lookback_days)
            CROSS JOIN (VALUES (7),(30),(90),(365)) f(forecast_days)
            LEFT JOIN (
                SELECT (i.uploaded_at AT TIME ZONE 'Asia/Bangkok')::date AS day,
                       bool_and(i.file_size_bytes IS NOT NULL) AS fully_sized,
                       sum(i.file_size_bytes) AS bytes
                FROM eligible e JOIN lpr.event_images i USING(event_id)
                WHERE i.upload_status='COMPLETED' AND i.uploaded_at >= %s AND i.uploaded_at < %s
                GROUP BY 1
            ) daily ON day >= least(%s::date,(now() AT TIME ZONE 'Asia/Bangkok')::date)-lookback_days
                   AND day < least(%s::date,(now() AT TIME ZONE 'Asia/Bangkok')::date)
            GROUP BY 1,3 ORDER BY 1,3""", [start, end, end.date(), end.date()]),
        'staging': query("""SELECT %s::int AS configured_days,
            count(*) FILTER (WHERE local_staging_path IS NOT NULL) AS staging_references,
            count(*) FILTER (WHERE local_staging_path IS NOT NULL AND upload_status='COMPLETED'
                AND storage_file_id IS NOT NULL AND uploaded_at <= now() - %s * interval '1 day')
                AS staging_retention_candidates
            FROM eligible e JOIN lpr.event_images USING(event_id)""",
            [EVIDENCE_RETENTION_DAYS, EVIDENCE_RETENTION_DAYS]),
    }


def visitors(db, query, filters, start, end):
    sections = {}
    if not any((filters.camera_id, filters.province, filters.validation_status, filters.registry_status,
                filters.access_status, (filters.hour_from, filters.hour_to) != (0, 24))):
        base = """WITH registrations AS (
            SELECT * FROM lpr.v_area_registrations
            WHERE registration_type='VISITOR'
              AND (%s::bigint IS NULL OR area_id=%s) AND (%s::text IS NULL OR vehicle_type::text=%s)
        ) """
        args = [filters.area_id, filters.area_id,
                filters.vehicle_type, filters.vehicle_type]
        sections.update({
            'registrations': select(db, base + """SELECT count(*) AS all_registrations,
                count(*) FILTER (WHERE created_at >= %s AND created_at < %s) AS new_registrations,
                count(DISTINCT (plate_number,province)) FILTER (
                    WHERE created_at >= %s AND created_at < %s
                      AND nullif(btrim(plate_number),'') IS NOT NULL
                      AND nullif(btrim(province),'') IS NOT NULL) AS unique_new_plates
                FROM registrations""", args + [start, end, start, end]),
            'new_registrations_by_area_vehicle': select(db, base + """SELECT area_id,vehicle_type,count(*) AS registrations
                FROM registrations WHERE created_at >= %s AND created_at < %s GROUP BY 1,2 ORDER BY 3 DESC,1,2""",
                args + [start, end]),
            'registration_snapshot': select(db, base + """SELECT approval_status,effective_status,
                count(*) AS registrations FROM registrations GROUP BY 1,2 ORDER BY 1,2""", args),
            'registration_actions': select(db, base + """SELECT action,count(*) AS registrations
                FROM registrations r CROSS JOIN LATERAL (VALUES ('CREATED',r.created_at),
                    ('APPROVED',r.approved_at),('REVOKED',r.revoked_at),
                    ('EXPIRED',CASE WHEN r.approval_status='APPROVED' AND r.valid_until <= now() THEN r.valid_until END))
                    a(action,ts)
                WHERE ts >= %s AND ts < %s GROUP BY 1 ORDER BY 1""", args + [start, end]),
        })
    access_query = """ FROM eligible e JOIN lpr.area_access_logs a USING(event_id)
        WHERE (%s::bigint IS NULL OR a.area_id=%s)
          AND (%s::text IS NULL OR a.access_status::text=%s) """
    access_args = [filters.area_id, filters.area_id,
                   filters.access_status, filters.access_status]
    sections['area_access'] = query("""SELECT a.area_id,a.camera_id,a.direction,a.access_status,
        count(*) AS checks """ + access_query + ' GROUP BY 1,2,3,4 ORDER BY 5 DESC,1,2,3,4', access_args)
    sections['visitor_hours'] = query("""SELECT extract(hour FROM e.detected_at AT TIME ZONE 'Asia/Bangkok')::int AS hour,
        count(*) AS detections """ + access_query + """ AND EXISTS (
            SELECT FROM lpr.area_vehicle_registrations r
            WHERE r.registration_id=a.registration_id AND r.area_id=a.area_id AND r.registration_type='VISITOR'
        ) GROUP BY 1 ORDER BY 1""", access_args)
    return sections


def alerts(query, filters):
    return {'alert_outcomes': query("""SELECT a.alert_type,a.severity,count(*) AS alerts,
        count(*) FILTER (WHERE a.watchlist_id IS NOT NULL) AS watchlist_matches,
        count(DISTINCT e.event_id) FILTER (WHERE a.watchlist_id IS NOT NULL) AS matched_events,
        count(*) FILTER (WHERE a.alert_status='FALSE_POSITIVE') AS false_positives,
        count(*) FILTER (WHERE a.alert_status IN ('RESOLVED','DISMISSED','FALSE_POSITIVE')) AS closed,
        round(100.0*count(*) FILTER (WHERE a.alert_status='FALSE_POSITIVE') /
            nullif(count(*) FILTER (WHERE a.alert_status IN ('RESOLVED','DISMISSED','FALSE_POSITIVE')),0),2)
            AS false_positive_pct_closed,
        round(avg(extract(epoch FROM a.acknowledged_at-a.created_at)),2) AS mean_ack_seconds,
        round(avg(extract(epoch FROM a.resolved_at-a.created_at))
            FILTER (WHERE a.alert_status='RESOLVED'),2) AS mean_resolution_seconds
        FROM eligible e JOIN lpr.alert_events a USING(event_id)
        WHERE (%s::bigint IS NULL OR a.area_id=%s)
          AND (%s::text IS NULL OR a.alert_type::text=%s)
          AND (%s::text IS NULL OR a.severity::text=%s)
        GROUP BY 1,2 ORDER BY 3 DESC,1,2""",
        [filters.area_id, filters.area_id, filters.alert_type, filters.alert_type,
         filters.alert_severity, filters.alert_severity])}


def run_section(db, run):
    try:
        with db.transaction():
            return {'status': 'AVAILABLE', 'tables': run()}
    except Error as error:
        if error.sqlstate not in ('42P01', '42703', '42501', '57014'):
            raise
        return {'status': {'42P01': 'MODULE_UNAVAILABLE', '42703': 'SCHEMA_UPDATE_REQUIRED',
                           '42501': 'DATABASE_PERMISSION_REQUIRED', '57014': 'TIMED_OUT'}[error.sqlstate]}


def comparison_bounds(start, end, mode):
    if mode == 'week':
        comparison_end = start - timedelta(days=start.weekday())
        return comparison_end - timedelta(days=7), comparison_end
    if mode == 'month':
        comparison_end = start.replace(day=1)
        return (comparison_end - timedelta(days=1)).replace(day=1), comparison_end
    if mode == 'year':
        comparison_end = start.replace(month=1, day=1)
        return comparison_end.replace(year=comparison_end.year-1), comparison_end
    return start - (end - start), start


def read_report(storage, filters):
    start, end = filters.dates()
    comparison_start, comparison_end = comparison_bounds(start, end, filters.comparison)
    if storage.backend_name != 'postgresql':
        raise HTTPException(503, 'postgresql_unavailable')
    series = {}
    try:
        with storage.pool.connection() as db, db.transaction():
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            db.execute("SET LOCAL statement_timeout = '4s'")
            as_of = db.execute("SELECT transaction_timestamp()").fetchone()[0]
            for source in SOURCES if filters.source_type == 'ALL' else (filters.source_type,):
                current_sql, current_args = event_query(filters, start, end, source)
                previous_sql, previous_args = event_query(filters, comparison_start, comparison_end, source)

                def query(sql, args=()):
                    return select(db, current_sql + sql, [*current_args, *args])

                def previous(sql):
                    return select(db, previous_sql + sql, previous_args)

                def uploads(sql, args):
                    upload_sql, upload_args = event_query(
                        filters, start, end, source, use_detection_dates=False,
                    )
                    return select(db, upload_sql + sql, [*upload_args, *args])

                runs = {
                    'traffic': lambda: traffic(query, previous, filters.period),
                    'cameras': lambda: camera_stats(query),
                    'registry': lambda: registry_stats(query),
                    'visitors': lambda: visitors(db, query, filters, start, end),
                    'ocr': lambda: ocr_stats(query, filters.period),
                    'alerts': lambda: alerts(query, filters),
                    'storage': lambda: storage_stats(query, uploads, start, end),
                }
                series[source] = {
                    name: (
                        {'status': 'NOT_APPLICABLE'} if name in ('visitors', 'alerts') and source == 'MP4'
                        else run_section(db, runs[name])
                    )
                    for name in TEMPLATES[filters.template]
                }
                if 'cameras' in series[source]:
                    if source == 'MP4':
                        history = {'status': 'NOT_APPLICABLE'}
                    elif any((filters.province, filters.vehicle_type, filters.validation_status, filters.registry_status)):
                        history = {'status': 'INCOMPATIBLE_FILTERS'}
                    else:
                        history = run_section(db, lambda: camera_history(db, filters, start, end))
                        if history['status'] == 'MODULE_UNAVAILABLE' or (
                                history['status'] == 'AVAILABLE' and not any(history['tables'].values())):
                            history = {'status': 'NOT_COLLECTED'}
                    series[source]['camera_history'] = history
    except (Error, PoolTimeout):
        raise HTTPException(503, 'postgresql_unavailable') from None
    return {
        'filters': {**filters.model_dump(mode='json', exclude_none=True),
                    'date_from': start.date().isoformat(), 'date_to': (end.date() - timedelta(days=1)).isoformat()},
        'timezone': 'Asia/Bangkok', 'start': start, 'end_exclusive': end,
        'comparison_start': comparison_start, 'comparison_end_exclusive': comparison_end, 'as_of': as_of,
        'current_period_incomplete': end > as_of,
        'export_allowed': True,
        'detail_allowed': True,
        'sources': series,
        'definitions': {
            'confirmed': 'Finalized events with VALID validation and CONFIRMED consensus',
            'unique_plates': 'Distinct stored normalized plate and verified province pairs among confirmed events',
            'coverage': 'First and last observed event in each period; absence of events does not establish uptime',
            'registry_outcomes': 'Latest HTTP status per event; not a request-level error or latency series',
            'area_access': 'Recorded access checks, not a count of persons or paired visits',
            'growth': 'Completed uploads grouped by uploaded_at; non-date filters still apply to the associated event',
            'forecast': 'Projected additional bytes from complete 7- or 30-day windows with observed sized uploads every day',
            'sha256_recorded': 'Well-formed stored hashes; does not establish object integrity',
        },
        'not_collected': [
            'central_request_latency', 'ocr_attempt_latency', 'system_incident_history', 'storage_capacity',
            'storage_integrity_verification_history',
        ],
    }


class EventFilters(Filters):
    source_type: Literal['IP_CAMERA', 'MP4'] = 'IP_CAMERA'
    bucket: datetime | None = None
    offset: int = Field(default=0, ge=0, le=1_000_000)


def report_events(request, filters):
    start, end = filters.dates()
    if filters.bucket is not None and filters.bucket.utcoffset() is None:
        raise HTTPException(422, 'invalid_analytics_bucket')
    sql, args = event_query(filters, start, end, filters.source_type)
    storage = request.app.state.storage
    if storage.backend_name != 'postgresql':
        raise HTTPException(503, 'postgresql_unavailable')
    clauses = []
    if filters.bucket is not None:
        clauses.append("date_trunc(%s,detected_at AT TIME ZONE 'Asia/Bangkok') "
                       "AT TIME ZONE 'Asia/Bangkok'=%s::timestamptz")
        args += [filters.period, filters.bucket]
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    limit = 50
    try:
        with storage.pool.connection() as db, db.transaction():
            db.execute('SET TRANSACTION READ ONLY')
            db.execute("SET LOCAL statement_timeout = '4s'")
            rows = select(db, sql + """SELECT event_id,detected_at,plate_number,province,vehicle_type,
                camera_id,area_id::text AS area_id,validation_status FROM eligible""" + where +
                ' ORDER BY detected_at DESC,event_id DESC LIMIT %s OFFSET %s',
                args + [limit + 1, filters.offset])
    except (Error, PoolTimeout):
        raise HTTPException(503, 'postgresql_unavailable') from None
    return {'items': rows[:limit], 'next_offset': filters.offset + limit if len(rows) > limit else None,
            'source_type': filters.source_type}


@router.get('/report')
def report(request: Request, response: Response, filters: Annotated[Filters, Query()]):
    response.headers['Cache-Control'] = 'no-store'
    return read_report(request.app.state.storage, filters)


def export_tables(report_data):
    metadata = [
        {'field': field, 'value': str(export_value(report_data[field]))}
        for field in ('timezone', 'as_of', 'start', 'end_exclusive', 'comparison_start',
                      'comparison_end_exclusive', 'current_period_incomplete')
    ]
    metadata.extend({'field': key, 'value': str(value)} for key, value in report_data['filters'].items())
    status = []
    tables = []
    for source, sections in report_data['sources'].items():
        for name, section in sections.items():
            status.append({'source': source, 'section': name, 'status': section['status']})
            for table, rows in section.get('tables', {}).items():
                if rows:
                    tables.append((source, table, rows))
    status.extend({'source': '', 'section': name, 'status': 'NOT_COLLECTED'}
                  for name in report_data['not_collected'])
    definitions = [{'metric': key, 'definition': value} for key, value in report_data['definitions'].items()]
    return [('REPORT', 'metadata', metadata), ('REPORT', 'status', status),
            ('REPORT', 'definitions', definitions), *tables]


def export_value(value):
    if isinstance(value, datetime):
        return value.astimezone(BANGKOK).isoformat()
    return value


def safe_csv(value):
    value = export_value(value)
    if isinstance(value, str) and (value.startswith(('\t', '\r', '\n'))
                                   or value.lstrip().startswith(('=', '+', '-', '@'))):
        return "'" + value
    return value


def csv_report(tables):
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(('source_type', 'table', 'row', 'metric', 'value'))
    for source, table, rows in tables:
        for index, row in enumerate(rows, 1):
            writer.writerows((source, table, index, key, safe_csv(value)) for key, value in row.items())
    return output.getvalue().encode('utf-8-sig')


def xlsx_report(tables):
    output = io.BytesIO()
    with xlsxwriter.Workbook(output, {'in_memory': True, 'strings_to_formulas': False,
                                      'strings_to_urls': False}) as book:
        heading = book.add_format({'bold': True, 'bg_color': '#CDE9DD'})
        for index, (source, table, rows) in enumerate(tables, 1):
            if not rows:
                continue
            sheet = book.add_worksheet(f'{index} {source} {table}'[:31])
            sheet.freeze_panes(1, 0)
            sheet.set_column(0, len(rows[0]) - 1, 22)
            sheet.write_row(0, 0, list(rows[0]), heading)
            for line, row in enumerate(rows, 1):
                sheet.write_row(line, 0, [export_value(value) for value in row.values()])
            sheet.autofilter(0, 0, len(rows), len(rows[0]) - 1)
    return output.getvalue()


def audit_export(request, report_data, fmt):
    try:
        with request.app.state.storage.pool.connection() as db, db.transaction():
            db.execute("SET LOCAL statement_timeout = '4s'")
            db.execute("""INSERT INTO lpr.audit_logs (user_id,action,resource_type,result_status,details)
                VALUES (NULL,'ANALYTICS_EXPORT','ANALYTICS_REPORT','SUCCESS',%s)""",
                (Jsonb({'actor_source': 'WEB', 'format': fmt, 'filters': report_data['filters'],
                               'as_of': report_data['as_of'].isoformat(),
                               'sources': list(report_data['sources'])}),))
    except (Error, PoolTimeout):
        raise HTTPException(503, 'analytics_audit_unavailable') from None


@router.post('/export/{fmt}')
def export(request: Request, fmt: Literal['csv', 'xlsx', 'print'], filters: Filters):
    storage = request.app.state.storage
    report_data = read_report(storage, filters)
    if fmt == 'print':
        audit_export(request, report_data, fmt)
        return JSONResponse(jsonable_encoder(report_data), headers={'Cache-Control': 'no-store'})
    tables = export_tables(report_data)
    if fmt == 'csv':
        content, mime = csv_report(tables), 'text/csv; charset=utf-8'
    else:
        content = xlsx_report(tables)
        mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    audit_export(request, report_data, fmt)
    return Response(content, media_type=mime, headers={'Cache-Control': 'no-store',
        'Content-Disposition': f'attachment; filename="analytics-{filters.template}.{fmt}"'})

import json
import logging
import sqlite3
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from threading import Event, Thread
from time import monotonic, time
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..history_csv import bangkok_day
from ..ocr_logging import confirmation_reason, lifecycle_log
from ..ocr_postprocessing import VEHICLE_LABELS
from ..registry_status import registry_status_display
from ..thai_plate import PLATE_REGIONS, normalized
from .exceptions import CentralError, InvalidResponse, TransientCentralError
from .schema import SearchRequest, normalize_registry_plate


PAGE_LIMIT = 10
CACHE_LIMIT = 512
CACHE_TTL = 300
RETRY_DELAY = 0.25
CONSENSUS_WAIT_SECONDS = 60
OWNER_FIELDS = dict(rg_id='rg_id', rg_lnumber='registered_plate', biog_name='owner_name', biog_posname='position',
                    biog_unitname='unit_name', rg_brand='brand', rg_model='model', rg_color='color',
                    rg_province='province_code', rg_owner='rg_owner', has_vehicle_image='has_vehicle_image',
                    has_license_file='has_license_file', has_tax_file='has_tax_file',
                    vehicle_type='central_vehicle_type')
log = logging.getLogger(__name__)


def lookup_plate(event):
    # The validator also supports older three-line motorcycle records.
    plate = event.get('plate_number')
    if not isinstance(plate, str):
        return ''
    lines = [line for raw in plate.splitlines() if (line := normalized(raw))]
    if len(lines) == 3 and lines[1] in PLATE_REGIONS:
        return lines[0] + lines[2]
    return ''.join(lines)


class EventRegistryLookup:
    def __init__(self, storage, service, enabled=True):
        self.storage, self.service = storage, service
        self.enabled = enabled
        self.stop = Event()
        self.cache = OrderedDict()
        with closing(storage.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS vehicle_event_registry (
                    event_id TEXT PRIMARY KEY, plate TEXT NOT NULL,
                    status TEXT NOT NULL, reason TEXT, owner TEXT, claim TEXT, claimed_until REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS vehicle_event_registry_pending
                ON vehicle_event_registry(event_id) WHERE status = 'PENDING';
            """)
            db.execute('BEGIN IMMEDIATE')
            columns = {row[1] for row in db.execute('PRAGMA table_info(vehicle_event_registry)')}
            for name, definition in (('pending_payload', 'TEXT'), ('lookup_result', 'TEXT'),
                                     ('verification_deadline', 'REAL NOT NULL DEFAULT 0')):
                if name not in columns:
                    db.execute(f'ALTER TABLE vehicle_event_registry ADD COLUMN {name} {definition}')
            staged = db.execute("""SELECT event_id, pending_payload FROM vehicle_event_registry
                WHERE status='PENDING' AND json_valid(pending_payload)
                  AND json_extract(pending_payload, '$.order') IS NULL ORDER BY rowid""").fetchall()
            for event_id, payload in staged:
                event = json.loads(payload)
                storage.reserve_order(db, event)
                event['registration_status'] = 'PENDING'
                db.execute('UPDATE vehicle_event_registry SET pending_payload=? WHERE event_id=?',
                           (json.dumps(event, ensure_ascii=False), event_id))
        self.thread = Thread(target=self.run, name='vehicle-registry-lookup', daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()

    def enqueue(self, db, event):
        """Keep every eligible lookup in the durable queue until a worker can process it."""
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        event_id = event['id']
        start = monotonic()
        if db.execute('SELECT 1 FROM vehicle_event_registry WHERE event_id=?', (event_id,)).fetchone():
            return True
        verification_reason = confirmation_reason(event)
        plate = lookup_plate(event)
        event['ocr_consensus_status'] = (
            'PENDING' if verification_reason == 'OCR_CONSENSUS_PENDING' else
            'UNCONFIRMED' if verification_reason else 'CONFIRMED'
        )
        if not plate:
            status, reason = 'REVIEW', verification_reason or 'MISSING_PLATE'
        elif not self.enabled:
            status, reason = 'NOT_CHECKED', 'registry_disabled'
        elif self.service is None:
            status, reason = 'API_ERROR', 'registry_not_configured'
        else:
            lifecycle_log.info('[REGISTRY_ELIGIBILITY] event_id=%s source_id=%s eligible=true',
                               event_id, event['source_id'])
            self.storage.reserve_order(db, event)
            event['registration_status'] = 'PENDING'
            deadline = time() + CONSENSUS_WAIT_SECONDS if event['ocr_consensus_status'] == 'PENDING' else 0
            db.execute('''INSERT INTO vehicle_event_registry(event_id, plate, status, pending_payload, verification_deadline)
                VALUES (?, ?, 'PENDING', ?, ?)''',
                       (event_id, plate, json.dumps(event, ensure_ascii=False), deadline))
            lifecycle_log.info('[CONSENSUS] event_id=%s status=%s', event_id, event['ocr_consensus_status'])
            lifecycle_log.info('[REGISTRY_QUEUE] Event queued event_id=%s source_id=%s status=ENQUEUED elapsed_ms=%.1f',
                               event_id, event['source_id'], (monotonic() - start) * 1000)
            return True
        lifecycle_log.info('[REGISTRY_ELIGIBILITY] event_id=%s source_id=%s eligible=false status=%s reason=%s elapsed_ms=%.1f',
                           event_id, event['source_id'], status, reason, (monotonic() - start) * 1000)
        if event['ocr_consensus_status'] == 'PENDING':
            event['ocr_consensus_status'] = 'UNCONFIRMED'
        self.store_result(db, event, status, reason)
        return False

    def update_verification(self, event_id, source_id, *, observation=None, reason=None):
        with closing(self.storage.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT pending_payload FROM vehicle_event_registry WHERE event_id=? AND status='PENDING'
                AND pending_payload IS NOT NULL AND verification_deadline > ?''', (event_id, time())).fetchone()
            if row is None:
                return False
            event = json.loads(row[0])
            if event['source_id'] != source_id or event.get('ocr_consensus_status') != 'PENDING':
                return False
            if observation is not None:
                if (confirmation_reason(observation) or lookup_plate(event) != lookup_plate(observation)
                        or event.get('province') != observation.get('province')
                        or event.get('track_id') != observation.get('track_id')):
                    return False
                event.update(ocr_consensus_status='CONFIRMED', ocr_confirmation=observation['ocr_confirmation'],
                             ocr_consensus_frames=observation.get('ocr_consensus_frames'),
                             ocr_confirmation_frame=observation.get('frame_number'),
                             ocr_confirmation_confidence=observation.get('ocr_confidence'))
            else:
                event.update(ocr_consensus_status='UNCONFIRMED', ocr_verification_reason=reason)
            db.execute('UPDATE vehicle_event_registry SET pending_payload=?, verification_deadline=0 WHERE event_id=?',
                       (json.dumps(event, ensure_ascii=False), event_id))
        lifecycle_log.info('[CONSENSUS] event_id=%s status=%s reason=%s', event_id, event['ocr_consensus_status'], reason)
        return True

    def store_result(self, db, event, status, reason, owner=None, checked_at=None, *, match_status=None):
        registry = dict(status=status, reason=reason, checked_at=checked_at,
                        **{target: (owner or {}).get(source) for source, target in OWNER_FIELDS.items()
                           if source != 'vehicle_type' or (owner or {}).get(source)})
        if match_status is not None:
            registry['match_status'] = match_status
        self.storage.finalize(db, event, registry)
        plate = event.get('plate_number')
        db.execute('''INSERT INTO vehicle_event_registry(event_id, plate, status, reason) VALUES (?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET status=excluded.status, reason=excluded.reason,
            pending_payload=NULL, owner=NULL, lookup_result=NULL, verification_deadline=0, claim=NULL, claimed_until=0''',
                   (event['id'], normalized(plate) if isinstance(plate, str) else '', status, reason))

    def run(self):
        next_export_retry = monotonic()
        while not self.stop.is_set():
            try:
                if monotonic() >= next_export_retry:
                    next_export_retry = monotonic() + 1
                    self.storage.retry_exports()
                if self.process_one():
                    continue
            except Exception:
                log.warning('Vehicle registry event could not be stored')
            self.stop.wait(0.4)

    def process_one(self):
        if self.stop.is_set():
            return False
        claim = uuid4().hex
        now = time()
        duration = max(10, self.service.client.settings.timeout * 3) if self.service else 10
        with closing(self.storage.connect()) as db, db:
            job = db.execute("""SELECT r.event_id, r.plate, COALESCE(r.pending_payload, e.payload), r.lookup_result
                FROM vehicle_event_registry r LEFT JOIN events e ON e.id=r.event_id
                WHERE r.status='PENDING' AND r.claimed_until <= ? AND (r.pending_payload IS NOT NULL OR e.id IS NOT NULL)
                  AND (r.lookup_result IS NULL OR r.verification_deadline <= ?)
                ORDER BY r.rowid LIMIT 1""", (now, now)).fetchone()
            if not job:
                return False
            event_id, plate, payload, staged_result = job
            acquired = db.execute("""UPDATE vehicle_event_registry SET claim=?, claimed_until=?
                WHERE event_id=? AND status='PENDING' AND claimed_until <= ?""",
                                  (claim, now + duration, event_id, now))
            if not acquired.rowcount:
                return False
        try:
            try:
                event = json.loads(payload)
                if (not isinstance(event, dict) or event.get('id') != event_id
                        or not event.get('source_id') or not event.get('json_file')):
                    raise ValueError
                day = bangkok_day(event['detected_at'])
            except (KeyError, TypeError, ValueError):
                with closing(self.storage.connect()) as db, db:
                    db.execute("""UPDATE vehicle_event_registry SET status='API_ERROR', reason='invalid_job_payload',
                        claim=NULL, claimed_until=0 WHERE event_id=? AND claim=?""", (event_id, claim))
                lifecycle_log.warning('[REGISTRY_QUEUE] event_id=%s status=API_ERROR reason=invalid_job_payload', event_id)
                return True
            start = monotonic()
            cache_key = (event_id, normalize_registry_plate(plate))
            if staged_result:
                result = json.loads(staged_result)
            elif self.service is not None:
                lifecycle_log.info('[REGISTRY] Lookup started event=%s source=%s status=PENDING',
                                   event_id, event['source_id'])
                result = self.resolve(cache_key, lambda: self.renew_claim(event_id, claim, duration),
                                      cache_allowed=confirmation_reason(event) is None)
            else:
                result = ('API_ERROR', 'registry_not_configured', None, None) if self.enabled else (
                    'NOT_CHECKED', 'registry_disabled', None, None)
            owner = result[2] or {}
            lifecycle_log.info('[REGISTRY_MATCH] Lookup completed event_id=%s source_id=%s status=%s reason=%s '
                               'owner_present=%s unit_present=%s elapsed_ms=%.1f',
                               event_id, event['source_id'], *result[:2], bool(owner.get('biog_name')),
                               bool(owner.get('biog_unitname')), (monotonic() - start) * 1000)
            if self.stop.is_set():
                raise InterruptedError()
            started = monotonic()
            with self.storage.lock, closing(self.storage.connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('SELECT pending_payload,verification_deadline FROM vehicle_event_registry '
                                     'WHERE event_id=? AND claim=?', (event_id, claim)).fetchone()
                if current is None:
                    return False
                if current[0]:
                    event = json.loads(current[0])
                if event.get('ocr_consensus_status') == 'PENDING' and current[1] > time():
                    db.execute('UPDATE vehicle_event_registry SET lookup_result=?, claim=NULL, claimed_until=0 '
                               'WHERE event_id=?', (json.dumps(result, ensure_ascii=False), event_id))
                    return True
                self.finalize_verified(db, event, result)
            self.cache.pop(cache_key, None)
            self.storage.log_finalized(event, started)
            self.storage.refresh_exports(day, event_id=event_id)
        except InterruptedError:
            self.release_claim(event_id, claim)
            return False
        except Exception:
            self.release_claim(event_id, claim, delay=1)
            lifecycle_log.warning('[STORAGE] event_id=%s status=RETRY_SCHEDULED', event_id)
            raise
        return True

    def finalize_verified(self, db, event, result):
        status, reason, owner, checked_at = result
        # On a retry, start from the same local decision and add only the latest Central result.
        event.setdefault('local_vehicle_type', event.get('vehicle_type') or 'Unknown')
        event.setdefault('local_vehicle_type_source', event.get('vehicle_type_source'))
        event['vehicle_type'] = event['local_vehicle_type']
        event['vehicle_type_source'] = event['local_vehicle_type_source']
        if event['vehicle_type'] in VEHICLE_LABELS:
            event['vehicle_type_display'] = VEHICLE_LABELS[event['vehicle_type']]
        verification_reason = confirmation_reason(event)
        if verification_reason:
            if verification_reason == 'OCR_CONSENSUS_PENDING':
                verification_reason = ('OCR_VERIFICATION_EXPIRED' if event.get('ocr_consensus_status') == 'PENDING'
                                       else 'OCR_CONFIRMATION_UNAVAILABLE')
            event['ocr_consensus_status'] = 'UNCONFIRMED'
            if not event.get('ocr_verification_reason'):
                event['ocr_verification_reason'] = verification_reason
        if event.get('ocr_verification_reason') == 'OCR_IDENTITY_CHANGED':
            self.store_result(db, event, 'REVIEW', 'OCR_IDENTITY_CHANGED', checked_at=checked_at,
                              match_status='EXACT_MATCH' if status == 'MATCHED' else status)
            return
        central_type = (owner or {}).get('vehicle_type')
        if status == 'MATCHED' and central_type in ('Car', 'Motorcycle'):
            event.update(vehicle_type=central_type, vehicle_type_display=VEHICLE_LABELS[central_type],
                         vehicle_type_source='CENTRAL')
        self.store_result(db, event, status, reason, owner, checked_at)

    def release_claim(self, event_id, claim, *, delay=0):
        with closing(self.storage.connect()) as db, db:
            db.execute('UPDATE vehicle_event_registry SET claim=NULL, claimed_until=? WHERE event_id=? AND claim=?',
                       (time() + delay if delay else 0, event_id, claim))

    def renew_claim(self, event_id, claim, duration):
        with closing(self.storage.connect()) as db, db:
            result = db.execute('UPDATE vehicle_event_registry SET claimed_until=? WHERE event_id=? AND claim=?',
                                (time() + duration, event_id, claim))
            if not result.rowcount:
                raise InterruptedError()

    def retry_event(self, event_id):
        with closing(self.storage.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute('''SELECT e.source, e.payload FROM events e JOIN vehicle_event_registry r
                ON r.event_id=e.id WHERE e.id=? AND (r.status IN ('API_ERROR', 'NOT_REGISTERED')
                   OR (r.status='REVIEW' AND r.reason IN ('OCR_CONSENSUS_PENDING','OCR_CONFIDENCE_UNAVAILABLE')))''',
                             (event_id,)).fetchone()
            if not job:
                return None
            event = json.loads(job[1])
            plate = lookup_plate(event)
            if not plate:
                return None
            db.execute("UPDATE vehicle_event_registry SET status='PENDING', reason=NULL, plate=? WHERE event_id=?",
                       (plate, event_id))
        return dict(event_id=event_id, source_id=job[0], registration_status='PENDING',
                    registration_status_display=registry_status_display('PENDING'), registration_reason=None, owner=None)

    def resolve(self, cache_key, renew_claim, *, cache_allowed):
        # Reuse the result only when retrying storage for the same event.
        event_id, plate = cache_key
        cached = self.cache.pop(cache_key, None)
        if cached and cached[0] > monotonic():
            self.cache[cache_key] = cached
            lifecycle_log.info('[REGISTRY_REQUEST] event_id=%s cache_hit=true', event_id)
            return cached[1]
        for attempt in range(2):
            try:
                lifecycle_log.info('[REGISTRY_REQUEST] event_id=%s cache_hit=false attempt=%s', event_id, attempt + 1)
                result = (*self.match(event_id, plate, renew_claim), datetime.now(ZoneInfo('Asia/Bangkok')).isoformat())
                if cache_allowed:
                    self.cache[cache_key] = (monotonic() + CACHE_TTL, result)
                if len(self.cache) > CACHE_LIMIT:
                    self.cache.popitem(last=False)
                return result
            except CentralError as error:
                if attempt or not isinstance(error, TransientCentralError):
                    return 'API_ERROR', error.code, None, datetime.now(ZoneInfo('Asia/Bangkok')).isoformat()
                if self.stop.wait(RETRY_DELAY):
                    raise InterruptedError() from None
            except (InterruptedError, sqlite3.Error):
                raise
            except Exception:
                return 'API_ERROR', 'lookup_failed', None, datetime.now(ZoneInfo('Asia/Bangkok')).isoformat()

    def match(self, event_id, plate, renew_claim):
        offset, match = 0, None
        for _ in range(PAGE_LIMIT):
            if self.stop.is_set():
                raise InterruptedError()
            renew_claim()
            # The manual search validates input format. The worker sends the OCR text
            # as an encoded query value and still requires an exact match on return.
            query = SearchRequest.model_construct(plate=plate, offset=offset)
            page = self.service.lookup_page(query, event_id=event_id)
            for row in page.items:
                if row.rg_lnumber is None or not (registered_plate := normalize_registry_plate(str(row.rg_lnumber))):
                    raise InvalidResponse()
                if registered_plate != query.plate:
                    continue
                if match is not None:
                    return 'REVIEW', 'AMBIGUOUS_REGISTRY', None
                match = row
            if not page.hasMore:
                if match is None:
                    return 'NOT_REGISTERED', None, None
                vehicle = self.service.project(match, query)
                if vehicle.rg_id is None or vehicle.rg_lnumber is None:
                    raise InvalidResponse()
                owner = vehicle.model_dump(include=set(OWNER_FIELDS))
                owner.update(biog_name=vehicle.registrant or vehicle.biog_name,
                             biog_unitname=vehicle.organization or vehicle.biog_unitname)
                return 'MATCHED', None, owner
            offset += page.limit
        raise InvalidResponse()

    def event_results(self, event_ids):
        params = tuple(dict.fromkeys(event_ids))
        if self.storage.backend_name == 'postgresql':
            events = self.storage.records(event_ids=params, include_pending=True)
            rows = [(event['id'], event['source_id'], json.dumps(event), event['registration_status'],
                     event['registry'].get('reason'), None,
                     json.dumps([event['pending_lookup_status'], None, None, event.get('pending_lookup_checked_at')])
                     if event.get('pending_lookup_status') else None) for event in events]
        else:
            placeholders = ','.join('?' for _ in params)
            with closing(self.storage.connect()) as db:
                rows = db.execute(f"""SELECT e.id, e.source, e.payload, r.status, r.reason, r.owner, r.lookup_result
                    FROM events e LEFT JOIN vehicle_event_registry r ON r.event_id=e.id
                    WHERE e.id IN ({placeholders})
                    UNION ALL SELECT r.event_id, CASE WHEN json_valid(r.pending_payload)
                        THEN json_extract(r.pending_payload, '$.source_id') END, r.pending_payload,
                        r.status, r.reason, NULL, r.lookup_result FROM vehicle_event_registry r
                    WHERE r.event_id IN ({placeholders}) AND r.pending_payload IS NOT NULL""", params * 2).fetchall()
        results = []
        for event_id, source_id, payload, status, reason, owner, staged_result in rows:
            try:
                event = json.loads(payload)
                event = event if isinstance(event, dict) else {}
            except (ValueError, TypeError):
                event = {}
            registry = event.get('registry')
            registry = registry if isinstance(registry, dict) else {}
            verification_pending = status == 'PENDING' and bool(staged_result)
            match_status = registry.get('match_status')
            checked_at = None if status == 'PENDING' else registry.get('checked_at')
            if verification_pending:
                lookup_status, _, _, checked_at = json.loads(staged_result)
                match_status = 'EXACT_MATCH' if lookup_status == 'MATCHED' else lookup_status
                status, reason = 'REVIEW', event.get('ocr_verification_reason') or 'OCR_CONSENSUS_PENDING'
            if not verification_pending and status != 'PENDING' and registry.get('status'):
                status, reason = registry['status'], registry.get('reason')
            elif status is None:
                reason = registry.get('reason') if registry else confirmation_reason(event)
                status = registry.get('status') or ('REVIEW' if reason else 'NOT_CHECKED')
            if status == 'MATCHED' and registry.get('status') == 'MATCHED':
                owner = {source: registry.get(target) for source, target in OWNER_FIELDS.items()}
            elif status == 'MATCHED' and owner:
                owner = json.loads(owner)
            else:
                owner = None
            results.append(dict(event_id=event_id, source_id=source_id, registration_status=status,
                                registration_status_display=registry_status_display(status, reason, match_status),
                                registration_reason=reason, checked_at=checked_at, owner=owner,
                                ocr_consensus_status=event.get('ocr_consensus_status'), registry_match_status=match_status,
                                verification_pending=verification_pending))
            lifecycle_log.debug('[EVENT_API] event_id=%s registry_status=%s', event_id, status)
        return results

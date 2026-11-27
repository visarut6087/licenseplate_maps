import logging
import queue
import threading
import time
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import cv2

from .config import INTERVAL, COOLDOWN
from .ocr_logging import CONSENSUS_FRAME_COUNT, display_reason, lifecycle_log, normalized_ocr, ocr_confidence
from .ocr_postprocessing import postprocess_ocr
from .visual_tracks import VisualTracker
from .thai_plate import normalized

log = logging.getLogger(__name__)


class Source:
    def __init__(self, name, uri, kind):
        self.id = uuid4().hex
        self.name, self.uri, self.kind = name, uri, kind
        self.status, self.error = 'starting', None
        self.frame = None
        self.frame_lock = threading.Lock()
        self.preview_lock = threading.Lock()
        self.preview_latest = None
        self.preview_overlay = None
        self.preview_tracks = ()
        self.preview_start_after = 0
        self.preview_cache = {}
        self.preview_encoding = set()
        self.visual_tracker = VisualTracker()
        self.stop = threading.Event()
        self.pending = threading.Event()
        self.ocr_pending = 0
        self.ocr_lock = threading.Lock()
        self.seek_event = threading.Event()
        self.seek_lock = threading.Lock()
        self.seek_target = None
        self.generation = 0
        self.track_lock = threading.Lock()
        self.tracks = []
        self.next_track_id = 1
        self.thread = None
        self.frames, self.media_seconds, self.duration_seconds = 0, 0, 0
        self.seen = {}
        self.track_outcomes = {}
        self.ocr_consensus = {}
        self.registry_candidates = {}
        self.final_tracks = set()

    def public(self):
        # Camera URLs can contain passwords. Never return them to clients or logs.
        return dict(id=self.id, name=self.name, kind=self.kind, status=self.status, error=self.error,
                    frames=self.frames, media_seconds=round(self.media_seconds, 2),
                    duration_seconds=round(self.duration_seconds, 2),
                    processing=self.pending.is_set() or self.ocr_count() > 0, ocr_queue=self.ocr_count(),
                    tracking=len(self.track_snapshot()))

    def request_seek(self, seconds, before_seek=None):
        with self.seek_lock:
            target = max(0.0, float(seconds))
            if self.duration_seconds:
                target = min(target, self.duration_seconds)
            self.seek_target = target
            if before_seek:
                before_seek()
            self.generation += 1
            self.seen.clear()
            self.track_outcomes.clear()
            self.ocr_consensus.clear()
            self.final_tracks.clear()
            with self.track_lock:
                self.tracks = []
            self.error = None
            self.status = 'seeking'
            self.seek_event.set()
            return target

    def take_seek(self):
        with self.seek_lock:
            if not self.seek_event.is_set():
                return None
            target = self.seek_target
            self.seek_event.clear()
            return target

    def current_generation(self):
        with self.seek_lock:
            return self.generation

    @staticmethod
    def box_iou(first, second):
        x1, y1 = max(first[0], second[0]), max(first[1], second[1])
        x2, y2 = min(first[2], second[2]), min(first[3], second[3])
        intersection = max(0, x2 - x1) * max(0, y2 - y1)
        first_area = max(0, first[2] - first[0]) * max(0, first[3] - first[1])
        second_area = max(0, second[2] - second[0]) * max(0, second[3] - second[1])
        union = first_area + second_area - intersection
        return intersection / union if union else 0

    def update_tracks(self, detections):
        with self.track_lock:
            previous = list(self.tracks)
            available = set(range(len(previous)))
            updated = []
            for detection in detections:
                box = list(map(int, detection['box']))
                match = max(available, key=lambda index: self.box_iou(box, previous[index]['box']), default=None)
                if match is not None and self.box_iou(box, previous[match]['box']) >= .25:
                    track_id = previous[match]['id']
                    available.remove(match)
                else:
                    track_id = self.next_track_id
                    self.next_track_id += 1
                updated.append(dict(id=track_id, box=box,
                                    confidence=float(detection.get('detector_probability', 0))))
            self.tracks = updated
            return list(updated)

    def track_snapshot(self):
        with self.track_lock:
            return [dict(track) for track in self.tracks]

    def annotate(self, frame):
        output = frame.copy()
        for track in self.track_snapshot():
            x1, y1, x2, y2 = track['box']
            label = f"PLATE #{track['id']} {track['confidence']:.2f}"
            cv2.rectangle(output, (x1, y1), (x2, y2), (80, 220, 130), 2)
            (width, height), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, .55, 1)
            top = max(0, y1 - height - 10)
            cv2.rectangle(output, (x1, top), (x1 + width + 8, y1), (20, 70, 45), -1)
            cv2.putText(output, label, (x1 + 4, y1 - 5), cv2.FONT_HERSHEY_SIMPLEX,
                        .55, (235, 255, 240), 1, cv2.LINE_AA)
        return output

    def ocr_count(self):
        with self.ocr_lock:
            return self.ocr_pending

    def ocr_started(self):
        with self.ocr_lock:
            self.ocr_pending += 1

    def ocr_finished(self):
        with self.ocr_lock:
            self.ocr_pending = max(0, self.ocr_pending - 1)

    def jpeg(self):
        with self.frame_lock:
            if self.frame is None:
                return None
            ok, data = cv2.imencode('.jpg', self.frame, [cv2.IMWRITE_JPEG_QUALITY, 78])
            return data.tobytes() if ok else None


class Manager:
    def __init__(self, pipeline, storage):
        self.pipeline, self.storage = pipeline, storage
        self.sources, self.lock = {}, threading.Lock()
        self.vision_jobs = queue.Queue(maxsize=16)
        self.ocr_jobs = queue.Queue(maxsize=64)
        self.shutdown = threading.Event()
        self.vision_worker = threading.Thread(target=self.detect, daemon=True)
        self.ocr_worker = threading.Thread(target=self.ocr, daemon=True)
        self.vision_worker.start()
        self.ocr_worker.start()

    def add(self, name, uri, kind):
        with self.lock:
            if sum(s.status not in ('stopped', 'finished', 'error') for s in self.sources.values()) >= 16:
                raise ValueError('รองรับแหล่งภาพที่ทำงานพร้อมกันสูงสุด 16 ตัว')
            source = Source(name, uri, kind)
            self.sources[source.id] = source
        source.thread = threading.Thread(target=self.capture, args=(source,), daemon=True)
        source.thread.start()
        return source

    def remove(self, source_id):
        # Drop the source from the active worker set; saved events stay available in storage.
        with self.lock:
            source = self.sources.pop(source_id, None)
        if source is None:
            return False
        self.stop_source(source)
        return True

    def stop_source(self, source):
        source.stop.set()
        with source.seek_lock:
            self.end_verification(source, reason='OCR_SOURCE_STOPPED')
        source.status = 'stopped'

    def end_verification(self, source, active=(), *, reason='OCR_TRACK_ENDED'):
        for track_id in source.registry_candidates.keys() - set(active):
            _, event_id = source.registry_candidates[track_id]
            self.storage.registry_lookup.update_verification(event_id, source.id, reason=reason)
            del source.registry_candidates[track_id]

    def capture(self, source):
        while not source.stop.is_set() and not self.shutdown.is_set():
            cap = cv2.VideoCapture()
            try:
                cap.open(source.uri, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000])
            except cv2.error:
                cap.release()
                source.status, source.error = 'error', 'เปิดแหล่งภาพไม่ได้ กรุณาตรวจ URL หรือไฟล์วิดีโอ'
                return
            if not cap.isOpened():
                source.status, source.error = 'error', 'เปิดแหล่งภาพไม่ได้ กรุณาตรวจ URL หรือไฟล์วิดีโอ'
                cap.release()
                if source.kind == 'video' or source.stop.wait(3):
                    return
                source.status = 'reconnecting'
                continue
            fps = cap.get(cv2.CAP_PROP_FPS)
            fps = fps if 0 < fps <= 240 else 25
            frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
            source.duration_seconds = frame_count / fps if frame_count > 0 else 0
            target = source.take_seek()
            if target is not None:
                cap.set(cv2.CAP_PROP_POS_MSEC, target * 1000)
                source.media_seconds = target
            if source.kind == 'camera':
                with source.preview_lock:
                    source.preview_latest = source.preview_overlay = None
                    source.preview_tracks = ()
                    source.preview_start_after = source.frames
            source.status, source.error = 'running', None
            next_sample = target or 0
            reopen = False
            try:
                while not source.stop.is_set() and not self.shutdown.is_set():
                    target = source.take_seek()
                    if target is not None:
                        cap.set(cv2.CAP_PROP_POS_MSEC, target * 1000)
                        source.media_seconds = target
                        next_sample = target
                        source.status, source.error = 'running', None
                        continue
                    start = time.monotonic()
                    ok, frame = cap.read()
                    if not ok:
                        if source.kind == 'video':
                            while (source.pending.is_set() or source.ocr_count()) and not source.stop.wait(.1):
                                if source.seek_event.is_set():
                                    reopen = True
                                    break
                            if reopen:
                                break
                            with source.seek_lock:
                                self.end_verification(source, reason='OCR_VIDEO_ENDED')
                            source.status = 'finished'
                            while not source.stop.is_set() and not self.shutdown.is_set():
                                if source.seek_event.wait(.25):
                                    reopen = True
                                    break
                            if reopen:
                                break
                            return
                        source.status, source.error = 'reconnecting', 'การเชื่อมต่อขาด กำลังเชื่อมต่อใหม่'
                        break
                    source.frames += 1
                    capture_ms = 0
                    if source.kind == 'camera':
                        capture_ms = time.time_ns() // 1_000_000
                        with source.preview_lock:
                            source.preview_latest = (source.frames, capture_ms, frame)
                    source.media_seconds = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000 if source.kind == 'video' else 0
                    with source.frame_lock:
                        source.frame = source.annotate(frame)
                    clock = source.media_seconds if source.kind == 'video' else start
                    if clock >= next_sample and not source.pending.is_set():
                        source.pending.set()
                        stamp = datetime.now(ZoneInfo('Asia/Bangkok')).isoformat(timespec='milliseconds')
                        try:
                            self.vision_jobs.put_nowait((source, frame.copy(), stamp, source.media_seconds,
                                                        source.current_generation(), source.frames, capture_ms))
                            next_sample = clock + INTERVAL
                        except queue.Full:
                            source.pending.clear()
                    if source.kind == 'video':
                        # Test video waits for inference; no sample is lost to a slow OCR.
                        while source.pending.is_set() and not source.stop.wait(.05):
                            pass
                        source.stop.wait(max(0, 1 / fps - (time.monotonic() - start)))
            except Exception:
                log.exception('Capture failed for source %s', source.id)
                source.status, source.error = 'error', 'อ่านภาพไม่สำเร็จ'
                return
            finally:
                cap.release()
            if reopen:
                continue
            if source.stop.wait(2):
                break
        source.status = 'stopped'

    def detect(self):
        while not self.shutdown.is_set():
            try:
                job = self.vision_jobs.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                source, frame, stamp, media_seconds, generation, frame_number, capture_ms = job
                if source.stop.is_set() or generation != source.current_generation():
                    continue
                detections = self.pipeline.detect(frame)
                if generation != source.current_generation():
                    continue
                tracks = source.update_tracks([vision for vision, _ in detections])
                active_track_ids = frozenset(track['id'] for track in tracks)
                evidence_frame = source.annotate(frame)
                if source.kind == 'camera':
                    with source.preview_lock:
                        if frame_number > source.preview_start_after:
                            source.preview_overlay = (frame_number, capture_ms, evidence_frame)
                            source.preview_tracks = (frame, tracks)
                with source.frame_lock:
                    source.frame = evidence_frame
                if not detections and not source.ocr_count():
                    with source.seek_lock:
                        if generation == source.generation:
                            self.end_verification(source)
                for (vision, crop), track in zip(detections, tracks, strict=True):
                    if (source.stop.is_set() or self.shutdown.is_set()
                            or generation != source.current_generation()):
                        break
                    source.ocr_started()
                    job = (source, evidence_frame, crop, dict(vision, track_id=track['id'], frame_number=frame_number), stamp,
                           media_seconds if source.kind == 'video' else None, generation, active_track_ids)
                    queued = False
                    while not self.shutdown.is_set() and not source.stop.is_set():
                        try:
                            self.ocr_jobs.put(job, timeout=.5)
                            queued = True
                            break
                        except queue.Full:
                            continue
                    if not queued:
                        source.ocr_finished()
                if self.pipeline.vision_error:
                    source.error = self.pipeline.vision_error
            except Exception as exc:
                source.error = f'ตรวจหาป้ายไม่ได้: {type(exc).__name__}: {exc}'
                # Avoid repeated heavyweight model initialization when setup is incomplete.
                source.stop.wait(3)
            finally:
                source.pending.clear()
                self.vision_jobs.task_done()

    def ocr(self):
        while not self.shutdown.is_set():
            try:
                source, frame, crop, vision, stamp, media_seconds, generation, active_track_ids = self.ocr_jobs.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                if source.stop.is_set() or generation != source.current_generation():
                    continue
                ocr_started = time.monotonic()
                result = self.pipeline.recognize(crop, vision)
                ocr_ms = (time.monotonic() - ocr_started) * 1000
                if not result:
                    source.error = self.pipeline.ocr_error
                    continue
                validation_started = time.monotonic()
                result.update(vision)
                result = postprocess_ocr(result)
                confidence = ocr_confidence(result)
                result.update(ocr_confidence=confidence,
                              ocr_confidence_status='UNAVAILABLE' if confidence is None else 'AVAILABLE',
                              normalized_ocr=normalized_ocr(result))
                if source.kind == 'video':
                    result['source_type'] = 'MP4'
                else:
                    protocol = source.uri.partition(':')[0].lower()
                    if protocol in ('rtsp', 'rtsps', 'http', 'https'):
                        result['source_type'] = protocol.upper()
                identity = (normalized(result.get('plate_number')),
                            normalized(result.get('province')).removeprefix('จังหวัด'))
                track_id = result.get('track_id')
                now = time.monotonic()
                with source.seek_lock:
                    stale = source.stop.is_set() or generation != source.generation
                    if stale:
                        self.storage.record_ocr_attempt(result, source, stamp, media_seconds, generation, stale=True)
                        continue
                    # OCR jobs arrive in capture order. After a track retires, its ID is never reused.
                    if source.registry_candidates:
                        self.end_verification(source, active_track_ids)
                    for retired in source.track_outcomes.keys() - active_track_ids:
                        del source.track_outcomes[retired]
                    for retired in source.ocr_consensus.keys() - active_track_ids:
                        del source.ocr_consensus[retired]
                    source.final_tracks.intersection_update(active_track_ids)
                    self.confirm_ocr(source, result, identity)
                    reason = display_reason(result)
                    result['ocr_consensus_status'] = (
                        'PENDING' if reason == 'OCR_CONSENSUS_PENDING' else 'UNCONFIRMED' if reason else 'CONFIRMED'
                    )
                    validation_ms = (time.monotonic() - validation_started) * 1000
                    result['ocr_confirmation'] = (None if reason else
                                                  'MULTI_FRAME' if confidence is None else 'OCR_CONFIDENCE')
                    result['ocr_attempt_id'] = self.storage.record_ocr_attempt(
                        result, source, stamp, media_seconds, generation)
                    candidate = source.registry_candidates.get(track_id)
                    if candidate:
                        previous_identity, previous_event_id = candidate
                        same_identity = previous_identity == identity
                        if same_identity and reason == 'OCR_CONSENSUS_PENDING':
                            continue
                        if same_identity and reason is None and self.storage.registry_lookup.update_verification(
                            previous_event_id, source.id, observation=result
                        ):
                            del source.registry_candidates[track_id]
                            source.final_tracks.add(track_id)
                            source.seen[('final', identity)] = now
                            continue
                        self.storage.registry_lookup.update_verification(
                            previous_event_id, source.id,
                            reason='OCR_VERIFICATION_REJECTED' if same_identity else 'OCR_IDENTITY_CHANGED')
                        del source.registry_candidates[track_id]
                    result_key = (identity, result.get('characters'), result.get('digits'),
                                  result['validation_status'], result.get('validation_reason'), reason,
                                  result['ocr_confidence_status']) if reason else ('final', identity)
                    outcomes = source.track_outcomes.setdefault(track_id, set()) if track_id is not None else None
                    if track_id in source.final_tracks and reason in (None, 'OCR_CONSENSUS_PENDING'):
                        continue
                    if outcomes is not None and result_key in outcomes:
                        continue
                    expired = [key for key, stamp_seen in source.seen.items() if now - stamp_seen >= COOLDOWN]
                    for key in expired:
                        del source.seen[key]
                    if all(identity) and result_key in source.seen:
                        if track_id is not None and reason is None:
                            source.final_tracks.add(track_id)
                        continue
                    event_id = uuid4().hex
                    lifecycle_log.info('[OCR] Processing completed event=%s source=%s elapsed_ms=%.1f',
                                       event_id, source.id, ocr_ms)
                    lifecycle_log.info(
                        '[VALIDATOR] Validation completed event=%s source=%s status=%s reason=%s elapsed_ms=%.1f',
                        event_id, source.id, result['validation_status'], reason, validation_ms)
                    saved = self.storage.save(result, frame, crop, source, stamp, media_seconds, event_id=event_id)
                    if saved.get('ocr_consensus_status') == 'PENDING' and saved.get('registration_status') == 'PENDING':
                        source.registry_candidates[track_id] = (identity, event_id)
                    if outcomes is not None:
                        outcomes.add(result_key)
                    if track_id is not None and reason is None:
                        source.final_tracks.add(track_id)
                    if all(identity):
                        source.seen[result_key] = now
                source.error = None
            except Exception as exc:
                source.error = f'OCR ไม่สำเร็จ: {type(exc).__name__}: {exc}'
            finally:
                source.ocr_finished()
                self.ocr_jobs.task_done()

    @staticmethod
    def confirm_ocr(source, result, identity):
        track_id, frame_number = result.get('track_id'), result.get('frame_number')
        if type(track_id) is not int or type(frame_number) is not int or frame_number <= 0:
            return
        if display_reason(result) != 'OCR_CONSENSUS_PENDING':
            source.ocr_consensus.pop(track_id, None)
            return
        previous, frames = source.ocr_consensus.get(track_id, (None, []))
        if frames and frame_number <= frames[-1]:
            return
        frames = (frames + [frame_number])[-CONSENSUS_FRAME_COUNT:] if previous == identity else [frame_number]
        source.ocr_consensus[track_id] = (identity, frames)
        result['ocr_consensus_frames'] = frames

    def seek(self, source, seconds):
        if source.kind != 'video':
            raise ValueError('เลื่อนเวลาได้เฉพาะวิดีโอ')
        return source.request_seek(seconds, lambda: self.end_verification(source, reason='OCR_SOURCE_SEEK'))

    def close(self):
        self.shutdown.set()
        for source in list(self.sources.values()):
            source.stop.set()
        for source in list(self.sources.values()):
            source.thread.join(timeout=6)
        self.vision_worker.join(timeout=2)
        self.ocr_worker.join(timeout=2)

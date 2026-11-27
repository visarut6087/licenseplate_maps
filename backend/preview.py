"""Latest camera frames, with bounded JPEG work shared by preview clients."""

from threading import BoundedSemaphore
import time

import cv2
from .visual_tracks import boxes_for, detections_for


PROFILES = {'low': (480, 54), 'medium': (800, 68), 'high': (1280, 78)}
ENCODERS = BoundedSemaphore(4)
STALE_MS = 3000
TRACK_MAX_AGE_MS = 500


def locate_track(frame, reference, box):
    x1, y1, x2, y2 = box
    if frame is reference:
        return box
    height, width = frame.shape[:2]
    if frame.shape != reference.shape or x2 - x1 < 8 or y2 - y1 < 5:
        return None
    if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
        return None
    radius = min(32, max(5, (x2 - x1) // 4))
    left, top = max(0, x1 - radius), max(0, y1 - radius)
    template = cv2.cvtColor(reference[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    if cv2.meanStdDev(template)[1].item() < 8:
        return None
    search = cv2.cvtColor(frame[top:min(height, y2 + radius), left:min(width, x2 + radius)], cv2.COLOR_BGR2GRAY)
    _, score, _, (dx, dy) = cv2.minMaxLoc(cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED))
    if score < .88:
        return None
    x, y = left + dx, top + dy
    return x, y, x + x2 - x1, y + y2 - y1


def draw_confidence(image, box, confidence, scale):
    x1, y1, x2, y2 = (round(coordinate * scale) for coordinate in box)
    accent = (80, 220, 130)
    cv2.rectangle(image, (x1, y1), (x2, y2), accent, 2)
    label = f'{confidence:.0%}'
    font = cv2.FONT_HERSHEY_SIMPLEX
    (width, height), baseline = cv2.getTextSize(label, font, .55, 1)
    right = min(image.shape[1] - 1, max(x2, width + 8))
    left = max(0, right - width - 8)
    label_height = height + baseline + 6
    top = max(0, y1 - label_height)
    cv2.rectangle(image, (left, top), (right, top + label_height), (20, 64, 44), -1)
    cv2.putText(image, label, (left + 4, top + height + 3), font, .55, (245, 255, 247), 1, cv2.LINE_AA)


def latest_jpeg(source, profile, after, view='live', mode=None):
    with source.preview_lock:
        overlay = source.preview_overlay
        snapshot = overlay if view == 'tracking' else source.preview_latest
        if source.stop.is_set() or source.status != 'running' or snapshot is None:
            return None
        sequence, stamp, image = snapshot
        if time.time_ns() // 1_000_000 - stamp > STALE_MS:
            return None
        if sequence <= after:
            return ()
        matching = overlay is not None and overlay[0] == sequence
        tracks = source.preview_tracks
        tracked = bool(tracks and overlay and 0 <= stamp - overlay[1] <= TRACK_MAX_AGE_MS)
        session = source.preview_start_after
        detection = (*overlay[:2], *tracks) if overlay and tracks and overlay[0] <= sequence else None
        if mode is not None and view == 'tracking':
            if detection is None:
                return None
            image = detection[2]
        elif tracked and view == 'tracking':
            image = tracks[0]
        elif mode is None and matching and not tracked:
            image = overlay[2]
        cache_key = (profile, 'raw' if mode is not None else view)
        version = (sequence, overlay[0] if mode is None and (matching or tracked) else None)
        cached = source.preview_cache.get(cache_key)
        data = cached[1] if cached and cached[0] == version else None
        if data is None and (cache_key in source.preview_encoding or not ENCODERS.acquire(blocking=False)):
            return ()
        if data is None:
            source.preview_encoding.add(cache_key)

    if data is None:
        data = encode_preview(source, cache_key, version, image, profile, tracks if tracked and mode is None else None)
        if data is None:
            return None
    if mode is None:
        return sequence, stamp, data

    state, boxes = 'OFF' if mode == 'off' else 'NO DETECTION', []
    if detection and mode != 'off':
        if mode == 'smooth' and view == 'live':
            try:
                state, boxes = source.visual_tracker.track((sequence, stamp, image), detection, session)
            except cv2.error:
                state = 'LOST'
        elif matching:
            boxes = boxes_for(detections_for(image, detection[3]), image)
            state = 'DETECTED' if boxes else 'NO DETECTION'
    with source.preview_lock:
        if source.preview_start_after != session or source.status != 'running' or source.stop.is_set():
            return None
    metadata = dict(source_id=source.id, sequence=sequence, timestamp=stamp, session=session,
                    mode=mode, view=view, state=state, boxes=boxes)
    if boxes and detection:
        metadata.update(detection_sequence=detection[0], detection_timestamp=detection[1])
    return sequence, stamp, data, metadata


def encode_preview(source, cache_key, version, image, profile, tracks):
    try:
        width, quality = PROFILES[profile]
        scale = min(1, width / max(image.shape[:2]))
        located = []
        if tracks:
            reference, detections = tracks
            for track in detections:
                box = locate_track(image, reference, track['box'])
                if box is not None:
                    located.append((box, track['confidence']))
        if scale < 1:
            image = cv2.resize(image, (max(1, round(image.shape[1] * scale)),
                                       max(1, round(image.shape[0] * scale))), interpolation=cv2.INTER_AREA)
        elif located:
            image = image.copy()
        for box, confidence in located:
            draw_confidence(image, box, confidence, scale)
        ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok:
            return None
        data = encoded.tobytes()
        with source.preview_lock:
            source.preview_cache[cache_key] = (version, data)
        return data
    finally:
        with source.preview_lock:
            source.preview_encoding.remove(cache_key)
        ENCODERS.release()

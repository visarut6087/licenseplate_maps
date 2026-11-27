"""Preview-only visual tracking seeded with immutable YOLO detections."""

from threading import Lock

import cv2


MAX_TRACKS = 12
MAX_AGE_MS = 750


def follow(frame, reference, box, previous):
    x1, y1, x2, y2 = box
    if frame.shape != reference.shape or x2 - x1 < 8 or y2 - y1 < 5:
        return None
    height, width = frame.shape[:2]
    radius = min(32, max(5, (x2 - x1) // 4))
    left, top = max(0, previous[0] - radius), max(0, previous[1] - radius)
    template = cv2.cvtColor(reference[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    if cv2.meanStdDev(template)[1].item() < 8:
        return None
    search = cv2.cvtColor(frame[top:min(height, previous[3] + radius),
                                left:min(width, previous[2] + radius)], cv2.COLOR_BGR2GRAY)
    _, score, _, (dx, dy) = cv2.minMaxLoc(cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED))
    if score < .88:
        return None
    x, y = left + dx, top + dy
    return x, y, x + x2 - x1, y + y2 - y1


def detections_for(image, tracks):
    height, width = image.shape[:2]
    detections = []
    for track in tracks[:MAX_TRACKS]:
        x1, y1, x2, y2 = track['box']
        box = (max(0, x1), max(0, y1), min(width, x2), min(height, y2))
        if box[0] < box[2] and box[1] < box[3]:
            detections.append((track, box))
    return detections


def boxes_for(detections, image):
    height, width = image.shape[:2]
    return [{'id': track['id'], 'box': [round(x1 / width, 6), round(y1 / height, 6),
                                        round(x2 / width, 6), round(y2 / height, 6)],
             'confidence': track['confidence']} for track, (x1, y1, x2, y2) in detections]


class VisualTracker:
    def __init__(self):
        self.lock = Lock()
        self.session = -1
        self.anchor = 0
        self.sequence = 0
        self.positions = {}
        self.result = ('NO DETECTION', [])

    def track(self, snapshot, detection, session):
        sequence, stamp, image = snapshot
        first, detected_at, reference, tracks = detection
        if not self.lock.acquire(blocking=False):
            return 'NO DETECTION', []
        try:
            if session < self.session or (session == self.session and sequence < self.sequence):
                return 'NO DETECTION', []
            if session != self.session or first > self.anchor:
                self.positions = dict((track['id'], box) for track, box in detections_for(reference, tracks))
                self.session, self.anchor, self.sequence = session, first, 0
            if sequence == self.sequence:
                return self.result
            predicted = []
            if stamp - detected_at <= MAX_AGE_MS:
                for track, box in detections_for(reference, tracks):
                    previous = self.positions.get(track['id'])
                    if previous is None:
                        continue
                    match = box if sequence == first else follow(image, reference, box, previous)
                    if match is not None:
                        predicted.append((track, match))
            self.positions = {track['id']: box for track, box in predicted}
            self.sequence = sequence
            state = 'DETECTED' if predicted and sequence == first else 'TRACKED' if predicted else 'LOST' if tracks else 'NO DETECTION'
            self.result = state, boxes_for(predicted, image)
            return self.result
        finally:
            self.lock.release()

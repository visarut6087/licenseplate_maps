import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import cv2
import numpy as np
from fastapi.testclient import TestClient

import backend.app as app_module
from backend import preview
from backend.sources import Source
from backend.storage import Storage


def test_preview_reuses_encodes_and_ignores_old_overlays(monkeypatch):
    source = Source('camera', 'unused', 'camera')
    source.status = 'running'
    stamp = time.time_ns() // 1_000_000
    frame = np.full((720, 1280, 3), 200, dtype=np.uint8)
    source.preview_latest = (2, stamp, frame)
    source.preview_overlay = (1, stamp, np.zeros_like(frame))
    original = cv2.imencode
    entered, resume = Event(), Event()
    calls = []

    def encode(*args):
        calls.append(True)
        entered.set()
        assert resume.wait(5)
        return original(*args)

    monkeypatch.setattr(preview.cv2, 'imencode', encode)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(preview.latest_jpeg, source, 'low', 0)
        assert entered.wait(5)
        try:
            assert preview.latest_jpeg(source, 'low', 0) == ()
        finally:
            resume.set()
        sequence, timestamp, data = first.result()
    assert (sequence, timestamp) == (2, stamp)
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    assert image.shape[:2] == (270, 480)
    assert image.mean() > 190
    assert preview.latest_jpeg(source, 'low', 2) == ()
    assert preview.latest_jpeg(source, 'low', 0)[2] == data
    assert len(calls) == 1
    assert preview.latest_jpeg(source, 'low', 0, 'tracking')[0] == 1

    source.preview_overlay = (2, stamp, np.zeros_like(frame))
    annotated = preview.latest_jpeg(source, 'low', 0)[2]
    assert cv2.imdecode(np.frombuffer(annotated, np.uint8), cv2.IMREAD_COLOR).mean() < 5
    source.preview_latest = (3, stamp - 10_000, frame)
    assert preview.latest_jpeg(source, 'low', 2) is None


def test_live_preview_places_percentage_over_matched_plate(monkeypatch):
    source = Source('camera', 'unused', 'camera')
    source.status = 'running'
    stamp = time.time_ns() // 1_000_000
    reference = np.zeros((120, 180, 3), dtype=np.uint8)
    plate = np.random.default_rng(8).integers(30, 230, (20, 40, 3), dtype=np.uint8)
    reference[50:70, 70:110] = plate
    current = np.zeros_like(reference)
    current[53:73, 76:116] = plate
    source.preview_latest = (2, stamp, current)
    source.preview_overlay = (1, stamp - 100, reference)
    source.preview_tracks = (reference, [{'box': [70, 50, 110, 70], 'confidence': .923}])
    original = cv2.putText
    labels = []

    def record(image, label, origin, *args):
        labels.append((label, origin))
        return original(image, label, origin, *args)

    monkeypatch.setattr(preview.cv2, 'putText', record)
    assert preview.latest_jpeg(source, 'low', 0)[0] == 2
    assert labels[0][0] == '92%'
    x, y = labels[0][1]
    assert 76 <= x < 116 and y < 53
    assert np.all(current[53:73, 76:116] == plate)

    source.preview_latest = (3, stamp, np.zeros_like(current))
    assert preview.latest_jpeg(source, 'low', 2)[0] == 3
    assert len(labels) == 1


def test_preview_api_headers_and_legacy_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, 'Storage', lambda: Storage(tmp_path / 'results'))
    monkeypatch.setattr(app_module, 'UPLOADS', tmp_path / 'uploads')
    source = Source('camera', 'unused', 'camera')
    source.frame = np.zeros((10, 10, 3), dtype=np.uint8)
    monkeypatch.setattr(app_module, 'get_source', lambda source_id: source)
    with TestClient(app_module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        path = '/api/sources/' + source.id
        assert client.get(path + '/preview').status_code == 503
        assert client.get(path + '/frame').status_code == 200
        source.status = 'running'
        source.preview_latest = (1, time.time_ns() // 1_000_000, source.frame)
        response = client.get(path + '/preview?profile=high', headers={'Origin': 'http://127.0.0.1:5173'})
        assert response.status_code == 200
        assert response.headers['x-frame-sequence'] == '1'
        assert response.headers['cache-control'] == 'no-store'
        assert 'X-Frame-Timestamp' in response.headers['access-control-expose-headers']
        raw = client.get(path + '/preview?overlay=off', headers={'Origin': 'http://127.0.0.1:5173'})
        assert raw.status_code == 200
        assert 'X-Preview-Overlay' in raw.headers['access-control-expose-headers']
        assert json.loads(raw.headers['X-Preview-Overlay']) == {
            'source_id': source.id, 'sequence': 1, 'timestamp': source.preview_latest[1],
            'session': 0, 'mode': 'off', 'view': 'live', 'state': 'OFF', 'boxes': [],
        }
        assert client.get(path + '/preview?after=1').status_code == 204
        assert client.get(path + '/preview?profile=unknown').status_code == 422
        source.stop.set()
        assert client.get(path + '/preview').status_code == 503


def test_overlay_modes_and_loss_preserve_raw_jpeg():
    source = Source('camera', 'unused', 'camera')
    source.status = 'running'
    stamp = time.time_ns() // 1_000_000
    reference = np.zeros((120, 180, 3), dtype=np.uint8)
    plate = np.random.default_rng(16).integers(30, 230, (20, 40, 3), dtype=np.uint8)
    reference[50:70, 70:110] = plate
    reference[20:40, 20:60] = plate[::-1]
    tracks = [{'id': 3, 'box': [70, 50, 110, 70], 'confidence': .92},
              {'id': 7, 'box': [20, 20, 60, 40], 'confidence': .84}]
    source.preview_latest = (1, stamp, reference)
    source.preview_overlay = (1, stamp, reference)
    source.preview_tracks = (reference, tracks)
    exact = preview.latest_jpeg(source, 'low', 0, mode='detection')
    assert exact[3]['state'] == 'DETECTED' and len(exact[3]['boxes']) == 2
    assert preview.latest_jpeg(source, 'low', 0, mode='off')[2] is exact[2]

    current = np.zeros_like(reference)
    current[53:73, 76:116] = plate
    current[22:42, 22:62] = plate[::-1]
    source.preview_latest = (2, stamp + 100, current)
    tracked = preview.latest_jpeg(source, 'low', 0, mode='smooth')
    assert tracked[3]['state'] == 'TRACKED'
    assert [(box['id'], box['confidence']) for box in tracked[3]['boxes']] == [(3, .92), (7, .84)]
    assert round(tracked[3]['boxes'][0]['box'][0] * 180) == 76
    assert preview.latest_jpeg(source, 'low', 0, mode='detection')[3]['boxes'] == []
    assert preview.latest_jpeg(source, 'low', 0, 'tracking', 'detection')[3]['detection_sequence'] == 1

    source.preview_latest = (3, stamp + 200, np.zeros_like(current))
    assert preview.latest_jpeg(source, 'low', 0, mode='smooth')[3]['state'] == 'LOST'
    source.preview_latest = (4, stamp + 300, current)
    assert preview.latest_jpeg(source, 'low', 0, mode='smooth')[3]['boxes'] == []
    source.preview_start_after = 4
    source.preview_latest = (5, stamp + 400, current)
    source.preview_overlay = (5, stamp + 400, current)
    source.preview_tracks = (current, [{'id': 3, 'box': [76, 53, 116, 73], 'confidence': .9}])
    reconnected = preview.latest_jpeg(source, 'low', 0, mode='smooth')[3]
    assert reconnected['session'] == 4 and reconnected['state'] == 'DETECTED'

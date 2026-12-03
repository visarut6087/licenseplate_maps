import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree
from zipfile import ZipFile

import cv2
import numpy as np
import pytest
from PIL import Image
from fastapi.testclient import TestClient

from backend.history_csv import BACKUP_DIR, UNIFIED_FIELDS, audit_history
from backend.pipeline import Pipeline, parse_ocr
import backend.storage as storage_module
from backend.storage import Storage


def test_evidence_pair_and_order_survive_restart(tmp_path):
    storage = Storage(tmp_path)
    frame = np.zeros((80, 120, 3), dtype=np.uint8)
    frame[20:40, 30:70] = [20, 100, 240]
    crop = Image.fromarray(cv2.cvtColor(frame[20:40, 30:70], cv2.COLOR_BGR2RGB))
    data = dict(plate_number='กข1234', digits='1234', province='กรุงเทพมหานคร',
                vehicle_type='รถยนต', vehicle_probability=.9, box=[30, 20, 70, 40])
    source = SimpleNamespace(id='camera1', name='ทางเข้า', kind='camera')
    first = storage.save(data, frame, crop, source, '2026-11-17T10:00:00+07:00')
    storage = Storage(tmp_path)
    first_partition = tmp_path / '2026-11-17.csv'
    first_modified = first_partition.stat().st_mtime_ns
    second = storage.save(data, frame, crop, source, '2026-11-18T10:00:00+07:00')
    assert second['order'] > first['order']
    assert json.loads((tmp_path / first['json_file']).read_text(encoding='utf-8')) == first
    assert Image.open(tmp_path / first['full_image']).size == (120, 80)
    assert Image.open(tmp_path / first['crop_image']).size == (40, 20)
    rows = list(csv.DictReader(io.StringIO((tmp_path / 'all.csv').read_text(encoding='utf-8-sig'))))
    assert [r['event_id'] for r in rows] == [first['id'], second['id']]
    daily = list(csv.DictReader(io.StringIO((tmp_path / '2026-11-17.csv').read_text(encoding='utf-8-sig'))))
    assert len(daily) == 1 and daily[0]['owner_name'] == daily[0]['unit_name'] == ''
    assert tuple(rows[0]) == tuple(daily[0]) == UNIFIED_FIELDS
    assert daily[0]['plate_number'] == 'กข1234' and daily[0]['province'] == 'กรุงเทพมหานคร'
    assert daily[0]['vehicle_type'] == 'รถยนต' and daily[0]['source_name'] == 'ทางเข้า'
    assert daily[0]['full_path'] == first['full_image']
    assert first_partition.stat().st_mtime_ns == first_modified
    assert not (tmp_path / 'summary.csv').exists()
    assert not list(tmp_path.glob('*/plates.csv'))


def test_migration_recovers_after_partial_publication_and_preserves_legacy_columns(tmp_path, monkeypatch):
    storage = Storage(tmp_path)
    source = SimpleNamespace(id='camera1', name='ทางเข้า', kind='camera')
    event = storage.save({'plate_number': 'กข1234', 'province': 'กรุงเทพมหานคร', 'vehicle_type': 'รถยนต์'},
                         np.zeros((24, 24, 3), dtype=np.uint8), Image.new('RGB', (8, 8)), source,
                         '2026-11-17T10:00:00+07:00')
    with storage.connect() as db:
        db.execute('DELETE FROM csv_migration')
    original = tmp_path / 'summary.csv'
    summary = f"ลำดับ / เวลา,ทะเบียน / จังหวัด,ประเภทรถ,แหล่งภาพ,archive_note\n" \
              f"#1 | {event['detected_at']},กข1234 | กรุงเทพมหานคร,รถยนต์,ทางเข้า,=1+2\n"
    original.write_text(summary, encoding='utf-8-sig')
    daily = tmp_path / '2026-11-17.csv'
    legacy_daily = tmp_path / '2026-11-17' / 'plates.csv'
    legacy_daily.write_text(storage.csv_text(), encoding='utf-8-sig')
    legacy = {path: path.read_bytes() for path in (original, legacy_daily)}
    write_snapshot = storage_module.write_snapshot

    def locked(path, content):
        if path == daily:
            raise PermissionError('simulated locked CSV')
        return write_snapshot(path, content)

    with monkeypatch.context() as patch:
        patch.setattr(storage_module, 'write_snapshot', locked)
        interrupted = Storage(tmp_path)
        assert interrupted.failed_exports
        assert all(path.read_bytes() == content for path, content in legacy.items())
    migrated = Storage(tmp_path)
    assert not migrated.failed_exports
    assert all(not path.exists() for path in legacy)
    backup = tmp_path / BACKUP_DIR
    assert all((backup / path.relative_to(tmp_path)).read_bytes() == content for path, content in legacy.items())
    with daily.open(encoding='utf-8-sig', newline='') as handle:
        row, = csv.DictReader(handle)
    assert row['archive_note'] == "'=1+2"
    assert row['event_id'] == event['id'] and row['json_path'] == event['json_file']
    assert not audit_history(migrated)['issues']
    report = json.loads((backup / 'migration-report.json').read_text(encoding='utf-8'))
    assert report['sqlite_events_before'] == report['unified_events_after'] == 1
    original_daily = daily.read_bytes()
    Storage(tmp_path)
    assert daily.read_bytes() == original_daily
    assert all((backup / path.relative_to(tmp_path)).read_bytes() == content for path, content in legacy.items())
    daily.write_bytes(original_daily.replace(b'REVIEW', b'API_ERROR', 1))
    issues = audit_history(migrated)['issues']
    assert any(issue['kind'] == 'FIELD_MISMATCH' for issue in issues)
    assert any(issue['kind'] == 'PARTITION_MISMATCH' for issue in issues)
    Storage(tmp_path)
    assert daily.read_bytes() == original_daily


def test_ocr_rejects_prose_and_supports_fenced_json():
    with pytest.raises(ValueError):
        parse_ocr('อ่านไม่ได้')
    result = parse_ocr('```json\n{"plate_number":"กข1234", "province":"กรุงเทพมหานคร"}\n```')
    assert result['digits'] == '1234'
    assert parse_ocr('{"plate_number":"1กข 1234"}')['digits'] == '1234'
    markdown = '**Plate Number:** กก 1234\n**Characters:** กก\n**Digits:** 1234\n**Province:** กรุงเทพมหานคร'
    parsed = parse_ocr(markdown)
    assert parsed['plate_number'] == 'กก 1234'
    assert parsed['province'] == 'กรุงเทพมหานคร'
    misplaced = parse_ocr('{"plate_number":"2ขย5548", "characters":"กรุงเทพมหานคร"}')
    assert misplaced['province'] == 'กรุงเทพมหานคร'


def test_model_status_reports_artifacts_without_loading(tmp_path, monkeypatch):
    import backend.pipeline as module
    (tmp_path / 'weights').mkdir()
    (tmp_path / 'classify').mkdir()
    (tmp_path / 'ocr').mkdir()
    (tmp_path / 'weights/detector.pt').touch()
    (tmp_path / 'classify/classify.pt').touch()
    (tmp_path / 'ocr/adapter_config.json').touch()
    monkeypatch.setattr(module, 'MODEL', tmp_path)
    monkeypatch.setattr(module, 'BASE_MODEL', str(tmp_path / 'ocr-base'))
    status = Pipeline().status()
    assert status['ready'] is False
    assert status['artifacts']['detector'] is True
    assert status['artifacts']['classifier'] is True
    assert status['artifacts']['ocr_base_model'] is False
    assert status['artifacts']['ocr_adapter_config'] is True
    assert status['artifacts']['ocr_adapter_weights'] is False


def test_api_and_path_guard(tmp_path, monkeypatch):
    import backend.app as module
    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')
    monkeypatch.setattr(module, 'Storage', lambda: Storage(tmp_path / 'results'))
    with TestClient(module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        assert client.get('/api/health').json()['status'] == 'ok'
        assert client.get('/api/events').json() == []
        assert client.post('/api/cameras', json={'name':'test','url':'file:///secret'}).status_code == 422
        assert client.post('/api/cameras', json={'name':'test','url':'http://127.0.0.1/'}).status_code == 422
        assert client.post('/api/cameras', json={'name':'test','url':'http://169.254.169.254/'}).status_code == 422
        assert client.post('/api/videos', files={'file':('x.mp4', b'', 'video/mp4')}).status_code == 422
        assert client.post('/api/videos', files={'file':('x.exe', b'xx')}).status_code == 422
        assert client.post('/api/videos', files={'file':('x.mp4', b'not an MP4', 'video/mp4')}).status_code == 422
        assert client.get('/api/sources/nope/frame').status_code == 404
        assert client.post('/api/sources/nope/seek', json={'seconds': 10}).status_code == 404
        assert client.get('/api/results/index.sqlite3').status_code == 404
        assert client.get('/api/results/..%2F..%2FREADME.md').status_code == 404
        assert client.get('/api/export.csv').content.startswith(b'\xef\xbb\xbf')
        assert client.get('/api/health').headers['x-frame-options'] == 'SAMEORIGIN'


def test_video_upload_limits_request_and_file_bytes(tmp_path, monkeypatch):
    import backend.app as module

    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')
    monkeypatch.setattr(module, 'Storage', lambda: Storage(tmp_path / 'results'))
    monkeypatch.setattr(module, 'MAX_UPLOAD', 128)
    header = b'\x00\x00\x00\x10ftypisom\x00\x00\x00\x00'
    with TestClient(module.app, base_url='http://localhost', client=('127.0.0.1', 50000)) as client:
        def accept_source(_name, path, kind):
            assert kind == 'video'
            assert Path(path).read_bytes() == header
            return SimpleNamespace(public=lambda: {'kind': kind})

        monkeypatch.setattr(module.app.state.manager, 'add', accept_source)
        assert client.post('/api/videos', files={'file': ('test.mp4', header)}).status_code == 201
        assert client.post('/api/videos', files={'file': ('test.mp4', header + b'Z' * 130)}).status_code == 413
        assert client.post('/api/videos', content=b'', headers={
            'Content-Type': 'multipart/form-data; boundary=upload', 'Content-Length': '999999',
        }).status_code == 413
        assert client.post('/api/videos', content=iter([
            b'--upload\r\nContent-Disposition: form-data; name="file"; filename="test.mp4"\r\n\r\n',
            header + b'Z' * 70000, b'\r\n--upload--\r\n',
        ]), headers={'Content-Type': 'multipart/form-data; boundary=upload'}).status_code == 413
        assert client.post('/api/videos', files=[('file', ('test.mp4', header)),
                                                 ('file', ('second.mp4', header))]).status_code == 422
    assert len(list((tmp_path / 'uploads').iterdir())) == 1


def test_xlsx_export_matches_csv_and_preserves_text(tmp_path, monkeypatch):
    import backend.app as module

    storage = Storage(tmp_path / 'results')
    monkeypatch.setattr(module, 'Storage', lambda: storage)
    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')
    with storage.connect() as db:
        events = [
            dict(order=1, plate_number='0012', digits='0012', source_name='=1+1', province='กรุงเทพมหานคร'),
            dict(order=2, plate_number='กข 23', digits='23', vehicle_probability=0.9, media_seconds=12.5),
        ]
        for day, event in zip(('2026-11-17', '2026-11-18'), events):
            db.execute('INSERT INTO events(id, day, payload) VALUES (?, ?, ?)',
                       (str(event['order']), day, json.dumps(event)))

    def read_rows(response):
        with ZipFile(io.BytesIO(response.content)) as workbook:
            root = ElementTree.fromstring(workbook.read('xl/worksheets/sheet1.xml'))
        assert root.find('.//{*}f') is None
        rows = []
        for row in root.findall('.//{*}sheetData/{*}row'):
            cells = {cell.attrib['r'].rstrip('0123456789'): cell.findtext('{*}is/{*}t') or cell.findtext('{*}v', '')
                     for cell in row}
            rows.append([cells.get(chr(65 + column), '') for column in range(len(storage.fields))])
        return rows

    with TestClient(module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        for query, count in [('', 2), ('?day=2026-11-17', 1), ('?day=2026-11-19', 0)]:
            xlsx = client.get('/api/export.xlsx' + query)
            csv_file = client.get('/api/export.csv' + query)
            assert xlsx.status_code == 200
            assert xlsx.headers['content-type'] == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            assert xlsx.headers['content-disposition'] == 'attachment; filename="plates.xlsx"'
            rows = read_rows(xlsx)
            expected_csv = [row.copy() for row in rows]
            if count:
                source_column = rows[0].index('source_name')
                assert rows[1][source_column] == '=1+1'
                expected_csv[1][source_column] = "'=1+1"
            assert expected_csv == list(csv.reader(io.StringIO(csv_file.content.decode('utf-8-sig'))))
            assert len(rows) == count + 1
        assert client.get('/api/export.xlsx?day=invalid').status_code == 422


def test_pipeline_order_full_frame_and_crop():
    torch = pytest.importorskip('torch')
    calls = []
    pipeline = Pipeline()
    pipeline.ready = pipeline.vision_ready = pipeline.ocr_ready = True
    pipeline.torch, pipeline.device = torch, 'cpu'
    pipeline.classifier_names = {0:'รถยนต',1:'รถจักรยานยนต'}
    boxes = SimpleNamespace(xyxy=torch.tensor([[30, 20, 70, 40]]), conf=torch.tensor([.95]))
    class Boxes:
        xyxy, conf = boxes.xyxy, boxes.conf
        def __len__(self):
            return 1
    class Detector:
        def predict(self, image, **kwargs):
            calls.append('detect')
            assert image.shape == (80, 120, 3)
            from backend.config import YOLO_CONF
            assert kwargs['conf'] == pytest.approx(YOLO_CONF)
            return [SimpleNamespace(boxes=Boxes())]
    pipeline.detector = Detector()
    class ClassifyBoxes:
        cls, conf = torch.tensor([0.]), torch.tensor([.88])
        def __len__(self):
            return 1
    class Classifier:
        def __call__(self, patch):
            calls.append('classify')
            assert patch.shape[2] == 3
            return [SimpleNamespace(boxes=ClassifyBoxes())]
    pipeline.classifier = Classifier()
    class Inputs(dict):
        input_ids = torch.zeros(1, 3, dtype=torch.long)
        def to(self, device):
            return self
    class Processor:
        def apply_chat_template(self, messages, **kwargs):
            calls.append('ocr')
            image = messages[0]['content'][0]['image']
            assert image.size == (40, 20)
            return Inputs()
        def batch_decode(self, *args, **kwargs):
            return ['{"plate_number":"กข1234", "digits":"1234", "province":"กรุงเทพมหานคร"}']
    pipeline.processor = Processor()
    pipeline.ocr = SimpleNamespace(generate=lambda **kwargs: torch.zeros(1, 10, dtype=torch.long))
    result = pipeline.run(np.zeros((80, 120, 3), dtype=np.uint8))
    assert calls == ['detect', 'classify', 'ocr']
    assert result[0][0]['box'] == [30, 20, 70, 40]
    assert result[0][0]['vehicle_type'] == 'Car'
    assert result[0][0]['classifier_vehicle_label'] == 'รถยนต'
    calls.clear()
    class EmptyDetector:
        def predict(self, *args, **kwargs):
            calls.append('detect')
            return [SimpleNamespace(boxes=None)]
    pipeline.detector = EmptyDetector()
    assert pipeline.run(np.zeros((80, 120, 3), dtype=np.uint8)) == []
    assert calls == ['detect']


def test_mp4_capture_worker_and_evidence(tmp_path):
    import time
    from backend.sources import Manager
    filename = str(tmp_path / 'test.mp4')
    writer = cv2.VideoWriter(filename, cv2.VideoWriter_fourcc(*'mp4v'), 10, (120, 80))
    assert writer.isOpened()
    for _ in range(4):
        writer.write(np.full((80, 120, 3), 100, dtype=np.uint8))
    writer.release()
    class StubPipeline:
        vision_error = ocr_error = None
        def detect(self, frame):
            return [(dict(vehicle_type='รถยนต', vehicle_probability=.9, box=[10, 10, 50, 30]),
                     Image.fromarray(cv2.cvtColor(frame[10:30, 10:50], cv2.COLOR_BGR2RGB)))]
        def recognize(self, crop, classification=None):
            time.sleep(.1)
            assert crop.size == (40, 20)
            return dict(plate_number='ทด1234', digits='1234', province='กรุงเทพมหานคร')
    storage = Storage(tmp_path / 'results')
    manager = Manager(StubPipeline(), storage)
    try:
        source = manager.add('test.mp4', filename, 'video')
        deadline = time.monotonic() + 8
        while source.status not in ('finished', 'error') and time.monotonic() < deadline:
            time.sleep(.05)
        assert source.status == 'finished', source.error
        events = storage.list()
        assert len(events) == 1
        assert events[0]['source_id'] == source.id
        assert events[0]['source_kind'] == 'video'
        assert events[0]['media_seconds'] is not None
        assert source.jpeg().startswith(b'\xff\xd8')
        assert source.ocr_count() == 0
        full = cv2.imread(str(tmp_path / 'results' / events[0]['full_image']))
        saved_crop = cv2.imread(str(tmp_path / 'results' / events[0]['crop_image']))
        assert full.shape[:2] == (80, 120)
        assert saved_crop.shape[:2] == (20, 40)
        assert source.duration_seconds > 0
        assert manager.seek(source, .2) == pytest.approx(.2)
        assert source.current_generation() == 1
        deadline = time.monotonic() + 8
        while source.status != 'finished' and time.monotonic() < deadline:
            time.sleep(.05)
        assert source.status == 'finished', source.error
        assert source.media_seconds >= .19
    finally:
        manager.close()


def test_seek_discards_ocr_result_from_old_video_position(tmp_path):
    import threading
    from backend.sources import Manager, Source

    started, release = threading.Event(), threading.Event()

    class SlowOCR:
        vision_error = ocr_error = None

        def recognize(self, crop, classification=None):
            started.set()
            assert release.wait(3)
            return dict(plate_number='กก1234', digits='1234', province='กรุงเทพมหานคร')

    storage = Storage(tmp_path / 'results')
    manager = Manager(SlowOCR(), storage)
    source = Source('test.mp4', 'unused.mp4', 'video')
    frame = np.zeros((80, 120, 3), dtype=np.uint8)
    crop = Image.fromarray(np.zeros((20, 40, 3), dtype=np.uint8))
    vision = dict(vehicle_type='รถยนต์', vehicle_probability=.9, box=[10, 10, 50, 30])
    source.ocr_started()
    manager.ocr_jobs.put((source, frame, crop, vision, '2026-11-17T10:00:00+07:00', 0.0, 0, frozenset()))
    try:
        assert started.wait(3)
        source.request_seek(20)
        release.set()
        manager.ocr_jobs.join()
        assert storage.list() == []
        assert source.ocr_count() == 0
    finally:
        release.set()
        manager.close()


def test_tracking_ids_are_isolated_and_boxes_are_drawn():
    from backend.sources import Source

    source = Source('camera', 'rtsp://example', 'camera')
    first = source.update_tracks([{'box': [10, 10, 50, 30], 'detector_probability': .91}])
    second = source.update_tracks([{'box': [12, 10, 52, 30], 'detector_probability': .88}])
    third = source.update_tracks([{'box': [70, 40, 110, 70], 'detector_probability': .80}])
    assert first[0]['id'] == second[0]['id']
    assert third[0]['id'] != first[0]['id']
    annotated = source.annotate(np.zeros((80, 120, 3), dtype=np.uint8))
    assert annotated.sum() > 0

import csv
import json
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from backend.pipeline import Pipeline, parse_ocr
from backend.ocr_logging import display_reason
from backend.ocr_postprocessing import postprocess_ocr
from backend.sources import Manager, Source
from backend.storage import Storage
from backend.thai_plate import PROVINCES, validate_plate


def classification(choices):
    def tensor(values):
        return SimpleNamespace(cpu=lambda: SimpleNamespace(tolist=lambda: list(values)))
    if not choices:
        return None
    labels, confidence = zip(*choices)
    return SimpleNamespace(cls=tensor(labels), conf=tensor(confidence))


@pytest.mark.parametrize(('choices', 'kind', 'reason'), [
    ([(0, .93)], 'รถยนต', None),
    ([(1, .91)], 'รถจักรยานยนต', None),
    ([], '', 'NO_CLASSIFICATION'),
    ([(0, .42)], '', 'LOW_CLASSIFICATION_CONFIDENCE'),
    ([(0, .93), (1, .90)], '', 'AMBIGUOUS_CLASSIFICATION'),
])
def test_vehicle_type_is_model_first(choices, kind, reason):
    pipeline = Pipeline()
    pipeline.classifier_names = {0: 'รถยนต', 1: 'รถจักรยานยนต'}
    result = pipeline.classify_vehicle(classification(choices))
    assert result['vehicle_type'] == (kind or 'Unknown') and result['classification_reason'] == reason
    assert result['vehicle_type_source'] == ('model' if kind else None)
    assert result['classification_confidence'] == (choices[0][1] if choices else None)
    assert len(result['classification_candidates']) == len(choices)
    if reason:
        assert validate_plate(result)['validation_reason'] == reason


@pytest.mark.parametrize(('vehicle', 'plate', 'province', 'digits', 'status', 'reason'), [
    (0, 'กข 4321', 'กรุงเทพมหานคร', '4321', 'VALID', None),
    (0, '๑กข๑๒๓๔', 'จังหวัดเชียงใหม่', '1234', 'VALID', None),
    (1, '2กง\nเบตง\n32', 'เบตง', '32', 'VALID', None),
    (0, '2กง\nเชียงใหม่\n32', 'เชียงใหม่', '32', 'REVIEW', 'VEHICLE_PLATE_FORMAT_MISMATCH'),
    (1, 'กง32', 'เชียงใหม่', '32', 'REVIEW', 'VEHICLE_PLATE_FORMAT_MISMATCH'),
    (0, 'กง32', '', '32', 'REVIEW', 'MISSING_PROVINCE'),
    (0, 'กง32', 'ผิดจังหวัด', '32', 'REVIEW', 'UNRECOGNIZED_PROVINCE'),
    (0, 'กง★32', 'เชียงใหม่', '32', 'INVALID', 'INVALID_CHARACTERS'),
    (0, 'กง32', 'เชียงใหม่', '33', 'REVIEW', 'AMBIGUOUS_OCR'),
    (0, 'ป้ายพิเศษ 123', 'เชียงใหม่', '123', 'REVIEW', 'UNSUPPORTED_PLATE_FORMAT'),
    (None, 'กง32', 'เชียงใหม่', '32', 'REVIEW', 'UNKNOWN_VEHICLE'),
])
def test_thai_validation_preserves_model_and_ocr(vehicle, plate, province, digits, status, reason):
    event = dict(vehicle_type='test' if vehicle is not None else '', classification_class_id=vehicle,
                 plate_number=plate, province=province, digits=digits, raw_text='original')
    original = event.copy()
    assert len(PROVINCES) == 77
    result = validate_plate(event)
    assert (result['validation_status'], result['validation_reason']) == (status, reason)
    assert event == original


def test_ocr_worker_persists_invalid_and_review(tmp_path):
    values = iter([
        dict(plate_number='กง★32', digits='32', province='เชียงใหม่', raw_text='invalid'),
        dict(plate_number='กง33', digits='33', province='', raw_text='review'),
    ])
    storage = Storage(tmp_path)
    manager = Manager(SimpleNamespace(recognize=lambda _crop, _classification: next(values)), storage)
    source = Source('test', 'rtsp://example.invalid', 'camera')
    frame = np.zeros((16, 16, 3), dtype=np.uint8)
    crop = Image.new('RGB', (8, 8))
    try:
        for _ in range(2):
            source.ocr_started()
            manager.ocr_jobs.put((source, frame, crop, dict(vehicle_type='รถยนต', classification_class_id=0,
                                                          classification_confidence=.95),
                                  '2026-11-20T12:00:00+07:00', None, 0, frozenset()))
        manager.ocr_jobs.join()
        recent = storage.list()
        assert [event['validation_status'] for event in recent] == ['REVIEW', 'INVALID']
        assert [event['vehicle_type'] for event in recent] == ['Car', 'Unknown']
        assert all(event['classifier_vehicle_label'] == 'รถยนต' and event['source_type'] == 'RTSP' for event in recent)
    finally:
        manager.close()


def test_ocr_worker_keeps_unreadable_output_and_suppresses_repeated_track_outcomes(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from backend import sources

    raw = iter([
        'อ่านไม่ได้ {invalid JSON}',
        'อ่านไม่ได้',
        '{"province":"กรุงเทพมหานคร"}',
        '{"plate_number":"กข1234","digits":"1234","province":"กรุงเทพมหานคร","ocr_confidence":0.99}',
        '{"plate_number":"กข 1234","digits":"1234","province":"กรุงเทพมหานคร"}',
        '{"plate_number":"กข1234","digits":"1234","province":"กรุงเทพมหานคร"}',
    ])
    pipeline = Pipeline()
    pipeline.load_ocr = lambda: None
    inputs = type('Inputs', (dict,), {
        'input_ids': np.zeros((1, 1)),
        'to': lambda self, _device: self,
    })()
    pipeline.processor = SimpleNamespace(
        apply_chat_template=lambda *args, **kwargs: inputs,
        batch_decode=lambda *args, **kwargs: [next(raw)],
    )
    pipeline.device = 'cpu'
    pipeline.torch = SimpleNamespace(inference_mode=nullcontext)
    pipeline.ocr = SimpleNamespace(generate=lambda **kwargs: np.zeros((1, 2)))
    monkeypatch.setattr(sources, 'COOLDOWN', 0)
    storage = Storage(tmp_path)
    manager = Manager(pipeline, storage)
    source = Source('test', 'rtsp://example.invalid', 'camera')
    frame = np.zeros((16, 16, 3), dtype=np.uint8)
    crop = Image.new('RGB', (8, 8))
    try:
        for track_id in (7, 7, 7, 7, 7, 8):
            source.ocr_started()
            vision = dict(vehicle_type='รถยนต์', classification_class_id=0, classification_confidence=.98,
                          detector_probability=.99, track_id=track_id)
            manager.ocr_jobs.put((source, frame, crop, vision, '2026-11-20T12:00:00+07:00',
                                  None, 0, frozenset({track_id})))
        manager.ocr_jobs.join()
        records = storage.list()[::-1]
        assert [(item['track_id'], item['validation_status'], item['validation_reason']) for item in records] == [
            (7, 'REVIEW', 'OCR_PARSE_FAILED'), (7, 'REVIEW', 'MISSING_PLATE'),
            (7, 'VALID', None), (8, 'VALID', None),
        ]
        assert records[0]['raw_text'] == 'อ่านไม่ได้ {invalid JSON}'
        assert records[0]['classifier_predicted_type'] == 'Car'
        assert records[1]['province'] == 'กรุงเทพมหานคร'
        for item in records:
            assert item['ocr_confidence'] is None and item['ocr_confidence_status'] == 'UNAVAILABLE'
            assert item['classification_confidence'] == .98 and item['detector_probability'] == .99
            assert all((tmp_path / item[field]).is_file() for field in ('full_image', 'crop_image', 'json_file'))
        assert tuple(source.track_outcomes) == (8,)
    finally:
        manager.close()


@pytest.mark.parametrize(('raw', 'class_id', 'plate', 'layout', 'status', 'reason'), [
    ('กข 1234\nกรุงเทพมหานคร', 0, 'กข1234', 'Car', 'VALID', None),
    ('2กง\nกรุงเทพมหานคร\n222', 1, '2กง222', 'Motorcycle', 'VALID', None),
    ('{"plate_number":"222","characters":"สยท","digits":"กรุงเทพมหานคร"}', 0,
     'สยท222', 'Motorcycle', 'REVIEW', 'CLASSIFIER_FORMAT_CONFLICT'),
    ('{"plate_number":"222","characters":"กข","digits":"กรุงเทพมหานคร"}', 0,
     'กข222', None, 'VALID', None),
    ('{"plate_number":"222","characters":"สยท","digits":"กรุงเทพมหานคร","province":"เชียงใหม่"}', 0,
     'สยท222', None, 'REVIEW', 'AMBIGUOUS_OCR'),
])
def test_ocr_layout_recovery_keeps_original_classification(raw, class_id, plate, layout, status, reason):
    original = dict(vehicle_type='รถยนต' if class_id == 0 else 'รถจักรยานยนต',
                    classification_class_id=class_id, classification_confidence=.9468,
                    classification_candidates=[{'class_id': class_id, 'confidence': .9468}])
    event = parse_ocr(raw, original)
    assert event['plate_number'] == plate
    assert event['province'] == ('กรุงเทพมหานคร' if reason != 'AMBIGUOUS_OCR' else None)
    assert event['digits'] == ('1234' if plate.endswith('1234') else '222')
    assert event['raw_text'] == raw and event['verified_vehicle_type'] == layout
    assert event['classifier_predicted_type'] == ('Car' if class_id == 0 else 'Motorcycle')
    assert all(event[key] == value for key, value in original.items())
    validation = validate_plate(event)
    assert (validation['validation_status'], validation['validation_reason']) == (status, reason)


@pytest.mark.parametrize(('payload', 'class_id', 'expected', 'reason'), [
    ({'lines': ['สยท', 'กรุงเทพมหานคร', '๒๒๒']}, 1, ('สยท222', 'สยท', '222', 'กรุงเทพมหานคร'), None),
    ({'plate_number': 'สยท\nกรุงเทพมหานคร\n222', 'lines': []}, 0,
     ('สยท222', 'สยท', '222', 'กรุงเทพมหานคร'), 'CLASSIFIER_FORMAT_CONFLICT'),
    ({'lines': ['2กข 1234', 'เชียงใหม่'], 'characters': 'กข'}, 0, ('2กข1234', 'กข', '1234', 'เชียงใหม่'), None),
    ({'plate_number': 'กรุงเทพมหานคร', 'characters': 222, 'province': 'สยท'}, 1,
     ('สยท222', 'สยท', '222', 'กรุงเทพมหานคร'), None),
    ({'plate_number': '222', 'characters': 'สยท กรุงเทพมหานคร'}, 1,
     ('สยท222', 'สยท', '222', 'กรุงเทพมหานคร'), None),
    ({'plate_number': '222', 'characters': 'สยท กรุงเทพมหานคร', 'province': 'เชียงใหม่'}, 1,
     ('สยท222', 'สยท', '222', None), 'AMBIGUOUS_OCR'),
    ({'plate_number': 222}, 1, ('', '', '222', None), 'INCOMPLETE_PLATE'),
    ({'plate_number': 222, 'province': 'กรุงเทพมหานคร'}, 1, ('', '', '222', 'กรุงเทพมหานคร'), 'INCOMPLETE_PLATE'),
    ({'characters': 'สยท', 'province': 'กรุงเทพมหานคร'}, 1, ('', 'สยท', '', 'กรุงเทพมหานคร'), 'INCOMPLETE_PLATE'),
    ({'plate_number': 'สยท222', 'province': 'กรุงเทพมหานคร'}, 1,
     ('สยท222', 'สยท', '222', 'กรุงเทพมหานคร'), 'MOTORCYCLE_LAYOUT_REQUIRED'),
    ({'lines': ['สยท', 'กรุงเทพมหานคร', '222'], 'digits': '223'}, 1,
     ('', 'สยท', '', 'กรุงเทพมหานคร'), 'AMBIGUOUS_OCR'),
])
def test_normalization_by_content(payload, class_id, expected, reason):
    result = parse_ocr(json.dumps(payload, ensure_ascii=False), dict(vehicle_type='test', classification_class_id=class_id))
    assert tuple(result[key] for key in ('plate_number', 'characters', 'digits', 'province')) == expected
    result.update(validate_plate(result))
    assert result['validation_reason'] == reason
    if reason:
        assert display_reason(dict(result, ocr_confidence=.99, track_id=1, frame_number=2,
                                   ocr_consensus_frames=[1, 2])) is not None


@pytest.mark.parametrize(('raw', 'class_id', 'score', 'plate', 'structure', 'category', 'reason'), [
    ('1ขฐ\nกรุงเทพมหานคร\n9959', 1, .91, '1ขฐ9959', 'Motorcycle', 'Motorcycle', None),
    ('6กล453\nกรุงเทพมหานคร', 0, .75, '6กล453', 'Car', 'Car', None),
    ('```text\n- **1ขฐ**\n- **กรุงเทพมหานคร**\n- **9959**\n```', 1, .91,
     '1ขฐ9959', 'Motorcycle', 'Motorcycle', None),
    ('1ขฐ\nกรุงเทพมหานคร\n9959', 0, .95, '1ขฐ9959', 'Motorcycle', 'Unknown', 'VEHICLE_TYPE_CONFLICT'),
    ('6กล453\nกรุงเทพมหานคร', 1, .95, '6กล453', 'Car', 'Unknown', 'VEHICLE_TYPE_CONFLICT'),
    ('1ขฐ\nกรุงเทพมหานคร\n9959', 1, .70, '1ขฐ9959', 'Motorcycle', 'Motorcycle', 'LOW_CLASSIFICATION_CONFIDENCE'),
    ('1ขฐ\nกรุงเทพมหานคร\n9959', 1, None, '1ขฐ9959', 'Motorcycle', 'Motorcycle', 'CLASSIFIER_CONFIDENCE_UNAVAILABLE'),
    ('1ขฐ\nกรุงเทพมหานคร\n9959', None, .99, '1ขฐ9959', 'Motorcycle', 'Motorcycle', 'UNKNOWN_VEHICLE'),
    ('{"plate_number":"6กล453","province":"กรุงเทพมหานคร"}', 1, .80, '6กล453', 'Ambiguous', 'Motorcycle', None),
    ('{"plate_number":"222","characters":"สยท กรุงเทพมหานคร"}', 1, .958,
     'สยท222', 'Motorcycle', 'Motorcycle', None),
    ('1ขฐ\nกรุงเทพมหานคร', 1, .91, '', 'Unknown', 'Motorcycle', 'INCOMPLETE_PLATE'),
    ('1ข*ฐ\nกรุงเทพมหานคร\n9959', 1, .91, '', 'Unknown', 'Motorcycle', 'INCOMPLETE_PLATE'),
])
def test_final_vehicle_type_requires_classifier_and_compatible_structure(raw, class_id, score, plate, structure,
                                                                     category, reason):
    result = postprocess_ocr(parse_ocr(raw, dict(vehicle_type='model-label', classification_class_id=class_id,
                                               classification_confidence=score, ocr_confidence=.99)))
    assert result['raw_ocr'] == raw and result['classifier_vehicle_label'] == 'model-label'
    assert result['classifier_confidence'] == score
    assert result['plate_number'] == plate and result['ocr_structure_type'] == structure
    assert result['vehicle_type'] == category and result['validation_reason'] == reason
    assert result['plate_display'] == (plate + '\n' if plate else '') + 'กรุงเทพมหานคร'
    assert result['validation_status'] == ('REVIEW' if reason else 'VALID')
    if category == 'Unknown':
        assert result['vehicle_type_display'] == 'ไม่ทราบประเภท'
    if reason == 'INCOMPLETE_PLATE':
        assert result['vehicle_type_source'] == 'YOLO'
        assert result['ocr_validation_vehicle_type'] == 'Unknown'
    if reason:
        assert display_reason(result) is not None


def test_no_classification_uses_unambiguous_ocr_for_display():
    raw = '{"plate_number":"กษ 353","characters":"กษ","digits":"353","province":"ลพบุรี"}'
    result = postprocess_ocr(parse_ocr(raw, {'classification_reason': 'NO_CLASSIFICATION'}))
    assert result['plate_number'] == 'กษ353'
    assert result['vehicle_type'] == 'Car'
    assert result['vehicle_type_source'] == 'OCR_PATTERN'
    assert result['ocr_validation_vehicle_type'] == 'Unknown'
    assert (result['validation_status'], result['validation_reason']) == ('REVIEW', 'NO_CLASSIFICATION')


@pytest.mark.parametrize(('name', 'province', 'method'), [
    ('กรุงเทพมหานคร', 'กรุงเทพมหานคร', 'EXACT'),
    ('กรุงเทพมหานค', 'กรุงเทพมหานคร', 'FUZZY'),
    ('ันทบุรี', None, None),
    ('ข้อความที่ไม่ใช่จังหวัด', None, None),
    ('เบตง', None, None),
])
def test_province_threshold_and_ambiguity(name, province, method):
    raw = f'1ขฐ\n{name}\n9959'
    model = dict(vehicle_type='รถจักรยานยนต', classification_class_id=1, classification_confidence=.91)
    result = postprocess_ocr(parse_ocr(raw, model))
    assert result['plate_number'] == '1ขฐ9959' and result['province'] == province
    assert result['province_match_method'] == method and 'ocr_confidence' not in result
    assert result['province_status'] == ('VALID' if province else 'UNKNOWN')
    assert result['plate_display'] == '1ขฐ9959\n' + (province or 'ไม่พบจังหวัด')
    assert result['validation_status'] == ('VALID' if province else 'REVIEW')
    if name == 'ันทบุรี':
        assert result['province_match_score'] >= .75


@pytest.mark.parametrize('serial', ['9', '99', '999', '9999'])
def test_supported_serial_lengths_preserve_leading_digit(serial):
    model = dict(vehicle_type='รถจักรยานยนต', classification_class_id=1, classification_confidence=.91)
    result = postprocess_ocr(parse_ocr(f'1ขฐ\nกรุงเทพมหานคร\n{serial}', model))
    assert result['plate_number'] == '1ขฐ' + serial and result['validation_status'] == 'VALID'


def test_consensus_persists_one_final_and_keeps_every_raw_attempt(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import backend.app as module

    region = 'กรุงเทพมหานคร'
    motorcycle = dict(vehicle_type='รถจักรยานยนต', classification_class_id=1, classification_confidence=.9468,
                      classification_candidates=[{'class_id': 1, 'confidence': .9468}])
    car = dict(motorcycle, vehicle_type='รถยนต', classification_class_id=0,
               classification_candidates=[{'class_id': 0, 'confidence': .9468}])
    split = json.dumps({'lines': ['สยท', region, '222']}, ensure_ascii=False)
    swapped = json.dumps({'plate_number': region, 'province': 'สยท', 'characters': 222}, ensure_ascii=False)
    other = json.dumps({'lines': ['กขง', region, '223']}, ensure_ascii=False)
    partial = '{"digits":"222"}'
    sequence = [(5, 1, car, split), (5, 2, car, swapped),
                (7, 3, motorcycle, split), (7, 3, motorcycle, swapped), (7, 4, motorcycle, partial),
                (7, 5, motorcycle, swapped), (7, 6, motorcycle, split),
                (7, 7, motorcycle, split), (7, 8, motorcycle, other), (7, 9, motorcycle, other),
                (8, 10, motorcycle, swapped), (8, 11, motorcycle, split)]
    generated = iter(raw for _, _, _, raw in sequence)
    pipeline = SimpleNamespace(recognize=lambda _crop, vision: parse_ocr(next(generated), vision))
    storage = Storage(tmp_path)
    source = Source('test', 'rtsp://example.invalid', 'camera')
    manager = Manager(pipeline, storage)
    image = Image.new('RGB', (8, 8))
    frame = np.zeros((16, 16, 3), dtype=np.uint8)
    stamp = '2026-11-20T12:00:00+07:00'
    try:
        for track, frame_number, model, _ in sequence:
            source.ocr_started()
            manager.ocr_jobs.put((source, frame, image, dict(model, track_id=track, frame_number=frame_number),
                                  stamp, None, 0, frozenset({track})))
        manager.ocr_jobs.join()
        rows = storage.list()
        final, = [item for item in rows if display_reason(item) is None]
        assert final['plate_number'] == 'สยท222' and final['province'] == region
        assert final['ocr_confidence'] is None and final['ocr_confidence_status'] == 'UNAVAILABLE'
        assert final['ocr_consensus_frames'] == [5, 6] and final['ocr_confirmation'] == 'MULTI_FRAME'
        assert final['normalized_ocr'] == dict(plate_number='สยท222', characters='สยท', digits='222', province=region)
        assert any(row['validation_reason'] == 'VEHICLE_TYPE_CONFLICT' and
                   row['classifier_predicted_type'] == 'Car' for row in rows)
        assert any(row['validation_reason'] == 'INCOMPLETE_PLATE' for row in rows)
        payload = json.loads((tmp_path / final['json_file']).read_text(encoding='utf-8'))
        assert payload == final
        for path in (tmp_path / 'all.csv', tmp_path / f'{stamp[:10]}.csv'):
            with path.open(encoding='utf-8-sig', newline='') as handle:
                csv_row, = [row for row in csv.DictReader(handle) if row['event_id'] == final['id']]
            assert all(csv_row[key] == final[key] for key in ('plate_number', 'digits', 'province', 'vehicle_type'))
        attempts = [json.loads(line) for line in (tmp_path / stamp[:10] / 'ocr_attempts.jsonl').read_text(
            encoding='utf-8').splitlines()]
        assert [item['raw_text'] for item in attempts] == [raw for _, _, _, raw in sequence]
        assert final['ocr_attempt_id'] == attempts[6]['attempt_id']
    finally:
        manager.close()
    monkeypatch.setattr(module, 'Storage', lambda: storage)
    monkeypatch.setattr(module, 'UPLOADS', tmp_path / 'uploads')
    with TestClient(module.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        logs = '/api/detection-logs'
        assert [item['id'] for item in client.get(logs, params={'scope': 'passed'}).json()['items']] == [final['id']]
        history = client.get(logs, params={'scope': 'review'}).json()['items']
        assert final['id'] not in {item['id'] for item in history}
        conflict = next(item for item in history if item['ocr_display_reason'] == 'VEHICLE_TYPE_CONFLICT')
        detail = client.get(f"{logs}/{conflict['id']}").json()
        assert detail['normalized_ocr'] == final['normalized_ocr']
        assert detail['classifier_predicted_type'] == 'Car' and detail['classification_confidence'] == .9468
        assert client.get(f"{logs}/{conflict['id']}/evidence/crop").status_code == 200

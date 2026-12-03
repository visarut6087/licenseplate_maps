"""YOLO detect -> classify.pt (vehicle type) -> crop -> OCR. No synthetic results."""
import json
import math
import threading
from pathlib import Path

# ultralytics checkpoints unpickle the model class from their own module; register it
# before torch.load() in load_vision so weights_only=False can reconstruct the object.
try:
    import ultralytics.nn.tasks  # noqa: F401
except ImportError:  # pragma: no cover - ultralytics is a declared dependency
    pass

from .config import (MODEL, BASE_MODEL, DEVICE, YOLO_CONF, CLASSIFY_CONF,
                     CLASSIFY_PATCH_MARGIN)
from .ocr_postprocessing import classification_metadata, parse_ocr, postprocess_ocr


class Pipeline:
    def __init__(self):
        self.ready = False
        self.vision_ready = False
        self.ocr_ready = False
        self.error = None
        self.vision_error = None
        self.ocr_error = None
        self.vision_load_lock = threading.Lock()
        self.ocr_load_lock = threading.Lock()
        self.vision_lock = threading.Lock()
        self.ocr_lock = threading.Lock()
        self.vision_loading = False
        self.ocr_loading = False
        self.classifier = None
        self.classifier_conf = 0.25

    @staticmethod
    def _placeholder_source():
        """A dummy BCHW tensor used only to put the classify predictor into tensor mode.

        The predictor requires a source before it can be called with in-memory patches; a tensor
        source keeps it in-memory (letterbox still runs per call) without touching the filesystem.
        """
        import torch
        return torch.zeros(1, 3, 64, 64, dtype=torch.uint8)

    def status(self):
        required = {
            'detector': MODEL / 'weights/detector.pt',
            'classifier': MODEL / 'classify/classify.pt',
            'ocr_base_model': Path(BASE_MODEL) / 'config.json',
            'ocr_adapter_config': MODEL / 'ocr/adapter_config.json',
            'ocr_adapter_weights': MODEL / 'ocr/adapter_model.safetensors',
        }
        return dict(ready=self.ready, loading=self.vision_loading or self.ocr_loading, error=self.error,
                    stages={
                        'vision': {'ready': self.vision_ready, 'loading': self.vision_loading, 'error': self.vision_error},
                        'ocr': {'ready': self.ocr_ready, 'loading': self.ocr_loading, 'error': self.ocr_error},
                    }, artifacts={name: path.is_file() for name, path in required.items()})

    @staticmethod
    def _require(paths):
        missing = [path for path in paths if not path.is_file()]
        if missing:
            names = ', '.join(str(path.relative_to(MODEL.parent)) for path in missing)
            raise FileNotFoundError(f'ไฟล์โมเดลยังไม่ครบ: {names}')

    def validate_vision_artifacts(self):
        self._require((
            MODEL / 'weights/detector.pt',
            MODEL / 'classify/classify.pt',
            MODEL / 'classify/class_map.json',
        ))

    def validate_ocr_artifacts(self):
        self._require((
            MODEL / 'ocr/adapter_config.json',
            MODEL / 'ocr/adapter_model.safetensors',
        ))
        if not (Path(BASE_MODEL) / 'config.json').is_file():
            raise FileNotFoundError('OCR base model ยังไม่อยู่ใน model/ocr-base')

    def load_vision(self):
        with self.vision_load_lock:
            if self.vision_ready:
                return
            self.vision_loading = True
            try:
                self.validate_vision_artifacts()
                import torch
                from ultralytics import YOLO
                self.torch = torch
                self.device = ('cuda' if torch.cuda.is_available() else 'cpu') if DEVICE == 'auto' else DEVICE
                self.detector = YOLO(str(MODEL / 'weights/detector.pt'))
                # classify.pt is the vehicle-type model: an ultralytics *detect* checkpoint whose
                # classes are plate categories (0='Car license plate', 1='Motorcycle license plate'),
                # so the vehicle type of a plate is read from the class of the matching box.
                # torch.load(..., weights_only=False) is required because the file pickles the model
                # class from ultralytics.nn.tasks; the module is imported at the top of this file.
                checkpoint = torch.load(MODEL / 'classify/classify.pt', map_location='cpu', weights_only=False)
                weights = checkpoint['model'] if isinstance(checkpoint, dict) else checkpoint
                if weights.__class__.__name__ == 'ClassificationModel':
                    raise ValueError('classify.pt เปนโมเดล classify (image-level) ไมใช detect checkpoint')
                from ultralytics.models.yolo.detect.predict import DetectionPredictor
                overrides = {
                    'task': 'detect', 'mode': 'predict', 'conf': CLASSIFY_CONF, 'iou': 0.45,
                    'classes': None, 'agnostic_nms': False, 'max_det': 300, 'dnn': False,
                    'augment': False, 'visualize': False, 'save': False, 'save_frames': False,
                    'save_txt': False, 'save_conf': False, 'save_crop': False, 'show_labels': False,
                    'show_conf': False, 'show': False, 'retina_masks': False, 'stream_buffer': False,
                    'compile': False, 'embed': None, 'source': None, 'plots': False,
                }
                predictor = DetectionPredictor(overrides=overrides)
                # setup_model() fuses conv+BN and moves the weights to the inference device; the
                # predictor is reused for every patch so nothing is rebuilt per frame.
                predictor.setup_model(weights, verbose=False)
                predictor.setup_source(self._placeholder_source())
                self.classifier = predictor
                # class_map.json maps the model class index to the Thai label shown in the UI
                # (0 -> 'รถยนต', 1 -> 'รถจักรยานยนต'). Fall back to the checkpoint's own names.
                map_path = MODEL / 'classify/class_map.json'
                if map_path.is_file():
                    raw = json.loads(map_path.read_text(encoding='utf-8'))
                    self.classifier_names = {int(k): str(v).strip() for k, v in raw.items()}
                else:
                    self.classifier_names = {int(i): str(n).strip()
                                             for i, n in (predictor.model.names or {}).items()}
                self.classifier_conf = CLASSIFY_CONF
                self.vision_ready, self.vision_error = True, None
                self.ready = self.vision_ready and self.ocr_ready
            except Exception as exc:
                self.vision_error = f'{type(exc).__name__}: {exc}'
                self.error = self.vision_error
                raise
            finally:
                self.vision_loading = False

    def load_ocr(self):
        with self.ocr_load_lock:
            if self.ocr_ready:
                return
            self.ocr_loading = True
            try:
                self.validate_ocr_artifacts()
                import torch
                from transformers import AutoModelForImageTextToText, AutoProcessor
                from peft import PeftModel
                self.torch = torch
                self.device = ('cuda' if torch.cuda.is_available() else 'cpu') if DEVICE == 'auto' else DEVICE
                self.processor = AutoProcessor.from_pretrained(
                    BASE_MODEL, local_files_only=True, trust_remote_code=False,
                    use_fast=True, extra_special_tokens={})
                # The 2B base model does not fit in memory as float32 on typical Windows hosts.
                base = AutoModelForImageTextToText.from_pretrained(
                    BASE_MODEL, local_files_only=True, trust_remote_code=False, use_safetensors=True,
                    dtype=torch.float16, low_cpu_mem_usage=True)
                self.ocr = PeftModel.from_pretrained(base, str(MODEL / 'ocr'),
                                                     local_files_only=True).to(self.device).eval()
                self.ocr_ready, self.ocr_error = True, None
                self.ready = self.vision_ready and self.ocr_ready
                if self.ready:
                    self.error = None
            except Exception as exc:
                self.ocr_error = f'{type(exc).__name__}: {exc}'
                self.error = self.ocr_error
                raise
            finally:
                self.ocr_loading = False

    def load(self):
        self.load_vision()
        self.load_ocr()
        self.ready = self.vision_ready and self.ocr_ready
        self.error = None if self.ready else self.error

    def detect(self, frame):
        import cv2
        import numpy as np
        from PIL import Image
        self.load_vision()
        with self.vision_lock, self.torch.inference_mode():
            self.vision_error = None
            boxes = self.detector.predict(frame, conf=YOLO_CONF, device=self.device, verbose=False)[0].boxes
            if boxes is None or len(boxes) == 0:
                return []
            full = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            xyxys = boxes.xyxy.cpu().tolist()
            confidences = boxes.conf.cpu().tolist()
            # Vehicle type comes from classify.pt, a detector whose classes are plate categories
            # (car plate vs motorcycle plate). Each plate box is re-checked in its own patch so the
            # class with the highest confidence in that patch supplies the vehicle type.
            classified = []
            for box in xyxys:
                bx1, by1, bx2, by2 = (max(0, int(v)) for v in box)
                mx1 = max(0, bx1 - CLASSIFY_PATCH_MARGIN)
                my1 = max(0, by1 - CLASSIFY_PATCH_MARGIN)
                mx2 = min(frame.shape[1], bx2 + CLASSIFY_PATCH_MARGIN + 1)
                my2 = min(frame.shape[0], by2 + CLASSIFY_PATCH_MARGIN + 1)
                patch = np.ascontiguousarray(frame[my1:my2, mx1:mx2])
                if patch.size == 0:
                    classified.append(None)
                    continue
                matches = self.classifier(patch)[0].boxes
                classified.append(None if matches is None or len(matches) == 0 else matches)
            results = []
            for box, confidence, matches in zip(xyxys, confidences, classified):
                x1, y1 = (max(0, int(v)) for v in box[:2])
                x2, y2 = (min(w, int(v)) for w, v in zip((full.width, full.height), box[2:]))
                if x2 <= x1 or y2 <= y1:
                    continue
                vehicle = self.classify_vehicle(matches)
                crop = full.crop((x1, y1, x2, y2))
                results.append((dict(vehicle, detector_probability=confidence, box=[x1, y1, x2, y2]), crop))
            return results

    def classify_vehicle(self, matches):
        candidates = [] if matches is None else [
            (int(class_id), float(score))
            for class_id, score in zip(matches.cls.cpu().tolist(), matches.conf.cpu().tolist())
            if math.isfinite(score)
        ]
        class_id, confidence = max(candidates, key=lambda candidate: candidate[1], default=(None, None))
        vehicle_type, reason = '', 'NO_CLASSIFICATION'
        if confidence is not None:
            if confidence < CLASSIFY_CONF:
                reason = 'LOW_CLASSIFICATION_CONFIDENCE'
            elif class_id not in (0, 1) or not self.classifier_names.get(class_id):
                reason = 'UNSUPPORTED_VEHICLE_CLASS'
            elif any(other != class_id and score >= CLASSIFY_CONF for other, score in candidates):
                reason = 'AMBIGUOUS_CLASSIFICATION'
            else:
                vehicle_type, reason = self.classifier_names[class_id], None
        return dict(vehicle_type=vehicle_type or 'Unknown', vehicle_probability=confidence or 0.0,
                    vehicle_type_source='model' if vehicle_type else None,
                    classification_class_id=class_id, classification_confidence=confidence, classification_reason=reason,
                    classification_candidates=[
                        {'class_id': candidate, 'confidence': max(score for label, score in candidates if label == candidate)}
                        for candidate in sorted({label for label, _ in candidates})
                    ])

    def recognize(self, crop, classification=None):
        self.load_ocr()
        with self.ocr_lock, self.torch.inference_mode():
            self.ocr_error = None
            prompt = ('อ่านป้ายทะเบียนรถในภาพ ตอบ JSON เท่านั้น: '
                      '{"plate_number":"", "characters":"", "digits":"", "province":"", "lines":[]} '
                      'ใส่ข้อความแต่ละบรรทัดใน lines จากบนลงล่างตามที่เห็น '
                      'characters คืออักษรหมวด digits คือเลขทะเบียน province คือจังหวัด '
                      'เว้นว่างส่วนที่อ่านไม่เห็นหรืออ่านไม่ออก ห้ามเดา')
            messages = [{'role': 'user', 'content': [{'type': 'image', 'image': crop}, {'type': 'text', 'text': prompt}]}]
            inputs = self.processor.apply_chat_template(messages, tokenize=True, add_generation_prompt=True,
                return_dict=True, return_tensors='pt').to(self.device)
            tokens = self.ocr.generate(**inputs, max_new_tokens=192, do_sample=False,
                                       temperature=None, top_p=None, top_k=None)
            raw = self.processor.batch_decode(tokens[:, inputs.input_ids.shape[1]:], skip_special_tokens=True)[0]
            try:
                return parse_ocr(raw, classification, allow_missing_plate=True)
            except (ValueError, TypeError):
                return dict(classification_metadata(classification), plate_number='', characters='', digits='', province='',
                            raw_text=raw, ocr_parse_failed=True)

    def run(self, frame):
        results = []
        for vision, crop in self.detect(frame):
            ocr = self.recognize(crop, vision)
            if ocr:
                ocr.update(vision)
                results.append((postprocess_ocr(ocr), crop))
        self.ready = self.vision_ready and self.ocr_ready
        if results:
            self.error = None
        return results

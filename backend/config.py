import os
from pathlib import Path
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def deployment_env():
    return {**dotenv_values(ROOT / '.env', encoding='utf-8-sig', interpolate=False), **os.environ}


CAMERA_CONFIGS = Path(os.getenv('CAMERA_CONFIGS_DIR', ROOT / 'camera-configs')).resolve()
MAP_DIR = (ROOT / (deployment_env().get('MAP_DIR') or 'Map')).resolve()
os.environ.setdefault('HF_HOME', str(ROOT / '.cache' / 'huggingface'))
MODEL = ROOT / 'model'
RESULTS = Path(os.getenv('RESULTS_DIR', ROOT / 'results')).resolve()
UPLOADS = Path(os.getenv('UPLOADS_DIR', ROOT / 'uploads')).resolve()
BASE_MODEL_REPO = os.getenv('OCR_BASE_MODEL_REPO', 'scb10x/typhoon-ocr1.5-2b')
OCR_ADAPTER_REPO = os.getenv('OCR_ADAPTER_REPO', 'Rattatammanoon/hurricane-ocr-tlpr-v1-LoRA')
LOCAL_BASE_MODEL = MODEL / 'ocr-base'
BASE_MODEL = os.getenv('OCR_BASE_MODEL', str(LOCAL_BASE_MODEL))
DEVICE = os.getenv('MODEL_DEVICE', 'auto')
YOLO_CONF = float(os.getenv('YOLO_CONF', '0.60'))
CLASSIFY_CONF = float(os.getenv('CLASSIFY_CONF', '0.75'))
VEHICLE_CONFIDENCE_THRESHOLD = 0.75
PROVINCE_CONFIDENCE_THRESHOLD = 0.75
CLASSIFY_PATCH_MARGIN = int(os.getenv('CLASSIFY_PATCH_MARGIN', '20'))
INTERVAL = float(os.getenv('INFERENCE_INTERVAL', '0.25'))
COOLDOWN = float(os.getenv('PLATE_COOLDOWN', '15'))
OCR_DISPLAY_THRESHOLD = float(os.getenv('OCR_DISPLAY_THRESHOLD', '0.75'))
if not 0 <= OCR_DISPLAY_THRESHOLD <= 1:
    raise ValueError('OCR_DISPLAY_THRESHOLD must be between 0 and 1')
MAX_UPLOAD = int(os.getenv('MAX_UPLOAD_MB', '2048')) * 1024 * 1024

"""Read-only selection policy for Main Detection Logs and OCR History."""

import logging

from .config import OCR_DISPLAY_THRESHOLD, VEHICLE_CONFIDENCE_THRESHOLD
from .thai_plate import PROVINCES, outcome, validate_plate


NORMALIZED_FIELDS = ('plate_number', 'characters', 'digits', 'province')
CONSENSUS_FRAME_COUNT = 2
lifecycle_log = logging.getLogger('uvicorn.error.detection')
UNVERIFIED_OCR = ('OCR_CONSENSUS_PENDING', 'OCR_CONFIDENCE_UNAVAILABLE')


def normalized_ocr(event):
    return {key: event.get(key) if key == 'province' else event.get(key) or '' for key in NORMALIZED_FIELDS}


def ocr_confidence(event):
    value = event.get('ocr_confidence')
    return value if type(value) in (int, float) and 0 <= value <= 1 else None


def validate_ocr(event):
    if event.get('ocr_parse_failed'):
        return outcome('REVIEW', 'OCR_PARSE_FAILED')
    return validate_plate(event)


def display_reason(event):
    return confirmation_reason(event)


def registry_eligibility_reason(event):
    reason = confirmation_reason(event)
    return None if reason in UNVERIFIED_OCR else reason


def confirmation_reason(event):
    """Verify the OCR evidence shared by display and automated registry lookup."""
    if event.get('validation_reason') == 'VEHICLE_TYPE_CONFLICT':
        return 'VEHICLE_TYPE_CONFLICT'
    if (event.get('validation_reason') in ('CLASSIFIER_FORMAT_CONFLICT', 'VEHICLE_PLATE_FORMAT_MISMATCH')
            or (event.get('classifier_predicted_type') in ('Car', 'Motorcycle')
                and event.get('verified_vehicle_type') in ('Car', 'Motorcycle')
                and event['classifier_predicted_type'] != event['verified_vehicle_type'])):
        return 'CLASSIFIER_FORMAT_CONFLICT'
    if event.get('validation_status') != 'VALID':
        return event.get('validation_reason') or 'NOT_VALIDATED'
    if 'province_status' in event and (event['province_status'] != 'VALID'
                                       or not isinstance(event.get('province'), str)
                                       or event['province'] not in PROVINCES):
        return 'PROVINCE_CONFIRMATION_REQUIRED'
    if 'classifier_vehicle_type' in event:
        score = event.get('classifier_confidence')
        if type(score) not in (int, float) or not VEHICLE_CONFIDENCE_THRESHOLD <= score <= 1:
            return 'VEHICLE_CONFIRMATION_REQUIRED'
        if event.get('vehicle_type') not in ('Car', 'Motorcycle') or event['classifier_vehicle_type'] != event['vehicle_type']:
            return 'VEHICLE_CONFIRMATION_REQUIRED'
    if (any(not isinstance(event.get(key), (str, type(None))) for key in ('plate_number', 'province', 'digits'))
            or validate_ocr(event)['validation_status'] != 'VALID'):
        return 'PLATE_VALIDATION_REQUIRED'
    confidence = ocr_confidence(event)
    if confidence is None and event.get('ocr_confirmation_confidence') is not None:
        confidence = ocr_confidence({'ocr_confidence': event['ocr_confirmation_confidence']})
    if confidence is not None:
        return 'OCR_CONFIDENCE_BELOW_THRESHOLD' if confidence < OCR_DISPLAY_THRESHOLD else None
    frames = event.get('ocr_consensus_frames')
    if (type(event.get('track_id')) is int and isinstance(frames, list)
            and len(frames) == CONSENSUS_FRAME_COUNT and all(type(frame) is int and frame > 0 for frame in frames)
            and frames == sorted(set(frames))
            and frames[-1] == event.get('ocr_confirmation_frame', event.get('frame_number'))):
        return None
    return 'OCR_CONSENSUS_PENDING' if type(event.get('track_id')) is int else 'OCR_CONFIDENCE_UNAVAILABLE'

"""Normalize plate OCR and reconcile it with the original classifier output."""

import json
import re
from difflib import SequenceMatcher

from .config import PROVINCE_CONFIDENCE_THRESHOLD, VEHICLE_CONFIDENCE_THRESHOLD
from .thai_plate import (CAR, CAR_GROUP, CONSONANTS, MOTORCYCLE, MOTORCYCLE_GROUP, PROVINCES, SERIAL,
                         normalized, outcome, validate_plate)


OCR_FIELDS = ('plate_number', 'characters', 'digits', 'province')
VEHICLE_TYPES = {0: 'Car', 1: 'Motorcycle'}
VEHICLE_LABELS = {'Car': 'รถยนต์', 'Motorcycle': 'รถจักรยานยนต์', 'Unknown': 'ไม่ทราบประเภท'}
PROVINCE_MARGIN = 0.08


def classification_metadata(classification):
    metadata = dict(classification or {})
    if classification is not None:
        metadata['classifier_predicted_type'] = VEHICLE_TYPES.get(
            metadata.get('classification_class_id'), 'Unknown')
    return metadata


def one_edit_apart(left, right):
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) == 1
    short, long = sorted((left, right), key=len)
    return len(long) == len(short) + 1 and any(long[:i] + long[i + 1:] == short for i in range(len(long)))


def match_province(exact, candidates):
    if exact:
        return (next(iter(exact)), 'EXACT', 1.0) if len(exact) == 1 else (None, None, None)
    accepted, scores = {}, []
    ambiguous = False
    for candidate in candidates:
        if not re.fullmatch(r'[\u0e01-\u0e4e]{4,}', candidate):
            continue
        ranked = sorted(((SequenceMatcher(None, candidate, province, autojunk=False).ratio(), province)
                         for province in PROVINCES), reverse=True)
        (score, name), (second_score, _) = ranked[:2]
        scores.append(score)
        if score >= PROVINCE_CONFIDENCE_THRESHOLD and one_edit_apart(candidate, name):
            if score - second_score < PROVINCE_MARGIN:
                ambiguous = True
            else:
                accepted[name] = max(accepted.get(name, 0.0), score)
    if not ambiguous and len(accepted) == 1:
        name, score = next(iter(accepted.items()))
        return name, 'FUZZY', score
    return None, None, max(scores, default=None)


def province_metadata(province, method, score):
    return dict(province=province, province_status='VALID' if province else 'UNKNOWN',
                province_display=province or 'ไม่พบจังหวัด', province_match_method=method, province_match_score=score)


def structure_type(plate, explicit):
    if explicit:
        return explicit
    car, motorcycle = CAR.fullmatch(normalized(plate)), MOTORCYCLE.fullmatch(normalized(plate))
    if car and motorcycle:
        return 'Ambiguous'
    return 'Car' if car else 'Motorcycle' if motorcycle else 'Unknown'


def unwrap_markdown(value):
    value = value.strip()
    for marker in ('**', '__', '`'):
        if len(value) > 2 * len(marker) and value.startswith(marker) and value.endswith(marker):
            return value[len(marker):-len(marker)].strip()
    return value


def strip_markdown_prefix(line):
    return re.sub(r'^\s*(?:[-+*>]\s+|#{1,6}\s+)', '', line).strip()


def parse_ocr(raw, classification=None, *, allow_missing_plate=False):
    text = raw.strip()
    match = re.search(r'\{.*\}', text, re.S)
    if match:
        data = json.loads(match.group())
    else:
        data = {}
        fields = {
            'plate number': 'plate_number', 'plate_number': 'plate_number',
            'characters': 'characters', 'digits': 'digits', 'province': 'province',
        }
        for line in text.splitlines():
            item = re.match(r'(\*\*|__|`)?([^:]+):\s*(.*)', strip_markdown_prefix(line))
            if item:
                marker, label, value = item.groups()
                if marker:
                    if label.endswith(marker):
                        label = label.removesuffix(marker)
                    else:
                        value = value.removeprefix(marker)
                if (key := fields.get(label.strip().lower())):
                    data[key] = unwrap_markdown(value)
    if not isinstance(data, dict):
        raise ValueError('OCR output must be an object')
    values = {key: str(data[key]).strip() for key in OCR_FIELDS if type(data.get(key)) in (str, int)}
    explicit = data.get('lines')
    if not isinstance(explicit, list) or not any(isinstance(line, str) and line.strip() for line in explicit):
        explicit = values.get('plate_number', '').splitlines() if data else text.splitlines()
    lines = [normalized(unwrap_markdown(strip_markdown_prefix(line))) for line in explicit
             if isinstance(line, str) and not re.fullmatch(r'\s*```[A-Za-z0-9_-]*\s*', line)]
    lines = [line for line in lines if line]
    regions, groups, serials, full_numbers = set(), set(), set(), {}
    components = set()
    # OCR can put the category and province together in the characters field.
    # Split only when both parts are recognized independently.
    characters = values.get('characters', '').split(maxsplit=1)
    if len(characters) == 2:
        group_part, province_part = map(normalized, characters)
        province_part = province_part.removeprefix('จังหวัด')
        group_is_valid = re.fullmatch(CAR_GROUP, group_part) or re.fullmatch(MOTORCYCLE_GROUP, group_part)
        if group_is_valid and province_part in PROVINCES:
            values['characters'] = group_part
            regions.add(province_part)
    for value in (*values.values(), *lines):
        compact = normalized(value)
        region = compact.removeprefix('จังหวัด')
        if region in PROVINCES:
            regions.add(region)
        elif match := CAR.fullmatch(compact) or MOTORCYCLE.fullmatch(compact):
            full_numbers.setdefault(compact, ' '.join(value.split()))
            groups.add(match['group'])
            serials.add(match['serial'])
        elif re.fullmatch(CAR_GROUP, compact) or re.fullmatch(MOTORCYCLE_GROUP, compact):
            groups.add(compact)
            components.add(compact)
        elif re.fullmatch(SERIAL, compact):
            serials.add(compact)
            components.add(compact)

    motorcycle_lines = (len(lines) == 3 and re.fullmatch(MOTORCYCLE_GROUP, lines[0])
                        and re.fullmatch(SERIAL, lines[2]))
    car_lines = len(lines) == 2 and CAR.fullmatch(lines[0])
    province_candidates = {normalized(value).removeprefix('จังหวัด') for value in values.values()}
    if motorcycle_lines or car_lines:
        province_candidates.add(lines[1].removeprefix('จังหวัด'))
    province, province_method, province_score = match_province(regions, province_candidates)
    digits = next(iter(serials)) if len(serials) == 1 else ''
    # The characters field can omit a leading category digit already read elsewhere.
    groups -= {item[1:] for item in groups if item[0].isdigit() and normalized(values.get('characters')) == item[1:]
               and item[1:] not in lines}
    group = next(iter(groups)) if len(groups) == 1 else ''
    ambiguous = any(len(candidates) > 1 for candidates in (regions, groups, serials, full_numbers))
    layout = None
    line_province = lines[1].removeprefix('จังหวัด') if motorcycle_lines or car_lines else ''
    province_on_line = province and (line_province == province or (province_method == 'FUZZY'
                                                                  and one_edit_apart(line_province, province)))
    if motorcycle_lines and lines[0] == group and lines[2] == digits and province_on_line:
        layout = 'Motorcycle'
    elif car_lines and province_on_line:
        layout = 'Car'
    elif (province and group in components and digits in components
            and re.fullmatch(rf'[{CONSONANTS}]{{3}}', group)):
        layout = 'Motorcycle'

    plate = next(iter(full_numbers.values())) if len(full_numbers) == 1 else ''
    if len(lines) in (2, 3) and layout and group and digits:
        plate = group + digits
    elif not full_numbers and group and digits:
        plate = group + digits
    elif not (plate or groups or serials or regions):
        plate = values.get('plate_number', '')
    if not (plate or groups or serials or regions or (allow_missing_plate and data)):
        raise ValueError('OCR ไม่พบเลขทะเบียน')
    verified = None if ambiguous else layout
    raw_plate = data.get('plate_number')
    if type(raw_plate) not in (str, int):
        raw_plate = '\n'.join(line for line in explicit if isinstance(line, str)) or None
    return dict(classification_metadata(classification), plate_number=plate, raw_plate_number=raw_plate,
                characters=re.sub(r'^[1-9]', '', group),
                digits=digits, raw_text=raw, **province_metadata(province, province_method, province_score),
                verified_vehicle_type=verified, ocr_structure_type=structure_type(plate, verified),
                ocr_ambiguous=ambiguous)


def postprocess_ocr(event):
    result = dict(event)
    if 'province_status' not in result:
        region = normalized(result.get('province')).removeprefix('จังหวัด')
        official = region if region in PROVINCES else None
        result.update(province_metadata(official, 'EXACT' if official else None, 1.0 if official else None))
    result.setdefault('raw_plate_number', result.get('plate_number'))
    result['plate_number'] = normalized(result.get('plate_number'))
    structure = result.get('ocr_structure_type') or structure_type(result['plate_number'], result.get('verified_vehicle_type'))
    classifier = VEHICLE_TYPES.get(result.get('classification_class_id'), 'Unknown')
    confidence = result.get('classification_confidence')
    confidence = confidence if type(confidence) in (float, int) and 0 <= confidence <= 1 else None
    final_type = 'Unknown'
    validation = (outcome('REVIEW', 'OCR_PARSE_FAILED') if result.get('ocr_parse_failed') else validate_plate(result))
    rule = validation['validation_rule']
    if not result.get('ocr_parse_failed'):
        if classifier == 'Unknown' or result.get('classification_reason') in ('AMBIGUOUS_CLASSIFICATION', 'UNSUPPORTED_VEHICLE_CLASS'):
            validation = outcome('REVIEW', result.get('classification_reason') or 'UNKNOWN_VEHICLE', rule)
        elif confidence is None or confidence < VEHICLE_CONFIDENCE_THRESHOLD:
            reason = 'CLASSIFIER_CONFIDENCE_UNAVAILABLE' if confidence is None else 'LOW_CLASSIFICATION_CONFIDENCE'
            validation = outcome('REVIEW', reason, rule)
        elif not result.get('ocr_ambiguous') and structure in VEHICLE_LABELS and structure not in (classifier, 'Unknown'):
            validation = outcome('REVIEW', 'VEHICLE_TYPE_CONFLICT', rule)
        elif not result.get('ocr_ambiguous') and structure in (classifier, 'Ambiguous') and validation['validation_reason'] not in (
            'MOTORCYCLE_LAYOUT_REQUIRED', 'VEHICLE_PLATE_FORMAT_MISMATCH', 'UNSUPPORTED_PLATE_FORMAT', 'UNKNOWN_VEHICLE',
        ):
            final_type = classifier
    validation_type = final_type
    type_source = 'YOLO' if final_type != 'Unknown' else None
    if (final_type == 'Unknown' and validation['validation_reason'] in ('INCOMPLETE_PLATE', 'MISSING_PLATE')
            and classifier != 'Unknown' and confidence is not None and confidence >= VEHICLE_CONFIDENCE_THRESHOLD):
        final_type, type_source = classifier, 'YOLO'
    if (final_type == 'Unknown' and not result.get('ocr_parse_failed') and not result.get('ocr_ambiguous')
            and validation['validation_reason'] in ('UNKNOWN_VEHICLE', 'NO_CLASSIFICATION', 'AMBIGUOUS_CLASSIFICATION',
                                                   'UNSUPPORTED_VEHICLE_CLASS', 'LOW_CLASSIFICATION_CONFIDENCE',
                                                   'CLASSIFIER_CONFIDENCE_UNAVAILABLE')
            and structure in ('Car', 'Motorcycle')):
        pattern = CAR if structure == 'Car' else MOTORCYCLE
        match = pattern.fullmatch(result['plate_number'])
        if match and not match['serial'].startswith('0'):
            final_type, type_source = structure, 'OCR_PATTERN'
    result.update(validation, raw_ocr=result.get('raw_text'),
                  plate_display='\n'.join(filter(None, (result['plate_number'], result['province_display']))),
                  ocr_structure_type=structure, classifier_vehicle_type=classifier, classifier_confidence=confidence,
                  classifier_vehicle_label=event.get('vehicle_type'), vehicle_type=final_type,
                  ocr_validation_vehicle_type=validation_type, vehicle_type_source=type_source,
                  vehicle_type_display=VEHICLE_LABELS[final_type], registration_status='REVIEW')
    return result

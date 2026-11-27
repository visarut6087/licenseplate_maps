"""Conservative format checks for ordinary Thai plates under Ministerial Regulation 2554, clause 3."""

import re
import unicodedata


PROVINCES = frozenset("""
กรุงเทพมหานคร กระบี่ กาญจนบุรี กาฬสินธุ์ กำแพงเพชร ขอนแก่น จันทบุรี ฉะเชิงเทรา ชลบุรี ชัยนาท
ชัยภูมิ ชุมพร เชียงราย เชียงใหม่ ตรัง ตราด ตาก นครนายก นครปฐม นครพนม นครราชสีมา นครศรีธรรมราช
นครสวรรค์ นนทบุรี นราธิวาส น่าน บึงกาฬ บุรีรัมย์ ปทุมธานี ประจวบคีรีขันธ์ ปราจีนบุรี ปัตตานี
พระนครศรีอยุธยา พะเยา พังงา พัทลุง พิจิตร พิษณุโลก เพชรบุรี เพชรบูรณ์ แพร่ ภูเก็ต มหาสารคาม
มุกดาหาร แม่ฮ่องสอน ยโสธร ยะลา ร้อยเอ็ด ระนอง ระยอง ราชบุรี ลพบุรี ลำปาง ลำพูน เลย ศรีสะเกษ
สกลนคร สงขลา สตูล สมุทรปราการ สมุทรสงคราม สมุทรสาคร สระแก้ว สระบุรี สิงห์บุรี สุโขทัย
สุพรรณบุรี สุราษฎร์ธานี สุรินทร์ หนองคาย หนองบัวลำภู อ่างทอง อำนาจเจริญ อุดรธานี อุตรดิตถ์
อุทัยธานี อุบลราชธานี
""".split())
PLATE_REGIONS = PROVINCES | {'เบตง'}
DIGITS = str.maketrans('๐๑๒๓๔๕๖๗๘๙', '0123456789')
PLATE_FORMATTING = str.maketrans('', '', '\u200b\u200c\u200d\u2060\ufeff')
CONSONANTS = 'กขฃคฅฆงจฉชซฌญฎฏฐฑฒณดตถทธนบปผฝพฟภมยรลวศษสหฬอฮ'
CAR_GROUP = rf'[1-9]?[{CONSONANTS}]{{2}}'
MOTORCYCLE_GROUP = rf'(?:[1-9][{CONSONANTS}]{{2}}|[{CONSONANTS}]{{3}})'
SERIAL = r'[0-9]{1,4}'
CAR = re.compile(rf'(?P<group>{CAR_GROUP})(?P<serial>{SERIAL})')
MOTORCYCLE = re.compile(rf'(?P<group>{MOTORCYCLE_GROUP})(?P<serial>{SERIAL})')


def normalized(value):
    return ''.join(unicodedata.normalize('NFC', (value or '').translate(PLATE_FORMATTING)).translate(DIGITS).split())


def validate_plate(event):
    vehicle_class = event.get('classification_class_id')
    if vehicle_class not in (0, 1):
        return outcome('REVIEW', event.get('classification_reason') or 'UNKNOWN_VEHICLE')

    rule = 'car_ordinary' if vehicle_class == 0 else 'motorcycle_ordinary'
    if event.get('ocr_ambiguous'):
        return outcome('REVIEW', 'AMBIGUOUS_OCR', rule)
    verified = event.get('verified_vehicle_type')
    if verified and verified != ('Car' if vehicle_class == 0 else 'Motorcycle'):
        return outcome('REVIEW', 'CLASSIFIER_FORMAT_CONFLICT', rule)
    if event.get('vehicle_type') in (None, '', 'Unknown'):
        return outcome('REVIEW', event.get('classification_reason') or 'UNKNOWN_VEHICLE')
    plate = event.get('plate_number') or ''
    province = normalized(event.get('province')).removeprefix('จังหวัด')
    if not normalized(plate) or re.fullmatch(SERIAL, normalized(plate)):
        partial = event.get('characters') or event.get('digits') or plate
        return outcome('REVIEW', 'INCOMPLETE_PLATE' if partial else 'MISSING_PLATE', rule)
    if not province:
        return outcome('REVIEW', 'MISSING_PROVINCE', rule)
    if province not in PLATE_REGIONS:
        return outcome('REVIEW', 'UNRECOGNIZED_PROVINCE', rule)

    lines = [normalized(line) for line in plate.splitlines() if normalized(line)]
    motorcycle_layout = (len(lines) == 3 and lines[1] in PLATE_REGIONS
                         and re.fullmatch(MOTORCYCLE_GROUP, lines[0])
                         and re.fullmatch(SERIAL, lines[2]))
    if motorcycle_layout and (vehicle_class == 0 or lines[1] != province):
        return outcome('REVIEW', 'VEHICLE_PLATE_FORMAT_MISMATCH' if vehicle_class == 0 else 'AMBIGUOUS_OCR', rule)
    compact = lines[0] + lines[2] if motorcycle_layout else normalized(plate)
    if any(unicodedata.category(char) in ('So', 'Cc') for char in compact):
        return outcome('INVALID', 'INVALID_CHARACTERS', rule)
    pattern = CAR if vehicle_class == 0 else MOTORCYCLE
    match = pattern.fullmatch(compact)
    if (vehicle_class == 1 and match and len(match['group']) == 3
            and not match['group'][0].isdigit() and not (verified == 'Motorcycle' or motorcycle_layout)):
        return outcome('REVIEW', 'MOTORCYCLE_LAYOUT_REQUIRED', rule)
    if not match:
        reason = 'VEHICLE_PLATE_FORMAT_MISMATCH' if vehicle_class == 1 and CAR.fullmatch(compact) else 'UNSUPPORTED_PLATE_FORMAT'
        return outcome('REVIEW', reason, rule)
    serial = match['serial']
    digits = normalized(event.get('digits'))
    if digits and digits != serial:
        return outcome('REVIEW', 'AMBIGUOUS_OCR', rule)
    if not int(serial):
        return outcome('REVIEW', 'ZERO_REGISTRATION_NUMBER', rule)
    if serial.startswith('0'):
        return outcome('REVIEW', 'UNSUPPORTED_PLATE_FORMAT', rule)
    return outcome('VALID', None, rule)


def outcome(status, reason, rule=None):
    return dict(validation_status=status, validation_reason=reason, validation_rule=rule)

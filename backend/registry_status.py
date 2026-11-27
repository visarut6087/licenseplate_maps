REGISTRY_STATUS_LABELS = {
    'PENDING': 'กำลังตรวจสอบ',
    'MATCHED': 'พบทะเบียน',
    'NOT_REGISTERED': 'ไม่พบทะเบียน',
    'API_ERROR': 'เชื่อมต่อฐานข้อมูลไม่ได้',
    'REVIEW': 'รอตรวจสอบข้อมูล',
    'NOT_CHECKED': 'ยังไม่ได้ตรวจสอบ',
}


def registry_status_display(status, reason=None, match_status=None):
    if status == 'REVIEW' and match_status == 'EXACT_MATCH' and reason == 'OCR_CONSENSUS_PENDING':
        return 'พบทะเบียน — รอยืนยัน OCR'
    return REGISTRY_STATUS_LABELS.get(status, REGISTRY_STATUS_LABELS['NOT_CHECKED'])

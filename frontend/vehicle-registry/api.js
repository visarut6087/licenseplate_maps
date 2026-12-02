let base = 'http://127.0.0.1:8000';
try { base = localStorage.getItem('plate_api_url') || base; } catch {}
if (globalThis.document?.querySelector('meta[name="plate-api-origin"]')) base = globalThis.location.origin;

const messages = {
  map_storage_unavailable: 'บันทึกหรืออ่านไฟล์หมุดในโฟลเดอร์ Map ไม่ได้',
  temporary_registration_schema_update_required: 'ฐานข้อมูลยังต้องอัปเดตเพื่อรองรับการบันทึกจากเว็บ',
  temporary_registration_area_inactive: 'พื้นที่นี้ไม่ได้เปิดรับลงทะเบียน',
  temporary_registration_permissions_unavailable: 'บัญชีฐานข้อมูลยังไม่มีสิทธิ์ใช้งานทะเบียนผู้มาติดต่อ',
  temporary_registration_unavailable: 'ระบบทะเบียนผู้มาติดต่อยังไม่พร้อม',
  overlapping_registration: 'ทะเบียนนี้มีคำขอหรือสิทธิ์ที่ยังใช้งานได้ในพื้นที่เดียวกัน',
  invalid_registration_transition: 'สถานะรายการเปลี่ยนแล้ว กรุณาโหลดข้อมูลใหม่',
  registry_not_configured: 'ระบบทะเบียนยังตั้งค่าไม่ครบ กรุณาติดต่อผู้ดูแล',
  registry_documents_not_configured: 'ระบบยังไม่ได้ตั้งค่าสิทธิ์สำหรับเปิดเอกสาร',
  central_unauthorized: 'ระบบทะเบียนกลางปฏิเสธสิทธิ์ของ backend',
  central_forbidden: 'ระบบทะเบียนกลางไม่อนุญาตให้อ่านข้อมูลนี้',
  central_not_found: 'ไม่พบข้อมูลหรือไฟล์ หรือสิทธิ์เปิดไฟล์หมดอายุ กรุณาค้นหาใหม่',
  central_unavailable: 'ระบบทะเบียนกลางไม่ตอบสนอง กรุณาลองอีกครั้ง',
  invalid_response: 'ข้อมูลตอบกลับจากระบบทะเบียนกลางไม่ตรงกับรูปแบบที่กำหนด',
  invalid_request: 'หมายเลขทะเบียนหรือคำขอไม่ถูกต้อง',
  record_changed: 'ข้อมูลรายการนี้เปลี่ยนแล้ว กรุณาค้นหาใหม่',
  timeout: 'หมดเวลารอระบบทะเบียนกลาง',
  file_too_large: 'ไฟล์มีขนาดเกินกำหนด',
  registry_busy: 'ระบบทะเบียนกำลังรับคำขอจำนวนมาก กรุณาลองอีกครั้ง',
  evidence_not_found: 'ไม่พบภาพหลักฐาน',
};

export function registryRequest(action, params, signal, file = false) {
  return backendRequest('/api/vehicle-registry/' + action, params, signal, file);
}

export async function registryEvidence(eventId, kind, reference, signal) {
  const imagePath = encodeURIComponent(eventId) + '/' + kind;
  try {
    return await registryRequest('history-evidence/' + imagePath, {reference}, signal, true);
  } catch (error) {
    // An already-running backend may still require an evidence code that has been removed.
    const hostname = URL.parse(base)?.hostname;
    if (error.status !== 403 || error.code !== 'evidence_access_not_configured'
        || !['localhost', '127.0.0.1', '[::1]'].includes(hostname)) throw error;
    return backendRequest('/api/detection-logs/' + encodeURIComponent(eventId) + '/evidence/' + kind,
      null, signal, true);
  }
}

export async function backendRequest(path, params, signal, file = false, payload) {
  const target = URL.parse(base);
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(target?.hostname);
  if (!target || target.username || target.password || target.search || target.hash
    || (target.protocol !== 'https:' && !(target.protocol === 'http:' && loopback))) {
    throw new Error('ใช้ backend ผ่าน HTTPS หรือ localhost เท่านั้น');
  }
  let response;
  try {
    const url = new URL(target.href.replace(/\/+$/, '') + path);
    if (params) url.search = new URLSearchParams(params);
    response = await fetch(url, {
      method: 'GET', cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer',
      ...(payload === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)}),
      signal: AbortSignal.any([signal, AbortSignal.timeout(path.endsWith('/events') ? 5000 : 65000)]),
    });
  } catch (error) {
    if (signal.aborted) throw error;
    throw new Error(error.name === 'TimeoutError' ? messages.timeout : 'เชื่อมต่อ backend ไม่สำเร็จ');
  }
  if (response.ok && file) return response.blob();
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const code = data?.detail;
    const message = messages[code] || (response.status === 404 ? 'backend ยังไม่เปิด API ทะเบียนรถ' : 'โหลดข้อมูลไม่สำเร็จ');
    throw Object.assign(new Error(message), { status: response.status, code });
  }
  return data;
}

const form = document.querySelector('#report-filters');
const tabs = document.querySelector('#report-tabs');
const preset = document.querySelector('#date-preset');
const template = document.querySelector('#report-template');
const content = document.querySelector('#report-content');
const message = document.querySelector('#report-message');
const printButton = document.querySelector('#print-report');
const exports = [...document.querySelectorAll('[data-export]')];
const fields = form.elements;
const endpoint = (() => {
  if (document.querySelector('meta[name="plate-api-origin"]')) return location.origin;
  try { return localStorage.getItem('plate_api_url') || 'http://127.0.0.1:8000'; }
  catch { return 'http://127.0.0.1:8000'; }
})();
const clock = new Intl.DateTimeFormat('th-TH', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Bangkok' });
const day = new Intl.DateTimeFormat('th-TH', { dateStyle: 'medium', timeZone: 'Asia/Bangkok' });
const shortDay = new Intl.DateTimeFormat('th-TH', { day: 'numeric', month: 'short', timeZone: 'Asia/Bangkok' });
const iso = new Intl.DateTimeFormat('sv-SE', { dateStyle: 'short', timeZone: 'Asia/Bangkok' });
const number = new Intl.NumberFormat('th-TH', { maximumFractionDigits: 2 });
const weekdays = ['จ.', 'อ.', 'พ.', 'พฤ.', 'ศ.', 'ส.', 'อา.'];
const labels = {
  traffic: 'สถิติการตรวจพบ', cameras: 'กล้องและพื้นที่', registry: 'ทะเบียนรถ', visitors: 'ผู้มาติดต่อและการเข้าพื้นที่',
  ocr: 'คุณภาพ OCR', alerts: 'การแจ้งเตือน', storage: 'การจัดเก็บภาพ',
  summary: 'ช่วงที่เลือก', previous: 'ช่วงเปรียบเทียบ', timeline: 'จำนวนเหตุการณ์ตามเวลา', vehicle_types: 'ประเภทรถ',
  change: 'การเปลี่ยนแปลง', comparison: 'ช่วงเปรียบเทียบ',
  heatmap: 'การตรวจพบตามวันและชั่วโมง', by_camera: 'ผลตรวจสอบแยกตามกล้อง', by_area: 'พื้นที่ ณ เวลาตรวจพบ',
  registry_status: 'สถานะการตรวจทะเบียน', registry_outcomes: 'HTTP status ล่าสุดที่บันทึกต่อเหตุการณ์',
  province: 'จังหวัด', units: 'หน่วยงานที่มีอย่างน้อย 5 เหตุการณ์', registrations: 'ทะเบียนผู้มาติดต่อ',
  new_registrations_by_area_vehicle: 'รายการใหม่ตามพื้นที่และประเภทรถ', registration_snapshot: 'สถานะปัจจุบันทุกช่วงวัน',
  registration_actions: 'การเปลี่ยนสถานะตามเวลาที่บันทึก', area_access: 'ผลตรวจสิทธิ์แยกตามทิศทาง', visitor_hours: 'ชั่วโมงที่พบรถผู้มาติดต่อ',
  validation: 'ผลตรวจสอบ OCR', consensus: 'ความสอดคล้องของ OCR', conflicts: 'สถานะจังหวัดและผลเทียบประเภทรถ',
  attempts: 'จำนวนครั้งที่อ่านต่อเหตุการณ์', attempt_outcomes: 'ผลการอ่านที่บันทึก', confidence: 'การกระจายค่าความมั่นใจ',
  validation_reasons: 'รหัสเหตุผลที่บันทึก', forecast: 'ประมาณการขนาดภาพที่จะอัปโหลดเพิ่ม',
  error_breakdown: 'ผลไม่ผ่านและรอตรวจแยกตามกล้อง พื้นที่ และประเภทรถ',
  error_trend: 'ผลไม่ผ่านและรอตรวจตามเวลา',
  alert_outcomes: 'ผลแจ้งเตือนตามประเภทและระดับ', image_status: 'ประเภทภาพและสถานะอัปโหลด',
  upload_completion: 'ผลอัปโหลด', growth: 'ขนาดภาพจากรายการอัปโหลดในช่วงที่เลือก', staging: 'ภาพสำรองชั่วคราว',
  events: 'เหตุการณ์', confirmed: 'ยืนยันแล้ว', review: 'รอตรวจสอบ', invalid: 'ไม่ผ่าน', unique_plates: 'ทะเบียนไม่ซ้ำ',
  vehicle_type: 'ประเภทรถ', camera_id: 'กล้อง', area_id: 'พื้นที่', validation_status: 'ผลตรวจสอบ',
  valid_pct: 'ผ่าน (%)', hour: 'ชั่วโมง', weekday: 'วันในสัปดาห์', bucket: 'ช่วงเวลา',
  first_event_at: 'ตรวจพบครั้งแรกในช่วง', last_event_at: 'ตรวจพบครั้งสุดท้ายในช่วง',
  camera_connectivity_history: 'ประวัติกล้องออนไลน์/ออฟไลน์', fps_history: 'ประวัติ FPS',
  camera_history: 'ประวัติสถานะกล้องและ FPS',
  central_request_latency: 'เวลาเรียก Central API', ocr_attempt_latency: 'เวลาอ่าน OCR',
  system_incident_history: 'ประวัติเหตุขัดข้อง', storage_capacity: 'ความจุ Storage', storage_integrity_verification_history: 'ประวัติการยืนยันความสมบูรณ์ของภาพ',
  date_from: 'วันเริ่ม', date_to: 'วันสิ้นสุด', hour_from: 'ชั่วโมงเริ่ม', hour_to: 'ก่อนชั่วโมง',
  period: 'จัดกลุ่ม', source_type: 'แหล่ง', access_status: 'ผลตรวจสิทธิ์', template: 'เทมเพลต',
};
const states = {
  NOT_APPLICABLE: 'หมวดนี้ใช้กับเหตุการณ์จากกล้อง IP',
  NOT_COLLECTED: 'ยังไม่มีตัวอย่างสถานะกล้องหรือ FPS ในช่วงนี้',
  INCOMPATIBLE_FILTERS: 'ตัวกรองเหตุการณ์ตรวจจับใช้กับประวัติสถานะกล้องและ FPS ไม่ได้',
  MODULE_UNAVAILABLE: 'ฐานข้อมูลยังไม่มีตารางสำหรับหมวดนี้',
  SCHEMA_UPDATE_REQUIRED: 'ฐานข้อมูลมีฟิลด์สำหรับหมวดนี้ไม่ครบ',
  DATABASE_PERMISSION_REQUIRED: 'บัญชี PostgreSQL ยังไม่มีสิทธิ์อ่านหมวดนี้',
  TIMED_OUT: 'ใช้เวลาค้นหานานเกินกำหนด ลองเลือกช่วงวันที่สั้นลง',
};
const apiErrors = {
  analytics_audit_unavailable: 'บันทึกประวัติการส่งออกไม่ได้ กรุณาติดต่อผู้ดูแล',
  invalid_analytics_date_range: 'ตรวจสอบช่วงวันที่และชั่วโมงก่อนค้นหา ช่วงวันที่เลือกได้สูงสุด 366 วัน',
  postgresql_unavailable: 'ติดต่อ PostgreSQL สำหรับรายงานไม่ได้',
  local_access_only: 'เชื่อมต่อ Backend รายงานผ่านที่อยู่ที่ระบบอนุญาต',
};
let activeTab = 'traffic';
let activeQuery;
let controller;
let requestSequence = 0;

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function label(key) {
  return labels[key] || key.replaceAll('_', ' ');
}

function formatValue(value, key) {
  if (value === null || value === undefined) return '—';
  if (key.endsWith('_at') || key === 'bucket') return clock.format(new Date(value));
  if (typeof value === 'boolean') return value ? 'ใช่' : 'ไม่ใช่';
  if (typeof value === 'number') return key.endsWith('_id') ? String(value) : number.format(value);
  return String(value);
}

function detailLink(name, row, data, source) {
  if (!data.detail_allowed) return;
  let filter;
  switch (name) {
    case 'timeline': filter = ['bucket', row.bucket]; break;
    case 'by_camera': filter = ['camera_id', row.camera_id]; break;
    case 'by_area': filter = ['area_id', row.area_id]; break;
    case 'province': filter = ['province', row.province]; break;
    case 'vehicle_types': filter = ['vehicle_type', row.vehicle_type === 'UNKNOWN' ? null : row.vehicle_type]; break;
    case 'validation': filter = ['validation_status', row.validation_status]; break;
    case 'registry_status': filter = ['registry_status', row.status]; break;
  }
  if (!filter || filter[1] === null || !row.events) return;
  const query = new URLSearchParams(data.filters);
  query.set('source_type', source);
  query.set(filter[0], filter[1]);
  const link = node('a', 'ดูเหตุการณ์');
  link.href = 'detection-logs.html?analytics=1&' + query;
  return link;
}

function table(name, rows, data, source) {
  const block = node('div');
  block.append(node('h4', label(name)));
  if (!rows.length) {
    block.append(node('p', 'ไม่มีข้อมูลในช่วงที่เลือก'));
    return block;
  }
  const table = node('table');
  table.setAttribute('aria-label', label(name));
  const keys = Object.keys(rows[0]);
  const links = rows.map(row => detailLink(name, row, data, source));
  const linked = links.some(Boolean);
  const head = table.createTHead().insertRow();
  for (const key of keys) {
    const cell = node('th', label(key));
    cell.scope = 'col';
    head.append(cell);
  }
  if (linked) head.append(node('th', 'Detection Logs'));
  const body = table.createTBody();
  rows.forEach((row, index) => {
    const tr = body.insertRow();
    for (const key of keys) tr.insertCell().textContent = formatValue(row[key], key);
    if (linked) {
      const cell = tr.insertCell();
      const link = links[index];
      if (link) cell.append(link);
    }
  });
  const scroll = node('div', undefined, 'report-table');
  scroll.tabIndex = 0;
  scroll.append(table);
  block.append(scroll);
  return block;
}

function trafficPlot(rows, data, source) {
  const figure = node('figure', undefined, 'report-plot');
  const title = node('figcaption', 'จำนวนเหตุการณ์ตามเวลา');
  const toggle = node('button', 'แสดงกราฟเส้น', 'secondary');
  toggle.type = 'button';
  title.append(toggle);
  const canvas = node('canvas');
  canvas.width = 960;
  canvas.height = 220;
  canvas.setAttribute('role', 'img');
  canvas.setAttribute('aria-label', 'กราฟจำนวนเหตุการณ์ มีค่าในตารางจำนวนเหตุการณ์ตามเวลา');
  const ctx = canvas.getContext('2d');
  const x0 = 58, y0 = 175, end = 941;
  let isLine = false;
  const max = rows.reduce((top, row) => Math.max(top, row.events), 1);
  const scale = (end - x0) / rows.length;
  function draw() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#101e27';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.font = '15px sans-serif';
    ctx.fillStyle = '#c5dae5';
    ctx.strokeStyle = '#465e69';
    ctx.beginPath();
    ctx.moveTo(x0, 18);
    ctx.lineTo(x0, y0);
    ctx.lineTo(end, y0);
    ctx.stroke();
    ctx.fillText(number.format(max), 5, 25);
    ctx.fillText('0', 30, y0 + 4);
    ctx.fillText(shortDay.format(new Date(rows[0].bucket)), x0, 205);
    if (rows.length > 1) {
      ctx.textAlign = 'right';
      ctx.fillText(shortDay.format(new Date(rows.at(-1).bucket)), end, 205);
      ctx.textAlign = 'left';
    }
    ctx.fillStyle = '#a6dab9';
    ctx.strokeStyle = '#a6dab9';
    ctx.lineWidth = 2;
    ctx.beginPath();
    rows.forEach((row, i) => {
      const x = x0 + (i + 0.5) * scale;
      const height = Math.max(1, row.events / max * 148);
      if (isLine) {
        if (i === 0) ctx.moveTo(x, y0 - height);
        else ctx.lineTo(x, y0 - height);
      } else ctx.fillRect(x - scale * .32, y0 - height, Math.max(1, scale * .64), height);
    });
    if (isLine) {
      ctx.stroke();
      if (rows.length === 1) ctx.fillRect(x0 + scale * .5 - 3, y0 - 150, 6, 6);
    }
  }
  toggle.addEventListener('click', () => {
    isLine = !isLine;
    toggle.textContent = isLine ? 'แสดงกราฟแท่ง' : 'แสดงกราฟเส้น';
    draw();
  });
  if (data.detail_allowed) {
    canvas.style.cursor = 'pointer';
    canvas.addEventListener('click', event => {
      const bounds = canvas.getBoundingClientRect();
      const x = (event.clientX - bounds.left) * canvas.width / bounds.width;
      const index = Math.floor((x - x0) / scale);
      if (rows[index]) detailLink('timeline', rows[index], data, source)?.click();
    });
  }
  draw();
  figure.append(title, canvas);
  return figure;
}

function heatmap(rows) {
  const wrapper = node('div', undefined, 'report-heatmap');
  wrapper.tabIndex = 0;
  wrapper.append(node('h4', label('heatmap')));
  const grid = node('table');
  grid.setAttribute('aria-label', label('heatmap'));
  const head = grid.createTHead().insertRow();
  for (const value of ['วัน', ...Array.from({ length: 24 }, (_, i) => String(i).padStart(2, '0'))]) {
    const cell = node('th', value);
    cell.scope = 'col';
    head.append(cell);
  }
  const max = Math.max(...rows.map(row => row.events));
  const counts = new Map(rows.map(row => [row.weekday + ':' + row.hour, row.events]));
  const body = grid.createTBody();
  weekdays.forEach((weekday, index) => {
    const row = body.insertRow();
    const cell = node('th', weekday);
    cell.scope = 'row';
    row.append(cell);
    for (let hour = 0; hour < 24; hour++) {
      const count = counts.get((index + 1) + ':' + hour) || 0;
      const item = row.insertCell();
      item.textContent = number.format(count);
      item.style.setProperty('--activity', (100 * count / max) + '%');
      if (count / max > .55) item.style.setProperty('--heat-text', '#14212a');
    }
  });
  const peak = rows.reduce((best, row) => row.events > best.events ? row : best);
  wrapper.append(grid, node('p', `สูงสุดวัน ${weekdays[peak.weekday - 1]} เวลา ${peak.hour}:00 น. · ${number.format(peak.events)} เหตุการณ์`));
  return wrapper;
}

function trafficSummary(section, tables, data, source) {
  const totals = tables.summary[0];
  const previous = tables.previous[0];
  const metrics = node('dl', undefined, 'report-metrics');
  for (const key of ['events', 'confirmed', 'review', 'invalid', 'unique_plates']) {
    const item = node('div');
    const description = node('dd', number.format(totals[key]));
    if (key === 'review') {
      const link = detailLink('validation', { validation_status: 'REVIEW', events: totals.review }, data, source);
      if (link && ['REVIEW', undefined].includes(data.filters.validation_status)) {
        description.replaceChildren(link);
        link.textContent = number.format(totals[key]);
        link.setAttribute('aria-label', 'ดูเหตุการณ์รอตรวจสอบ ' + totals[key] + ' รายการ');
      }
    }
    item.append(node('dt', label(key)), description);
    metrics.append(item);
  }
  const delta = totals.events - previous.events;
  const percent = previous.events ? number.format(100 * delta / previous.events) + '%' : 'คำนวณ % ไม่ได้เมื่อช่วงก่อนหน้าเป็น 0';
  section.append(metrics, node('p', `เปลี่ยนแปลงจากช่วงก่อนหน้า ${number.format(delta)} เหตุการณ์ · ${percent}`));
  section.append(node('p', 'ทะเบียนไม่ซ้ำนับจากคู่ทะเบียนและจังหวัดที่ยืนยันแล้ว'));
  if (tables.timeline.length) section.append(trafficPlot(tables.timeline, data, source));
  if (tables.heatmap.length) section.append(heatmap(tables.heatmap));
}

function render(data) {
  content.replaceChildren();
  const filters = Object.entries(data.filters).map(([key, value]) => label(key) + ' ' + value);
  const last = new Date(new Date(data.end_exclusive).getTime() - 1);
  const comparisonEnd = new Date(new Date(data.comparison_end_exclusive).getTime() - 1);
  content.append(
    node('p', `ช่วงรายงาน ${day.format(new Date(data.start))} – ${day.format(last)} · ข้อมูล ณ ${clock.format(new Date(data.as_of))}`, 'report-meta'),
    node('p', filters.join(' · '), 'report-meta'),
  );
  if (Object.values(data.sources).some(sections => sections.traffic?.status === 'AVAILABLE')) {
    const incomplete = data.current_period_incomplete ? ' · ช่วงรายงานยังไม่สิ้นสุด' : '';
    content.append(node('p', `ช่วงเปรียบเทียบ ${day.format(new Date(data.comparison_start))} – ${day.format(comparisonEnd)}${incomplete}`, 'report-meta'));
  }
  for (const [source, sections] of Object.entries(data.sources)) {
    const region = node('section', undefined, 'report-source');
    const heading = node('h2', source === 'IP_CAMERA' ? 'IP Camera' : 'MP4 Testing');
    if (source === 'MP4') heading.append(node('small', 'TEST DATA'));
    region.append(heading);
    for (const [name, sectionData] of Object.entries(sections)) {
      const section = node('section', undefined, 'report-section');
      section.append(node('h3', label(name)));
      if (sectionData.status !== 'AVAILABLE') {
        section.append(node('p', states[sectionData.status] || 'ข้อมูลยังไม่พร้อม'));
      } else {
        const tables = sectionData.tables;
        if (name === 'traffic') trafficSummary(section, tables, data, source);
        if (name === 'visitors' && !tables.registrations) {
          section.append(node('p', 'ตัวกรองที่เลือกใช้กับการตรวจพบรถเท่านั้น จึงแสดงเฉพาะผลตรวจสิทธิ์และการตรวจพบรถผู้มาติดต่อ'));
        }
        const group = node('div', undefined, 'report-tables');
        for (const [metric, rows] of Object.entries(tables)) {
          if (metric !== 'heatmap') group.append(table(metric, rows, data, source));
        }
        section.append(group);
      }
      region.append(section);
    }
    content.append(region);
  }
  const missing = node('section', undefined, 'report-section');
  missing.append(node('h3', 'ข้อมูลที่ระบบยังไม่ได้เก็บ'), node('p', data.not_collected.map(label).join(' · ')));
  const definitions = node('details');
  definitions.append(node('summary', 'นิยามตัวชี้วัด'));
  for (const [metric, definition] of Object.entries(data.definitions)) {
    definitions.append(node('p', label(metric) + ' · ' + definition));
  }
  missing.append(definitions);
  content.append(missing);
}

function setMessage(text) {
  message.hidden = !text;
  message.textContent = text || '';
}

function applyPreset() {
  const today = new Date(iso.format(new Date()) + 'T00:00:00Z');
  const start = new Date(today);
  const end = new Date(today);
  switch (preset.value) {
    case 'custom': return;
    case 'yesterday': start.setUTCDate(start.getUTCDate() - 1); end.setUTCDate(end.getUTCDate() - 1); break;
    case '7': case '30': start.setUTCDate(start.getUTCDate() - Number(preset.value) + 1); break;
    case 'week': start.setUTCDate(start.getUTCDate() - (start.getUTCDay() + 6) % 7); break;
    case 'month': start.setUTCDate(1); break;
    case 'last-month': start.setUTCDate(1); start.setUTCMonth(start.getUTCMonth() - 1); end.setUTCDate(0); break;
    case 'year': start.setUTCMonth(0, 1); break;
  }
  fields.date_from.value = start.toISOString().slice(0, 10);
  fields.date_to.value = end.toISOString().slice(0, 10);
}

function query() {
  const entries = [...new FormData(form)].filter(([, value]) => value.trim());
  const params = new URLSearchParams(entries);
  params.set('template', activeTab === 'generator' ? template.value : activeTab);
  return params;
}

async function request(path, params, options = {}) {
  const response = await fetch(new URL('/api/analytics/v2/' + path + (params ? '?' + params : ''), endpoint), {
    credentials: 'same-origin', cache: 'no-store', ...options,
  });
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const text = apiErrors[data?.detail] || (response.status === 422
      ? 'ตรวจสอบรูปแบบตัวกรองรายงาน'
      : 'โหลดรายงานไม่สำเร็จ (HTTP ' + response.status + ')');
    throw new Error(text);
  }
  return response;
}

async function load() {
  const sequence = ++requestSequence;
  controller?.abort();
  controller = new AbortController();
  const params = query();
  activeQuery = undefined;
  exports.forEach(button => { button.disabled = true; });
  printButton.disabled = true;
  content.replaceChildren();
  content.setAttribute('aria-busy', 'true');
  setMessage('กำลังโหลดรายงาน…');
  try {
    const response = await request('report', params, { signal: controller.signal });
    const data = await response.json();
    if (sequence !== requestSequence) return;
    render(data);
    activeQuery = params;
    exports.forEach(button => { button.disabled = !data.export_allowed; });
    printButton.disabled = !data.export_allowed;
    setMessage();
  } catch (error) {
    if (sequence === requestSequence) setMessage(error.name === 'TypeError' ? 'ติดต่อ Backend รายงานไม่ได้' : error.message);
  } finally {
    if (sequence === requestSequence) content.setAttribute('aria-busy', 'false');
  }
}

function exportRequest(format, params) {
  const payload = Object.fromEntries(params);
  for (const field of ['hour_from', 'hour_to']) {
    if (field in payload) payload[field] = Number(payload[field]);
  }
  return request('export/' + format, null, {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
}

async function download(button) {
  const params = activeQuery;
  const fmt = button.dataset.export;
  button.disabled = true;
  try {
    const response = await exportRequest(fmt, params);
    const url = URL.createObjectURL(await response.blob());
    const link = node('a');
    link.href = url;
    link.download = 'analytics-' + params.get('template') + '.' + fmt;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    if (activeQuery === params) setMessage(error.message);
  } finally {
    if (activeQuery === params) button.disabled = false;
  }
}

async function printReport() {
  const params = activeQuery;
  printButton.disabled = true;
  try {
    const response = await exportRequest('print', params);
    const data = await response.json();
    if (activeQuery === params) {
      render(data);
      content.querySelector('details').open = true;
      window.print();
    }
  } catch (error) {
    if (activeQuery === params) setMessage(error.message);
  } finally {
    if (activeQuery === params) printButton.disabled = false;
  }
}

function activate(tab) {
  activeTab = tab;
  for (const button of tabs.querySelectorAll('button')) button.setAttribute('aria-pressed', String(button.dataset.template === tab));
  for (const field of form.querySelectorAll('[data-for]')) {
    field.hidden = !field.dataset.for.split(' ').includes(tab);
    field.querySelector('input, select').disabled = field.hidden;
  }
}

tabs.addEventListener('click', event => {
  const button = event.target.closest('button[data-template]');
  if (!button || button.dataset.template === activeTab) return;
  activate(button.dataset.template);
  if (form.reportValidity()) load();
});
preset.addEventListener('change', applyPreset);
for (const input of [fields.date_from, fields.date_to]) input.addEventListener('change', () => { preset.value = 'custom'; });
form.addEventListener('submit', event => { event.preventDefault(); load(); });
exports.forEach(button => button.addEventListener('click', () => download(button)));
printButton.addEventListener('click', printReport);
applyPreset();
activate(activeTab);
load();

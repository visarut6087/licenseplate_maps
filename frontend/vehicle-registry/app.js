import { backendRequest, registryEvidence, registryRequest } from './api.js';

const $ = (id) => document.getElementById(id);
const form = $('registry-search');
const fields = {
  plate: 'ทะเบียน', province_code: 'จังหวัด / รหัสจังหวัด', registrant: 'ผู้ลงทะเบียน', position: 'ตำแหน่ง',
  organization: 'หน่วยงาน', make: 'ยี่ห้อ', model: 'รุ่น', color: 'สีรถ',
  rg_owner: 'ค่า rg_owner', has_vehicle_image: 'ภาพรถ', has_license_file: 'เอกสารทะเบียน', has_tax_file: 'เอกสารภาษี',
};
const documents = [
  ['image', 'has_vehicle_image', 'เปิดภาพรถ'],
  ['license', 'has_license_file', 'ดาวน์โหลดเอกสารทะเบียน'],
  ['tax', 'has_tax_file', 'ดาวน์โหลดเอกสารภาษี'],
];
const extensions = new Map([
  ['image/jpeg', 'jpg'], ['image/png', 'png'], ['image/gif', 'gif'], ['image/webp', 'webp'], ['application/pdf', 'pdf'],
]);
const statuses = { MATCHED:'พบทะเบียน', NOT_REGISTERED:'ไม่พบทะเบียน', PENDING:'กำลังตรวจสอบ',
  API_ERROR:'เชื่อมต่อฐานข้อมูลไม่ได้', REVIEW:'รอตรวจสอบข้อมูล', NOT_CHECKED:'ยังไม่ได้ตรวจสอบ' };
const dateFormat = new Intl.DateTimeFormat('th-TH', {timeZone:'Asia/Bangkok', calendar:'gregory', dateStyle:'medium'});
const timeFormat = new Intl.DateTimeFormat('th-TH', {timeZone:'Asia/Bangkok', timeStyle:'medium'});
const modeLabels = {plate:'หมายเลขทะเบียน',name:'ชื่อ-สกุล',unit:'สังกัด / หน่วยงาน',camera:'กล้อง'};
const evidenceUrls = new Set();
let page = null, activeSearch, pending, detailRequest, history, selection, observer, evidenceEpoch = 0;
let camerasLoaded = false;
let documentRequest, imageUrl;

function el(tag, value) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
}

function text(id, value) {
  $(id).textContent = value;
}

function documentStatus(value) {
  return value === true ? 'มีข้อมูล' : value === false ? 'ไม่มี' : '—';
}

function notice(message) {
  $('registry-message').hidden = !message;
  text('registry-message', message);
}

function resetPage() {
  pending?.abort();
  activeSearch = null;
  page = null;
  form.reset();
  camerasLoaded = false;
  void configureSearch();
  $('search-button').disabled = false;
  clearResults('กรอกหมายเลขทะเบียนเพื่อเริ่มค้นหา');
  notice('');
}

function clearDetail() {
  detailRequest?.abort();
  selection = history = null;
  clearEvidence();
  $('registry-history').hidden = true;
  $('history-rows').replaceChildren();
  documentRequest?.abort();
  clearImage();
  $('registry-documents').replaceChildren();
  $('registry-documents').hidden = $('document-state').hidden = true;
  $('detail-fields').replaceChildren();
  $('detail-fields').hidden = true;
  $('detail-state').hidden = false;
  text('detail-state', 'เลือกทะเบียนในผลการค้นหา');
}

function clearResults(message) {
  $('results-scroll').hidden = $('registry-pages').hidden = $('result-count').hidden = true;
  $('registry-results').replaceChildren();
  $('results-state').hidden = !message;
  text('results-state', message);
  clearDetail();
}

async function configureSearch() {
  const kind = $('search-type').value;
  const cameraMode = kind === 'camera';
  $('query-label').hidden = $('plate-query').disabled = cameraMode;
  $('camera-label').hidden = $('camera-query').disabled = !cameraMode;
  $('camera-query').required = cameraMode;
  text('query-caption', modeLabels[kind]);
  $('plate-query').placeholder = kind === 'plate' ? 'เช่น กข 1234' : 'พิมพ์บางส่วนหรือทั้งหมด';
  text('registry-search-source', kind === 'plate' ? 'ค้นทะเบียนจาก Central API' : 'ค้นข้อมูลที่บันทึกใน SQLite ภายในระบบ');
  if (!cameraMode || camerasLoaded) return;
  const controller = new AbortController();
  const cameras = [];
  try {
    let offset = 0;
    while (true) {
      const result = await backendRequest('/api/camera-registry', {limit:200, offset}, controller.signal);
      cameras.push(...result.items);
      offset += result.items.length;
      if (offset >= result.total || !result.items.length) break;
    }
    $('camera-query').replaceChildren(new Option('เลือกกล้อง', ''),
      ...cameras.map(camera => new Option(camera.name, camera.id)));
    camerasLoaded = true;
  } catch (error) {
    if ($('search-type').value === 'camera') notice(error.message);
  }
}

async function find(query, offset) {
  pending?.abort();
  const controller = new AbortController();
  pending = controller;
  $('search-button').disabled = true;
  clearResults('กำลังค้นหาข้อมูลทะเบียน…');
  notice('');
  try {
    const results = await registryRequest('advanced-search', {...query, offset}, controller.signal);
    if (controller.signal.aborted) return;
    page = results;
    activeSearch = query;
    renderResults(results);
    document.dispatchEvent(new CustomEvent('plate:connection', { detail: true }));
  } catch (error) {
    if (controller.signal.aborted) return;
    clearResults('ไม่สามารถแสดงผลการค้นหา');
    notice(error.message);
    document.dispatchEvent(new CustomEvent('plate:connection', { detail: Boolean(error.status) }));
  } finally {
    if (pending === controller || !pending) $('search-button').disabled = false;
  }
}

function renderResults(results) {
  const rows = results.items.map((item) => {
    const row = el('tr');
    const plateCell = el('td');
    const button = el('button', item.plate || 'ดูรายละเอียด');
    button.type = 'button';
    button.setAttribute('aria-controls', 'registry-detail');
    button.addEventListener('click', () => void showDetail(item, row));
    plateCell.append(button);
    const detailsCell = el('td');
    const details = el('button', 'ดูรายละเอียด');
    details.type = 'button';
    details.addEventListener('click', () => void showDetail(item, row));
    detailsCell.append(details);
    row.append(plateCell, el('td', item.province || '—'), el('td', item.registrant || '—'),
      el('td', item.organization || '—'), el('td', item.status_display || statuses[item.status]),
      el('td', String(item.detections)), detailsCell);
    return row;
  });
  $('registry-results').replaceChildren(...rows);
  $('results-scroll').hidden = !rows.length;
  $('results-state').hidden = Boolean(rows.length);
  text('results-state', 'ไม่พบข้อมูลทะเบียน');
  $('result-count').hidden = false;
  text('result-count', results.count + ' รายการในหน้านี้');
  $('registry-pages').hidden = !results.hasMore && !results.offset;
  $('prev-page').disabled = !results.offset;
  $('next-page').disabled = !results.hasMore;
}

async function showDetail(record, row) {
  for (const entry of $('registry-results').children) entry.toggleAttribute('data-selected', entry === row);
  clearDetail();
  selection = record;
  text('detail-state', 'กำลังโหลดข้อมูลทะเบียนและประวัติ…');
  if (matchMedia('(max-width: 1250px)').matches) $('registry-detail').scrollIntoView({ block: 'nearest' });
  await loadDetail(0, true);
}

function renderCentral(result) {
  const record = result.central;
  const status = record ? statuses.MATCHED : ({
    unverified_link:'รอตรวจสอบข้อมูลทะเบียนกลาง', record_changed:'ข้อมูลทะเบียนกลางเปลี่ยนหรือไม่พบรายการเดิม',
    central_not_found:'ไม่พบทะเบียนในระบบกลาง', registry_not_configured:'ระบบทะเบียนกลางยังตั้งค่าไม่ครบ',
    timeout:'หมดเวลารอระบบทะเบียนกลาง',
  })[result.central_issue] || 'เชื่อมต่อระบบทะเบียนกลางไม่ได้';
  const attributes = record ? Object.entries(fields).flatMap(([key, label]) => [
    el('dt', label), el('dd', key.startsWith('has_') ? documentStatus(record[key]) : record[key] ?? '—'),
  ]) : [];
  if (activeSearch?.search_type !== 'plate') {
    attributes.push(el('dt', 'ผู้ลงทะเบียน ณ เวลาตรวจพบ'), el('dd', selection.registrant || '—'),
      el('dt', 'หน่วยงาน ณ เวลาตรวจพบ'), el('dd', selection.organization || '—'));
  }
  $('detail-fields').replaceChildren(el('dt', 'ทะเบียนกลางล่าสุด'), el('dd', status), ...attributes);
  $('detail-fields').hidden = false;
  $('detail-state').hidden = true;
  const buttons = [];
  for (const [kind, flag, label] of documents) {
    if (!record?.rg_id || record.documents_available === false || record[flag] !== true) continue;
    const button = el('button', label);
    button.type = 'button';
    button.className = 'secondary';
    button.addEventListener('click', () => void openDocument(String(record.rg_id), kind));
    buttons.push(button);
  }
  $('registry-documents').replaceChildren(...buttons);
  $('registry-documents').hidden = !buttons.length;
}

async function loadDetail(offset, includeCentral) {
  const record = selection;
  detailRequest?.abort();
  const controller = new AbortController();
  detailRequest = controller;
  try {
    const result = await registryRequest('vehicle-detail', {reference:record.reference, offset,
      include_central:includeCentral}, controller.signal);
    if (controller.signal.aborted) return;
    if (includeCentral) renderCentral(result);
    history = result.history;
    renderHistory();
  } catch (error) {
    if (controller.signal.aborted) return;
    const target = includeCentral ? 'detail-state' : 'history-state';
    $(target).hidden = false;
    text(target, error.message);
  }
}

function clearEvidence() {
  evidenceEpoch++;
  observer?.disconnect();
  if ($('evidence-zoom').open) $('evidence-zoom').close();
  $('evidence-zoom-image').removeAttribute('src');
  for (const url of evidenceUrls) URL.revokeObjectURL(url);
  evidenceUrls.clear();
}

function renderHistory() {
  clearEvidence();
  $('registry-history').hidden = false;
  const status = history.items.length ? (history.linkage === 'REVIEW' ? 'รอตรวจสอบการเชื่อมโยง แสดงเฉพาะเหตุการณ์ที่เลือก' : '')
    : (history.linkage === 'REVIEW' ? 'รอตรวจสอบการเชื่อมโยงประวัติ' : 'ยังไม่มีประวัติการตรวจพบ');
  $('history-state').hidden = !status;
  text('history-state', status);
  $('history-pages').hidden = history.total <= history.limit;
  $('history-prev').disabled = !history.offset;
  $('history-next').disabled = history.offset + history.limit >= history.total;
  $('history-rows').replaceChildren(...history.items.map(event => {
    const entry = el('article');
    entry.className = 'history-event';
    entry.dataset.eventId = event.event_id;
    const timestamp = new Date(event.detected_at);
    const source = event.source_name || '—';
    entry.append(el('strong', '#' + event.order + ' · ' + dateFormat.format(timestamp) + ' · ' + timeFormat.format(timestamp)),
      el('p', event.source_kind === 'video' ? 'ไฟล์ MP4 · ' + source : 'กล้อง · ' + source));
    if (event.location) entry.append(el('p', event.location));
    if (Number.isFinite(event.media_seconds)) entry.append(el('p', 'ตำแหน่งในวิดีโอ · ' + event.media_seconds.toFixed(2) + ' วินาที'));
    if (event.recorded_registrant || event.recorded_organization) {
      entry.append(el('p', 'ข้อมูล ณ เวลาตรวจพบ · ' +
        [event.recorded_registrant, event.recorded_organization].filter(Boolean).join(' · ')));
    }
    const images = el('div');
    images.className = 'registry-evidence';
    entry.append(images);
    return entry;
  }));
  if (history.items.length) observeEvidence();
}

function observeEvidence() {
  observer?.disconnect();
  observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      observer.unobserve(entry.target);
      if (!entry.target.querySelector('.registry-evidence').children.length) loadEvidence(entry.target);
    }
  });
  for (const row of $('history-rows').children) observer.observe(row);
}

function loadEvidence(entry) {
  const target = entry.querySelector('.registry-evidence');
  const epoch = evidenceEpoch;
  const reference = selection.reference;
  const signal = detailRequest.signal;
  for (const [kind, label] of [['full','ภาพเต็ม'], ['crop','ภาพ Crop ทะเบียน']]) {
    const figure = el('figure');
    const info = el('p', 'กำลังโหลดภาพ…');
    figure.append(el('figcaption', label), info);
    target.append(figure);
    void registryEvidence(entry.dataset.eventId, kind, reference, signal).then(blob => {
      if (signal.aborted || epoch !== evidenceEpoch) return;
      const url = URL.createObjectURL(blob);
      evidenceUrls.add(url);
      const img = el('img');
      img.alt = label;
      img.src = url;
      const button = el('button');
      button.type = 'button';
      button.setAttribute('aria-label', 'ขยาย' + label);
      button.append(img);
      button.addEventListener('click', () => {
        $('evidence-zoom-image').src = url;
        $('evidence-zoom').showModal();
      });
      info.replaceWith(button);
    }).catch(error => {
      if (signal.aborted || epoch !== evidenceEpoch) return;
      info.textContent = error.status === 404 ? 'ไม่พบภาพหลักฐาน' : error.message;
    });
  }
}

function clearImage() {
  $('vehicle-image').hidden = true;
  $('vehicle-image').removeAttribute('src');
  if (imageUrl) URL.revokeObjectURL(imageUrl);
  imageUrl = null;
}

async function openDocument(id, kind) {
  documentRequest?.abort();
  clearImage();
  const controller = new AbortController();
  documentRequest = controller;
  $('document-state').hidden = false;
  text('document-state', 'กำลังโหลดไฟล์…');
  try {
    const blob = await registryRequest(id + '/' + kind, null, controller.signal, true);
    if (controller.signal.aborted) return;
    const extension = extensions.get(blob.type);
    if (!extension || (kind === 'image' && !blob.type.startsWith('image/'))) {
      throw new Error('ประเภทไฟล์ไม่รองรับ');
    }
    const url = URL.createObjectURL(blob);
    if (kind === 'image') {
      imageUrl = url;
      $('vehicle-image').src = url;
      $('vehicle-image').hidden = false;
    } else {
      const link = el('a');
      link.href = url;
      link.download = kind + '.' + extension;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    $('document-state').hidden = true;
  } catch (error) {
    if (controller.signal.aborted) return;
    text('document-state', error.message);
  }
}

$('vehicle-image').addEventListener('error', () => {
  clearImage();
  $('document-state').hidden = false;
  text('document-state', 'เปิดภาพรถไม่ได้');
});

form.addEventListener('submit', (event) => {
  event.preventDefault();
  const search_type = $('search-type').value;
  const q = $(search_type === 'camera' ? 'camera-query' : 'plate-query').value.trim();
  if (q) void find({search_type, q}, 0);
});
$('search-type').addEventListener('change', () => {
  pending?.abort();
  activeSearch = page = null;
  $('search-button').disabled = false;
  $('plate-query').value = '';
  clearResults('กรอกข้อมูลเพื่อเริ่มค้นหา');
  notice('');
  void configureSearch();
});
$('prev-page').addEventListener('click', () => { if (page) void find(activeSearch, Math.max(0, page.offset - page.limit)); });
$('next-page').addEventListener('click', () => { if (page) void find(activeSearch, page.offset + page.limit); });
$('history-prev').addEventListener('click', () => void loadDetail(Math.max(0, history.offset - history.limit), false));
$('history-next').addEventListener('click', () => void loadDetail(history.offset + history.limit, false));
window.addEventListener('pagehide', resetPage);

import {backendRequest} from './api.js';

const endpoint = '/api/vehicle-registry/temporary';
const byId = id => document.getElementById(id);
const filters = byId('temporary-filters');
const form = byId('temporary-create');
const createPanel = byId('temporary-create-panel');
const createButton = byId('temporary-new');
const rows = byId('temporary-rows');
const notice = byId('temporary-message');
const previous = byId('temporary-prev');
const next = byId('temporary-next');
const pageSize = 25;
const dates = new Intl.DateTimeFormat('th-TH', {timeZone:'Asia/Bangkok', dateStyle:'short', timeStyle:'short'});
const labels = {PENDING_APPROVAL:'รออนุมัติ', ACTIVE:'ใช้งานได้', EXPIRED:'หมดอายุ', REJECTED:'ไม่อนุมัติ',
  REVOKED:'ยกเลิกสิทธิ์', NOT_YET_VALID:'ยังไม่ถึงเวลาเริ่ม'};
const actions = {approve:'อนุมัติ', reject:'ไม่อนุมัติ', revoke:'ยกเลิกสิทธิ์'};
let offset = 0;
let pending;

function replaceOptions(select, options, placeholder) {
  const selected = select.value;
  select.replaceChildren(new Option(placeholder, ''), ...options);
  if ([...select.options].some(option => option.value === selected)) select.value = selected;
}

function showCreateForm(open) {
  createPanel.hidden = !open;
  createButton.setAttribute('aria-expanded', String(open));
  if (open) form.elements.owner_name.focus();
}

function countdown() {
  for (const cell of rows.querySelectorAll('[data-expires]')) {
    const seconds = Math.max(0, Math.ceil((Number(cell.dataset.expires) - Date.now()) / 1000));
    cell.textContent = seconds ? [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map(part => String(part).padStart(2, '0')).join(':') : 'หมดเวลา';
  }
}

function renderItem(item) {
  const tr = rows.insertRow();
  const active = item.effective_status === 'ACTIVE';
  const displayTime = value => value && item.effective_status !== 'PENDING_APPROVAL'
    ? dates.format(new Date(value)) : '—';
  for (const value of [item.registration_no, item.plate_number, item.province, item.owner_name,
    item.area_name, displayTime(item.valid_from), displayTime(item.valid_until)]) {
    tr.insertCell().textContent = value ?? '—';
  }
  const remaining = tr.insertCell();
  remaining.textContent = '—';
  if (active && item.valid_until) remaining.dataset.expires = Date.parse(item.valid_until);
  tr.insertCell().textContent = labels[item.effective_status] ?? item.effective_status;
  const controls = tr.insertCell();
  if (item.effective_status === 'EXPIRED' &&
      [...form.elements.area_id.options].some(option => option.value === item.area_id)) {
    const renew = document.createElement('button');
    renew.type = 'button';
    renew.className = 'secondary';
    renew.textContent = 'ลงทะเบียนใหม่';
    renew.addEventListener('click', async () => {
      renew.disabled = true;
      try {
        const detail = await backendRequest(endpoint + '/' + encodeURIComponent(item.registration_id),
          null, new AbortController().signal);
        for (const field of Object.keys(Object.fromEntries(new FormData(form)))) {
          form.elements[field].value = detail[field] ?? '';
        }
        showCreateForm(true);
      } catch (error) {
        notice.textContent = error.message;
      } finally {
        renew.disabled = false;
      }
    });
    controls.append(renew);
  }
  const available = item.effective_status === 'PENDING_APPROVAL' ? ['approve','reject']
    : (active ? ['revoke'] : []);
  for (const action of item.registration_source === 'WEB' ? available : []) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'secondary';
    button.textContent = actions[action];
    button.addEventListener('click', async () => {
      const reason = window.prompt('เหตุผลสำหรับการ' + actions[action])?.trim();
      if (!reason) return;
      button.disabled = true;
      try {
        await backendRequest(endpoint + '/' + encodeURIComponent(item.registration_id) + '/' + action,
          null, new AbortController().signal, false, {reason});
        await load('บันทึกการดำเนินการแล้ว');
      } catch (error) {
        notice.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
    controls.append(button);
  }
}

async function load(successMessage) {
  pending?.abort();
  const controller = new AbortController();
  pending = controller;
  rows.replaceChildren();
  byId('temporary-summary').replaceChildren();
  createButton.disabled = true;
  previous.disabled = next.disabled = true;
  notice.textContent = 'กำลังโหลดรายการ…';
  const params = {limit:pageSize, offset};
  for (const [key, value] of new FormData(filters)) if (value) params[key] = value;
  try {
    const data = await backendRequest(endpoint, params, controller.signal);
    if (controller.signal.aborted) return;
    replaceOptions(filters.elements.area_id, data.areas.map(area => new Option(area.area_name, area.area_id)), 'ทั้งหมด');
    replaceOptions(form.elements.area_id, data.areas.map(area => new Option(area.area_name, area.area_id)), 'เลือกพื้นที่');
    replaceOptions(form.elements.province, data.provinces.map(province => new Option(province, province)), 'เลือกจังหวัด');
    createButton.disabled = false;
    form.querySelector('button[type="submit"]').disabled = !data.areas.length;
    for (const [key, label] of Object.entries({today:'ลงทะเบียนวันนี้', pending:'รออนุมัติ', active:'ใช้งานได้',
      expired:'หมดอายุ', revoked:'ยกเลิก'})) {
      const group = document.createElement('div');
      const term = document.createElement('dt');
      const count = document.createElement('dd');
      term.textContent = label;
      count.textContent = new Intl.NumberFormat('th-TH').format(data.summary[key]);
      group.append(term, count);
      byId('temporary-summary').append(group);
    }
    data.items.forEach(renderItem);
    countdown();
    const count = data.items.length;
    const listMessage = count ? 'แสดงรายการลงทะเบียน ' + count.toLocaleString('th-TH') + ' รายการ'
      : 'ไม่มีรายการลงทะเบียน';
    notice.textContent = successMessage ? successMessage + ' · ' + listMessage : listMessage;
    previous.disabled = offset === 0;
    next.disabled = !data.has_more;
  } catch (error) {
    if (!controller.signal.aborted) {
      showCreateForm(false);
      notice.textContent = error.message;
    }
  }
}

createButton.addEventListener('click', () => {
  if (createPanel.hidden) form.reset();
  showCreateForm(createPanel.hidden);
});
filters.addEventListener('submit', event => { event.preventDefault(); offset = 0; load(); });
previous.addEventListener('click', () => { offset = Math.max(0, offset - pageSize); load(); });
next.addEventListener('click', () => { offset += pageSize; load(); });
form.addEventListener('submit', async event => {
  event.preventDefault();
  const submit = form.querySelector('button[type="submit"]');
  submit.disabled = true;
  try {
    await backendRequest(endpoint, null, new AbortController().signal, false, Object.fromEntries(new FormData(form)));
    form.reset();
    showCreateForm(false);
    offset = 0;
    await load('ส่งคำขอลงทะเบียนแล้ว');
  } catch (error) {
    notice.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
setInterval(countdown, 1000);
load().then(() => {
  const url = new URL(location.href);
  const areaId = url.searchParams.get('area_id');
  if (!areaId || ![...form.elements.area_id.options].some(option => option.value === areaId)) return;
  form.elements.area_id.value = areaId;
  showCreateForm(true);
  url.searchParams.delete('area_id');
  history.replaceState(history.state, '', url);
});

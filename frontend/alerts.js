import {backendRequest} from './vehicle-registry/api.js';

const byId = id => document.getElementById(id);
const status = byId('alerts-status');
const filters = byId('alerts-filters');
const prev = byId('alerts-prev');
const next = byId('alerts-next');
const detail = byId('alert-detail');
const actionForm = byId('alert-action');
const actionOptions = [...actionForm.elements.action.options];
const tabButtons = [...document.querySelectorAll('[data-view]')];
const take = 25;
const dates = new Intl.DateTimeFormat('th-TH', {timeZone:'Asia/Bangkok', dateStyle:'short', timeStyle:'short'});
let view = 'alerts', offset = 0, currentAlert, listRequest, detailRequest;

function node(tag, value = '') {
  const item = document.createElement(tag);
  item.textContent = value ?? '—';
  return item;
}

function message(value) {
  status.hidden = !value;
  status.textContent = value;
}

function updateReasonInput() {
  const falsePositive = actionForm.elements.action.value === 'false-positive';
  actionForm.elements.reason.closest('label').hidden = falsePositive;
  byId('alert-false-positive-reason').hidden = !falsePositive;
}

async function openAlert(id) {
  detailRequest?.abort();
  const controller = new AbortController();
  detailRequest = controller;
  currentAlert = id;
  detail.hidden = true;
  try {
    const path = '/api/alerts/' + encodeURIComponent(id);
    const [alert, history] = await Promise.all([
      backendRequest(path, null, controller.signal), backendRequest(path + '/actions', null, controller.signal),
    ]);
    if (controller.signal.aborted) return;
    byId('alert-fields').replaceChildren(...Object.entries({
      'ประเภท':alert.alert_type, 'สถานะ':alert.alert_status, 'ทะเบียน':alert.plate_number,
      'จังหวัด':alert.province, 'เหตุผล':alert.reason_code, 'ผล OCR':alert.validation_status,
    }).flatMap(([label,value]) => [node('dt',label),node('dd',value)]));
    byId('alert-history').replaceChildren(...history.map(item => node('li', [
      item.action_type, dates.format(new Date(item.performed_at)), item.action_reason,
    ].filter(Boolean).join(' · '))));
    const allowed = alert.allowed_actions || [];
    actionForm.elements.action.replaceChildren(...actionOptions.filter(option => allowed.includes(option.value)));
    actionForm.hidden = !allowed.length;
    updateReasonInput();
    byId('alert-evidence').replaceChildren();
    detail.hidden = false;
    for (const [kind, label] of [['full','ภาพเต็ม'], ['crop','ภาพป้าย']]) {
      const evidence = alert.evidence?.[kind];
      if (evidence !== path + '/evidence/' + kind) continue;
      const frame = node('div', 'กำลังโหลด' + label);
      byId('alert-evidence').append(frame);
      backendRequest(evidence, null, controller.signal, true).then(blob => {
        if (controller.signal.aborted) return;
        const image = document.createElement('img');
        const url = URL.createObjectURL(blob);
        image.alt = label;
        image.addEventListener('load', () => URL.revokeObjectURL(url), {once:true});
        image.addEventListener('error', () => URL.revokeObjectURL(url), {once:true});
        image.src = url;
        frame.replaceChildren(image);
      }).catch(() => { if (!controller.signal.aborted) frame.textContent = 'ไม่พบ' + label; });
    }
  } catch (error) {
    if (!controller.signal.aborted) message(error.message);
  }
}

async function load() {
  listRequest?.abort();
  const controller = new AbortController();
  listRequest = controller;
  const rows = byId('alerts-rows');
  const cards = byId('alerts-summary');
  rows.replaceChildren();
  cards.hidden = true;
  prev.disabled = next.disabled = true;
  message('กำลังโหลดรายการ…');
  const isAlerts = view === 'alerts';
  const parameters = {limit:take,offset};
  if (isAlerts) for (const [key,value] of new FormData(filters)) if (value) parameters[key] = value;
  const fields = isAlerts
    ? [['severity','ระดับ'],['alert_type','ประเภท'],['plate_number','ทะเบียน'],['province','จังหวัด'],
      ['reason_code','เหตุผล'],['alert_status','สถานะ']]
    : [['priority','ระดับ'],['plate_number','ทะเบียน'],['province','จังหวัด'],['category','หมวดหมู่'],
      ['reason','เหตุผล'],['status','สถานะ']];
  byId('alerts-headers').replaceChildren(...fields.map(([,label]) => node('th',label)));
  if (isAlerts) byId('alerts-headers').append(node('th','รายละเอียด'));
  try {
    const [result, summary] = await Promise.all([
      backendRequest('/api/' + view, parameters, controller.signal),
      isAlerts ? backendRequest('/api/alerts/summary', null, controller.signal) : null,
    ]);
    if (controller.signal.aborted) return;
    if (summary) {
      cards.replaceChildren(...[['new','รายการใหม่'],['high','ระดับสูงที่ยังไม่รับทราบ']].map(([key,label]) => {
        const card = node('div'); card.append(node('dt',label),node('dd',summary[key])); return card;
      }));
      cards.hidden = false;
    }
    for (const record of result.items) {
      const row = node('tr');
      row.append(...fields.map(([field]) => node('td',record[field])));
      if (isAlerts) {
        const cell = node('td'), button = node('button','เปิดรายละเอียด');
        button.type = 'button';
        button.addEventListener('click', () => void openAlert(record.alert_id));
        cell.append(button); row.append(cell);
      }
      rows.append(row);
    }
    message(result.items.length ? '' : 'ไม่มีรายการ');
    prev.disabled = offset === 0;
    next.disabled = !result.has_more;
  } catch (error) {
    if (!controller.signal.aborted) message(error.status === 503 ? 'ฐานข้อมูล Alerts & Watchlist ยังไม่พร้อม' : error.message);
  }
}

for (const button of tabButtons) button.addEventListener('click', () => {
  view = button.dataset.view;
  offset = 0;
  detailRequest?.abort();
  detail.hidden = true;
  filters.hidden = view !== 'alerts';
  for (const tab of tabButtons) tab.setAttribute('aria-pressed', String(tab === button));
  void load();
});
filters.addEventListener('submit', event => {event.preventDefault();offset=0;void load();});
prev.addEventListener('click', () => {offset=Math.max(0,offset-take);void load();});
next.addEventListener('click', () => {offset+=take;void load();});
actionForm.elements.action.addEventListener('change', updateReasonInput);
actionForm.addEventListener('submit', async event => {
  event.preventDefault();
  const id = currentAlert;
  const action = actionForm.elements.action.value;
  const reason = action === 'false-positive' ? actionForm.elements.false_positive_reason.value
    : actionForm.elements.reason.value.trim() || null;
  const submit = actionForm.querySelector('button');
  submit.disabled = true;
  try {
    await backendRequest('/api/alerts/' + encodeURIComponent(id) + '/' + action,
      null, new AbortController().signal, false, {reason});
    actionForm.reset();
    await load();
    if (view === 'alerts' && currentAlert === id) await openAlert(id);
  } catch (error) {
    message(error.message);
  } finally {submit.disabled = false;}
});
void load();

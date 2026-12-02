'use strict';

const $ = (id) => document.getElementById(id);
let API = 'http://127.0.0.1:8000';
try { API = localStorage.getItem('plate_api_url') || API; } catch {}
if (document.querySelector('meta[name="plate-api-origin"]')) API = '';
const labels = {
  unknown: 'ไม่ทราบสถานะ', starting: 'กำลังเชื่อมต่อ', running: 'กำลังสตรีม',
  stopped: 'หยุดแล้ว', reconnecting: 'กำลังเชื่อมต่อใหม่', error: 'เชื่อมต่อขัดข้อง',
};
const registryPath = '/api/camera-registry';
const form = $('editor');
const fields = ['name', 'source_id', 'location_label', 'latitude', 'longitude', 'description', 'notes'];
const loginFields = ['url', 'username', 'password'];
const dateFormat = new Intl.DateTimeFormat('th-TH', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Bangkok' });
const leaflet = window.L;
const offline = (camera) => ['error', 'reconnecting'].includes(camera.status);
const pinned = (camera) => camera.latitude !== null && camera.longitude !== null;
const coords = (camera) => [camera.latitude, camera.longitude];

let cameras = [];
let sources = [];
let selected = null;
let loaded = false;
let fetching = false;
let saving = false;
let revision = 0;
let edit = null;
let placing = false;
let toastTimer;
let map, tiles, draft;
let mapTimer;
let tileFailures = 0;
const markers = new Map();

function element(tag, value, className) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (className) item.className = className;
  return item;
}

function action(label, handler, className = 'secondary') {
  const button = element('button', label, className);
  button.type = 'button';
  button.addEventListener('click', handler);
  return button;
}

async function api(path, method = 'GET', data) {
  let response;
  try {
    response = await fetch(API + path, {
      method, signal: AbortSignal.timeout(8000), cache: 'no-store',
      ...(data === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }),
    });
  } catch {
    setBackendConnection(false);
    throw new Error('ติดต่อ API ไม่สำเร็จ กรุณาตรวจสอบว่า backend ทำงานอยู่แล้วลองอีกครั้ง');
  }
  setBackendConnection(true);
  if (response.ok) return response.status === 204 ? null : response.json();
  const messages = {
    400: 'คำขอไม่ถูกต้อง กรุณาตรวจข้อมูลแล้วลองอีกครั้ง',
    404: 'ไม่พบกล้องนี้ในทะเบียนแล้ว กรุณาโหลดข้อมูลอีกครั้ง',
    409: 'ชื่อหรือแหล่งภาพซ้ำ หรือแหล่งภาพที่เลือกไม่พร้อมใช้งาน กรุณาตรวจข้อมูลแล้วลองอีกครั้ง',
    422: 'กรุณาตรวจชื่อ พิกัดทั้งคู่ และใช้ข้อความที่ไม่มี URL',
  };
  throw new Error(messages[response.status] || 'ระบบทะเบียนกล้องมีปัญหา กรุณาลองอีกครั้ง');
}

function setBackendConnection(online) {
  document.dispatchEvent(new CustomEvent('plate:connection', { detail: online }));
}

function notice(message) {
  $('toast').textContent = message;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 4500);
}

async function refresh(showLoading = false) {
  if (fetching) return;
  fetching = true;
  const requestedRevision = revision;
  $('retry').hidden = true;
  if (showLoading) {
    $('api-feedback').textContent = 'กำลังโหลดทะเบียนกล้อง…';
    $('api-feedback').hidden = false;
  }
  try {
    const first = await api(registryPath + '?limit=200');
    const next = [...first.items];
    for (let offset = 200; offset < first.total; offset += 200) {
      next.push(...(await api(registryPath + '?limit=200&offset=' + offset)).items);
    }
    if (requestedRevision !== revision || saving) return;
    const unique = [...new Map(next.map((camera) => [camera.id, camera])).values()];
    if (!loaded || JSON.stringify(unique) !== JSON.stringify(cameras)) {
      const initial = !loaded;
      loaded = true;
      cameras = unique;
      if (!edit && !current()) selected = null;
      render();
      if (initial) fitPins();
    }
    $('api-feedback').hidden = true;
    $('add-camera').disabled = Boolean(edit);
  } catch (error) {
    $('api-feedback').textContent = error.message + (loaded ? ' กำลังแสดงข้อมูลล่าสุดที่โหลดได้' : '');
    $('api-feedback').hidden = false;
    $('retry').hidden = false;
  } finally {
    $('roster-loading').hidden = true;
    $('browse').setAttribute('aria-busy', 'false');
    fetching = false;
    scheduleRefresh();
  }
}

function statusNode(camera) {
  const status = element('span', labels[camera.status], 'camera-status');
  status.dataset.status = camera.status;
  return status;
}

function current() {
  return cameras.find((camera) => camera.id === selected);
}

function choose(camera, centerMap = false) {
  if (edit) return;
  if (!centerMap && ![...$('roster').querySelectorAll('button')].some((button) => button.dataset.cameraId === camera.id)) {
    $('search').value = '';
    $('filter').value = 'all';
  }
  togglePanel('roster', true);
  selected = camera.id;
  render();
  if (centerMap) centerPin(camera);
}

function render() {
  for (const [key, value] of Object.entries({
    total: cameras.length,
    running: cameras.filter((camera) => camera.status === 'running').length,
    offline: cameras.filter(offline).length,
    unknown: cameras.filter((camera) => camera.status === 'unknown').length,
    unpinned: cameras.filter((camera) => !pinned(camera)).length,
  })) $('count-' + key).textContent = value;

  const query = $('search').value.trim().toLocaleLowerCase();
  const filter = $('filter').value;
  const visible = cameras.filter((camera) => {
    const searchable = [camera.name, camera.id, camera.location_label].join(' ').toLocaleLowerCase();
    const matches = filter === 'all' || filter === camera.status
      || (filter === 'offline' && offline(camera)) || (filter === 'unpinned' && !pinned(camera));
    return matches && searchable.includes(query);
  });
  const focusedRow = document.activeElement?.dataset.cameraId;
  const rows = visible.map((camera) => {
    const row = element('li');
    const button = action(undefined, () => choose(camera, true));
    button.dataset.cameraId = camera.id;
    button.setAttribute('aria-pressed', String(camera.id === selected));
    const title = element('span', undefined, 'camera-row-title');
    title.append(element('strong', camera.name), statusNode(camera));
    button.append(title, element('span', [
      'กล้อง IP', camera.location_label, pinned(camera) ? 'มีหมุด' : 'ยังไม่มีหมุด',
    ].filter(Boolean).join(' · '), 'camera-row-meta'), element('span', camera.id, 'camera-row-meta'));
    row.append(button);
    return row;
  });
  $('roster').replaceChildren(...rows);
  if (focusedRow) {
    const target = rows.find((row) => row.firstChild.dataset.cameraId === focusedRow)?.firstChild || $('search');
    if (!target.closest('[hidden]')) target.focus({ preventScroll: true });
  }
  $('roster-count').textContent = visible.length + ' กล้อง';
  $('roster-empty').hidden = visible.length > 0;
  $('empty-message').textContent = cameras.length ? 'ไม่พบกล้องที่ตรงกับตัวกรอง' : 'ยังไม่มีกล้องในทะเบียน';
  $('empty-add').hidden = cameras.length > 0;

  renderDetails();
  renderPins();
}

function renderDetails() {
  const camera = current();
  const details = $('details');
  details.hidden = !camera || Boolean(edit);
  if (details.hidden) return;
  // Keep focus and action handlers in place when a background refresh has no detail changes.
  const signature = JSON.stringify(camera);
  if (details.dataset.signature === signature) return;
  details.dataset.signature = signature;
  const focused = details.contains(document.activeElement) ? document.activeElement.textContent : null;
  const heading = element('div', undefined, 'panel-head');
  heading.append(element('h2', camera.name), statusNode(camera));
  const info = element('dl');
  const entries = [
    ['รหัสกล้อง', camera.id], ['ประเภท', 'กล้อง IP'],
    ['รหัสแหล่งภาพ', camera.source_id || 'ยังไม่ได้ผูก'],
    ['การผูกแหล่งภาพ', camera.source_present ? 'พบในหน้าสตรีมมิ่ง'
      : camera.source_id ? 'ไม่พบแหล่งภาพเดิม · เลือกแหล่งภาพใหม่ในการแก้ไข' : 'ยังไม่ได้ผูก'],
    ['ตำแหน่ง', camera.location_label || '—'],
    ['พิกัด', pinned(camera) ? coords(camera).join(', ') : 'ยังไม่มีหมุด'],
    ['แก้ไขล่าสุด', dateFormat.format(new Date(camera.updated_at))],
  ];
  if (camera.description) entries.push(['คำอธิบาย', camera.description]);
  if (camera.notes) entries.push(['หมายเหตุ', camera.notes]);
  for (const [label, value] of entries) info.append(element('dt', label), element('dd', value));
  const actions = element('div', undefined, 'form-actions');
  const stream = element('a', 'เปิดหน้าสตรีมมิ่ง', 'button secondary');
  stream.href = liveUrl(camera);
  actions.append(stream, action('แก้ไข', () => openEditor(current())),
    action('นำออกจากทะเบียน', () => archive(current()), 'danger'));
  details.replaceChildren(heading, info, actions);
  if (focused) [...actions.children].find((node) => node.textContent === focused)?.focus({ preventScroll: true });
}

function liveUrl(camera) {
  if (!camera.source_present || !camera.source_id) return 'index.html';
  return 'index.html?' + new URLSearchParams({ source: camera.source_id, camera: camera.id });
}

function confirmAction(title, message, label) {
  const dialog = $('confirm-action');
  $('confirm-title').textContent = title;
  $('confirm-message').textContent = message;
  $('confirm-button').textContent = label;
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), { once: true });
  });
}

function formValues() {
  const names = [...fields, ...loginFields];
  return Object.fromEntries(names.map((name) => [name, form.elements[name].value]));
}

function draftChanged() {
  if (!edit) return false;
  const values = formValues();
  return Object.keys(values).some((name) => values[name] !== edit.initial[name]);
}

async function openEditor(camera) {
  if (edit || saving) return;
  togglePanel('roster', true);
  $('toggle-roster').disabled = true;
  edit = { id: camera?.id || null, needsPin: !camera || camera.configured, initial: null, trigger: document.activeElement };
  $('editor-title').textContent = camera ? 'แก้ไขข้อมูลกล้อง' : 'เพิ่มกล้อง IP';
  $('camera-login').hidden = $('camera-login').disabled = false;
  $('camera-login-help').hidden = !camera;
  $('legacy-source').hidden = !camera || camera.configured;
  for (const name of loginFields) {
    form.elements[name].value = '';
    form.elements[name].required = !camera;
  }
  for (const name of ['location_label', 'latitude', 'longitude']) form.elements[name].required = edit.needsPin;
  $('coordinate-help').textContent = edit.needsPin
    ? 'ปักหมุดบนแผนที่ หรือกรอกพิกัดทั้งสองช่อง'
    : 'กรอกพิกัดทั้งคู่ หรือเว้นว่างทั้งคู่';
  for (const name of fields) {
    if (name !== 'source_id') form.elements[name].value = camera?.[name] ?? '';
  }
  setSourceOptions(camera?.source_id || '', false);
  edit.initial = formValues();
  $('browse').hidden = true;
  form.hidden = false;
  $('add-camera').disabled = true;
  $('editor-error').hidden = true;
  renderDetails();
  updateDraft();
  form.elements.name.focus();
  if ($('legacy-source').hidden) return;
  const opening = edit;
  try {
    const available = await api('/api/sources');
    if (edit !== opening) return;
    sources = available.filter((source) => source.kind === 'camera' && /^[a-f0-9]{32}$/.test(source.id));
    setSourceOptions(form.elements.source_id.value, true);
  } catch {
    if (edit === opening) $('source-help').textContent = 'โหลดแหล่งภาพไม่สำเร็จ ยังแก้ไขข้อมูลกล้องได้';
  }
}

function setSourceOptions(value, ready) {
  const select = form.elements.source_id;
  select.replaceChildren(new Option('ยังไม่ผูกแหล่งภาพ', ''));
  if (ready) {
    for (const source of sources) {
      const name = /[a-z][a-z0-9+.-]*:\/\//i.test(source.name) ? 'กล้อง IP' : source.name;
      select.add(new Option(name + ' · ' + source.id, source.id));
    }
  }
  if (value && ![...select.options].some((option) => option.value === value)) {
    select.add(new Option((ready ? 'แหล่งภาพเดิมไม่อยู่ในรายการ · ' : 'แหล่งภาพเดิม · ') + value, value));
  }
  select.value = value;
  $('source-help').textContent = ready
    ? (sources.length ? 'เลือกจากกล้อง IP ที่เพิ่มไว้' : 'ใช้ปุ่ม เพิ่มกล้อง IP ก่อนผูกแหล่งภาพ')
    : 'กำลังโหลดแหล่งภาพ…';
}

function closeEditor() {
  const trigger = edit.trigger;
  edit = null;
  form.reset();
  updateLeaveWarning();
  setPlacing(false);
  form.hidden = true;
  $('browse').hidden = false;
  $('add-camera').disabled = false;
  $('toggle-roster').disabled = false;
  updateDraft();
  render();
  if (trigger.isConnected && !trigger.closest('[hidden]')) trigger.focus();
  else (document.querySelector('#roster [aria-pressed="true"]') || $('add-camera')).focus();
}

async function cancelEditor() {
  if (!edit || saving || $('confirm-action').open) return;
  if (draftChanged() && !await confirmAction('ละทิ้งการแก้ไข', 'ข้อมูลที่แก้ไขไว้จะไม่ได้รับการบันทึก', 'ละทิ้งการแก้ไข')) return;
  closeEditor();
}

function setSaving(value) {
  saving = value;
  $('editor-fields').disabled = value;
  $('save-camera').disabled = value;
  $('cancel-edit').disabled = value;
  $('save-camera').textContent = value ? 'กำลังบันทึก…' : 'บันทึก';
}

function editorError(message) {
  $('editor-error').textContent = message;
  $('editor-error').hidden = false;
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!edit || saving) return;
  $('editor-error').hidden = true;
  const values = formValues();
  if (!values.name.trim()) {
    editorError('กรุณากรอกชื่อกล้อง');
    form.elements.name.focus();
    return;
  }
  const savingConnection = !edit.id || loginFields.some(name => values[name]);
  if (savingConnection) {
    const url = URL.parse(values.url.trim());
    if (!url?.hostname || url.username || url.password || url.hash || !/^(rtsps?|https?):\/\//i.test(values.url.trim())) {
      editorError('กรอก URL กล้องแบบ RTSP, RTSPS, HTTP หรือ HTTPS และใส่ชื่อผู้ใช้กับรหัสผ่านแยกช่อง');
      form.elements.url.focus();
      return;
    }
    if (!values.username.trim() || !values.password || !values.location_label.trim()
        || !values.latitude || !values.longitude) {
      editorError('กรุณากรอกชื่อผู้ใช้ รหัสผ่าน ชื่อตำแหน่งที่ตั้ง และพิกัดกล้อง');
      return;
    }
  }
  if (Boolean(values.latitude) !== Boolean(values.longitude)) {
    editorError('กรอกละติจูดและลองจิจูดทั้งคู่ หรือเว้นว่างทั้งคู่');
    form.elements[values.latitude ? 'longitude' : 'latitude'].focus();
    return;
  }
  const changed = edit.id ? fields.filter((name) => values[name] !== edit.initial[name]) : fields;
  if (changed.includes('latitude') || changed.includes('longitude')) {
    for (const key of ['latitude', 'longitude']) {
      if (!changed.includes(key)) changed.push(key);
    }
  }
  const payload = Object.fromEntries(changed.map((name) => [name, values[name].trim() || null]));
  if (savingConnection) {
    const connection = { url: values.url.trim(), username: values.username.trim(), password: values.password };
    if (edit.id) {
      delete payload.source_id;
      payload.connection = connection;
    } else Object.assign(payload, connection);
  }
  for (const key of ['latitude', 'longitude']) {
    if (key in payload && payload[key] !== null) payload[key] = Number(payload[key]);
  }
  setSaving(true);
  setPlacing(false);
  try {
    const id = edit.id;
    const camera = await api(id ? registryPath + '/' + id : registryPath + '/setup', id ? 'PATCH' : 'POST', payload);
    revision += 1;
    cameras = [...cameras.filter((item) => item.id !== camera.id), camera]
      .sort((left, right) => left.name.localeCompare(right.name, 'th'));
    selected = camera.id;
    closeEditor();
    centerPin(camera);
    notice(id ? 'บันทึกข้อมูลกล้องแล้ว' : camera.source_present
      ? 'บันทึกแล้ว · ดูภาพจากกล้องได้ในหน้าสตรีมมิ่ง' : 'บันทึกแล้ว · กดเชื่อมต่อในหน้ากล้อง IP เพื่อเปิดภาพ');
  } catch (error) {
    editorError(error.message);
  } finally {
    setSaving(false);
  }
});

async function archive(camera) {
  if (!camera || edit || saving) return;
  if (!await confirmAction('นำกล้องออกจากทะเบียน', 'นำ “' + camera.name + '” และหมุดออกจากทะเบียน สตรีมและประวัติการอ่านป้ายจะยังอยู่', 'นำออกจากทะเบียน')) return;
  saving = true;
  try {
    await api(registryPath + '/' + camera.id, 'DELETE');
    revision += 1;
    cameras = cameras.filter((item) => item.id !== camera.id);
    selected = null;
    $('add-camera').focus();
    render();
    notice('นำกล้องออกจากทะเบียนแล้ว');
  } catch (error) {
    notice(error.message);
  } finally {
    saving = false;
  }
}

function setMapMessage(message, retry = false) {
  $('map-message').textContent = message;
  $('map-message').hidden = !message;
  $('retry-map').hidden = !retry;
}

const placeSearch = $('place-search');
const placeQuery = $('place-query');
const findPlace = $('find-place');
const placeResults = $('place-results');
const placeStatus = $('place-status');
let lastSearch = { query: '', places: [] };

function showPlaceStatus(message) {
  placeStatus.textContent = message;
  placeStatus.hidden = !message;
}

function zoomToPlace(feature, label) {
  const [longitude, latitude] = feature.geometry.coordinates;
  const center = [latitude, longitude];
  const extent = feature.properties.extent;
  if (Array.isArray(extent) && extent.length === 4 && extent.every(Number.isFinite)) {
    const [west, north, east, south] = extent;
    map.fitBounds([[south, west], [north, east]], { padding: [24, 24], maxZoom: 16, animate: false });
  } else {
    map.setView(center, 16, { animate: false });
  }
  placeResults.hidden = true;
  showPlaceStatus('แสดงตำแหน่ง ' + label);
  $('camera-map').focus();
}

placeSearch.addEventListener('submit', async (event) => {
  event.preventDefault();
  const query = placeQuery.value.trim();
  if (!map || findPlace.disabled || query.length < 2) return;
  placeResults.hidden = true;
  findPlace.disabled = placeQuery.readOnly = true;
  showPlaceStatus('กำลังค้นหาสถานที่…');
  try {
    if (lastSearch.query !== query) {
      const url = new URL(document.querySelector('meta[name="place-search-url"]')?.content || 'https://photon.komoot.io/api/');
      url.searchParams.set('q', query);
      url.searchParams.set('limit', '6');
      const response = await fetch(url, { signal: AbortSignal.timeout(8000), credentials: 'omit' });
      if (!response.ok) throw new Error('Place search unavailable');
      const { features } = await response.json();
      const places = features.filter(({ geometry, properties }) => geometry?.type === 'Point'
        && geometry.coordinates?.length === 2 && geometry.coordinates.every(Number.isFinite)
        && properties && Math.abs(geometry.coordinates[0]) <= 180 && Math.abs(geometry.coordinates[1]) <= 90);
      lastSearch = { query, places };
    }
    const rows = lastSearch.places.slice(0, 6).map((feature) => {
      const { name, street, housenumber, district, city, county, state, country } = feature.properties;
      const address = [street, housenumber].filter(Boolean).join(' ');
      const label = [...new Set([name, address, district, city, county, state, country].filter(Boolean))].join(' · ')
        || feature.geometry.coordinates.slice().reverse().join(', ');
      const row = element('li');
      row.append(action(label, () => zoomToPlace(feature, label)));
      return row;
    });
    placeResults.replaceChildren(...rows);
    placeResults.hidden = !rows.length;
    showPlaceStatus(rows.length ? 'เลือกสถานที่เพื่อซูมแผนที่' : 'ไม่พบสถานที่ ลองระบุชื่อเขตหรือจังหวัดเพิ่ม');
  } catch {
    showPlaceStatus('ค้นหาสถานที่ไม่ได้ในขณะนี้ กรุณาลองอีกครั้ง');
  } finally {
    findPlace.disabled = placeQuery.readOnly = false;
  }
});

function loadMapTiles() {
  clearTimeout(mapTimer);
  if (tiles) tiles.remove();
  tileFailures = 0;
  setMapMessage('กำลังโหลดแผนที่…');
  mapTimer = setTimeout(() => setMapMessage('แผนที่โหลดช้า คุณยังดูหมุดและกรอกพิกัดเองได้', true), 8000);
  tiles = leaflet.tileLayer(
    document.querySelector('meta[name="tile-url"]')?.content || 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
    { maxZoom: 19, noWrap: true },
  ).on('tileerror', () => {
    tileFailures += 1;
    clearTimeout(mapTimer);
    setMapMessage('โหลดภาพแผนที่ได้ไม่ครบ คุณยังดูหมุดและกรอกพิกัดเองได้', true);
  }).on('loading', () => { tileFailures = 0; })
    .on('load', () => {
      clearTimeout(mapTimer);
      if (!tileFailures) setMapMessage('');
    }).addTo(map);
}

function initMap() {
  if (!leaflet) {
    placeSearch.hidden = true;
    setMapMessage('เปิดแผนที่ไม่ได้ คุณยังกรอกพิกัดเองได้');
    return;
  }
  map = leaflet.map('camera-map', {
    minZoom: 2, maxZoom: 19, scrollWheelZoom: false, zoomAnimation: false, fadeAnimation: false,
  }).setView([0, 0], 2);
  const mapSize = new ResizeObserver(() => {
    const container = map.getContainer();
    if (container.clientWidth && container.clientHeight) map.invalidateSize({ animate: false });
  });
  mapSize.observe(map.getContainer());
  map.attributionControl.setPrefix(false).addAttribution(
    '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  );
  const zoom = map.zoomControl.getContainer();
  zoom.querySelector('.leaflet-control-zoom-in').setAttribute('aria-label', 'ขยายแผนที่');
  zoom.querySelector('.leaflet-control-zoom-out').setAttribute('aria-label', 'ย่อแผนที่');
  map.on('click', ({ latlng }) => {
    if (edit && placing && !saving) {
      setCoordinates(latlng);
      setPlacing(false);
      $('camera-map').focus({ preventScroll: true });
    }
  });
  loadMapTiles();
}

function markerIcon(isDraft) {
  return leaflet.divIcon({
    className: isDraft ? 'camera-pin draft' : 'camera-pin',
    html: isDraft ? '+' : '●',
    iconSize: [32, 32], iconAnchor: [16, 16],
  });
}

function renderPins() {
  const cameraPins = cameras.filter((camera) => pinned(camera) && camera.id !== edit?.id);
  $('fit').disabled = !map || !cameraPins.length;
  $('center').disabled = !map || (edit ? !draft : !current() || !pinned(current()));
  $('pin-message').textContent = placing ? 'คลิกแผนที่เพื่อวางหมุด' : edit && draft
    ? 'ลากหมุดสีน้ำเงินหรือแก้พิกัดในฟอร์ม'
    : current() && pinned(current()) ? 'หมุดที่เลือก · ' + current().name
      : cameraPins.length ? cameraPins.length + ' หมุดกล้อง' : 'ยังไม่มีหมุดกล้อง';
  if (!map) return;

  const ids = new Set(cameraPins.map((camera) => camera.id));
  for (const [id, marker] of markers) {
    if (!ids.has(id)) {
      marker.remove();
      markers.delete(id);
    }
  }
  for (const camera of cameraPins) {
    let marker = markers.get(camera.id);
    if (!marker) {
      marker = leaflet.marker(coords(camera), { icon: markerIcon(false) }).addTo(map);
      marker.on('click', () => {
        if (edit) return;
        const item = cameras.find((entry) => entry.id === camera.id);
        if (!item) return;
        choose(item);
        if (item.source_present) {
          const link = element('a', 'เปิดภาพสด · ' + item.name);
          link.href = liveUrl(item);
          leaflet.popup().setLatLng(marker.getLatLng()).setContent(link).openOn(map);
        }
      });
      markers.set(camera.id, marker);
    }
    marker.setLatLng(coords(camera));
    const active = selected === camera.id;
    marker.setZIndexOffset(active ? 1000 : 0);
    const node = marker.getElement();
    node.dataset.status = camera.status;
    node.classList.toggle('selected', active);
    node.setAttribute('aria-label', camera.name + ' · ' + labels[camera.status]);
    node.setAttribute('title', camera.name + ' · ' + labels[camera.status]);
    node.setAttribute('aria-pressed', String(active));
  }
}

function fitPins() {
  if (!map || !markers.size) return;
  const points = [...markers.values()].map((marker) => marker.getLatLng());
  map.fitBounds(leaflet.latLngBounds(points), { padding: [30, 30], maxZoom: 15, animate: false });
}

function centerPin(camera) {
  if (map && camera && pinned(camera)) {
    map.setView(coords(camera), Math.max(map.getZoom(), 15), { animate: false });
  }
}

function setPlacing(value) {
  placing = value;
  if (placing) togglePanel('map', true);
  $('place-pin').setAttribute('aria-pressed', String(value));
  $('camera-map').classList.toggle('placing', value);
  renderPins();
}

function setCoordinates(latlng) {
  const point = latlng.wrap();
  form.elements.latitude.value = Math.max(-90, Math.min(90, point.lat)).toFixed(6);
  form.elements.longitude.value = point.lng.toFixed(6);
  updateDraft();
  updateLeaveWarning();
}

function updateDraft() {
  $('place-pin').disabled = !map;
  const lat = form.elements.latitude;
  const lng = form.elements.longitude;
  const valid = edit && lat.value && lng.value && lat.validity.valid && lng.validity.valid;
  $('clear-pin').hidden = Boolean(edit?.needsPin);
  $('clear-pin').disabled = !lat.value && !lng.value;
  if (!map || !valid) {
    if (draft) draft.remove();
    draft = null;
  } else {
    const point = [lat.valueAsNumber, lng.valueAsNumber];
    if (!draft) {
      draft = leaflet.marker(point, { icon: markerIcon(true), draggable: true, keyboard: false }).addTo(map);
      draft.getElement().setAttribute('aria-label', 'หมุดที่กำลังแก้ไข');
      draft.on('dragend', () => {
        if (!saving) setCoordinates(draft.getLatLng());
        else updateDraft();
      });
    }
    draft.setLatLng(point);
  }
  renderPins();
}

$('add-camera').addEventListener('click', () => openEditor(null));
$('empty-add').addEventListener('click', () => openEditor(null));
$('retry').addEventListener('click', () => refresh(true));
$('search').addEventListener('input', render);
$('filter').addEventListener('change', render);
$('fit').addEventListener('click', fitPins);
$('center').addEventListener('click', () => {
  if (edit && draft) map.setView(draft.getLatLng(), Math.max(map.getZoom(), 15), { animate: false });
  else centerPin(current());
});
$('retry-map').addEventListener('click', loadMapTiles);
function togglePanel(panel, expanded) {
  const button = $('toggle-' + panel);
  const label = panel === 'map' ? 'แผนที่' : 'รายชื่อ';
  $(panel + '-body').classList.toggle('collapsed', !expanded);
  button.setAttribute('aria-expanded', String(expanded));
  button.textContent = (expanded ? 'ย่อ' : 'แสดง') + label;
  if (panel === 'map' && expanded) map?.invalidateSize({ pan: false });
}
for (const panel of ['roster', 'map']) {
  $('toggle-' + panel).addEventListener('click', (event) => {
    togglePanel(panel, event.currentTarget.getAttribute('aria-expanded') !== 'true');
  });
}
$('cancel-edit').addEventListener('click', cancelEditor);
$('place-pin').addEventListener('click', () => {
  setPlacing(!placing);
  if (placing) $('camera-map').scrollIntoView({ block: 'nearest' });
});
$('clear-pin').addEventListener('click', () => {
  form.elements.latitude.value = '';
  form.elements.longitude.value = '';
  updateDraft();
  updateLeaveWarning();
});
for (const key of ['latitude', 'longitude']) form.elements[key].addEventListener('input', updateDraft);
document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape' || !edit || $('confirm-action').open) return;
  event.preventDefault();
  if (placing) {
    setPlacing(false);
    $('place-pin').focus();
  } else {
    cancelEditor();
  }
});
function warnBeforeLeaving(event) {
  if (!draftChanged()) return;
  event.preventDefault();
  event.returnValue = true;
}
function updateLeaveWarning() {
  if (draftChanged()) window.addEventListener('beforeunload', warnBeforeLeaving);
  else window.removeEventListener('beforeunload', warnBeforeLeaving);
}
form.addEventListener('input', updateLeaveWarning);
form.addEventListener('change', updateLeaveWarning);

let refreshTimer;
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  if (!document.hidden) refreshTimer = setTimeout(() => {
    if (edit || saving) scheduleRefresh();
    else refresh();
  }, 15000);
}
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && !edit && !saving) refresh();
  else scheduleRefresh();
});
window.addEventListener('pagehide', () => clearTimeout(refreshTimer));
window.addEventListener('pageshow', (event) => {
  if (event.persisted) scheduleRefresh();
});

initMap();
refresh();

(() => {
  'use strict';
  let api = 'http://127.0.0.1:8000';
  try { api = localStorage.getItem('plate_api_url') || api; } catch {}
  if (document.querySelector('meta[name="plate-api-origin"]')) api = '';
  const url = api + '/api/detection-logs';
  const byId = (id) => document.getElementById(id);
  const reportQuery = new URLSearchParams(location.search);
  if (reportQuery.get('analytics') === '1') {
    reportQuery.delete('analytics');
    showReportEvents(reportQuery);
    return;
  }
  const form = byId('log-filters');
  const limit = 25;
  const formatDate = new Intl.DateTimeFormat('th-TH', {
    timeZone: 'Asia/Bangkok', calendar: 'gregory', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  });
  const number = new Intl.NumberFormat('th-TH');
  const percent = new Intl.NumberFormat('th-TH', { style: 'percent', maximumFractionDigits: 3 });
  let applied = formParams();
  let offset = 0, total = 0, ready = false, selected = null, through = null, indexedThrough = null;
  let listRequest, detailRequest;
  let evidenceStatus = null;
  const owners = new VehicleOwners();
  let ownerSelected = null, ownerRows = [];
  owners.changed = renderOwnerValues;
  const exports = [...document.querySelectorAll('[data-export]')];

  function element(tag, text = '', className) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function showReportEvents(params) {
    const workspace = byId('workspace');
    const title = element('h1', 'Detection Logs');
    const destination = element('a', 'กลับไปยัง Reports & Analytics');
    destination.href = 'reports-analytics.html';
    const state = element('p', '', 'notice');
    state.setAttribute('role', 'status');
    const region = element('section', '', 'panel');
    const scroller = element('div', '', 'table-wrap');
    scroller.tabIndex = 0;
    const table = element('table');
    table.setAttribute('aria-label', 'เหตุการณ์จากรายงาน');
    const header = table.createTHead().insertRow();
    const columns = {
      detected_at: 'เวลาตรวจพบ', event_id: 'รหัสเหตุการณ์', plate_number: 'ทะเบียน', province: 'จังหวัด',
      vehicle_type: 'ประเภทรถ', camera_id: 'กล้อง', area_id: 'พื้นที่', validation_status: 'ผลตรวจสอบ',
    };
    for (const title of Object.values(columns)) {
      const cell = element('th', title);
      cell.scope = 'col';
      header.append(cell);
    }
    const body = table.createTBody();
    scroller.append(table);
    const pagination = element('div', '', 'detection-pagination');
    const back = element('button', 'ก่อนหน้า', 'secondary');
    const next = element('button', 'ถัดไป', 'secondary');
    pagination.append(back, next);
    region.append(scroller, pagination);
    const tag = params.get('source_type') === 'MP4' ? 'MP4 Testing · TEST DATA' : 'IP Camera';
    workspace.replaceChildren(title, destination, element('p', tag), state, region);
    let offset = 0;
    let nextOffset;
    async function readPage() {
      next.disabled = back.disabled = true;
      state.hidden = false;
      state.textContent = 'กำลังโหลดเหตุการณ์จาก PostgreSQL…';
      body.replaceChildren();
      params.set('offset', String(offset));
      try {
        const response = await fetch(url + '/report-events?' + params, { cache: 'no-store' });
        if (!response.ok) {
          state.textContent = 'โหลดเหตุการณ์จากรายงานไม่ได้';
          return;
        }
        const page = await response.json();
        for (const item of page.items) {
          const row = body.insertRow();
          for (const key of Object.keys(columns)) {
            row.insertCell().textContent = key === 'detected_at'
              ? new Date(item[key]).toLocaleString('th-TH', {timeZone: 'Asia/Bangkok'})
              : item[key] ?? '—';
          }
        }
        state.hidden = page.items.length > 0;
        state.textContent = 'ไม่มีเหตุการณ์ตรงกับตัวกรอง';
        nextOffset = page.next_offset;
        next.disabled = nextOffset === null;
        back.disabled = offset === 0;
      } catch {
        state.textContent = 'ติดต่อ Backend รายละเอียดเหตุการณ์ไม่ได้';
      }
    }
    back.addEventListener('click', () => { offset = Math.max(0, offset - 50); void readPage(); });
    next.addEventListener('click', () => { offset = nextOffset; void readPage(); });
    void readPage();
  }

  function message(id, value) {
    const node = byId(id);
    node.hidden = !value;
    node.textContent = value;
  }

  async function fetchResult(path, signal) {
    const response = await fetch(url + path, { cache: 'no-store', signal });
    if (!response.ok) {
      if (response.status === 404) throw new Error('ไม่พบข้อมูล หรือ backend ยังไม่รองรับ Detection Logs');
      if (response.status === 422) throw new Error('ช่วงวันที่หรือตัวกรองไม่ถูกต้อง');
      throw new Error('โหลดข้อมูลไม่สำเร็จ กรุณาลองอีกครั้ง');
    }
    return response;
  }

  function dateText(value) {
    const date = typeof value === 'string' && /(?:Z|[+-]\d\d:\d\d)$/i.test(value) ? new Date(value) : null;
    return date && Number.isFinite(+date) ? formatDate.format(date) : value || '—';
  }

  function statusText(value) {
    return value === 'NOT_EVALUATED' ? 'Not Evaluated' : value;
  }

  function vehicleText(value) {
    return VehicleOwners.vehicleDisplay({vehicle_type: value});
  }

  function classificationConfidence(event) {
    const value = Number.isFinite(event.classification_confidence) ? event.classification_confidence : event.vehicle_probability;
    return Number.isFinite(value) && (value > 0 || Number.isFinite(event.classification_confidence))
      ? (value * 100).toFixed(1) + '%' : 'N/A';
  }

  function ocrConfidence(event) {
    return Number.isFinite(event.ocr_confidence) ? percent.format(event.ocr_confidence) : 'UNAVAILABLE';
  }

  const eventPath = (event) => '/' + encodeURIComponent(event.id);
  function imageView(event, kind, label, thumbnail = false) {
    const wrapper = element('div', '', thumbnail ? 'log-thumb' : 'log-image');
    const evidencePath = '/api/detection-logs' + eventPath(event) + '/evidence/' + kind;
    const imagePath = event[kind + '_image_url'] === evidencePath
      || (thumbnail && event.history_origin === 'csv') ? evidencePath : null;
    const placeholder = element('span', imagePath ? 'กำลังโหลดภาพ…' : 'ไม่มีภาพ');
    wrapper.append(placeholder);
    if (!imagePath) return wrapper;
    const image = element('img');
    image.alt = label;
    image.loading = thumbnail ? 'lazy' : 'eager';
    const open = element('button');
    open.type = 'button';
    open.setAttribute('aria-label', 'ขยาย' + label);
    open.append(image);
    const imageNode = thumbnail ? image : open;
    imageNode.hidden = !thumbnail;
    if (thumbnail) wrapper.append(image);
    else wrapper.append(open);
    image.addEventListener('load', () => {
      image.setAttribute('data-loaded', '');
      imageNode.hidden = false;
      placeholder.hidden = true;
    }, { once: true });
    image.addEventListener('error', () => { placeholder.textContent = 'ไม่พบภาพ'; }, { once: true });
    open.addEventListener('click', () => {
      byId('image-title').textContent = label + ' · #' + event.order;
      byId('zoom-image').alt = label;
      byId('zoom-image').src = image.src;
      byId('image-dialog').showModal();
    });
    image.src = api + imagePath;
    return wrapper;
  }

  function renderEvidenceImages(item) {
    byId('event-images').replaceChildren(...[['full', 'ภาพเต็ม'], ['crop', 'ภาพป้ายทะเบียน']].map(([kind, label]) => {
      const area = element('div');
      area.append(element('h3', label), imageView(item, kind, label));
      return area;
    }));
  }

  function formParams() {
    const params = new URLSearchParams();
    for (const [key, value] of new FormData(form)) {
      if (value.trim()) params.set(key, value.trim());
    }
    return params;
  }

  function clearDetail() {
    detailRequest?.abort();
    selected = null;
    ownerSelected = null;
    owners.watch('detail', []);
    owners.render(byId('event-owner'), null);
    byId('evidence-content').hidden = true;
    byId('event-images').replaceChildren();
    message('evidence-state', 'เลือกเหตุการณ์ในตารางเพื่อดูหลักฐาน');
  }

  function showRows(items) {
    const existing = new Map(ownerRows.map(([event, cells]) => [event.id, cells]));
    ownerRows = items.map((event) => {
      const cells = existing.get(event.id);
      if (cells) return [event, cells];
      const row = element('tr');
      const order = element('td', '#' + event.order);
      const id = element('small', event.id);
      id.title = event.id;
      order.append(id);
      if (event.history_origin === 'csv') order.append(element('small', 'CSV สำรอง'));
      const plate = element('td');
      const button = element('button', event.plate_number || 'เปิดเหตุการณ์');
      button.type = 'button';
      button.setAttribute('aria-controls', 'evidence-panel');
      row.toggleAttribute('data-selected', selected === event.id);
      button.setAttribute('aria-pressed', String(selected === event.id));
      button.addEventListener('click', () => void loadDetail(ownerRows.find(([item]) => item.id === event.id)?.[0] || event, row));
      plate.append(button, element('small', VehicleOwners.provinceDisplay(event), 'plate-display'));
      const status = element('td');
      const badge = element('span', statusText(event.validation_status), 'log-status');
      badge.dataset.status = event.validation_status;
      status.append(badge);
      const thumbnail = element('td');
      thumbnail.append(imageView(event, 'crop', 'ภาพป้าย', true));
      const vehicle = element('td', VehicleOwners.vehicleDisplay(event));
      vehicle.append(element('small', classificationConfidence(event)));
      if (event.verified_vehicle_type && event.verified_vehicle_type !== event.classifier_predicted_type) {
        vehicle.append(element('small', 'รูปแบบ OCR: ' + event.verified_vehicle_type));
      }
      row.append(order, element('td', dateText(event.detected_at)), plate,
        vehicle, element('td', event.source_name || '—'), status, element('td', ocrConfidence(event)), thumbnail);
      const ownerCells = Array.from({ length: 6 }, () => element('td', '', 'owner-log-value'));
      ownerCells[1].colSpan = 2;
      row.append(...ownerCells);
      return [event, ownerCells];
    });
    VehicleOwners.updateRows(byId('log-rows'), ownerRows.map(([, cells]) => cells[0].parentNode));
    owners.watch('table', items);
    renderOwnerValues();
  }

  function renderOwnerValues() {
    for (const [event, [status, registrant, brand, model, color, visitor]] of ownerRows) {
      const owner = owners.owner(event);
      owners.renderRegistrant(registrant, event, '-');
      const registration = event.visitor_registration;
      const values = [[status, owners.status(event)], [brand, owner?.rg_brand], [model, owner?.rg_model],
        [color, owner?.rg_color], [visitor, registration && [registration.name, registration.access_status].filter(Boolean).join(' · ')]];
      for (const [cell, value] of values) {
        const label = value ?? '-';
        if (cell.textContent !== label) cell.textContent = label;
      }
    }
    owners.render(byId('event-owner'), ownerSelected);
  }

  async function loadDetail(event, row) {
    detailRequest?.abort();
    evidenceStatus = null;
    const controller = new AbortController();
    detailRequest = controller;
    selected = event.id;
    ownerSelected = event;
    owners.watch('detail', [event]);
    owners.render(byId('event-owner'), event);
    for (const entry of byId('log-rows').children) {
      entry.toggleAttribute('data-selected', entry === row);
      entry.querySelector('button').setAttribute('aria-pressed', String(entry === row));
    }
    byId('evidence-content').hidden = true;
    byId('event-images').replaceChildren();
    message('evidence-state', 'กำลังโหลดหลักฐาน…');
    if (matchMedia('(max-width: 1300px)').matches) byId('evidence-panel').scrollIntoView({block:'nearest'});
    try {
      const response = await fetchResult(eventPath(event), AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]));
      const item = await response.json();
      if (controller.signal.aborted || selected !== item.id) return;
      renderEvidenceImages(item);
      const fields = [
        ['ลำดับ / Event ID', '#' + item.order + ' · ' + item.id], ['เวลารับเฟรม', dateText(item.detected_at)],
        ['แหล่งข้อมูลประวัติ', {csv: 'CSV สำรอง', sqlite: 'SQLite', postgresql: 'PostgreSQL'}[item.history_origin]],
        ['ทะเบียน', item.plate_number], ['อักษรหมวด', item.characters], ['ตัวเลขทะเบียน', item.digits],
        ['จังหวัด', VehicleOwners.provinceDisplay(item)],
        ['ความมั่นใจ OCR', ocrConfidence(item)], ['ประเภทรถ', VehicleOwners.vehicleDisplay(item)],
        ['ความมั่นใจประเภทรถ', classificationConfidence(item)], ['ที่มาของประเภทรถ', item.vehicle_type_source],
        ['ผล Classifier', item.classifier_vehicle_type || item.classifier_predicted_type],
        ['ประเภทตามรูปแบบ OCR', item.ocr_structure_type || item.verified_vehicle_type],
        ['Class ID', Number.isInteger(item.classification_class_id) ? String(item.classification_class_id) : null],
        ['เหตุผลการจำแนก', item.classification_reason],
        ['แหล่งภาพ', [item.source_name, item.source_kind === 'video' ? 'MP4' : item.source_kind === 'camera' ? 'กล้อง IP' : ''].filter(Boolean).join(' · ')],
        ['Source ID', item.source_id], ['ประเภทแหล่งภาพที่บันทึก', item.source_type],
        ['สถานะ', statusText(item.validation_status)], ['เหตุผล', item.validation_reason], ['กฎ', item.validation_rule],
      ];
      if (Number.isFinite(item.province_match_score)) fields.push(['คะแนนความคล้ายชื่อจังหวัด',
        (item.province_match_score * 100).toFixed(1) + '%']);
      if (item.ocr_display_reason && item.ocr_display_reason !== item.validation_reason) {
        fields.push(['เหตุผลที่อยู่ใน OCR History', item.ocr_display_reason]);
      }
      if (item.ocr_confirmation === 'MULTI_FRAME' && Array.isArray(item.ocr_consensus_frames)) {
        fields.push(['การยืนยัน OCR', 'ผลตรงกันจากเฟรม ' + item.ocr_consensus_frames.join(', ')]);
      } else if (item.ocr_confirmation === 'OCR_CONFIDENCE') {
        fields.push(['การยืนยัน OCR', 'คะแนน OCR ผ่านเกณฑ์']);
      }
      if (Number.isInteger(item.track_id)) fields.push(['Tracking ID', String(item.track_id)]);
      if (item.camera_id) fields.splice(7, 0, ['Camera ID', item.camera_id]);
      if (item.system_timestamp) fields.push(['เวลาระบบที่บันทึก', dateText(item.system_timestamp)]);
      if (item.camera_timestamp && item.camera_timestamp_verified === true) fields.push(['เวลาที่กล้องรายงาน', dateText(item.camera_timestamp)]);
      if (Number.isFinite(item.media_seconds)) fields.splice(2, 0, ['เวลาใน MP4', item.media_seconds.toFixed(2) + ' วินาที']);
      if (Number.isFinite(item.detector_probability)) fields.push(['ความมั่นใจ YOLO', (item.detector_probability * 100).toFixed(1) + '%']);
      if (Array.isArray(item.classification_candidates)) {
        const candidates = item.classification_candidates.filter((candidate) =>
          Number.isInteger(candidate?.class_id) && Number.isFinite(candidate.confidence));
        if (candidates.length) fields.push(['ผล Classifier แต่ละคลาส', candidates.map((candidate) =>
          '#' + candidate.class_id + ' · ' + (candidate.confidence * 100).toFixed(1) + '%').join(' / ')]);
      }
      if (item.visitor_registration) {
        const visitor = item.visitor_registration;
        fields.push(['ผู้มาติดต่อ', visitor.name], ['หน่วยงานผู้มาติดต่อ', visitor.organization],
          ['เลขทะเบียนชั่วคราว', visitor.registration_no], ['ผลตรวจสิทธิ์เข้าพื้นที่', visitor.access_status],
          ['สิทธิ์หมดอายุ', visitor.valid_until ? dateText(visitor.valid_until) : '—']);
      }
      byId('event-fields').replaceChildren(...fields.flatMap(([label, value]) => [
        element('dt', label), element('dd', value || '—'),
      ]));
      const statusCells = {};
      for (const [kind, label] of [['full', 'การจัดเก็บภาพเต็ม'], ['crop', 'การจัดเก็บภาพป้ายทะเบียน']]) {
        statusCells[kind] = element('dd', VehicleOwners.uploadStatus(item[kind + '_upload_status']) || '—');
        byId('event-fields').append(element('dt', label), statusCells[kind]);
      }
      evidenceStatus = { id: item.id, cells: statusCells, item };
      byId('event-ocr').textContent = item.raw_text || 'ไม่มีข้อความ OCR ที่บันทึกไว้';
      byId('evidence-content').hidden = false;
      message('evidence-state', '');
    } catch (error) {
      if (!controller.signal.aborted) message('evidence-state', error.message);
    }
  }

  function toggleControls(pending) {
    byId('prev-page').disabled = pending || offset === 0;
    byId('next-page').disabled = pending || offset + limit >= total;
    for (const button of exports) button.disabled = pending || !ready;
  }

  async function loadPage(start = 0, { pinned = false, background = false } = {}) {
    listRequest?.abort();
    const controller = new AbortController();
    listRequest = controller;
    if (!background) {
      clearDetail();
      ownerRows = [];
      owners.watch('table', []);
      ready = false;
      toggleControls(true);
      byId('log-rows').replaceChildren();
      message('logs-notice', '');
      message('log-state', 'กำลังโหลดเหตุการณ์…');
    }
    const params = new URLSearchParams(applied);
    const scope = params.get('scope');
    byId('events-heading').textContent = scope === 'passed' ? 'Main Detection Logs' : 'OCR History';
    params.set('limit', String(limit));
    params.set('offset', String(start));
    if (pinned && through !== null) params.set('through', String(through));
    if (pinned && indexedThrough !== null) params.set('indexed_through', String(indexedThrough));
    try {
      const response = await fetchResult('?' + params, AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]));
      const page = await response.json();
      if (controller.signal.aborted) return;
      if (scope !== 'all' && !Number.isFinite(page.ocr_display_threshold)) {
        throw new Error('Backend ยังไม่รองรับตัวกรอง OCR กรุณาเริ่ม Backend เวอร์ชันล่าสุด');
      }
      offset = start;
      through = page.through;
      indexedThrough = page.indexed_through ?? page.through;
      total = page.total;
      ready = true;
      if (!pinned) byId('new-events').hidden = true;
      byId('total-events').textContent = number.format(total);
      byId('unevaluated').textContent = number.format(page.counts.NOT_EVALUATED) + ' Not Evaluated';
      for (const type of ['VALID', 'INVALID', 'REVIEW']) byId('count-' + type.toLowerCase()).textContent = number.format(page.counts[type]);
      showRows(page.items);
      const empty = scope === 'passed'
        ? 'ยังไม่มีผลที่ยืนยันด้วยคะแนน OCR หรือผลตรงกันจากสองเฟรม เลือกรอตรวจสอบเพื่อดู OCR History'
        : 'ไม่พบเหตุการณ์ตรงกับตัวกรอง';
      message('log-state', page.items.length ? '' : empty);
      byId('page-info').textContent = total ? number.format(start + 1) + '–' + number.format(start + page.items.length) + ' จาก ' + number.format(total) : '0 เหตุการณ์';
      document.dispatchEvent(new CustomEvent('plate:connection', { detail: true }));
    } catch (error) {
      if (controller.signal.aborted || background) return;
      for (const id of ['total-events', 'count-valid', 'count-invalid', 'count-review']) byId(id).textContent = '—';
      byId('unevaluated').textContent = byId('page-info').textContent = '';
      message('log-state', error.message + ' · กดโหลดใหม่เพื่อลองอีกครั้ง');
      if (error instanceof TypeError || error.name === 'TimeoutError') {
        document.dispatchEvent(new CustomEvent('plate:connection', { detail: false }));
      }
    } finally {
      if (!controller.signal.aborted) toggleControls(!ready);
      if (listRequest === controller) listRequest = null;
    }
  }

  async function loadOptions() {
    try {
      const response = await fetchResult('/filters', AbortSignal.timeout(10000));
      const data = await response.json();
      for (const [key, options] of [
        ['source_id', data.sources.map((source) => new Option(source.name, source.id))],
        ['vehicle_type', data.vehicle_types.map((vehicle) => new Option(vehicleText(vehicle), vehicle))],
      ]) {
        const control = form.elements[key];
        const chosen = control.value;
        control.replaceChildren(new Option('ทั้งหมด', ''), ...options);
        control.value = chosen;
      }
    } catch { /* The search table remains available independently. */ }
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    applied = formParams();
    void loadPage();
  });
  form.addEventListener('reset', () => {
    applied = new URLSearchParams({ scope: 'passed' });
    void loadPage();
  });
  form.elements.scope.addEventListener('change', () => {
    applied = formParams();
    void loadPage();
  });
  byId('reload-logs').addEventListener('click', () => { void loadPage(offset); void loadOptions(); });
  byId('prev-page').addEventListener('click', () => void loadPage(Math.max(0, offset - limit), {pinned:true}));
  byId('next-page').addEventListener('click', () => void loadPage(offset + limit, {pinned:true}));
  byId('new-events').addEventListener('click', () => void loadPage());
  let checking = false;
  async function checkRevision() {
    if (checking || document.hidden || listRequest || !ready) return;
    checking = true;
    const snapshot = indexedThrough;
    try {
      const response = await fetchResult('/revision', AbortSignal.timeout(4000));
      const {sequence} = await response.json();
      if (sequence <= snapshot || listRequest || document.hidden || snapshot !== indexedThrough) return;
      if (offset) byId('new-events').hidden = false;
      else {
        void loadPage(0, {background:true});
        void loadOptions();
      }
    } catch {} finally { checking = false; }
  }
  setInterval(checkRevision, 1000);
  let checkingEvidence = false;
  async function refreshEvidenceStatus() {
    const current = evidenceStatus;
    if (checkingEvidence || document.hidden || !current || current.id !== selected
        || !['full', 'crop'].some(kind => ['PENDING', 'UPLOADING'].includes(current.item[kind + '_upload_status']))) return;
    checkingEvidence = true;
    try {
      const response = await fetchResult(eventPath(current.item), AbortSignal.timeout(4000));
      const item = await response.json();
      if (current !== evidenceStatus || selected !== item.id) return;
      if (['full', 'crop'].some((kind) => item[kind + '_upload_status'] === 'COMPLETED'
          && current.item[kind + '_upload_status'] !== 'COMPLETED')) {
        renderEvidenceImages(item);
      }
      current.item = item;
      for (const kind of ['full', 'crop']) {
        current.cells[kind].textContent = VehicleOwners.uploadStatus(item[kind + '_upload_status']) || '—';
      }
    } catch {} finally { checkingEvidence = false; }
  }
  setInterval(refreshEvidenceStatus, 4000);
  document.addEventListener('visibilitychange', checkRevision);
  byId('audit-history').addEventListener('click', async (event) => {
    const button = event.currentTarget;
    const labels = {
      UNSUPPORTED_HEADER:'ไม่รู้จักหัวคอลัมน์', UNVERIFIED_IDENTITY:'ยืนยัน Event ID หรือลำดับไม่ได้',
      DATE_MISMATCH:'วันที่ไม่ตรงกับชื่อไฟล์', DUPLICATE_CSV_ID:'พบ Event ID ซ้ำในไฟล์เดียว',
      CSV_CONFLICT:'ไฟล์ CSV ให้ค่าต่างกัน', CSV_UNREADABLE:'อ่านไฟล์ไม่ได้', FIELD_MISMATCH:'ค่าใน SQLite และ CSV ต่างกัน',
      CSV_ONLY:'พบเฉพาะใน CSV', SQLITE_ONLY:'พบใน SQLite แต่ไม่พบในไฟล์นี้',
      PARTITION_MISMATCH:'all.csv และผลรวม CSV รายวันต่างกัน',
      INVALID_PAYLOAD:'ข้อมูล event ใน SQLite อ่านไม่ได้', MISSING_FILE:'ไม่พบไฟล์นี้',
    };
    button.disabled = true;
    byId('audit-issues').replaceChildren();
    byId('csv-summary').hidden = true;
    message('audit-state', 'กำลังเปรียบเทียบข้อมูลเดิม…');
    try {
      const response = await fetchResult('/integrity?include_evidence=true', AbortSignal.timeout(30000));
      const result = await response.json();
      const count = number.format(result.issue_count);
      message('audit-state', (result.sqlite_available ? '' : 'อ่าน SQLite ไม่ได้ · ')
        + (result.issue_count ? 'พบความต่าง ' + count + ' รายการ'
          + (result.issues.length < result.issue_count ? ' (แสดง 100 รายการแรก)' : '') : 'ไม่พบความต่างในไฟล์ที่อ่านได้'));
      const evidence = result.evidence_integrity;
      const evidenceRows = evidence ? [
        element('li', 'PostgreSQL · ' + evidence.postgresql),
        ...Object.entries(evidence.findings).filter(([, total]) => total > 0)
          .map(([status, total]) => element('li', status + ' · ' + number.format(total))),
      ] : [];
      byId('audit-issues').replaceChildren(...evidenceRows, ...result.issues.map((item) => element('li', [
        item.file, labels[item.kind] || item.kind, item.event_id, item.line ? 'บรรทัด ' + item.line : '',
        item.fields?.join(', '),
      ].filter(Boolean).join(' · '))));
      byId('csv-summary-head').replaceChildren(...result.preview_columns.map((label) => element('th', label)));
      byId('csv-summary-rows').replaceChildren(...result.preview_rows.map((values) => {
        const row = element('tr');
        row.append(...values.map((value) => element('td', value || '—')));
        return row;
      }));
      byId('csv-summary').hidden = !result.preview_rows.length;
    } catch (error) { message('audit-state', error.message); }
    finally { button.disabled = false; }
  });
  byId('scan-orphans').addEventListener('click', async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    byId('orphan-list').replaceChildren();
    message('orphan-state', 'กำลังตรวจโฟลเดอร์หลักฐาน…');
    try {
      const response = await fetchResult('/orphans', AbortSignal.timeout(15000));
      const report = await response.json();
      const rows = report.items.map((item) => element('li', item.day + '/' + item.event_id + ' · ' + item.files.join(', ')));
      byId('orphan-list').replaceChildren(...rows);
      message('orphan-state', rows.length
        ? 'พบ ' + rows.length + (report.truncated ? ' โฟลเดอร์ (ยังมีเพิ่มเติม)' : ' โฟลเดอร์') : 'ไม่พบหลักฐานที่ไม่มีรายการใน SQLite');
    } catch (error) { message('orphan-state', error.message); }
    finally { button.disabled = false; }
  });
  for (const button of exports) button.addEventListener('click', async () => {
    const format = button.dataset.export;
    button.disabled = true;
    message('logs-notice', 'กำลังสร้างไฟล์ ' + format.toUpperCase() + '…');
    try {
      const response = await fetchResult('/export/' + format + '?' + applied, AbortSignal.timeout(60000));
      const file = URL.createObjectURL(await response.blob());
      const link = element('a');
      link.href = file;
      link.download = 'detection-logs.' + format;
      link.click();
      setTimeout(() => URL.revokeObjectURL(file), 1000);
      message('logs-notice', '');
    } catch (error) {
      message('logs-notice', error.message);
    } finally { button.disabled = !ready; }
  });
  byId('image-dialog').addEventListener('close', () => byId('zoom-image').removeAttribute('src'));
  void loadOptions();
  void loadPage();
})();

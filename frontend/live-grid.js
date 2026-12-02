(() => {
  'use strict';

  const maxSlots = 10;
  const qualities = ['auto', 'low', 'medium', 'high'];
  const rates = ['auto', '5', '10', '15', '24', '30'];
  const staleAfter = 3000;
  const cameraKey = (id) => 'c:' + id;
  const sourceKey = (id) => 's:' + id;
  const validKey = (key) => typeof key === 'string' && /^[cs]:[a-f0-9]{32}$/.test(key);
  const isSelectable = (source) => source.status === 'running' && source.frames > 0;
  const timeFormat = new Intl.DateTimeFormat('th-TH', {
    timeZone: 'Asia/Bangkok', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  });
  const byId = (id) => document.getElementById(id);

  function preference() {
    try { return JSON.parse(localStorage.getItem('plate_live_grid') || '{}') || {}; }
    catch { return {}; }
  }

  class LiveGrid {
    constructor({ apiBase, changeSource, startCamera, openEvent, reportError, owners }) {
      this.apiBase = apiBase;
      this.changeSource = changeSource;
      this.startCamera = startCamera;
      this.openEvent = openEvent;
      this.reportError = reportError;
      this.owners = owners;
      this.container = byId('source-list');
      this.dialog = byId('live-camera-details');
      this.dialog.addEventListener('close', () => {
        this.detailEvent = null;
        this.owners.watch('camera-detail', []);
        this.renderOwners();
      });
      this.sources = new Map();
      this.saved = new Map();
      this.events = new Map();
      this.history = new Map();
      this.lookups = new Set();
      this.inFlight = new Map();
      this.cursor = 0;
      this.online = false;
      this.tiles = [];
      const saved = preference();
      this.layout = Number.isInteger(saved.layout) && saved.layout > 0 ? Math.min(saved.layout, maxSlots) : 4;
      this.quality = qualities.includes(saved.quality) ? saved.quality : 'auto';
      this.overlayMode = ['smooth', 'detection', 'off'].includes(saved.overlayMode) ? saved.overlayMode : 'smooth';
      this.rate = rates.includes(saved.rate) ? saved.rate : 'auto';
      this.concurrency = [2, 4, 6].includes(saved.concurrency) ? saved.concurrency : 6;
      this.timeout = [1200, 2200, 4000].includes(saved.timeout) ? saved.timeout : 2200;
      this.initialized = Array.isArray(saved.slots);
      this.autoSelectedSaved = false;
      this.autoStarted = new Set();
      const used = new Set();
      this.slots = Array.from({ length: maxSlots }, (_, index) => {
        const key = saved.slots?.[index];
        if (!validKey(key) || used.has(key)) return null;
        used.add(key);
        return key;
      });
      const query = new URLSearchParams(location.search);
      const target = query.get('source');
      const camera = query.get('camera');
      this.target = /^[a-f0-9]{32}$/.test(target || '')
        ? { source: target, camera: /^[a-f0-9]{32}$/.test(camera || '') ? camera : null } : null;
      const layoutControl = byId('live-layout');
      layoutControl.value = String(this.layout);
      layoutControl.addEventListener('change', () => {
        const previous = this.layout;
        this.layout = Number(layoutControl.value);
        if (this.layout > previous) this.fillSavedSlots(previous);
        this.save();
        this.render();
        this.startVisibleCameras();
      });
      byId('preview-quality').value = this.quality;
      const overlayControl = byId('preview-overlay');
      overlayControl.value = this.overlayMode;
      overlayControl.addEventListener('change', () => {
        this.overlayMode = overlayControl.value;
        this.abortAll();
        for (const tile of this.tiles) {
          this.clearOverlay(tile);
          tile.sequence = 0;
          tile.next = 0;
        }
        this.save();
      });
      byId('preview-quality').addEventListener('change', (event) => {
        this.quality = event.target.value;
        this.abortAll();
        for (const tile of this.tiles) tile.next = 0;
        this.save();
      });
      byId('preview-rate').value = this.rate;
      byId('preview-rate').addEventListener('change', (event) => {
        this.rate = event.target.value;
        for (const tile of this.tiles) tile.next = 0;
        this.save();
      });
      for (const setting of ['concurrency', 'timeout']) {
        const control = byId('preview-' + setting);
        control.value = String(this[setting]);
        control.addEventListener('change', () => {
          this[setting] = Number(control.value);
          this.save();
        });
      }
      for (const operation of ['stop', 'remove']) byId('live-' + operation).addEventListener('click', () => {
        void this.manage(operation);
      });
      document.addEventListener('fullscreenchange', () => {
        for (const tile of this.tiles) {
          tile.full.textContent = document.fullscreenElement === tile.node ? 'ออกเต็มจอ' : 'เต็มจอ';
        }
      });
      document.addEventListener('visibilitychange', () => this.running(!document.hidden));
      window.addEventListener('pagehide', () => this.running(false));
      window.addEventListener('pageshow', () => this.running(!document.hidden));
      this.render();
      this.running(!document.hidden);
    }

    save() {
      try {
        const settings = {
          layout: this.layout, quality: this.quality, rate: this.rate, overlayMode: this.overlayMode,
          concurrency: this.concurrency, timeout: this.timeout,
        };
        if (this.initialized) settings.slots = this.slots;
        localStorage.setItem('plate_live_grid', JSON.stringify(settings));
      } catch {}
    }

    keyFor(id) {
      const definition = [...this.saved.values()].find((camera) => camera.source_id === id);
      return definition ? cameraKey(definition.id) : sourceKey(id);
    }

    resolve(key) {
      if (!key) return null;
      const id = key.slice(2);
      const sourceId = key.startsWith('c:') ? this.saved.get(id)?.source_id : id;
      return this.sources.get(sourceId) || null;
    }

    fillSavedSlots(start = 0) {
      const options = [...this.saved.keys()].map(cameraKey).filter(key => !this.slots.includes(key));
      for (let index = start; index < this.layout && options.length; index += 1) {
        if (!this.slots[index]) this.slots[index] = options.shift();
      }
    }

    startVisibleCameras() {
      if (!this.online) return;
      for (const key of this.slots.slice(0, this.layout)) {
        const id = key?.startsWith('c:') ? key.slice(2) : null;
        if (!id || !this.saved.has(id) || this.autoStarted.has(id)) continue;
        this.autoStarted.add(id);
        this.startSelectedCamera(key);
      }
    }

    startSelectedCamera(key) {
      const id = key?.startsWith('c:') ? key.slice(2) : null;
      if (!id || !this.online || !this.saved.has(id)) return;
      const source = this.resolve(key);
      if (!source || ['stopped', 'error', 'finished'].includes(source.status)) void this.startCamera(id);
    }

    update(sources, saved, events, online = true) {
      this.online = online;
      this.sources = new Map(sources.filter((source) => source.kind === 'camera').map((source) => [source.id, source]));
      for (const sourceId of this.history.keys()) {
        if (!this.sources.has(sourceId)) this.history.delete(sourceId);
      }
      this.saved = new Map(saved.map((camera) => [camera.id, camera]));
      this.events = new Map();
      for (const event of events) {
        const previous = this.events.get(event.source_id);
        if (!previous || event.order > previous.order) this.events.set(event.source_id, event);
      }
      const eligible = [...this.sources.values()].filter(isSelectable);
      if (!this.initialized && eligible.length) {
        eligible.slice(0, this.layout).forEach((source, index) => { this.slots[index] = this.keyFor(source.id); });
        this.initialized = true;
        this.save();
      }
      let changed = false;
      for (let index = 0; index < this.slots.length; index += 1) {
        const key = this.slots[index];
        if (!key?.startsWith('s:')) continue;
        const canonical = this.keyFor(key.slice(2));
        if (canonical !== key) {
          this.slots[index] = this.slots.includes(canonical) ? null : canonical;
          changed = true;
        }
      }
      if (online && !this.autoSelectedSaved && this.saved.size) {
        this.autoSelectedSaved = true;
        this.fillSavedSlots();
        changed = true;
      }
      if (changed) this.save();
      if (this.target && online) {
        const { source, camera } = this.target;
        const key = this.sources.has(source) || !camera ? this.keyFor(source) : cameraKey(camera);
        this.select(0, key);
        this.clearTarget();
      }
      if (!online) this.abortAll();
      this.render();
      this.startVisibleCameras();
    }

    clearTarget() {
      const url = new URL(location.href);
      url.searchParams.delete('source');
      url.searchParams.delete('camera');
      history.replaceState(history.state, '', url);
      this.target = null;
    }

    select(index, key) {
      const existing = key ? this.slots.indexOf(key) : -1;
      if (existing >= 0 && existing !== index) this.slots[existing] = this.slots[index];
      this.slots[index] = key;
      this.initialized = true;
      this.save();
      this.render();
    }

    createTile(index) {
      const node = byId('live-tile').content.firstElementChild.cloneNode(true);
      const tile = { node, index, view: 'live', sequence: 0, next: 0, stamps: [], received: null, frameTime: null };
      for (const name of ['name', 'status', 'full', 'wait', 'id', 'fps', 'time', 'picker', 'details',
        'plate', 'error', 'retry', 'telemetry', 'evidence', 'tracking', 'owner']) tile[name] = node.querySelector('.live-' + name);
      tile.canvas = node.querySelector('canvas');
      tile.overlay = node.querySelector('.live-overlay');
      tile.overlayState = node.querySelector('.live-overlay-state');
      tile.ocr = node.querySelector('.live-ocr');
      tile.ocrLabel = node.querySelector('.live-ocr-label');
      tile.ocrCount = node.querySelector('.live-ocr-count');
      tile.context = tile.canvas.getContext('2d', { alpha: false });
      tile.picker.setAttribute('aria-label', 'เลือกกล้องช่อง ' + (index + 1));
      tile.picker.addEventListener('change', () => {
        const key = tile.picker.value || null;
        this.select(index, key);
        if (this.online && key?.startsWith('c:')) this.autoStarted.add(key.slice(2));
        this.startSelectedCamera(key);
      });
      tile.details.addEventListener('click', () => this.openDetails(tile));
      tile.tracking.setAttribute('aria-label', 'แสดงเฟรมตรวจจับล่าสุด');
      tile.tracking.addEventListener('click', () => {
        this.reset(tile);
        tile.view = tile.view === 'live' ? 'tracking' : 'live';
        this.render();
      });
      tile.evidence.addEventListener('click', () => {
        if (!tile.event) return;
        if (document.fullscreenElement) void document.exitFullscreen();
        this.openEvent(tile.event);
        byId('evidence-heading').scrollIntoView({ block: 'nearest' });
      });
      tile.retry.addEventListener('click', () => {
        tile.failure = '';
        tile.next = 0;
        this.updateStatus(tile, performance.now());
      });
      tile.full.addEventListener('click', async () => {
        try {
          if (document.fullscreenElement === node) await document.exitFullscreen();
          else await node.requestFullscreen();
        } catch {
          this.reportError('เบราว์เซอร์เปิดโหมดเต็มจอไม่ได้');
        }
      });
      return tile;
    }

    reset(tile) {
      if (tile.sourceId) this.inFlight.get(tile.sourceId)?.controller.abort();
      tile.sequence = 0;
      tile.received = tile.frameTime = null;
      tile.stamps = [];
      tile.next = 0;
      tile.failure = '';
      tile.canvas.hidden = true;
      tile.canvas.width = tile.canvas.height = 1;
      tile.session = undefined;
      this.clearOverlay(tile);
    }

    clearOverlay(tile) {
      tile.overlay.hidden = true;
      tile.overlay.width = tile.overlay.height = 1;
      tile.overlayState.textContent = '';
      tile.overlayAt = null;
    }

    paintOverlay(tile, metadata, bitmap) {
      const state = metadata.state;
      tile.overlayState.textContent = state === 'OFF' ? '' : state === 'TRACKED' ? 'TRACKING' : state;
      tile.overlayAt = performance.now();
      if (!metadata.boxes.length) {
        tile.overlay.hidden = true;
        return;
      }
      const fit = Math.min(tile.canvas.clientWidth / bitmap.width, tile.canvas.clientHeight / bitmap.height) || 1;
      const width = bitmap.width, height = bitmap.height;
      const dpr = Math.min(window.devicePixelRatio || 1, 3);
      const raster = Math.min(3072 / Math.max(width, height), Math.max(1, fit * dpr));
      const pixelWidth = Math.round(width * raster), pixelHeight = Math.round(height * raster);
      if (tile.overlay.width !== pixelWidth || tile.overlay.height !== pixelHeight) {
        tile.overlay.width = pixelWidth;
        tile.overlay.height = pixelHeight;
      }
      const ctx = tile.overlay.getContext('2d');
      ctx.resetTransform();
      ctx.clearRect(0, 0, pixelWidth, pixelHeight);
      ctx.setTransform(raster, 0, 0, raster, 0, 0);
      const unit = 1 / (fit || 1);
      ctx.strokeStyle = '#69e6ad';
      ctx.lineWidth = 2 * unit;
      ctx.font = 'bold ' + 12 * unit + 'px system-ui';
      ctx.textBaseline = 'top';
      for (const item of metadata.boxes) {
        const [x, y, right, bottom] = item.box.map((value, index) => value * (index % 2 ? height : width));
        ctx.strokeRect(x, y, right - x, bottom - y);
        const label = '#' + item.id + ' · ' + Math.round(item.confidence * 100) + '%';
        const labelWidth = ctx.measureText(label).width + 8 * unit;
        const left = Math.max(0, right - labelWidth);
        const top = Math.max(0, y - 18 * unit);
        ctx.fillStyle = '#123e31';
        ctx.fillRect(left, top, labelWidth, 18 * unit);
        ctx.fillStyle = '#fff';
        ctx.fillText(label, left + 4 * unit, top + 2 * unit);
      }
      tile.overlay.hidden = false;
    }

    validateOverlay(header, sourceId, sequence, stamp, mode, view, session) {
      try {
        const data = JSON.parse(header);
        if (!data || data.source_id !== sourceId || data.sequence !== sequence || data.timestamp !== stamp
          || data.mode !== mode || data.view !== view || !Number.isSafeInteger(data.session)
          || data.session < 0 || data.session >= sequence || (session !== undefined && data.session < session)
          || !['DETECTED', 'TRACKED', 'LOST', 'NO DETECTION', 'OFF'].includes(data.state)
          || !Array.isArray(data.boxes) || data.boxes.length > 12) return null;
        if (data.boxes.length && (mode === 'off' || !Number.isSafeInteger(data.detection_sequence)
          || data.detection_sequence <= data.session || data.detection_sequence > sequence
          || !Number.isFinite(data.detection_timestamp) || data.detection_timestamp > stamp
          || (data.state === 'DETECTED' && data.detection_sequence !== sequence)
          || (data.state === 'TRACKED' && (mode !== 'smooth' || view !== 'live'
            || data.detection_sequence === sequence || stamp - data.detection_timestamp > 750))
          || !['DETECTED', 'TRACKED'].includes(data.state))) return null;
        data.boxes = data.boxes.filter(({ id, confidence, box }) => Number.isSafeInteger(id)
          && Number.isFinite(confidence) && confidence >= 0 && confidence <= 1
          && Array.isArray(box) && box.length === 4
          && box.every((value) => Number.isFinite(value) && value >= 0 && value <= 1)
          && box[0] < box[2] && box[1] < box[3]);
        return data;
      } catch { return null; }
    }

    render() {
      this.container.style.setProperty('--live-columns', String(Math.ceil(Math.sqrt(this.layout))));
      while (this.tiles.length > this.layout) {
        const tile = this.tiles.pop();
        this.reset(tile);
        tile.node.remove();
      }
      while (this.tiles.length < this.layout) {
        const tile = this.createTile(this.tiles.length);
        this.tiles.push(tile);
        this.container.append(tile.node);
      }
      const options = new Map([...this.saved.values()].map(camera => [cameraKey(camera.id), camera.name]));
      for (const source of this.sources.values()) {
        if (isSelectable(source)) options.set(this.keyFor(source.id), source.name);
      }
      const now = performance.now();
      for (const tile of this.tiles) {
        const key = this.slots[tile.index];
        const source = this.resolve(key);
        const camera = key?.startsWith('c:') ? this.saved.get(key.slice(2)) : null;
        if (tile.key !== key || tile.sourceId !== source?.id) {
          this.reset(tile);
          tile.view = 'live';
        }
        else if (tile.source?.status === 'running' && source?.status !== 'running') this.reset(tile);
        tile.key = key;
        tile.sourceId = source?.id;
        tile.source = source;
        tile.camera = camera;
        const label = source?.name || camera?.name || (key ? 'กล้องไม่พร้อมใช้งาน' : 'ช่อง ' + (tile.index + 1));
        tile.name.textContent = label;
        tile.canvas.setAttribute('aria-label', 'ภาพสด ' + label);
        tile.id.textContent = camera?.id || source?.id || '';
        tile.telemetry.hidden = !source;
        tile.details.hidden = !source;
        tile.full.hidden = !source;
        tile.tracking.hidden = !source;
        tile.tracking.setAttribute('aria-pressed', String(tile.view === 'tracking'));
        const available = [...options].map(([id, name]) => {
          const assigned = this.slots.indexOf(id);
          return [id, assigned >= 0 && assigned !== tile.index ? name + ' · ช่อง ' + (assigned + 1) : name];
        });
        if (key && !available.some(([id]) => id === key)) available.push([key, label]);
        const signature = JSON.stringify(available);
        if (signature !== tile.options) {
          tile.picker.replaceChildren(new Option('เลือกกล้อง', ''),
            ...available.map(([id, name]) => new Option(name, id)));
          tile.options = signature;
        }
        tile.picker.value = key || '';
        const candidate = this.events.get(source?.id) || this.history.get(source?.id);
        const event = candidate?.source_id === source?.id ? candidate : null;
        if (this.online && source && !event && !this.history.has(source.id)) void this.findEvent(source.id);
        if (tile.event?.full_image_url !== event?.full_image_url) {
          const image = tile.evidence.querySelector('img');
          if (event?.full_image_url) image.src = this.apiBase + event.full_image_url;
          else image.removeAttribute('src');
        }
        tile.event = event;
        tile.evidence.hidden = !event?.full_image_url;
        tile.plate.hidden = !event;
        const confidence = Number.isFinite(event?.detector_probability)
          ? (event.detector_probability * 100).toFixed(0) + '% ตรวจพบ' : '';
        tile.plate.textContent = event ? VehicleOwners.plateDisplay(event) + '\n'
          + [VehicleOwners.vehicleDisplay(event), confidence].filter(Boolean).join(' · ') : '';
        const queued = source?.ocr_queue;
        const hasCount = this.online && Number.isInteger(queued) && queued >= 0;
        tile.ocr.hidden = !source;
        tile.ocr.dataset.pending = String(hasCount && queued > 0);
        tile.ocrLabel.textContent = !hasCount ? 'สถานะ OCR ไม่พร้อมใช้งาน'
          : queued > 0 ? 'รอการวิเคราะห์ภาพ' : source.processing ? 'กำลังตรวจจับป้าย' : 'คิว OCR ว่าง';
        tile.ocrCount.textContent = hasCount ? 'OCR ' + queued + ' งาน' : 'OCR —';
        this.updateStatus(tile, now);
      }
      this.owners.watch('cameras', this.tiles.filter((tile) => !tile.node.hidden && tile.event).map((tile) => tile.event));
      this.renderOwners();
    }

    renderOwners() {
      for (const tile of this.tiles) this.owners.render(tile.owner, tile.node.hidden ? null : tile.event, true);
      this.owners.render(byId('live-detail-owner'), this.detailEvent);
    }

    async findEvent(id) {
      if (this.lookups.has(id)) return;
      this.lookups.add(id);
      try {
        const response = await fetch(this.apiBase + '/api/events?source_id=' + id + '&limit=1',
          { signal: AbortSignal.timeout(3000) });
        if (!response.ok) return;
        const [event] = await response.json();
        if (this.sources.has(id)) {
          this.history.set(id, event || null);
          this.render();
        }
      } catch {} finally {
        if (this.sources.has(id) && !this.history.has(id)) this.history.set(id, null);
        this.lookups.delete(id);
      }
    }

    updateStatus(tile, now) {
      if (tile.overlayAt != null && (now - tile.overlayAt > 750 || !this.online || tile.source?.status !== 'running')) {
        this.clearOverlay(tile);
      }
      const { source, received } = tile;
      const fresh = received !== null && now - received < staleAfter;
      const live = this.online && source?.status === 'running' && fresh;
      const messages = {
        starting: 'กำลังเชื่อมต่อ', reconnecting: 'กำลังเชื่อมต่อใหม่', stopped: 'หยุดแล้ว', error: 'กล้องขัดข้อง',
      };
      let message = 'เลือกกล้องเพื่อดูภาพสด';
      if (tile.key) {
        if (!this.online) message = 'ติดต่อ Backend ไม่ได้';
        else if (!source) message = 'ไม่พบแหล่งภาพ';
        else if (live) message = tile.view === 'tracking' ? 'เฟรมตรวจจับล่าสุด' : 'ภาพสด';
        else message = messages[source.status] || (tile.view === 'tracking'
          ? 'กำลังรอเฟรมตรวจจับ' : received === null ? 'กำลังรอเฟรมแรก' : 'ภาพไม่อัปเดต');
      }
      tile.status.textContent = tile.key ? message : '';
      tile.status.dataset.active = String(live);
      tile.wait.textContent = message;
      tile.wait.hidden = live;
      tile.wait.dataset.loading = String(source?.status === 'starting' || (source?.status === 'running' && received === null));
      tile.stamps = tile.stamps.filter((stamp) => now - stamp <= 2000);
      const span = tile.stamps.at(-1) - tile.stamps[0];
      tile.fps.textContent = live && span > 0
        ? ((tile.stamps.length - 1) * 1000 / span).toFixed(1) + ' FPS' : '— FPS';
      tile.time.textContent = tile.frameTime ? timeFormat.format(tile.frameTime) : '—';
      const error = source?.error || (!live && tile.failure) || '';
      tile.error.textContent = error;
      tile.error.hidden = !error;
      tile.retry.hidden = !source || live || !this.online || source.status !== 'running' || (!tile.failure && received === null);
    }

    running(active) {
      clearTimeout(this.timer);
      this.active = active;
      if (active) this.tick();
      else this.abortAll();
    }

    abortAll() {
      for (const { controller } of this.inFlight.values()) controller.abort();
    }

    tick() {
      if (!this.active) return;
      const now = performance.now();
      if (now >= (this.nextTelemetry || 0)) {
        for (const tile of this.tiles) this.updateStatus(tile, now);
        this.nextTelemetry = now + 250;
      }
      if (this.online) {
        for (let count = 0; count < this.tiles.length && this.inFlight.size < this.concurrency; count += 1) {
          const index = this.cursor % this.tiles.length;
          this.cursor = index + 1;
          const tile = this.tiles[index];
          if (tile.source?.status === 'running' && now >= tile.next && !this.inFlight.has(tile.sourceId)) {
            void this.fetchFrame(tile, now);
          }
        }
      }
      this.timer = setTimeout(() => this.tick(), 24);
    }

    async fetchFrame(tile, now) {
      const { sourceId, key, view } = tile;
      const mode = this.overlayMode;
      const controller = new AbortController();
      this.inFlight.set(sourceId, { controller });
      const fullscreen = document.fullscreenElement === tile.node;
      const profile = this.quality !== 'auto' ? this.quality : fullscreen || this.layout === 1
        ? 'high' : this.layout > 4 ? 'low' : 'medium';
      const fps = this.rate !== 'auto' ? Number(this.rate) : fullscreen || this.layout === 1 ? 24 : this.layout <= 4 ? 15 : 8;
      tile.next = now + 1000 / (view === 'tracking' ? Math.min(5, fps) : fps);
      const expires = AbortSignal.timeout(this.timeout);
      const signal = AbortSignal.any([controller.signal, expires]);
      const stillAssigned = () => !controller.signal.aborted && tile.node.isConnected
        && tile.key === key && tile.sourceId === sourceId && tile.view === view && this.overlayMode === mode;
      try {
        const response = await fetch(this.apiBase + '/api/sources/' + sourceId + '/preview?profile=' + profile
          + '&view=' + view + '&overlay=' + mode + '&after=' + tile.sequence,
          { signal, cache: 'no-store' });
        if (response.status === 204) return;
        if (response.status === 503 && stillAssigned()) tile.received = null;
        if (response.status === 404 && stillAssigned()) {
          tile.failure = 'ไม่พบ Preview API หรือแหล่งภาพ กรุณาตรวจสอบ Backend';
          tile.next = performance.now() + 3000;
          return;
        }
        if (!response.ok) throw new Error('preview unavailable');
        const sequence = Number(response.headers.get('X-Frame-Sequence'));
        const stamp = Number(response.headers.get('X-Frame-Timestamp'));
        if (!Number.isSafeInteger(sequence) || sequence <= tile.sequence || !Number.isFinite(stamp) || stamp <= 0) return;
        const bitmap = await createImageBitmap(await response.blob());
        try {
          if (!stillAssigned() || signal.aborted) return;
          if (tile.canvas.width !== bitmap.width || tile.canvas.height !== bitmap.height) {
            tile.canvas.width = bitmap.width;
            tile.canvas.height = bitmap.height;
          }
          tile.context.drawImage(bitmap, 0, 0);
          tile.canvas.hidden = false;
          const overlay = this.validateOverlay(response.headers.get('X-Preview-Overlay'), sourceId, sequence,
            stamp, mode, view, tile.session);
          if (overlay) {
            tile.session = overlay.session;
            this.paintOverlay(tile, overlay, bitmap);
          } else this.clearOverlay(tile);
          tile.sequence = sequence;
          tile.frameTime = stamp;
          tile.received = performance.now();
          tile.stamps.push(tile.received);
          tile.failure = '';
          tile.wait.hidden = true;
        } finally { bitmap.close(); }
      } catch {
        if (stillAssigned()) {
          tile.failure = 'รับภาพไม่ได้ กำลังลองใหม่';
          tile.next = performance.now() + 700;
        }
      } finally {
        this.inFlight.delete(sourceId);
      }
    }

    openDetails(tile) {
      if (!tile.source) return;
      this.detailId = tile.sourceId;
      this.detailEvent = tile.event;
      this.owners.watch('camera-detail', tile.event ? [tile.event] : []);
      this.renderOwners();
      byId('live-detail-title').textContent = tile.source.name;
      byId('live-detail-meta').textContent = [
        tile.camera?.location_label, 'Source ID ' + tile.sourceId, tile.status.textContent,
      ].filter(Boolean).join('\n');
      byId('live-stop').disabled = tile.source.status === 'stopped';
      this.dialog.showModal();
    }

    async manage(operation) {
      const id = this.detailId;
      if (operation === 'remove' && !window.confirm('ลบแหล่งภาพนี้จากรายการหรือไม่?')) return;
      const buttons = [byId('live-stop'), byId('live-remove')];
      buttons.forEach((button) => { button.disabled = true; });
      try {
        await this.changeSource(id, operation);
        this.dialog.close();
      } catch (error) {
        this.dialog.close();
        this.reportError(error.message);
      } finally { buttons.forEach((button) => { button.disabled = false; }); }
    }
  }

  window.LiveGrid = LiveGrid;
})();

(() => {
  'use strict';

  const labels = {
    PENDING: 'กำลังตรวจสอบ', MATCHED: 'พบทะเบียน', NOT_REGISTERED: 'ไม่พบทะเบียน',
    API_ERROR: 'เชื่อมต่อฐานข้อมูลไม่ได้', REVIEW: 'รอตรวจสอบข้อมูล',
    NOT_CHECKED: 'ยังไม่ได้ตรวจสอบ',
  };
  const retryable = new Set(['API_ERROR', 'NOT_REGISTERED']);
  const ownerFields = [
    ['rg_id', 'Registration ID'], ['rg_lnumber', 'ทะเบียนในระบบกลาง'], ['biog_name', 'ผู้ลงทะเบียน'],
    ['biog_unitname', 'หน่วยงาน'], ['biog_posname', 'ตำแหน่ง'], ['rg_brand', 'ยี่ห้อ'],
    ['rg_model', 'รุ่น'], ['vehicle_type', 'ประเภทจากทะเบียนกลาง'], ['rg_color', 'สีรถ'], ['rg_province', 'รหัสจังหวัด'],
    ['rg_owner', 'ค่า rg_owner'], ['has_vehicle_image', 'ภาพรถ'],
    ['has_license_file', 'เอกสารทะเบียน'], ['has_tax_file', 'เอกสารภาษี'],
  ];
  const eventKey = (event) => event?.id ? JSON.stringify([event.id, event.source_id ?? null]) : null;

  class VehicleOwners {
    static uploadStatus(status) {
      return {
        PENDING: 'เก็บในเครื่อง · รออัปโหลด',
        UPLOADING: 'กำลังอัปโหลด',
        COMPLETED: 'อัปโหลดแล้ว',
        FAILED: 'อัปโหลดไม่สำเร็จ · เก็บในเครื่อง',
      }[status] || '';
    }

    static updateRows(body, rows) {
      const retained = new Set(rows);
      for (const row of [...body.children]) {
        if (!retained.has(row)) row.remove();
      }
      let next = body.firstElementChild;
      for (const row of rows) {
        if (row === next) next = next.nextElementSibling;
        else body.insertBefore(row, next);
      }
    }

    static provinceDisplay(event) {
      return event.province_display || event.province || 'ไม่พบจังหวัด';
    }

    static plateDisplay(event) {
      return event.plate_display || [event.plate_number, VehicleOwners.provinceDisplay(event)].filter(Boolean).join('\n');
    }

    static vehicleDisplay(event) {
      const types = {Car: 'รถยนต์', Motorcycle: 'รถจักรยานยนต์', Unknown: 'ไม่ทราบประเภท',
        'รถยนต': 'รถยนต์', 'รถจักรยานยนต': 'รถจักรยานยนต์'};
      return event.vehicle_type_display || types[event.vehicle_type] || event.vehicle_type || types.Unknown;
    }

    constructor() {
      this.groups = new Map();
      this.targets = new Map();
      this.results = new Map();
      this.nextRequest = 0;
      this.changed = () => {};
      window.addEventListener('pagehide', () => this.clear());
      window.addEventListener('pageshow', () => void this.refresh());
      setInterval(() => { if (!document.hidden) void this.refresh(); }, 1100);
    }

    clear() {
      this.request?.abort();
      this.request = null;
      this.nextRequest = 0;
      this.results.clear();
      this.changed();
    }

    watch(group, events) {
      if (events.length) this.groups.set(group, events);
      else this.groups.delete(group);
      this.targets.clear();
      for (const items of this.groups.values()) {
        for (const event of items) {
          if (event.registry_snapshot) continue;
          const key = eventKey(event);
          if (key) this.targets.set(key, event);
        }
      }
      for (const key of this.results.keys()) {
        if (!this.targets.has(key)) this.results.delete(key);
      }
      void this.refresh();
    }

    result(event) {
      if (event?.registry_snapshot) return event.registry_snapshot;
      const key = eventKey(event);
      const result = this.results.get(key);
      if (!result || (result.registration_status === 'PENDING' && event?.registration_status === 'MATCHED')) {
        return { registration_status: event?.registration_status || 'NOT_CHECKED',
          registration_reason: event?.registration_reason };
      }
      return result;
    }

    status(event) {
      const state = this.result(event);
      return state.registration_status_display || labels[state.registration_status] || labels.NOT_CHECKED;
    }

    owner(event) {
      const state = this.result(event);
      return state.registration_status === 'MATCHED' && !state.verification_pending
        && state.ocr_consensus_status !== 'PENDING' ? state.owner : null;
    }

    renderRegistrant(cell, event, fallback = this.status(event)) {
      const owner = this.owner(event);
      const name = owner ? owner.biog_name || '-' : fallback;
      const unit = owner ? owner.biog_unitname || '-' : '';
      if (cell.firstChild?.textContent === name && (cell.lastElementChild?.textContent || '') === unit) return;
      if (owner) {
        const detail = document.createElement('small');
        detail.className = 'registrant-unit';
        detail.textContent = unit;
        cell.replaceChildren(name, detail);
      } else {
        cell.textContent = name;
      }
    }

    render(root, event, compact = false) {
      const key = eventKey(event);
      root.hidden = !key;
      if (!key) {
        delete root.dataset.registrationStatus;
        root.replaceChildren();
        return;
      }
      root.dataset.registrationStatus = this.result(event).registration_status;
      const status = document.createElement('p');
      const owner = this.owner(event);
      status.textContent = compact && owner ? owner.biog_name || '-' : this.status(event);
      if (compact) {
        if (owner) {
          const unit = document.createElement('small');
          unit.textContent = owner.biog_unitname || '-';
          status.append(document.createElement('br'), unit);
        }
        root.replaceChildren(status);
        return;
      }
      const heading = document.createElement('h3');
      heading.textContent = 'ข้อมูลทะเบียนกลาง';
      const plate = document.createElement('p');
      plate.className = 'plate-display';
      plate.textContent = VehicleOwners.plateDisplay(event);
      if (!owner) {
        root.replaceChildren(heading, plate, status);
        return;
      }
      const fields = document.createElement('dl');
      for (const [field, label] of ownerFields) {
        const title = document.createElement('dt');
        const value = document.createElement('dd');
        title.textContent = label;
        value.textContent = field === 'vehicle_type' && owner.vehicle_type ? VehicleOwners.vehicleDisplay(owner)
          : typeof owner[field] === 'boolean' ? (owner[field] ? 'มีข้อมูล' : 'ไม่มีข้อมูล') : owner[field] ?? '-';
        fields.append(title, value);
      }
      root.replaceChildren(heading, plate, status, fields);
    }

    async refresh() {
      const now = Date.now();
      if (this.request || now < this.nextRequest) return;
      const pending = new Map();
      for (const [key, event] of this.targets) {
        const result = this.results.get(key);
        if (!result || result.registration_status === 'PENDING' || result.verification_pending
            || (retryable.has(result.registration_status) && now >= result.recheckAt)) pending.set(key, event.id);
      }
      if (!pending.size) return;
      const controller = new AbortController();
      this.request = controller;
      let changed = false;
      try {
        const { registryRequest } = await import('./vehicle-registry/api.js');
        const ids = [...new Set(pending.values())];
        for (let offset = 0; offset < ids.length; offset += 120) {
          const batch = new Set(ids.slice(offset, offset + 120));
          const params = new URLSearchParams();
          for (const id of batch) params.append('event_id', id);
          const records = await registryRequest('events', params, controller.signal);
          if (controller.signal.aborted) return;
          if (!Array.isArray(records)) throw new Error('Invalid event registry response');
          const returned = new Map(records.map((row) => [eventKey({ id: row.event_id, source_id: row.source_id }), row]));
          for (const [key, id] of pending) {
            const target = this.targets.get(key);
            if (!target || !batch.has(id)) continue;
            const previous = this.results.get(key);
            if (previous && previous.registration_status !== 'PENDING' && !previous.verification_pending
                && !retryable.has(previous.registration_status)) continue;
            const result = returned.get(key);
            if (result?.registration_status === 'PENDING' && target.registration_status === 'MATCHED') continue;
            if (result && Object.hasOwn(labels, result.registration_status)) {
              this.results.set(key, { ...result, recheckAt: Date.now() + 5000 });
              changed ||= !previous || result.registration_status !== previous.registration_status
                || result.registration_status_display !== previous.registration_status_display
                || result.verification_pending !== previous.verification_pending;
            } else if (!previous && !target.registration_status) {
              this.results.set(key, this.result(target));
              changed = true;
            }
          }
        }
        this.nextRequest = Date.now() + 900;
      } catch {
        if (controller.signal.aborted) return;
        this.nextRequest = Date.now() + 5000;
      } finally {
        if (this.request === controller) {
          this.request = null;
          if (changed) this.changed();
        }
      }
    }
  }

  window.VehicleOwners = VehicleOwners;
})();

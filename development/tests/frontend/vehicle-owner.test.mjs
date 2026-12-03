import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

test('a visible event updates in place after a targeted retry', async () => {
  let response, requests = [];
  const context = vm.createContext({
    window: { addEventListener() {} },
    document: { createElement: () => ({}) },
    setInterval() {},
    AbortController, URLSearchParams,
    registryRequest: async (_, params) => {
      requests.push(params.getAll('event_id'));
      return [response];
    },
  });
  const script = readFileSync(new URL('../../../frontend/vehicle-owner.js', import.meta.url), 'utf8');
  const injected = script.replace("await import('./vehicle-registry/api.js')", 'globalThis');
  assert.notEqual(injected, script);
  vm.runInContext(injected, context);
  const owners = new context.window.VehicleOwners();
  const event = { id: 'event-a', source_id: 'camera-a', registration_status: 'PENDING' };
  const record = (status, owner, source = event.source_id) => ({
    event_id: event.id, source_id: source, registration_status: status, owner,
  });
  const poll = async (row) => {
    response = row;
    owners.nextRequest = 0;
    await owners.refresh();
  };
  response = record('PENDING');
  owners.watch('table', [event]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(owners.status(event), 'กำลังตรวจสอบ');
  await poll(record('MATCHED', { biog_name: 'Other camera' }, 'camera-b'));
  assert.equal(owners.owner(event), null);
  await poll(record('NOT_REGISTERED'));
  assert.equal(owners.status(event), 'ไม่พบทะเบียน');
  owners.result(event).recheckAt = 0;
  await poll(record('PENDING'));
  assert.equal(owners.status(event), 'กำลังตรวจสอบ');
  await poll({ ...record('REVIEW'), verification_pending: true,
    registration_status_display: 'พบทะเบียน — รอยืนยัน OCR', ocr_consensus_status: 'PENDING' });
  assert.equal(owners.status(event), 'พบทะเบียน — รอยืนยัน OCR');
  assert.equal(owners.owner(event), null);
  await poll({ ...record('MATCHED', { biog_name: 'ชื่อทดสอบ', biog_unitname: 'หน่วยงานทดสอบ' }),
    ocr_consensus_status: 'UNCONFIRMED' });
  const cell = { replaceChildren(...children) { this.children = children; } };
  owners.renderRegistrant(cell, event);
  assert.equal(cell.children[0], 'ชื่อทดสอบ');
  assert.equal(cell.children[1].textContent, 'หน่วยงานทดสอบ');
  assert.ok(requests.every(ids => ids.length === 1 && ids[0] === event.id));
  const last = requests.length;
  await poll(record('PENDING'));
  assert.equal(requests.length, last);
  assert.equal(owners.status(event), 'พบทะเบียน');
  const persisted = { ...event, registry_snapshot: { registration_status: 'MATCHED',
    owner: { biog_name: 'Database owner' } } };
  owners.watch('table', [persisted]);
  await poll(record('PENDING'));
  assert.equal(requests.length, last);
  assert.equal(owners.owner(persisted).biog_name, 'Database owner');
});

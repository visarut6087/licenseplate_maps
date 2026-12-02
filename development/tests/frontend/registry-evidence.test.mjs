import assert from 'node:assert/strict';
import test from 'node:test';
import { registryEvidence } from '../../../frontend/vehicle-registry/api.js';

test('the older backend fallback requests the same event and crop', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url) => {
    requests.push(new URL(url));
    if (requests.length === 1) {
      return Response.json({detail:'evidence_access_not_configured'}, {status:403});
    }
    return new Response('fixture crop', {headers:{'Content-Type':'image/jpeg'}});
  });
  const response = await registryEvidence('selected-event', 'crop', 'selection', new AbortController().signal);
  assert.equal(response.type, 'image/jpeg');
  assert.deepEqual(requests.map(url => url.pathname), [
    '/api/vehicle-registry/history-evidence/selected-event/crop',
    '/api/detection-logs/selected-event/evidence/crop',
  ]);
});

test('an unrelated forbidden response does not trigger the fallback', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () =>
    Response.json({detail:'local_access_only'}, {status:403}));
  await assert.rejects(registryEvidence('selected-event', 'full', 'selection', new AbortController().signal),
    {status:403, code:'local_access_only'});
  assert.equal(fetch.mock.callCount(), 1);
});

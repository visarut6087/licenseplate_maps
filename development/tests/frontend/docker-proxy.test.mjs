import assert from 'node:assert/strict';
import { once } from 'node:events';
import { randomUUID } from 'node:crypto';
import { mkdtemp, rmdir } from 'node:fs/promises';
import http from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createFrontendServer } from '../../../frontend/server.mjs';

async function listen(server, context) {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  context.after(() => new Promise((resolve) => server.close(resolve)));
  return server.address().port;
}

test('Docker frontend streams same-origin API requests to the loopback backend', async (context) => {
  const backend = await listen(http.createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ method: req.method, url: req.url, body: Buffer.concat(chunks).toString(),
      origin: req.headers.origin, host: req.headers.host, forwarded: req.headers['x-forwarded-for'],
      privateHop: req.headers['x-private-hop'] }));
  }), context);
  const port = await listen(createFrontendServer({ backendPort: backend }), context);
  const origin = `http://127.0.0.1:${port}`;
  const page = await fetch(origin + '/video.html');
  assert.match(await page.text(), /<meta name="plate-api-origin" content="same-origin">/);
  assert.equal(page.headers.get('x-frame-options'), 'SAMEORIGIN');
  assert.equal(page.headers.get('referrer-policy'), 'same-origin');
  assert.match(page.headers.get('content-security-policy'), /script-src 'self'/);
  const head = await fetch(origin + '/video.html', { method: 'HEAD' });
  assert.equal(head.headers.get('Content-Length'), page.headers.get('Content-Length'));

  const response = await new Promise((resolve, reject) => {
    const request = http.request(origin + '/api/videos?test=1', {method: 'POST',
      headers: { Origin: origin, 'X-Forwarded-For': '192.0.2.1',
        Connection: 'origin, x-private-hop', 'X-Private-Hop': 'skip' }},
    async incoming => {
      try {
        let body = '';
        for await (const chunk of incoming) body += chunk.toString();
        resolve(JSON.parse(body));
      } catch (error) { reject(error); }
    });
    request.on('error', reject);
    request.end('mock binary');
  });
  assert.deepEqual(response, { method: 'POST', url: '/api/videos?test=1', body: 'mock binary',
    origin, host: `127.0.0.1:${port}` });
  assert.equal((await fetch(origin + '/.env')).status, 403);
  assert.equal((await fetch(origin + '/results/all.csv')).status, 404);

  const invalidHost = await new Promise((resolve, reject) => {
    http.get(origin + '/', {headers: {Host: 'untrusted.invalid'}}, incoming => {
      incoming.resume();
      resolve(incoming.statusCode);
    }).on('error', reject);
  });
  assert.equal(invalidHost, 403);
});

test('standalone frontend keeps the existing separate API behavior', async (context) => {
  const port = await listen(createFrontendServer(), context);
  const origin = `http://127.0.0.1:${port}`;
  assert.doesNotMatch(await (await fetch(origin + '/video.html')).text(), /plate-api-origin/);
  assert.equal((await fetch(origin + '/api/health')).status, 404);
});

test('container frontend forwards API over a local socket', async (context) => {
  const directory = process.platform === 'win32' ? null : await mkdtemp(path.join(tmpdir(), 'lpr-'));
  const socket = directory ? path.join(directory, 'api.sock') : '\\\\.\\pipe\\lpr-' + randomUUID();
  const backend = http.createServer((request, response) => response.end(request.url));
  backend.listen(socket);
  await once(backend, 'listening');
  context.after(async () => {
    await new Promise(resolve => backend.close(resolve));
    if (directory) await rmdir(directory);
  });
  const port = await listen(createFrontendServer({ backendSocket: socket }), context);
  const response = await fetch(`http://127.0.0.1:${port}/api/health`);
  assert.equal(await response.text(), '/api/health');
});

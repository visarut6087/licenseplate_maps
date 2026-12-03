import http from 'node:http';
import { readFile, realpath, stat } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = await realpath(fileURLToPath(new URL('.', import.meta.url)));
const types = new Map([
  ['.html', 'text/html; charset=utf-8'],
  ['.js', 'text/javascript; charset=utf-8'],
  ['.css', 'text/css; charset=utf-8'],
]);
const localHost = /^(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?$/i;
const hopHeaders = ['connection', 'keep-alive', 'proxy-connection', 'proxy-authenticate', 'proxy-authorization',
  'te', 'trailer', 'transfer-encoding', 'upgrade'];
const checkedHeaders = new Set(['host', 'origin', 'referer', 'sec-fetch-site', 'content-length']);

function forwardedHeaders(input, request = false) {
  const tokens = (input.connection || '').toLowerCase().split(',').map(name => name.trim());
  const headers = { ...input };
  for (const name of hopHeaders) delete headers[name];
  for (const name of tokens) if (!request || !checkedHeaders.has(name)) delete headers[name];
  if (request) {
    for (const name of Object.keys(headers)) {
      if (name === 'forwarded' || name.startsWith('x-forwarded-')) delete headers[name];
    }
  }
  return headers;
}

function proxyApi(request, response, upstreamAddress) {
  const headers = forwardedHeaders(request.headers, true);
  const upstream = http.request({
    ...upstreamAddress, method: request.method, path: request.url, headers,
  }, (result) => {
    response.writeHead(result.statusCode, forwardedHeaders(result.headers));
    result.on('error', () => response.destroy());
    result.pipe(response);
  });
  upstream.on('error', () => {
    if (response.headersSent) response.destroy();
    else if (!response.destroyed) response.writeHead(502).end('Backend unavailable');
  });
  request.on('error', () => upstream.destroy());
  response.on('close', () => upstream.destroy());
  request.pipe(upstream);
}

export function createFrontendServer({ backendPort = null, backendSocket = null } = {}) {
  const upstream = backendSocket ? { socketPath: backendSocket }
    : backendPort ? { hostname: '127.0.0.1', port: backendPort } : null;
  return http.createServer(async (request, response) => {
    response.setHeader('Cache-Control', 'no-store');
    response.setHeader('X-Content-Type-Options', 'nosniff');
    response.setHeader('Referrer-Policy', 'same-origin');
    response.setHeader('X-Frame-Options', 'SAMEORIGIN');
    response.setHeader('Content-Security-Policy', "frame-ancestors 'self'; script-src 'self'; object-src 'none'; base-uri 'self'");
    if (!localHost.test(request.headers.host || '')) {
      response.writeHead(403).end('Forbidden');
      return;
    }
    try {
      const pathname = decodeURIComponent(request.url.split('?', 1)[0]);
      if (!pathname.startsWith('/') || /[\\:\x00-\x1f\x7f]/.test(pathname)
          || pathname.split('/').some((part) => part.startsWith('.') || /[. ]$/.test(part))) {
        response.writeHead(403).end('Forbidden');
        return;
      }
      if (upstream && pathname.startsWith('/api/')) {
        proxyApi(request, response, upstream);
        return;
      }
      if (request.method !== 'GET' && request.method !== 'HEAD') {
        response.writeHead(405, { Allow: 'GET, HEAD' }).end();
        return;
      }
      const name = pathname === '/' ? 'index.html' : pathname.slice(1);
      const type = types.get(path.extname(name));
      if (type) {
        const file = await realpath(path.resolve(root, name));
        const relative = path.relative(root, file);
        const segments = relative.split(path.sep);
        if (path.isAbsolute(relative) || segments.some((part) => part.startsWith('.'))) {
          response.writeHead(403).end('Forbidden');
          return;
        }
        if (types.get(path.extname(file)) === type) {
          const info = await stat(file);
          if (info.isFile()) {
            const sameOrigin = upstream && path.extname(file) === '.html';
            let body = request.method === 'HEAD' && !sameOrigin ? undefined : await readFile(file);
            if (sameOrigin) {
              body = Buffer.from(body.toString('utf8').replace(/<head\b[^>]*>/i,
                '$&<meta name="plate-api-origin" content="same-origin">'));
            }
            response.writeHead(200, { 'Content-Type': type, 'Content-Length': body?.length ?? info.size })
              .end(request.method === 'HEAD' ? undefined : body);
            return;
          }
        }
      }
    } catch {
      // Malformed paths and files that are unavailable are handled as missing.
    }
    response.writeHead(404).end('Not found');
  });
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  const container = process.env.LPR_CONTAINER_FRONTEND === 'true';
  const host = container ? '0.0.0.0' : '127.0.0.1';
  const port = 5173;
  const server = createFrontendServer({ backendSocket: container ? process.env.LPR_API_SOCKET : null });
  server.on('error', (error) => {
    console.error(`Frontend cannot start at http://${host}:${port}/ (${error.code || 'listen error'}).`);
    process.exitCode = 1;
  });
  server.listen(port, host, () => console.log(`Frontend: http://${host}:${port}/ (Ctrl+C to stop).`));
}

import logging
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from tempfile import SpooledTemporaryFile
from threading import BoundedSemaphore
from time import monotonic
from typing import BinaryIO, Callable

import httpx
from pydantic import ValidationError

from .exceptions import (CentralError, CentralForbidden, CentralNotFound, CentralTimeout, CentralUnauthorized,
                         DocumentsNotConfigured, FileTooLarge, InvalidResponse, RegistryBusy, TransientCentralError)
from .schema import CentralPage


MAX_RESPONSE_BYTES = 1_048_576
SEARCH_PAGE_SIZE = 25
STATUS_ERRORS = {401: CentralUnauthorized, 403: CentralForbidden, 404: CentralNotFound}
TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
FILE_TYPES = {
    'image/jpeg': ('jpg', lambda data: data.startswith(b'\xff\xd8\xff')),
    'image/png': ('png', lambda data: data.startswith(b'\x89PNG\r\n\x1a\n')),
    'image/gif': ('gif', lambda data: data.startswith((b'GIF87a', b'GIF89a'))),
    'image/webp': ('webp', lambda data: data[:4] == b'RIFF' and data[8:12] == b'WEBP'),
    'application/pdf': ('pdf', lambda data: data.startswith(b'%PDF-')),
}
log = logging.getLogger('uvicorn.error.vehicle_registry')
registry_request = ContextVar('vehicle_registry_request', default=False)


def allow_transport_log(_record):
    return not registry_request.get()


@dataclass
class RegistryFile:
    body: BinaryIO
    media_type: str
    extension: str
    size: int
    cleanup: Callable[[], None]

    def close(self):
        self.cleanup()

    def chunks(self):
        try:
            yield from iter(lambda: self.body.read(64 * 1024), b'')
        finally:
            self.close()


def content_type(response):
    return response.headers.get('content-type', '').partition(';')[0].strip().lower()


def bounded_chunks(response, limit, deadline, oversize):
    declared = response.headers.get('content-length')
    if response.headers.get('content-encoding', 'identity').lower() != 'identity':
        raise InvalidResponse()
    if declared is not None:
        if len(declared) > 12 or not declared.isascii() or not declared.isdecimal():
            raise InvalidResponse()
        if int(declared) > limit:
            raise oversize()
    size = 0
    for chunk in response.iter_bytes():
        if monotonic() > deadline:
            raise CentralTimeout()
        size += len(chunk)
        if size > limit:
            raise oversize()
        yield chunk
    if not size or (declared is not None and size != int(declared)):
        raise InvalidResponse()


class CentralClient:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.slots = BoundedSemaphore(settings.max_concurrent)
        self.downloads = BoundedSemaphore(settings.max_concurrent)
        self.http = httpx.Client(
            timeout=settings.timeout, verify=True, follow_redirects=False, trust_env=False, transport=transport,
            limits=httpx.Limits(max_connections=settings.max_concurrent,
                                max_keepalive_connections=settings.max_concurrent),
        )
        for name in ('httpx', 'httpcore.connection', 'httpcore.http11', 'httpcore.http2',
                     'httpcore.proxy', 'httpcore.socks'):
            logging.getLogger(name).addFilter(allow_transport_log)

    def close(self):
        self.http.close()

    @contextmanager
    def request(self, action, path, accept, params=None, *, event_id=None):
        settings = self.settings
        started = monotonic()
        status = None
        outcome = 'central_unavailable'
        if not self.slots.acquire(blocking=False):
            log.info('VEHICLE_API | %s | registry_busy | 503 | 0ms', action)
            if event_id:
                log.info('[REGISTRY_RESPONSE] event_id=%s reason=registry_busy', event_id)
            raise RegistryBusy()
        token = registry_request.set(True)
        try:
            headers = {'Accept': accept, 'Accept-Encoding': 'identity'}
            if settings.header and settings.api_key:
                headers[settings.header] = ('Bearer ' if settings.bearer else '') + settings.api_key
            with self.http.stream('GET', settings.base_url + path, params=params,
                                  headers=headers) as response:
                status = response.status_code
                if status != 200:
                    if status in TRANSIENT_STATUSES:
                        raise TransientCentralError()
                    raise STATUS_ERRORS.get(status, CentralError)()
                yield response, started + settings.timeout
            outcome = 'SUCCESS'
        except CentralError as error:
            outcome = error.code
            raise
        except httpx.TimeoutException:
            outcome = CentralTimeout.code
            raise CentralTimeout() from None
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            raise TransientCentralError() from None
        except (httpx.HTTPError, OSError):
            raise CentralError() from None
        finally:
            registry_request.reset(token)
            self.slots.release()
            log.info('VEHICLE_API | %s | %s | %s | %dms', action, outcome, status or '-',
                     (monotonic() - started) * 1000)
            if event_id and outcome != 'SUCCESS':
                log.info('[REGISTRY_RESPONSE] event_id=%s http_status=%s reason=%s', event_id, status or '-', outcome)

    def search(self, plate, offset, *, event_id=None):
        with self.request('SEARCH', '/VP_CHK', 'application/json',
                          {'RG_LNUMBER': plate, 'offset': offset, 'limit': SEARCH_PAGE_SIZE},
                          event_id=event_id) as (response, deadline):
            mime = content_type(response)
            if mime != 'application/json' and not (mime.startswith('application/') and mime.endswith('+json')):
                raise InvalidResponse()
            data = b''.join(bounded_chunks(response, MAX_RESPONSE_BYTES, deadline, InvalidResponse))
            try:
                page = CentralPage.model_validate_json(data)
            except ValidationError:
                raise InvalidResponse() from None
            if page.count != len(page.items) or (page.offset is not None and page.offset != offset) or (
                page.hasMore and (page.offset is None or not page.limit or not 0 < page.count <= page.limit)
            ):
                raise InvalidResponse()
            if event_id:
                log.info('[REGISTRY_RESPONSE] event_id=%s http_status=200 items_count=%s has_more=%s',
                         event_id, page.count, page.hasMore)
            if page.offset is None:
                page.offset = offset
            if page.limit is None:
                page.limit = SEARCH_PAGE_SIZE
            return page

    def document(self, rg_id, kind):
        if not self.settings.api_key:
            raise DocumentsNotConfigured()
        if not self.downloads.acquire(blocking=False):
            log.info('VEHICLE_API | %s | registry_busy | 503 | 0ms', kind.upper())
            raise RegistryBusy()
        try:
            with ExitStack() as cleanup:
                cleanup.callback(self.downloads.release)
                body = cleanup.enter_context(SpooledTemporaryFile(max_size=256 * 1024, mode='w+b'))
                with self.request(kind.upper(), f'/{kind}/{rg_id}', ', '.join(FILE_TYPES)) as (response, deadline):
                    mime = content_type(response)
                    if mime not in FILE_TYPES or (kind == 'image' and not mime.startswith('image/')):
                        raise InvalidResponse()
                    extension, matches = FILE_TYPES[mime]
                    for chunk in bounded_chunks(response, self.settings.max_file_bytes, deadline, FileTooLarge):
                        body.write(chunk)
                    size = body.tell()
                    body.seek(0)
                    if not matches(body.read(12)):
                        raise InvalidResponse()
                    body.seek(0)
                return RegistryFile(body, mime, extension, size, cleanup.pop_all().close)
        except OSError:
            raise CentralError() from None

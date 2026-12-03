import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .config import CAMERA_CONFIGS, UPLOADS, MAX_UPLOAD, deployment_env
from .camera_registry import Registry, router as camera_registry_router
from .camera_configs import camera_url
from .analytics import router as analytics_router
from .reports import router as reports_router
from .alerts import router as alerts_router
from .detection_logs import evidence_response, find_event, public_event, router as detection_logs_router
from .history_csv import DAY, EVENT_ID, csv_without_registry
from .image_storage import ImageUploadWorker, UploadSettings, evidence_path
from .pipeline import Pipeline
from .postgres_runtime import PostgresStorage
from .preview import latest_jpeg
from .sources import Manager
from .storage import Storage
from .storage_api import MinioStorageAdapter, StorageAPIError
from .vehicle_registry.router import router as vehicle_registry_router


@asynccontextmanager
async def lifespan(app):
    env = deployment_env()
    engine = env.get('DB_ENGINE', 'sqlite')
    if engine not in ('sqlite', 'postgresql'):
        raise RuntimeError('Unsupported DB_ENGINE.')
    try:
        settings = UploadSettings.from_env(env)
    except ValueError:
        settings = None
        app.state.image_storage_status = 'INVALID_CONFIGURATION'
    else:
        app.state.image_storage_status = 'NOT_CONFIGURED'
    UPLOADS.mkdir(parents=True, exist_ok=True)
    app.state.pipeline = Pipeline()
    app.state.storage = PostgresStorage(env) if engine == 'postgresql' else Storage()
    app.state.manager = Manager(app.state.pipeline, app.state.storage)
    adapter = getattr(app.state, 'image_adapter', None)
    owned_adapter = False
    worker = None
    try:
        if settings and (env.get('LOG_IMAGE_UPLOADS_ENABLED') or '').lower() == 'true':
            if adapter is None:
                try:
                    adapter = MinioStorageAdapter(env, settings)
                except StorageAPIError:
                    app.state.image_storage_status = 'NOT_CONFIGURED'
                else:
                    owned_adapter = True
            if adapter is not None:
                worker = ImageUploadWorker(app.state.storage.image_queue, adapter, settings, only_eligible=owned_adapter)
                app.state.storage.image_worker = worker
                worker.thread.start()
                app.state.image_storage_status = 'CONFIGURED'
        app.state.camera_registry = Registry(app.state.storage.root / 'cameras.sqlite3', app.state.manager, CAMERA_CONFIGS)
        yield
    finally:
        app.state.manager.close()
        if worker:
            worker.stop.set()
            await asyncio.to_thread(worker.thread.join)
        if engine == 'postgresql':
            await asyncio.to_thread(app.state.storage.close)
        if owned_adapter:
            adapter.close()


app = FastAPI(title='License Plate API', version='1.0.0', lifespan=lifespan)
LOCAL_ORIGINS = ['http://localhost:5173', 'http://127.0.0.1:5173']
LOCAL_HOST = re.compile(r'(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?', re.I)
app.add_middleware(CORSMiddleware, allow_origins=LOCAL_ORIGINS,
                   allow_methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'], allow_headers=['Content-Type', 'Authorization'],
                   expose_headers=['X-Frame-Sequence', 'X-Frame-Timestamp', 'X-Preview-Overlay'])
app.include_router(camera_registry_router)
app.include_router(detection_logs_router)
app.include_router(analytics_router)
app.include_router(reports_router)
app.include_router(alerts_router)
app.include_router(vehicle_registry_router)


@app.middleware('http')
async def local_access(request: Request, call_next):
    # Only the local browser and the deployment proxy may reach this backend.
    try:
        loopback = (bool(os.getenv('LPR_API_SOCKET')) if request.client is None
                    else ip_address(request.client.host).is_loopback)
    except ValueError:
        loopback = False
    host = request.headers.get('host', '')
    origin = request.headers.get('origin')
    referer = request.headers.get('referer', '')
    untrusted_embed = (request.headers.get('sec-fetch-site') == 'cross-site' and not origin
                       and not any(referer.startswith(allowed + '/') for allowed in LOCAL_ORIGINS))
    if (not loopback or not LOCAL_HOST.fullmatch(host)
            or (origin and origin not in LOCAL_ORIGINS and origin != f'{request.url.scheme}://{host}')
            or untrusted_embed):
        return JSONResponse({'detail': 'local_access_only'}, status_code=403, headers={'Cache-Control': 'no-store'})
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Content-Security-Policy'] = "frame-ancestors 'self'"
    return response


class CameraRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2048)


class SeekRequest(BaseModel):
    seconds: float = Field(ge=0)


def get_source(source_id):
    source = app.state.manager.sources.get(source_id)
    if source is None:
        raise HTTPException(404, 'ไม่พบแหล่งภาพ')
    return source


@app.get('/api/health')
def health():
    lookup = getattr(app.state, 'vehicle_event_lookup', None)
    worker = app.state.storage.image_worker
    queue = app.state.storage.image_queue.counts()
    postgres = app.state.storage.backend_name == 'postgresql'
    online = not postgres or app.state.storage.ready()
    return dict(status='ok' if online else 'degraded', models=app.state.pipeline.status(),
                postgresql=('READY' if online else 'UNAVAILABLE') if postgres else 'NOT_ENABLED',
                postgresql_schema='VERIFIED' if postgres else 'NOT_VERIFIED',
                pending_database_sync=app.state.storage.pending_sync() if postgres else 0,
                registry_worker='RUNNING' if lookup and lookup.thread.is_alive() and lookup.service else 'NOT_CONFIGURED',
                pending_events=app.state.storage.pending_event_count() if lookup else 0,
                image_storage=app.state.image_storage_status,
                image_worker='RUNNING' if worker and worker.thread.is_alive() else 'STOPPED',
                upload_reconciliation_required=app.state.storage.image_queue.reconciliation_count(),
                upload_queue={key: queue.get(key, 0) for key in ('PENDING', 'UPLOADING', 'COMPLETED', 'FAILED')})


@app.post('/api/models/load')
async def load_models():
    try:
        await asyncio.to_thread(app.state.pipeline.load)
    except Exception:
        raise HTTPException(503, app.state.pipeline.error)
    return app.state.pipeline.status()


@app.get('/api/sources')
def sources():
    return [s.public() for s in list(app.state.manager.sources.values())]


@app.post('/api/cameras', status_code=201)
def cameras(body: CameraRequest):
    try:
        camera_url(body.url, allow_userinfo=True)
    except ValueError:
        raise HTTPException(422, 'URL กล้องไม่ถูกต้องหรือปลายทางไม่ได้รับอนุญาต') from None
    try:
        return app.state.manager.add(body.name.strip(), body.url, 'camera').public()
    except ValueError as exc:
        raise HTTPException(409, str(exc))


class UploadTooLarge(MultiPartException):
    pass


async def bounded_upload(request: Request, limit: int):
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            raise UploadTooLarge('MP4 upload exceeds the request limit.')
        yield chunk


def has_mp4_header(header: bytes):
    # Accept file type after a leading padding box, within the bounded prefix.
    offset = 0
    while offset + 8 <= len(header):
        size = int.from_bytes(header[offset:offset + 4], 'big')
        box = header[offset + 4:offset + 8]
        if box == b'ftyp':
            return 16 <= size <= len(header) - offset
        if box not in (b'free', b'skip', b'wide') or size < 8:
            return False
        offset += size
    return False


@app.post('/api/videos', status_code=201, openapi_extra={'requestBody': {
    'required': True, 'content': {'multipart/form-data': {'schema': {
        'type': 'object', 'required': ['file'],
        'properties': {'file': {'type': 'string', 'format': 'binary'}},
    }}},
}})
async def videos(request: Request):
    if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'multipart/form-data':
        raise HTTPException(422, 'ส่งไฟล์ .mp4 แบบ multipart/form-data')
    limit = MAX_UPLOAD + 64 * 1024
    length = request.headers.get('content-length')
    if length is not None:
        if not length.isascii() or not length.isdecimal() or len(length) > 18:
            raise HTTPException(400, 'Invalid Content-Length.')
        if int(length) > limit:
            raise HTTPException(413, 'ไฟล์ใหญ่เกินกำหนด')
    try:
        form = await MultiPartParser(request.headers, bounded_upload(request, limit),
                                     max_files=1, max_fields=0).parse()
    except UploadTooLarge:
        raise HTTPException(413, 'ไฟล์ใหญ่เกินกำหนด') from None
    except MultiPartException:
        raise HTTPException(422, 'ส่งไฟล์ .mp4 หนึ่งไฟล์ในช่อง file') from None
    path = UPLOADS / f'{uuid4().hex}.mp4'
    size = 0
    try:
        file = form.get('file')
        if (not isinstance(file, UploadFile) or Path(file.filename or '').suffix.lower() != '.mp4'
                or not has_mp4_header(await file.read(4096))):
            raise HTTPException(422, 'รองรับไฟล์ .mp4 เท่านั้น')
        await file.seek(0)
        with path.open('wb') as output:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, 'ไฟล์ใหญ่เกินกำหนด')
                await asyncio.to_thread(output.write, chunk)
        if size == 0:
            raise HTTPException(422, 'ไฟล์ว่าง')
        return app.state.manager.add(file.filename, str(path), 'video').public()
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        await form.close()


@app.delete('/api/sources/{source_id}')
def stop_source(source_id: str):
    source = get_source(source_id)
    app.state.manager.stop_source(source)
    return source.public()


@app.delete('/api/sources/{source_id}/remove')
def remove_source(source_id: str):
    if not app.state.manager.remove(source_id):
        raise HTTPException(404, 'ไม่พบแหล่งภาพ')
    return dict(id=source_id, removed=True)


@app.post('/api/sources/{source_id}/seek')
def seek_source(source_id: str, body: SeekRequest):
    source = get_source(source_id)
    try:
        app.state.manager.seek(source, body.seconds)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return source.public()


@app.get('/api/sources/{source_id}/frame')
async def frame(source_id: str):
    data = await asyncio.to_thread(get_source(source_id).jpeg)
    if data is None:
        raise HTTPException(503, 'รอภาพจากแหล่งภาพ')
    return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})


@app.get('/api/sources/{source_id}/preview')
def preview(source_id: str, profile: Literal['low', 'medium', 'high'] = 'medium',
            after: int = Query(0, ge=0), view: Literal['live', 'tracking'] = 'live',
            overlay: Literal['off', 'smooth', 'detection'] | None = None):
    source = get_source(source_id)
    if source.kind != 'camera':
        raise HTTPException(404, 'Camera preview is unavailable for this source.')
    result = latest_jpeg(source, profile, after, view, overlay)
    headers = {'Cache-Control': 'no-store'}
    if not result:
        return Response(status_code=204 if result == () else 503, headers=headers)
    sequence, stamp, data, *metadata = result
    headers.update({'X-Frame-Sequence': str(sequence), 'X-Frame-Timestamp': str(stamp)})
    if metadata:
        headers['X-Preview-Overlay'] = json.dumps(metadata[0], separators=(',', ':'))
    return Response(data, media_type='image/jpeg', headers=headers)


@app.get('/api/events')
def events(source_id: str | None = None, limit: int = Query(100, ge=1, le=500)):
    records = app.state.storage.list(source_id, limit, include_pending=True)
    for event in records:
        registry = event.pop('registry', None)
        if isinstance(registry, dict):
            event['registration_reason'] = registry.get('reason')
    return [public_event(event) for event in records]


@app.get('/api/export.csv')
def export(day: str | None = Query(None, pattern=r'^\d{4}-\d{2}-\d{2}$')):
    return Response('\ufeff' + app.state.storage.csv_text(day), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="plates.csv"'})


@app.get('/api/export.xlsx')
def export_xlsx(day: str | None = Query(None, pattern=r'^\d{4}-\d{2}-\d{2}$')):
    return Response(app.state.storage.xlsx_bytes(day),
                    media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition': 'attachment; filename="plates.xlsx"', 'Cache-Control': 'no-store'})


@app.get('/api/results/{file_path:path}')
def result_file(file_path: str):
    storage = app.state.storage
    if file_path == 'all.csv' or (file_path.endswith('.csv') and DAY.fullmatch(file_path[:-4])):
        target = evidence_path(storage.root, file_path, '.csv')
        if target:
            return Response(csv_without_registry(target.read_bytes()), media_type='text/csv; charset=utf-8')
    parts = file_path.split('/')
    if len(parts) == 3 and DAY.fullmatch(parts[0]) and EVENT_ID.fullmatch(parts[1]):
        _, event_id, name = parts
        if name in ('full.jpg', 'crop.jpg'):
            kind = name[:-4]
            relative = find_event(storage, event_id, kind + '_image').get(kind + '_image')
            if relative == file_path:
                return evidence_response(storage, event_id, kind, relative)
        elif name == 'ocr.json':
            event = find_event(storage, event_id)
            if event.get('json_file') == file_path and event.get('registration_status') != 'PENDING':
                event.pop('registry_snapshot', None)
                return JSONResponse(public_event(event))
    raise HTTPException(404, 'ไม่พบไฟล์')

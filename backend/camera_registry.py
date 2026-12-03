"""Persistent camera metadata with read-only access to the current source manager."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import logging
import re
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, ValidationError, field_validator, model_validator

from .camera_configs import CameraConfigs, camera_url, stream_uri

log = logging.getLogger(__name__)
SourceID = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{32}$')]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
CameraStatus = Literal['unknown', 'starting', 'running', 'stopped', 'reconnecting', 'error']
STATUSES = {'unknown', 'starting', 'running', 'stopped', 'reconnecting', 'error'}


class CameraPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)

    name: str | None = Field(None, min_length=1, max_length=80)
    description: str | None = Field(None, max_length=500)
    source_id: SourceID | None = None
    location_label: str | None = Field(None, max_length=160)
    latitude: Latitude | None = None
    longitude: Longitude | None = None
    notes: str | None = Field(None, max_length=2000)

    @field_validator('name', 'description', 'location_label', 'notes')
    @classmethod
    def plain_text(cls, value):
        if value and (re.search(r'(?i)[a-z][a-z0-9+.-]*://', value) or '\x00' in value):
            raise ValueError('Use plain text without URLs.')
        return value


class CameraFields(CameraPatch):
    name: str = Field(min_length=1, max_length=80)

    @model_validator(mode='after')
    def coordinate_pair(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError('Latitude and longitude must be provided together.')
        return self


class Camera(CameraFields):
    id: str
    source_type: Literal['ip_camera'] = 'ip_camera'
    status: CameraStatus
    source_present: bool
    created_at: str
    updated_at: str
    configured: bool = False


class CameraSetup(CameraFields):
    source_id: None = None
    url: str = Field(min_length=1, max_length=2048)
    username: str = Field(min_length=1, max_length=256)
    password: SecretStr = Field(min_length=1, max_length=512)
    location_label: str = Field(min_length=1, max_length=160)
    latitude: Latitude
    longitude: Longitude


class CameraConnection(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    url: str = Field(min_length=1, max_length=2048)
    username: str = Field(min_length=1, max_length=256)
    password: SecretStr = Field(min_length=1, max_length=512)


class CameraEdit(CameraPatch):
    connection: CameraConnection | None = None


class Page(BaseModel):
    items: list[Camera]
    total: int


class RegistryRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request):
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse({'detail': 'Invalid camera registry request.'}, status_code=422)
            except (sqlite3.Error, OSError) as exc:
                log.error('Camera registry storage failure (%s)', type(exc).__name__)
                return JSONResponse({'detail': 'Camera registry storage is unavailable.'}, status_code=500)

        return safe_handler


class Registry:
    def __init__(self, path, manager, configs_dir):
        self.path = path
        self.manager = manager
        self.configs = CameraConfigs(configs_dir)
        self.start_lock = Lock()
        self.schema_lock = Lock()
        self.schema_ready = False

    def ensure_schema(self, db):
        with self.schema_lock:
            if self.schema_ready:
                return
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cameras (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
                    description TEXT, source_id TEXT, location_label TEXT,
                    latitude REAL, longitude REAL, notes TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT,
                    CHECK ((latitude IS NULL) = (longitude IS NULL)),
                    CHECK (latitude BETWEEN -90 AND 90),
                    CHECK (longitude BETWEEN -180 AND 180)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS camera_active_name ON cameras(name_key)
                    WHERE archived_at IS NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS camera_active_source ON cameras(source_id)
                    WHERE archived_at IS NULL AND source_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS camera_source_history (
                    camera_id TEXT NOT NULL, source_id TEXT NOT NULL, PRIMARY KEY(camera_id, source_id)
                );
                INSERT OR IGNORE INTO camera_source_history
                    SELECT id, source_id FROM cameras WHERE source_id IS NOT NULL;
            """)
            self.schema_ready = True

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.create_function('casefold', 1, str.casefold, deterministic=True)
            self.ensure_schema(db)
            yield db

    def camera_sources(self):
        with self.manager.lock:
            return {source.id: source for source in self.manager.sources.values() if source.kind == 'camera'}

    def present(self, row, sources):
        source = sources.get(row['source_id'])
        status = source.status if source else 'unknown'
        if status not in STATUSES or (status == 'running' and not source.frames):
            status = 'unknown'
        return Camera(
            **{key: row[key] for key in CameraFields.model_fields},
            id=row['id'], status=status, source_present=source is not None,
            created_at=row['created_at'], updated_at=row['updated_at'],
            configured=self.configs.path(row['id']).is_file(),
        )

    @staticmethod
    def find(db, camera_id):
        row = db.execute('SELECT * FROM cameras WHERE id=? AND archived_at IS NULL', (camera_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'Camera metadata was not found.')
        return row

    def list(self, search, limit, offset):
        with self.connect() as db:
            db.execute('BEGIN')
            where = 'archived_at IS NULL'
            params = ()
            if search:
                where += " AND instr(name_key || ' ' || id || ' ' || casefold(coalesce(location_label, '')), ?) > 0"
                params = (search.casefold(),)
            total = db.execute(f'SELECT count(*) FROM cameras WHERE {where}', params).fetchone()[0]
            rows = db.execute(
                f'SELECT * FROM cameras WHERE {where} ORDER BY name_key, id LIMIT ? OFFSET ?',
                (*params, limit, offset),
            ).fetchall()
        sources = self.camera_sources()
        return Page(items=[self.present(row, sources) for row in rows], total=total)

    def get(self, camera_id):
        with self.connect() as db:
            row = self.find(db, camera_id)
        return self.present(row, self.camera_sources())

    def save(self, body, camera_id=None, connection=None):
        changes = body.model_dump(exclude_unset=True)
        now = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        try:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                previous = self.find(db, camera_id) if camera_id else None
                fields = {key: previous[key] for key in CameraFields.model_fields} if previous else {}
                try:
                    camera = CameraFields.model_validate(fields | changes)
                except ValidationError:
                    raise HTTPException(422, 'Check the camera name and provide both coordinates or neither.') from None
                previous_config = self.configs.read(camera_id) if previous else None
                config = connection if connection is not None else previous_config
                if config and (not camera.location_label or camera.latitude is None):
                    raise HTTPException(422, 'A configured camera requires a location name and pin.')
                if config and previous and camera.source_id != previous['source_id']:
                    raise HTTPException(409, 'Configured cameras use their saved connection.')
                if (camera.source_id and (not previous or previous['source_id'] != camera.source_id)
                        and camera.source_id not in self.camera_sources()):
                    raise HTTPException(409, 'The selected camera source is no longer available. Refresh and select a source again.')
                values = (camera.name, camera.name.casefold(), camera.description, camera.source_id,
                          camera.location_label, camera.latitude, camera.longitude, camera.notes, now)
                if previous:
                    db.execute("""
                        UPDATE cameras SET name=?, name_key=?, description=?, source_id=?, location_label=?,
                        latitude=?, longitude=?, notes=?, updated_at=? WHERE id=?
                    """, (*values, camera_id))
                else:
                    camera_id = uuid4().hex
                    db.execute("""
                        INSERT INTO cameras (name, name_key, description, source_id, location_label, latitude,
                        longitude, notes, updated_at, id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (*values, camera_id, now))
                row = self.find(db, camera_id)
                if camera.source_id:
                    db.execute('INSERT OR IGNORE INTO camera_source_history VALUES (?,?)', (camera_id, camera.source_id))
                if config:
                    self.configs.write(camera_id, {
                        **config, 'id': camera_id,
                        **camera.model_dump(exclude={'source_id'}),
                    })
                    try:
                        db.commit()
                    except sqlite3.Error:
                        if previous_config:
                            self.configs.write(camera_id, previous_config)
                        else:
                            self.configs.path(camera_id).unlink(missing_ok=True)
                        raise
        except sqlite3.IntegrityError:
            raise HTTPException(409, 'That camera name or source is already registered.') from None
        return self.present(row, self.camera_sources())

    def configured(self):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM cameras WHERE archived_at IS NULL ORDER BY name_key, id').fetchall()
        sources = self.camera_sources()
        return [self.present(row, sources) for row in rows if self.configs.path(row['id']).is_file()]

    def encrypted_connection(self, body):
        try:
            uri = stream_uri(body.url, body.username, body.password.get_secret_value())
        except ValueError:
            raise HTTPException(422, 'Use a valid camera URL and enter login details separately.') from None
        parts = urlsplit(body.url)
        try:
            encrypted = self.configs.protect(uri)
        except OSError:
            raise HTTPException(503, 'Camera credential storage is not configured or unavailable.') from None
        return {'endpoint': f'{parts.scheme}://{parts.netloc}', 'encrypted_connection': encrypted}

    def setup(self, body):
        fields = CameraFields.model_validate(body.model_dump(include=set(CameraFields.model_fields)))
        camera = self.save(fields, connection=self.encrypted_connection(body))
        try:
            return self.start(camera.id)
        except HTTPException:
            # The definition is already saved and can be started explicitly later.
            return camera

    def start(self, camera_id):
        with self.start_lock:
            camera = self.get(camera_id)
            previous = self.camera_sources().get(camera.source_id)
            if previous and not previous.stop.is_set() and previous.thread.is_alive():
                return camera
            try:
                config = self.configs.read(camera_id)
                if config is None:
                    raise HTTPException(404, 'Camera connection settings were not found.')
                uri = self.configs.reveal(config)
            except (KeyError, ValueError, OSError):
                raise HTTPException(503, 'Camera settings could not be opened. Re-enter the connection details if moved from another host.') from None
            try:
                camera_url(uri, allow_userinfo=True)
            except ValueError:
                raise HTTPException(422, 'Camera connection address is not allowed.') from None
            try:
                source = self.manager.add(camera.name, uri, 'camera')
            except ValueError:
                raise HTTPException(409, 'The active source limit has been reached.') from None
            try:
                with self.connect() as db:
                    self.find(db, camera_id)
                    db.execute('UPDATE cameras SET source_id=? WHERE id=?', (source.id, camera_id))
                    db.execute('INSERT OR IGNORE INTO camera_source_history VALUES (?,?)', (camera_id, source.id))
            except Exception:
                self.manager.remove(source.id)
                raise
            if previous:
                self.manager.remove(previous.id)
            return self.get(camera_id)

    def archive(self, camera_id):
        now = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        with self.connect() as db:
            result = db.execute(
                'UPDATE cameras SET archived_at=?, updated_at=? WHERE id=? AND archived_at IS NULL',
                (now, now, camera_id),
            )
            if not result.rowcount:
                raise HTTPException(404, 'Camera metadata was not found.')


router = APIRouter(prefix='/api/camera-registry', tags=['Camera registry'], route_class=RegistryRoute)


@router.get('', response_model=Page)
def list_cameras(request: Request, q: str = Query('', max_length=160),
                 limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
    return request.app.state.camera_registry.list(q.strip(), limit, offset)


@router.post('', response_model=Camera, status_code=201)
def create_camera(request: Request, body: CameraFields):
    return request.app.state.camera_registry.save(body)


@router.get('/configured', response_model=list[Camera])
def configured_cameras(request: Request):
    return request.app.state.camera_registry.configured()


@router.post('/setup', response_model=Camera, status_code=201)
def setup_camera(request: Request, body: CameraSetup):
    return request.app.state.camera_registry.setup(body)


@router.post('/{camera_id}/start', response_model=Camera)
def start_camera(request: Request, camera_id: SourceID):
    return request.app.state.camera_registry.start(camera_id)


@router.get('/{camera_id}', response_model=Camera)
def get_camera(request: Request, camera_id: SourceID):
    return request.app.state.camera_registry.get(camera_id)


@router.patch('/{camera_id}', response_model=Camera)
def edit_camera(request: Request, camera_id: SourceID, body: CameraEdit):
    registry = request.app.state.camera_registry
    fields = CameraPatch.model_validate(body.model_dump(exclude_unset=True, exclude={'connection'}))
    connection = registry.encrypted_connection(body.connection) if body.connection else None
    return registry.save(fields, camera_id, connection=connection)


@router.delete('/{camera_id}', status_code=204)
def archive_camera(request: Request, camera_id: SourceID):
    request.app.state.camera_registry.archive(camera_id)

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from starlette.background import BackgroundTask

from ..history_csv import EVENT_ID
from ..detection_logs import evidence_response
from ..thai_plate import CAR, MOTORCYCLE
from .client import CentralClient
from .config import CentralSettings, registry_enabled, registry_env
from .event_lookup import EventRegistryLookup
from .exceptions import CentralError, ConfigurationError
from .history import (SelectionReferences, central_selection, current_registration, evidence_reference,
                      events_connection, history_page, history_where, local_search)
from .schema import DocumentKind, ID_PATTERN, DetailRequest, EventRegistration, SearchRequest, Vehicle, VehiclePage
from .service import RegistryService
from .temporary import router as temporary_router


NO_STORE = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
PREFIX = '/api/vehicle-registry'
audit = logging.getLogger('uvicorn.error.vehicle_registry')


class RegistryRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError:
                return JSONResponse({'detail': 'invalid_request'}, status_code=422, headers=NO_STORE)
            response.headers.update(NO_STORE)
            return response

        return safe_handler


def redact_access_log(record):
    args = record.args
    if (isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str)
            and args[2].startswith(PREFIX)):
        record.args = (*args[:2], PREFIX + '/[redacted]', *args[3:])
    return True


@asynccontextmanager
async def registry_lifespan(app):
    app.state.vehicle_registry_service = None
    logging.getLogger('uvicorn.access').addFilter(redact_access_log)
    client = None
    lookup_worker = None
    env = registry_env()
    app.state.vehicle_history_references = SelectionReferences()
    try:
        client = CentralClient(CentralSettings.from_env(env))
        app.state.vehicle_registry_service = RegistryService(client)
    except ConfigurationError:
        pass
    try:
        storage = getattr(app.state, 'storage', None)
        if storage is not None:
            lookup_worker = EventRegistryLookup(storage, app.state.vehicle_registry_service, registry_enabled(env))
            app.state.vehicle_event_lookup = storage.registry_lookup = lookup_worker
            if storage.backend_name == 'postgresql':
                storage.start()
            lookup_worker.start()
        yield
    finally:
        if lookup_worker is not None:
            lookup_worker.close()
        if client is not None:
            client.close()


router = APIRouter(prefix=PREFIX, tags=['Vehicle Registry'], route_class=RegistryRoute, lifespan=registry_lifespan)


def registry_service(request: Request):
    service = getattr(request.app.state, 'vehicle_registry_service', None)
    if service is None:
        raise HTTPException(503, 'registry_not_configured', headers=NO_STORE)
    return service


def registry_access(request: Request):
    user = request.scope.get('user')
    auth = request.scope.get('auth')
    return bool(getattr(user, 'is_authenticated', False)
                and 'vehicle_registry:read' in getattr(auth, 'scopes', ()))


def require_registry_access(allowed: Annotated[bool, Depends(registry_access)]):
    if not allowed:
        raise HTTPException(403, 'registry_access_required', headers=NO_STORE)


Registry = Annotated[RegistryService, Depends(registry_service)]
Access = Depends(require_registry_access)


@router.get('/advanced-search', dependencies=[Access])
def advanced_search(request: Request, search_type: Literal['plate', 'name', 'unit', 'camera'],
                    q: Annotated[str, Query(min_length=1, max_length=160)],
                    limit: Annotated[int, Query(ge=1, le=50)] = 25,
                    offset: Annotated[int, Query(ge=0, le=100_000)] = 0):
    query = q.strip()
    if not query or (search_type == 'camera' and not EVENT_ID.fullmatch(query)):
        raise HTTPException(422, 'invalid_request')
    audit.info('VEHICLE_HISTORY scope=history action=advanced_search outcome=allowed')
    state = request.app.state
    refs = state.vehicle_history_references
    if search_type != 'plate':
        with events_connection(state.storage, include_pending=search_type == 'camera') as db:
            return local_search(db, state.camera_registry, search_type, query, limit, offset, refs)
    try:
        request_plate = SearchRequest(plate=query, offset=offset)
    except ValueError:
        raise HTTPException(422, 'invalid_request') from None
    if not (CAR.fullmatch(request_plate.plate) or MOTORCYCLE.fullmatch(request_plate.plate)):
        raise HTTPException(422, 'invalid_request')
    page = lookup(request_plate, registry_service(request))
    items = []
    with events_connection(state.storage, include_pending=True) as db:
        for vehicle in page.items:
            selection = central_selection(vehicle, offset)
            if selection.plate != request_plate.plate:
                continue
            where, params, linkage = history_where(db, selection)
            count = db.execute(f'SELECT count(*) FROM registry_history WHERE {where}', params).fetchone()[0]
            status = 'REVIEW' if not selection.rg_id or linkage == 'REVIEW' else 'MATCHED'
            province = params[-1] if linkage == 'LINKED' else selection.province or vehicle.rg_province
            items.append(dict(reference=refs.issue(selection), plate=vehicle.rg_lnumber,
                              province=province, registrant=vehicle.registrant if status == 'MATCHED' else None,
                              organization=vehicle.organization if status == 'MATCHED' else None, status=status,
                              detections=count))
    return dict(items=items, count=len(items), offset=page.offset, limit=page.limit, hasMore=page.hasMore,
                source='central')


@router.get('/vehicle-detail', dependencies=[Access])
def vehicle_detail(request: Request, reference: Annotated[str, Query(min_length=32, max_length=32)],
                   limit: Annotated[int, Query(ge=1, le=25)] = 10,
                   offset: Annotated[int, Query(ge=0, le=100_000)] = 0, include_central: bool = True):
    state = request.app.state
    selection = state.vehicle_history_references.get(reference)
    audit.info('VEHICLE_HISTORY scope=history action=vehicle_detail outcome=allowed')
    with events_connection(state.storage, include_pending=True) as db:
        history = history_page(db, state.camera_registry, selection, limit, offset)
    result = {'history': history}
    if include_central:
        result.update(central=None, central_issue=None)
        if selection.rg_id:
            try:
                result['central'] = current_registration(registry_service(request), selection)
                if result['central'] is None:
                    result['central_issue'] = 'record_changed'
            except CentralError as error:
                result['central_issue'] = error.code
            except HTTPException as error:
                result['central_issue'] = error.detail
        else:
            result['central_issue'] = 'unverified_link'
    return result


@router.get('/history-evidence/{event_id}/{kind}', dependencies=[Access])
def history_evidence(request: Request, event_id: Annotated[str, Path(pattern=EVENT_ID.pattern)],
                     kind: Literal['full', 'crop'], reference: Annotated[str, Query(min_length=32, max_length=32)]):
    state = request.app.state
    selection = state.vehicle_history_references.get(reference)
    with events_connection(state.storage, include_pending=True) as db:
        relative = evidence_reference(db, selection, event_id, kind)
    response = evidence_response(state.storage, event_id, kind, relative)
    audit.info('VEHICLE_HISTORY scope=evidence action=history_evidence outcome=allowed')
    return response


@router.get('/events', response_model=list[EventRegistration])
def registration_events(request: Request, event_id: Annotated[list[str], Query(min_length=1, max_length=120)],
                        allowed: Annotated[bool, Depends(registry_access)]):
    if any(not EVENT_ID.fullmatch(value) for value in event_id):
        raise HTTPException(422, 'invalid_request', headers=NO_STORE)
    worker = getattr(request.app.state, 'vehicle_event_lookup', None)
    if worker is None:
        raise HTTPException(503, 'registry_not_configured', headers=NO_STORE)
    results = worker.event_results(event_id)
    return results if allowed else [result | {'owner': None} for result in results]


@router.post('/events/{event_id}/retry', status_code=202, response_model=EventRegistration,
             dependencies=[Access, Depends(registry_service)])
def retry_event(request: Request, event_id: str):
    if not EVENT_ID.fullmatch(event_id):
        raise HTTPException(422, 'invalid_request', headers=NO_STORE)
    worker = getattr(request.app.state, 'vehicle_event_lookup', None)
    if worker is None:
        raise HTTPException(503, 'registry_not_configured', headers=NO_STORE)
    result = worker.retry_event(event_id)
    if result is None:
        raise HTTPException(409, 'event_retry_unavailable', headers=NO_STORE)
    return result


def lookup(query, service):
    try:
        return service.search(query)
    except CentralError as error:
        raise HTTPException(error.status, error.code, headers=NO_STORE) from None


@router.get('/search', response_model=VehiclePage, dependencies=[Access])
def get_search(query: Annotated[SearchRequest, Query()], service: Registry):
    return lookup(query, service)


@router.post('/search', response_model=VehiclePage, dependencies=[Access])
def search(query: SearchRequest, service: Registry):
    return lookup(query, service)


@router.post('/detail', response_model=Vehicle, dependencies=[Access])
def detail(query: DetailRequest, service: Registry):
    for vehicle in lookup(query, service).items:
        if hmac.compare_digest(vehicle.reference, query.reference):
            return vehicle
    raise HTTPException(404, 'record_changed', headers=NO_STORE)


router.include_router(temporary_router)


@router.get('/{rg_id}/{kind}', dependencies=[Access])
def document(rg_id: Annotated[str, Path(pattern=ID_PATTERN)], kind: DocumentKind, service: Registry):
    try:
        file = service.document(rg_id, kind)
    except CentralError as error:
        raise HTTPException(error.status, error.code, headers=NO_STORE) from None
    disposition = 'inline' if kind == 'image' else 'attachment'
    return StreamingResponse(file.chunks(), media_type=file.media_type, background=BackgroundTask(file.close), headers={
        'Content-Disposition': f'{disposition}; filename="{kind}.{file.extension}"',
        'Content-Length': str(file.size),
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "sandbox; default-src 'none'",
    })

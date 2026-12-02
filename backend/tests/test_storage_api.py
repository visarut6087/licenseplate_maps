import json
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import httpx
import pytest

from backend.image_storage import UploadedImage, UploadSettings
from backend.storage_api import MinioStorageAdapter, StorageAPIError


CONFIG = dict(LOG_IMAGE_UPLOADS_API_URL='https://storage.test', LOG_IMAGE_UPLOADS_KEY='fixture-secret',
              LOG_IMAGE_UPLOADS_APPLICATION_SLUG='lpr-fixture')
FILE_ID = str(uuid4())
OBJECT_PATH = 'licenseplate_maps/detection/full_images/2026-11-27/event-id.jpg'
FOLDER = 'detection/full_images/2026-11-27'
JPEG = b'\xff\xd8\xffmock jpeg\xff\xd9'


@pytest.mark.parametrize('bare_folders', [False, True])
def test_minio_contract_uses_app_relative_folders_and_downloads_by_file_id(bare_folders):
    calls, references = [], []
    folders = {'detection'}

    def handle(request):
        assert request.url.scheme == 'https' and request.url.host == 'storage.test'
        assert request.headers['X-API-Key'] == 'fixture-secret'
        assert 'fixture-secret' not in str(request.url)
        path = request.url.path.removeprefix('/api/v1/')
        assert path != request.url.path
        calls.append((request.method, path))
        if path == 'me':
            return httpx.Response(200, json={'success': True, 'data': {'application_slug': 'lpr-fixture'}})
        if path == 'folders':
            if request.method == 'GET':
                items = [{'path': name} for name in folders]
                return httpx.Response(200, json={'items': items} if bare_folders else {
                    'success': True, 'data': {'folders': items}})
            folder = json.loads(request.read())['path']
            if folder in folders:
                return httpx.Response(409)
            folders.add(folder)
            return httpx.Response(201, json={'path': folder, 'application': 'lpr-fixture'} if bare_folders else {
                'success': True, 'data': {'path': folder}})
        if path == 'files':
            mime = ('Content-Type: ' + request.headers['content-type'] + '\r\n\r\n').encode('ascii')
            parts = BytesParser(policy=policy.default).parsebytes(mime + request.read())
            fields = {part.get_param('name', header='content-disposition'): part
                      for part in parts.iter_parts()}
            assert fields['file'].get_filename() == 'event-id.jpg'
            assert fields['file'].get_content_type() == 'image/jpeg'
            assert fields['file'].get_payload(decode=True) == JPEG
            assert fields['folder'].get_content() == FOLDER
            references.append(fields['external_reference'].get_content())
            return httpx.Response(201, json={'success': True, 'data': {
                'file_id': FILE_ID, 'application_slug': 'lpr-fixture', 'folder': FOLDER,
                'original_filename': 'event-id.jpg', 'file_size': len(JPEG), 'status': 'READY',
                'access': {'download_url': 'https://untrusted.test/wrong'},
            }})
        assert path == f'files/{FILE_ID}/download'
        return httpx.Response(200, headers={'Content-Type': 'image/jpeg'}, content=JPEG)

    adapter = MinioStorageAdapter(CONFIG, UploadSettings(), transport=httpx.MockTransport(handle))
    try:
        first = adapter.upload(OBJECT_PATH, JPEG, idempotency_key='fixture-event-content', timeout=5)
        second = adapter.upload(OBJECT_PATH, JPEG, idempotency_key='fixture-event-content', timeout=5)
        assert first == second == UploadedImage(OBJECT_PATH, FILE_ID)
        assert references[0] == references[1] and references[0].startswith('lpr-')
        assert adapter.download(first, max_bytes=len(JPEG), timeout=5) == JPEG
        assert calls.count(('GET', 'me')) == 1 and calls.count(('POST', 'folders')) == 3
    finally:
        adapter.close()


def test_no_http_authentication_and_no_redirect_to_another_host():
    with pytest.raises(StorageAPIError, match='INVALID_STORAGE_API_CONFIGURATION'):
        MinioStorageAdapter(CONFIG | {'LOG_IMAGE_UPLOADS_API_URL': 'http://storage.test:3000'}, UploadSettings())

    seen = []

    def redirect(request):
        seen.append(request.url.host)
        return httpx.Response(307, headers={'Location': 'https://untrusted.test/download'})

    adapter = MinioStorageAdapter(CONFIG, UploadSettings(), transport=httpx.MockTransport(redirect))
    try:
        with pytest.raises(StorageAPIError, match='STORAGE_HTTP_307'):
            adapter.download(UploadedImage(OBJECT_PATH, FILE_ID), max_bytes=100, timeout=5)
        assert seen == ['storage.test']
    finally:
        adapter.close()


def test_application_identity_is_checked_before_folder_creation():
    def wrong_application(request):
        assert request.method == 'GET' and request.url.path == '/api/v1/me'
        return httpx.Response(200, json={'success': True, 'data': {'slug': 'different-app'}})

    adapter = MinioStorageAdapter(CONFIG, UploadSettings(), transport=httpx.MockTransport(wrong_application))
    try:
        with pytest.raises(StorageAPIError, match='INVALID_STORAGE_APPLICATION'):
            adapter.upload(OBJECT_PATH, JPEG, idempotency_key='fixture', timeout=5)
    finally:
        adapter.close()

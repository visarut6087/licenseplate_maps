"""Client for the application-scoped MinIO File Storage API v1."""

import hashlib
import json
import re
import ssl
from pathlib import PurePosixPath
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from .image_storage import StorageAPIError, StorageUploadUncertain, UploadedImage

MAX_JSON_BYTES = 1024 * 1024
PATH_PART = re.compile(r'[A-Za-z0-9_-]{1,128}(?:\.jpg)?')


def client_settings(env):
    origin = env.get('LOG_IMAGE_UPLOADS_API_URL') or ''
    key = env.get('LOG_IMAGE_UPLOADS_KEY') or ''
    try:
        url = urlsplit(origin)
        if (url.scheme != 'https' or not url.hostname or url.username is not None or url.query or url.fragment
                or url.path.rstrip('/') not in ('', '/api/v1') or url.port == 0
                or any(ord(char) < 33 or char == '\\' for char in origin)
                or not key.isascii() or not key or any(not 33 <= ord(char) < 127 for char in key)):
            raise ValueError
        context = ssl.create_default_context(cafile=env.get('LOG_IMAGE_UPLOADS_CA_FILE') or None)
    except (ValueError, OSError):
        raise StorageAPIError('INVALID_STORAGE_API_CONFIGURATION') from None
    return f'https://{url.netloc}/api/v1/', key, context


class MinioStorageAdapter:
    requires_upload_reconciliation = True

    def __init__(self, env, settings, *, transport=None):
        base_url, key, verify = client_settings(env)
        self.root = settings.root
        self.expected_slug = env.get('LOG_IMAGE_UPLOADS_APPLICATION_SLUG') or None
        self.application_slug = None
        self.folders = set()
        self.lock = Lock()
        self.client = httpx.Client(base_url=base_url, headers={'X-API-Key': key}, verify=verify,
                                   follow_redirects=False, trust_env=False, transport=transport)

    def close(self):
        self.client.close()

    @staticmethod
    def remaining(deadline):
        value = deadline - monotonic()
        if value <= 0:
            raise TimeoutError('Storage operation timed out')
        return value

    def exchange(self, method, path, deadline, limit, *, allow_conflict=False, **kwargs):
        try:
            with self.client.stream(method, path, timeout=self.remaining(deadline), **kwargs) as response:
                if allow_conflict and response.status_code == 409:
                    return None, None
                if not response.is_success:
                    raise StorageAPIError(f'STORAGE_HTTP_{response.status_code}')
                content = bytearray()
                for chunk in response.iter_bytes():
                    self.remaining(deadline)
                    if len(content) + len(chunk) > limit:
                        raise StorageAPIError('STORAGE_RESPONSE_TOO_LARGE')
                    content.extend(chunk)
                return response.headers.get('content-type', '').split(';', 1)[0].strip().lower(), bytes(content)
        except (httpx.ConnectTimeout, httpx.PoolTimeout):
            raise StorageAPIError('STORAGE_CONNECT_FAILED') from None
        except httpx.TimeoutException:
            raise TimeoutError('Storage request timed out') from None
        except httpx.HTTPError as error:
            cause = error
            while cause is not None:
                if isinstance(cause, ssl.SSLCertVerificationError):
                    raise StorageAPIError('STORAGE_TLS_FAILED') from None
                cause = cause.__cause__
            if isinstance(error, httpx.ConnectError):
                raise StorageAPIError('STORAGE_CONNECT_FAILED') from None
            raise StorageAPIError('STORAGE_CONNECTION_FAILED') from None

    def json_request(self, method, path, deadline, **kwargs):
        mime, body = self.exchange(method, path, deadline, MAX_JSON_BYTES, **kwargs)
        if body is None:
            return None
        try:
            response = json.loads(body)
            if mime != 'application/json' or not isinstance(response, dict):
                raise ValueError
            if response.get('success') is True:
                return response['data']
            if 'success' not in response:
                if (method, path) == ('GET', 'me') and 'slug' in response:
                    return response
                if (method, path) == ('GET', 'folders') and isinstance(response.get('items'), list):
                    return response
                if (method, path) == ('POST', 'folders') and isinstance(response.get('path'), str):
                    return response
            raise ValueError
        except (ValueError, KeyError, TypeError):
            raise StorageAPIError('INVALID_STORAGE_API_RESPONSE') from None

    def check_application(self, deadline):
        if self.application_slug is not None:
            return
        data = self.json_request('GET', 'me', deadline)
        if not isinstance(data, dict):
            raise StorageAPIError('INVALID_STORAGE_APPLICATION')
        identity = data.get('application') or data.get('app') or {}
        slug = data.get('application_slug') or data.get('slug')
        if not slug and isinstance(identity, dict):
            slug = identity.get('slug') or identity.get('application_slug')
        if (not isinstance(slug, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', slug)
                or (self.expected_slug and slug != self.expected_slug)):
            raise StorageAPIError('INVALID_STORAGE_APPLICATION')
        if data.get('can_read') is False or data.get('can_write') is False:
            raise StorageAPIError('STORAGE_APPLICATION_PERMISSIONS_REQUIRED')
        self.application_slug = slug

    def ensure_folder(self, folder, deadline):
        if folder in self.folders:
            return
        result = self.json_request('POST', 'folders', deadline, allow_conflict=True, json={'path': folder})
        if result is None:
            folders = self.json_request('GET', 'folders', deadline)
            if isinstance(folders, dict):
                folders = folders.get('folders') or folders.get('items')
            if not isinstance(folders, list) or not any(
                    item == folder or (isinstance(item, dict) and item.get('path') == folder) for item in folders):
                raise StorageAPIError('STORAGE_FOLDER_CONFLICT')
        elif not isinstance(result, dict) or result.get('path') != folder:
            raise StorageAPIError('INVALID_STORAGE_API_RESPONSE')
        self.folders.add(folder)

    def upload(self, path, content, *, idempotency_key, timeout):
        parts = path.split('/')
        if (len(parts) != 5 or parts[0] != self.root or parts[1] not in ('detection', 'review')
                or parts[2] not in ('full_images', 'plate_crops') or not parts[4].endswith('.jpg')
                or not all(PATH_PART.fullmatch(part) for part in parts[1:])
                or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', parts[3])):
            raise StorageAPIError('INVALID_STORAGE_OBJECT_PATH')
        deadline = monotonic() + timeout
        folder = '/'.join(parts[1:-1])
        filename = PurePosixPath(path).name
        with self.lock:
            self.check_application(deadline)
            for stop in range(2, len(parts)):
                self.ensure_folder('/'.join(parts[1:stop]), deadline)
        reference = 'lpr-' + hashlib.sha256(idempotency_key.encode()).hexdigest()
        try:
            data = self.json_request('POST', 'files', deadline, files={'file': (filename, content, 'image/jpeg')},
                                     data={'folder': folder, 'external_reference': reference})
        except TimeoutError:
            raise StorageUploadUncertain() from None
        except StorageAPIError as error:
            code = str(error)
            if code == 'STORAGE_HTTP_404':
                with self.lock:
                    self.folders.clear()
            if (code.startswith('STORAGE_HTTP_5') or code in
                    {'STORAGE_CONNECTION_FAILED', 'STORAGE_HTTP_408', 'INVALID_STORAGE_API_RESPONSE',
                     'STORAGE_RESPONSE_TOO_LARGE'}):
                raise StorageUploadUncertain() from None
            raise
        if (not isinstance(data, dict) or data.get('status') != 'READY'
                or data.get('application_slug') != self.application_slug or data.get('folder') != folder
                or data.get('original_filename') != filename or data.get('file_size') != len(content)):
            raise StorageUploadUncertain()
        try:
            return UploadedImage(path, self.file_id(data.get('file_id')))
        except StorageAPIError:
            raise StorageUploadUncertain() from None

    @staticmethod
    def file_id(value):
        try:
            return str(UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise StorageAPIError('INVALID_STORAGE_FILE_ID') from None

    def download(self, image, *, max_bytes, timeout):
        file_id = self.file_id(image.file_id)
        mime, content = self.exchange('GET', f'files/{file_id}/download', monotonic() + timeout, max_bytes)
        if mime not in ('image/jpeg', 'application/octet-stream'):
            raise StorageAPIError('INVALID_STORAGE_DOWNLOAD_TYPE')
        return content


if __name__ == '__main__':
    import argparse
    from pathlib import Path

    from .config import deployment_env
    from .image_storage import UploadSettings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue-manifest', type=Path, help='After authenticating, queue only the listed images.')
    args = parser.parse_args()
    env = deployment_env()
    try:
        settings = UploadSettings.from_env(env)
        adapter = MinioStorageAdapter(env, settings)
        try:
            adapter.check_application(monotonic() + settings.timeout)
        finally:
            adapter.close()
    except (StorageAPIError, TimeoutError, ValueError) as error:
        print(f'STORAGE_PROBE_FAILED={error}')
        raise SystemExit(1) from None
    print('STORAGE_TLS_AND_APPLICATION_AUTHENTICATED')
    if args.queue_manifest:
        from .storage_backfill import queue_manifest

        try:
            queued, skipped = queue_manifest(args.queue_manifest, env, settings)
        except StorageAPIError as error:
            print(f'STORAGE_QUEUE_FAILED={error}')
            raise SystemExit(1) from None
        print(f'STORAGE_SAMPLE_QUEUED={queued} ALREADY_QUEUED_OR_UPLOADED={skipped}')

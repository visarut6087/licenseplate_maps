"""Project-local camera configuration files with Windows user-bound credentials."""

import base64
import ctypes as ct
import json
import os
from ctypes import wintypes
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit, urlunsplit


class Blob(ct.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ct.POINTER(ct.c_ubyte))]


def dpapi(value, decrypt=False):
    if os.name != 'nt':
        raise OSError('Camera credential storage requires Windows.')
    crypt = ct.WinDLL('crypt32', use_last_error=True)
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    convert = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    convert.argtypes = [ct.POINTER(Blob), ct.c_void_p, ct.c_void_p, ct.c_void_p,
                        ct.c_void_p, wintypes.DWORD, ct.POINTER(Blob)]
    convert.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ct.c_void_p]
    kernel.LocalFree.restype = ct.c_void_p
    buffer = (ct.c_ubyte * len(value)).from_buffer_copy(value)
    source, output = Blob(len(value), buffer), Blob()
    if not convert(ct.byref(source), None, None, None, None, 1, ct.byref(output)):
        raise ct.WinError(ct.get_last_error())
    try:
        return ct.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(output.data)


def stream_uri(url, username, password):
    parts = urlsplit(url)
    if (parts.scheme not in ('rtsp', 'rtsps', 'http', 'https') or not parts.hostname
            or parts.username is not None or parts.fragment or '\\' in url
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
        raise ValueError('Use a camera URL without embedded login details.')
    _ = parts.port  # Validate malformed and out-of-range ports.
    auth = f'{quote(username, safe="")}:{quote(password, safe="")}'
    return urlunsplit(parts._replace(netloc=f'{auth}@{parts.netloc}'))


class CameraConfigs:
    def __init__(self, directory):
        self.directory = directory

    def path(self, camera_id):
        return self.directory / f'{camera_id}.json'

    def read(self, camera_id):
        try:
            return json.loads(self.path(camera_id).read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None

    def write(self, camera_id, data):
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = NamedTemporaryFile(dir=self.directory, delete=False)
        path = Path(temporary.name)
        try:
            with temporary:
                temporary.write(json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8'))
                temporary.flush()
                os.fsync(temporary.fileno())
            path.replace(self.path(camera_id))
        finally:
            path.unlink(missing_ok=True)

    @staticmethod
    def protect(uri):
        return base64.b64encode(dpapi(uri.encode('utf-8'))).decode('ascii')

    @staticmethod
    def reveal(data):
        return dpapi(base64.b64decode(data['encrypted_connection'], validate=True), decrypt=True).decode('utf-8')

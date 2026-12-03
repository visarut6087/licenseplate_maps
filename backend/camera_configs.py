"""Project-local camera configuration files with encrypted credentials."""

import base64
import ctypes as ct
import json
import os
import socket
from ctypes import wintypes
from ipaddress import ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit, urlunsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import deployment_env


SERVER_FORMAT = 'aes256gcm:'
CAMERA_CONTEXT = b'licenseplate-maps/camera/v1'


def camera_cipher():
    key_file = os.getenv('CAMERA_CREDENTIAL_KEY_FILE')
    if not key_file:
        raise OSError('Camera encryption key is not configured.')
    key = Path(key_file).read_bytes()
    if len(key) != 32:
        raise OSError('Camera encryption key must contain exactly 32 bytes.')
    return AESGCM(key)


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


def camera_url(url, *, allow_userinfo=False):
    parts = urlsplit(url)
    if (parts.scheme not in ('rtsp', 'rtsps', 'http', 'https') or not parts.hostname
            or (parts.username is not None and not allow_userinfo) or parts.fragment or '\\' in url
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
        raise ValueError('Invalid camera URL.')
    _ = parts.port  # Validate malformed and out-of-range ports.
    host = parts.hostname.rstrip('.').casefold()
    if not host or host == 'localhost' or host.endswith('.localhost'):
        raise ValueError('Local camera host is not allowed.')
    try:
        address = ip_address(host)
    except ValueError:
        try:
            socket.inet_aton(host)
        except OSError:
            pass
        else:
            raise ValueError('Use canonical IP address notation.') from None
    else:
        address = getattr(address, 'ipv4_mapped', None) or address
        if address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
            raise ValueError('Camera address is not allowed.')
    allowed = {value.strip().rstrip('.').casefold()
               for value in (deployment_env().get('CAMERA_ALLOWED_HOSTS') or '').split(',') if value.strip()}
    if allowed and host not in allowed:
        raise ValueError('Camera host is not allowed.')
    return parts


def stream_uri(url, username, password):
    parts = camera_url(url)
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
        if os.getenv('CAMERA_CREDENTIAL_KEY_FILE') or os.name != 'nt':
            nonce = os.urandom(12)
            ciphertext = camera_cipher().encrypt(nonce, uri.encode('utf-8'), CAMERA_CONTEXT)
            return SERVER_FORMAT + base64.b64encode(nonce + ciphertext).decode('ascii')
        return base64.b64encode(dpapi(uri.encode('utf-8'))).decode('ascii')

    @staticmethod
    def reveal(data):
        encrypted = data['encrypted_connection']
        if encrypted.startswith(SERVER_FORMAT):
            payload = base64.b64decode(encrypted.removeprefix(SERVER_FORMAT), validate=True)
            try:
                return camera_cipher().decrypt(payload[:12], payload[12:], CAMERA_CONTEXT).decode('utf-8')
            except InvalidTag as exc:
                raise OSError('Camera credentials could not be decrypted.') from exc
        return dpapi(base64.b64decode(encrypted, validate=True), decrypt=True).decode('utf-8')

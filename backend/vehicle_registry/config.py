import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from .exceptions import ConfigurationError
from .schema import Vehicle


CENTRAL_HOST = 'milcoor.rtarf.mi.th'
BASE_PATH = '/ords/ntsc/CHK'
ENV_FILE = Path(__file__).resolve().parents[2] / '.env'


def registry_env():
    return {**dotenv_values(ENV_FILE, encoding='utf-8-sig', interpolate=False), **os.environ}


def registry_enabled(env):
    legacy = 'VEHICLE_API_BASE_URL' not in env and 'VEHICLE_REGISTRY_CENTRAL_URL' in env
    return (env.get('VEHICLE_API_ENABLED', 'true' if legacy else 'false') or '').casefold() == 'true'


def valid_secret(value):
    return bool(value and value.isascii() and all(33 <= ord(char) < 127 for char in value))


@dataclass(frozen=True)
class CentralSettings:
    base_url: str
    header: str | None
    api_key: str | None = field(repr=False)
    bearer: bool = False
    mapping: dict[str, str] = field(default_factory=dict)
    timeout: float = 15
    max_file_bytes: int = 10 * 1024 * 1024
    max_concurrent: int = 4

    @classmethod
    def from_env(cls, env=None):
        env = registry_env() if env is None else env
        legacy = 'VEHICLE_API_BASE_URL' not in env and 'VEHICLE_REGISTRY_CENTRAL_URL' in env
        url = env.get('VEHICLE_API_BASE_URL', env.get('VEHICLE_REGISTRY_CENTRAL_URL', '')) or ''
        key = env.get('VEHICLE_API_KEY', env.get('VEHICLE_REGISTRY_CENTRAL_API_KEY', '')) or ''
        mode = (env.get('VEHICLE_API_AUTH_TYPE', env.get('VEHICLE_REGISTRY_CENTRAL_AUTH_MODE', '')) or '').casefold()
        header = env.get('VEHICLE_API_AUTH_HEADER', env.get('VEHICLE_REGISTRY_CENTRAL_AUTH_HEADER', '')) or ''
        try:
            parts = urlsplit(url)
            allowed = env.get('VEHICLE_API_ALLOWED_HOST') or (parts.hostname if legacy else CENTRAL_HOST)
            verify = (env.get('VEHICLE_API_VERIFY_SSL', 'true') or '').casefold()
            timeout = float(env.get('VEHICLE_API_TIMEOUT', '15'))
            max_file_bytes = int(env.get('VEHICLE_API_MAX_FILE_BYTES', str(10 * 1024 * 1024)))
            max_concurrent = int(env.get('VEHICLE_API_MAX_CONCURRENT', '4'))
            mapping = json.loads(env.get('VEHICLE_REGISTRY_FIELD_MAP', '{}'))
            if (parts.scheme != 'https' or not parts.hostname or parts.hostname != allowed.casefold()
                    or parts.port not in (None, 443) or parts.username is not None or parts.query or parts.fragment
                    or parts.path.rstrip('/') not in ('', BASE_PATH, BASE_PATH + '/VP_CHK')
                    or any(ord(char) < 33 or char == '\\' for char in url)
                    or not registry_enabled(env) or verify != 'true' or not 0 < timeout <= 60
                    or not 1 <= max_file_bytes <= 50 * 1024 * 1024 or not 1 <= max_concurrent <= 16
                    or mode not in ('none', 'header', 'bearer')
                    or (mode != 'none' and (not valid_secret(key) or key == 'REPLACE_WITH_REAL_KEY'))):
                raise ConfigurationError()
        except (ValueError, TypeError):
            raise ConfigurationError() from None
        if mode == 'header' and not re.fullmatch(r'(?:x-[a-z0-9-]+|api-key|apikey)', header, re.I):
            raise ConfigurationError()
        fields = {'plate', 'province_code', 'registrant', 'position', 'organization', 'make', 'model', 'color',
                  'vehicle_type', 'has_document', 'has_image'} & Vehicle.model_fields.keys()
        if not isinstance(mapping, dict) or any(
            name not in fields or not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_]{1,80}', value)
            for name, value in mapping.items()
        ):
            raise ConfigurationError()
        if mode == 'none':
            return cls(f'https://{parts.netloc}{BASE_PATH}', None, None, False,
                       mapping, timeout, max_file_bytes, max_concurrent)
        return cls(f'https://{parts.netloc}{BASE_PATH}', 'Authorization' if mode == 'bearer' else header,
                   key, mode == 'bearer', mapping, timeout, max_file_bytes, max_concurrent)

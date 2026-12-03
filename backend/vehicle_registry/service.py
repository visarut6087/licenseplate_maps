import hmac
import json
import math
import re
from collections import OrderedDict
from secrets import token_bytes
from threading import Lock
from time import monotonic

from .exceptions import CentralNotFound, DocumentsNotConfigured
from .schema import DOCUMENT_FLAGS, ID_PATTERN, Vehicle, VehiclePage


URL = re.compile(r'\w+://|^\s*//')
RAW_FIELDS = ('biog_name', 'biog_posname', 'biog_unitname', 'rg_owner', 'rg_lnumber', 'rg_province',
              'rg_brand', 'rg_model', 'rg_color', 'rg_iv_mimetype')
LEGACY_FIELDS = dict(plate='rg_lnumber', province_code='rg_province', registrant='biog_name',
                     position='biog_posname', organization='biog_unitname', make='rg_brand',
                     model='rg_model', color='rg_color', has_image='has_vehicle_image', has_document='has_license_file')
DOCUMENT_GRANT_TTL = 300
DOCUMENT_GRANT_LIMIT = 2048


def document_flag(value):
    if type(value) is bool:
        return value
    if type(value) in (str, int):
        text = str(value).strip().casefold()
        if text in ('1', 'y', 'yes', 'true'):
            return True
        if text in ('0', 'n', 'no', 'false'):
            return False
    return None


class RegistryService:
    def __init__(self, client):
        self.client = client
        key = client.settings.api_key
        self.reference_key = hmac.digest(key.encode(), b'vehicle-registry/reference', 'sha256') if key else token_bytes(32)
        self.document_grants = OrderedDict()
        self.lock = Lock()

    def search(self, query):
        page = self.lookup_page(query)
        records = [self.project(row, query) for row in page.items]
        now = monotonic()
        with self.lock:
            for record in records:
                if record.rg_id is None or not record.documents_available:
                    continue
                rg_id = str(record.rg_id)
                kinds = frozenset(kind for kind, flag in DOCUMENT_FLAGS.items() if getattr(record, flag) is True)
                self.document_grants[rg_id] = (now + DOCUMENT_GRANT_TTL, kinds)
                self.document_grants.move_to_end(rg_id)
            while self.document_grants and (
                len(self.document_grants) > DOCUMENT_GRANT_LIMIT or next(iter(self.document_grants.values()))[0] <= now
            ):
                self.document_grants.popitem(last=False)
        return VehiclePage(items=records, hasMore=page.hasMore, limit=page.limit,
                           offset=page.offset, count=page.count)

    def lookup_page(self, query, *, event_id=None):
        return self.client.search(query.plate, query.offset, event_id=event_id)

    def safe_value(self, value):
        if type(value) is float and math.isfinite(value) or type(value) in (str, int):
            text = str(value)
            key = self.client.settings.api_key
            if text.strip() and len(text) <= 200 and not URL.search(text) and (not key or key not in text):
                return value
        return None

    def project(self, row, query):
        fields = row.model_dump()
        values = {name: self.safe_value(fields.get(name)) for name in RAW_FIELDS}
        flags = {name: document_flag(fields.get(name)) for name in DOCUMENT_FLAGS.values()}
        rg_id = self.safe_value(row.rg_id)
        values['rg_id'] = str(rg_id) if rg_id is not None and re.fullmatch(ID_PATTERN, str(rg_id)) else None
        values['documents_available'] = bool(self.client.settings.api_key)
        values.update(flags)
        overrides = self.client.settings.mapping
        # Require a type supplied by Central. Brand, model and OCR are independent evidence.
        type_fields = (overrides['vehicle_type'],) if 'vehicle_type' in overrides else (
            'vehicle_type', 'rg_vehicle_type', 'rg_type')
        types = set()
        for field in type_fields:
            value = self.safe_value(fields.get(field.casefold()))
            if isinstance(value, str):
                label = ''.join(value.casefold().split())
                if label in ('car', 'automobile', 'passengercar', 'รถยนต์', 'รถยนต์นั่งส่วนบุคคล'):
                    types.add('Car')
                elif label in ('motorcycle', 'motorbike', 'รถจักรยานยนต์', 'มอเตอร์ไซค์'):
                    types.add('Motorcycle')
        if len(types) == 1:
            values['vehicle_type'] = types.pop()
        for alias, name in LEGACY_FIELDS.items():
            if alias in overrides:
                mapped = fields.get(overrides[alias].casefold())
                if alias in ('has_document', 'has_image'):
                    flag = document_flag(mapped)
                    if flag is None and isinstance(mapped, str) and URL.search(mapped):
                        flag = True  # Legacy custom maps can indicate presence with a URL.
                    if flag is None and overrides[alias].casefold() in fields:
                        flag = bool(mapped)
                    values[alias] = flag
                    continue
            else:
                mapped = values[name]
                if alias in ('has_document', 'has_image'):
                    values[alias] = mapped
                    continue
            value = self.safe_value(mapped)
            values[alias] = str(value).strip() if value is not None else None
        identity = json.dumps([query.plate, query.offset, values], sort_keys=True, ensure_ascii=False)
        reference = hmac.digest(self.reference_key, identity.encode(), 'sha256').hex()
        return Vehicle(reference=reference, **values)

    def document(self, rg_id, kind):
        if not self.client.settings.api_key:
            raise DocumentsNotConfigured()
        with self.lock:
            expires, kinds = self.document_grants.get(rg_id, (0, ()))
            if monotonic() >= expires or kind not in kinds:
                raise CentralNotFound()
        return self.client.document(rg_id, kind)

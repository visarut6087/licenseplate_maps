from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..thai_plate import normalized


DocumentKind = Literal['image', 'license', 'tax']
DOCUMENT_FLAGS = {'image': 'has_vehicle_image', 'license': 'has_license_file', 'tax': 'has_tax_file'}
ID_PATTERN = r'^[0-9]{1,18}$'
Scalar = str | int | float
Flag = bool | str | int
def normalize_registry_plate(value):
    return normalized(value)


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    plate: str = Field(min_length=1, max_length=32)
    offset: int = Field(0, ge=0, le=100_000)

    @field_validator('plate')
    @classmethod
    def clean_plate(cls, value):
        value = normalize_registry_plate(value)
        if not value or not all(char.isalnum() or char == '-' or '\u0e01' <= char <= '\u0e4e' for char in value):
            raise ValueError('Invalid plate format')
        return value


class DetailRequest(SearchRequest):
    reference: str = Field(pattern=r'^[0-9a-f]{64}$')


class CentralVehicle(BaseModel):
    model_config = ConfigDict(strict=True, extra='allow', hide_input_in_errors=True)
    rg_id: str | int | None = None
    biog_name: str | None = None
    biog_posname: str | None = None
    biog_unitname: str | None = None
    rg_owner: Scalar | None = None
    rg_lnumber: str | int | None = None
    rg_province: Scalar | None = None
    rg_brand: str | None = None
    rg_model: str | None = None
    rg_color: str | None = None
    rg_iv_mimetype: str | None = None
    has_vehicle_image: Flag | None = None
    has_license_file: Flag | None = None
    has_tax_file: Flag | None = None
    vehicle_image_url: str | None = None
    license_file_url: str | None = None
    tax_file_url: str | None = None

    @model_validator(mode='before')
    @classmethod
    def case_insensitive_keys(cls, value):
        if isinstance(value, dict):
            fields = {key.casefold(): field for key, field in value.items()}
            if len(fields) != len(value):
                raise ValueError('Duplicate vehicle fields')
            return fields
        return value


class CentralPage(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    items: list[CentralVehicle] = Field(max_length=100)
    hasMore: bool
    limit: int | None = Field(default=None, ge=0)
    offset: int | None = Field(default=None, ge=0)
    count: int = Field(ge=0)
    links: list[dict[str, Any]] = Field(default_factory=list)


class Vehicle(BaseModel):
    reference: str
    plate: str | None = None
    province_code: str | None = None
    registrant: str | None = None
    position: str | None = None
    organization: str | None = None
    make: str | None = None
    model: str | None = None
    color: str | None = None
    vehicle_type: Literal['Car', 'Motorcycle'] | None = None
    has_document: bool | None = None
    documents_available: bool = False
    has_image: bool | None = None
    rg_id: str | int | None = None
    biog_name: str | None = None
    biog_posname: str | None = None
    biog_unitname: str | None = None
    rg_owner: Scalar | None = None
    rg_lnumber: str | int | None = None
    rg_province: Scalar | None = None
    rg_brand: str | None = None
    rg_model: str | None = None
    rg_color: str | None = None
    rg_iv_mimetype: str | None = None
    has_vehicle_image: bool | None = None
    has_license_file: bool | None = None
    has_tax_file: bool | None = None


class VehiclePage(BaseModel):
    items: list[Vehicle]
    hasMore: bool
    limit: int
    offset: int
    count: int


class RegistrationOwner(BaseModel):
    rg_id: str
    rg_lnumber: str | int
    biog_name: str | None = None
    biog_posname: str | None = None
    biog_unitname: str | None = None
    rg_brand: str | None = None
    rg_model: str | None = None
    rg_color: str | None = None
    vehicle_type: Literal['Car', 'Motorcycle'] | None = None
    rg_province: Scalar | None = None
    rg_owner: Scalar | None = None
    has_vehicle_image: bool | None = None
    has_license_file: bool | None = None
    has_tax_file: bool | None = None


class EventRegistration(BaseModel):
    event_id: str
    source_id: str | None
    registration_status: Literal['PENDING', 'MATCHED', 'NOT_REGISTERED', 'API_ERROR', 'REVIEW', 'NOT_CHECKED']
    registration_status_display: str
    registration_reason: str | None
    ocr_consensus_status: str | None = None
    registry_match_status: str | None = None
    verification_pending: bool = False
    checked_at: str | None = None
    owner: RegistrationOwner | None

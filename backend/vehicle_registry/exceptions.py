class ConfigurationError(Exception):
    pass


class CentralError(Exception):
    code = 'central_unavailable'
    status = 502


class TransientCentralError(CentralError):
    pass


class CentralTimeout(TransientCentralError):
    code, status = 'timeout', 504


class CentralUnauthorized(CentralError):
    code = 'central_unauthorized'


class CentralForbidden(CentralError):
    code = 'central_forbidden'


class CentralNotFound(CentralError):
    code, status = 'central_not_found', 404


class InvalidResponse(CentralError):
    code = 'invalid_response'


class FileTooLarge(CentralError):
    code = 'file_too_large'


class RegistryBusy(TransientCentralError):
    code, status = 'registry_busy', 503


class DocumentsNotConfigured(CentralError):
    code, status = 'registry_documents_not_configured', 503

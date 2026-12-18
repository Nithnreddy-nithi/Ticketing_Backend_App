"""One error shape for every service.

    {"error": {"code": "...", "message": "...", "details": {...}}, "request_id": "..."}

Clients (and Locust scripts, and other services) branch on `code`, never on
`message`. `details` carries field errors for validation failures.
"""

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.http import Http404
from rest_framework import exceptions, status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.views import exception_handler as drf_exception_handler

from .request_id import get_request_id


class ApiError(APIException):
    """Raise from views/services for a domain error with a stable code."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "bad_request"
    default_detail = "Bad request."

    def __init__(self, message=None, *, code=None, status_code=None, details=None):
        super().__init__(detail=message or self.default_detail, code=code or self.default_code)
        if status_code is not None:
            self.status_code = status_code
        self.error_code = code or self.default_code
        self.details = details or {}


def _first_code(codes):
    if isinstance(codes, str):
        return codes
    if isinstance(codes, list) and codes:
        return _first_code(codes[0])
    if isinstance(codes, dict) and codes:
        return _first_code(next(iter(codes.values())))
    return "error"


def api_exception_handler(exc, context):
    # Django's own Http404/PermissionDenied (e.g. from get_object_or_404) are not
    # DRF exceptions. DRF converts them internally, but hands US the original,
    # so convert first or they'd fall through to a generic "error" code.
    if isinstance(exc, Http404):
        exc = exceptions.NotFound()
    elif isinstance(exc, DjangoPermissionDenied):
        exc = exceptions.PermissionDenied()
    response = drf_exception_handler(exc, context)
    if response is None:
        return None  # unhandled -> Django's 500 handling (never leak tracebacks)

    if isinstance(exc, ApiError):
        code, message, details = exc.error_code, str(exc.detail), exc.details
    elif isinstance(exc, ValidationError):
        code, message, details = "validation_error", "Request validation failed.", response.data
    elif isinstance(exc, APIException):
        code = _first_code(exc.get_codes())
        message = str(exc.detail) if not isinstance(exc.detail, (dict, list)) else "Request failed."
        details = {} if not isinstance(exc.detail, (dict, list)) else response.data
    else:  # pragma: no cover - DRF only handles APIException/Http404/PermissionDenied
        code, message, details = "error", "Request failed.", {}

    response.data = {
        "error": {"code": code, "message": message, "details": details},
        "request_id": get_request_id(),
    }
    return response

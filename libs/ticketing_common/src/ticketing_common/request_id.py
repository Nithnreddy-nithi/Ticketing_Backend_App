"""X-Request-ID propagation.

Every request gets an ID: the caller's (if well-formed) or a fresh one. It is
stored on the request, in a contextvar (so log formatters and outbox writers
can read it without being passed the request), and echoed in the response.

We validate incoming IDs because they end up in logs: an unvalidated header is
a log-injection vector (newlines, megabyte-long values).
"""

import contextvars
import re
import uuid

HEADER = "X-Request-ID"
_META_KEY = "HTTP_X_REQUEST_ID"
_VALID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

current_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_request_id", default=None
)


def get_request_id() -> str | None:
    return current_request_id.get()


class RequestIDMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        incoming = request.META.get(_META_KEY, "")
        request_id = incoming if _VALID.match(incoming) else uuid.uuid4().hex
        request.request_id = request_id
        token = current_request_id.set(request_id)
        try:
            response = self.get_response(request)
        finally:
            current_request_id.reset(token)
        response[HEADER] = request_id
        return response

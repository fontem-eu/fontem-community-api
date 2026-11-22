"""Errors the services raise, mapped to HTTP answers in src/api/app.py.

``message`` is English, for the API's callers and the logs. ``code`` names
the error for the web, which says it in the reader's language as the message
``errors.code.<code>`` (fontem-web src/api/apiError.js), with ``params`` put
into it. An error without a code is said there by its HTTP status. A code is
a contract with the web's 24 locale files: rename one only together with
them.
"""
from __future__ import annotations


class ServiceError(Exception):
    """A message, and optionally a code and its params."""

    def __init__(self, message: str, *, code: str | None = None,
                 params: dict | None = None) -> None:
        self.message = message
        self.code = code
        self.params = params or {}
        super().__init__(message)

    def body(self) -> dict:
        """The JSON answer: detail, and the code and params when named."""
        out: dict = {"detail": self.message}
        if self.code:
            out["code"] = self.code
            if self.params:
                out["params"] = self.params
        return out


class PermissionDenied(ServiceError):
    def __init__(self, message: str = "Permission denied", **coded) -> None:
        super().__init__(message, **coded)


class NotFound(ServiceError):
    def __init__(self, message: str = "Not found", **coded) -> None:
        super().__init__(message, **coded)


class Conflict(ServiceError):
    """A write that cannot be applied to the current state.

    ``payload`` rides along to the 409 body. A conflict the caller can
    only be told about is a dead end; one that arrives with the current
    state attached can be shown as a difference and resolved in place.
    """

    def __init__(self, message: str = "Conflict",
                 payload: dict | None = None, **coded) -> None:
        self.payload = payload or {}
        super().__init__(message, **coded)


class InvalidInput(ServiceError):
    """Caller-provided data failed validation (slug, limit, etc.).
    Maps to HTTP 400 in the router layer."""
    def __init__(self, message: str = "Invalid input", **coded) -> None:
        super().__init__(message, **coded)


class StoreUnavailable(ServiceError):
    """A dependency the operation needed could not be reached.

    Distinct from InvalidInput on purpose. The caller did nothing wrong
    and there is nothing for them to fix; the right answer is 503 and a
    retry, not 400 and an edit.

    It exists because the alternative is worse than an unhelpful error
    message: validate_query DEMOTES a published query that fails to
    validate, and that demotion is persisted. Treating an outage as a
    failed validation un-published three briefings on a single Neo4j
    OOMKill and left the public landing feed empty after the store
    recovered.
    """

    def __init__(self, message: str = "Store unavailable", **coded) -> None:
        super().__init__(message, code=coded.pop("code", "store_unavailable"), **coded)


class TooSoon(ServiceError):
    """The caller may do this again, but not yet. Maps to 429.

    ``payload`` says why and until when, so the client can show the wait
    instead of a bare refusal.
    """

    def __init__(self, message: str = "Too soon", payload: dict | None = None,
                 retry_after: int = 60, **coded) -> None:
        self.payload = payload or {}
        self.retry_after = max(1, int(retry_after))
        super().__init__(message, **coded)

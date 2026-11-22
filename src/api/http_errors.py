"""HTTP errors that name themselves for the web (src/services/exceptions.py
says why). The handler in src/api/app.py answers {detail, code, params}."""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from src.services.exceptions import ServiceError


class CodedHTTPException(HTTPException):
    """An HTTPException with a code the web says in the reader's language."""

    # pylint: disable-next=too-many-arguments
    def __init__(self, status_code: int, detail, *, code: str,
                 params: dict | None = None, headers: dict[str, str] | None = None) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code
        self.params = params or {}


def coded_http_handler(_request: Request, exc: CodedHTTPException) -> JSONResponse:
    """Answer {detail, code, params}, keeping the exception's headers.

    Plain, not async: it awaits nothing, and Starlette takes either."""
    content = {"detail": exc.detail, "code": exc.code}
    if exc.params:
        content["params"] = exc.params
    return JSONResponse(status_code=exc.status_code, content=content, headers=exc.headers)


def from_service(status_code: int, exc: ServiceError) -> HTTPException:
    """The HTTP error for a service error, keeping its code."""
    if exc.code:
        return CodedHTTPException(status_code, exc.message, code=exc.code, params=exc.params)
    return HTTPException(status_code=status_code, detail=exc.message)

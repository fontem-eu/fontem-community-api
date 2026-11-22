from __future__ import annotations

import os
import time
import uuid as _uuid
from datetime import datetime, timezone

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt

from src.domain.user import User
from src.repositories.user_repository import UserRepository
from src.api.http_errors import CodedHTTPException

JWT_SECRET = os.environ.get("JWT_SECRET", "dev-secret-do-not-use-in-production")
JWT_ALGORITHM = "HS256"

_bearer_scheme = HTTPBearer()


def _decode(token: str) -> tuple[dict, str]:
    """A verified token's claims and the user id they name, or a 401."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired token") from exc

    user_id: str | None = payload.get("sub")
    if user_id is None:
        raise HTTPException(status_code=401, detail="Token missing 'sub' claim")

    # Ensure user_id is a valid UUID. Non-UUID subs (legacy Google tokens,
    # test tokens, etc.) get a deterministic UUID5 derived from the sub value.
    try:
        _uuid.UUID(user_id)
    except ValueError:
        user_id = str(_uuid.uuid5(_uuid.NAMESPACE_URL, user_id))
    return payload, user_id


#: Assumed lifetime of a token that carries no ``exp`` — the access TTL.
_DEFAULT_TTL_S = 15 * 60


def decode_token(token: str) -> tuple[str, float]:
    """(user id, expiry in epoch seconds) from an access token, or a 401.

    For the live stream, which must not hold a database session open for
    its lifetime the way a route dependency does (see routers/live.py).
    """
    payload, user_id = _decode(token)
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        exp = time.time() + _DEFAULT_TTL_S
    return user_id, float(exp)


async def _resolve_user(
    credentials: HTTPAuthorizationCredentials,
    user_repo: UserRepository,
) -> User:
    """Core token → User logic; shared by the strict and optional deps."""
    payload, user_id = _decode(credentials.credentials)

    # Auto-create user on first request. This only fires when no row
    # exists for a JWT we *signed* — i.e. a deleted account whose token
    # is still live, or an integration-test token. Such a user already
    # passed a real auth flow, so we create them email-verified: the
    # "Required" verification gate is enforced at /auth/register (which
    # creates email_verified_at=NULL and never reaches this branch,
    # because the row exists). Lazily-recreated users are NOT fresh
    # registrants and shouldn't be re-gated.
    user = await user_repo.get_by_id(user_id)
    if user is None:
        email = payload.get("email", f"{user_id}@unknown")
        name = payload.get("name", user_id)
        user = User(
            id=user_id, email=email, name=name,
            email_verified_at=datetime.now(timezone.utc),
        )
        user = await user_repo.upsert(user)

    # Check ban
    sanction = await user_repo.get_active_sanction(user_id)
    if sanction is not None and sanction.type == "ban":
        raise CodedHTTPException(401, "Account is banned", code="account_banned")

    return user


@inject
async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer_scheme),
    user_repo: FromDishka[UserRepository] = None,  # type: ignore[assignment]
) -> User:
    return await _resolve_user(credentials, user_repo)


@inject
async def get_optional_user(
    request: Request,
    user_repo: FromDishka[UserRepository] = None,  # type: ignore[assignment]
) -> User | None:
    """Auth dep that returns None for anonymous callers instead of 401-ing.

    Use on endpoints that must serve unauthenticated clients for at least
    some code paths (e.g. public feed browsing). NO credentials means
    anonymous; PRESENTED credentials that fail to resolve mean 401. The
    distinction matters: a caller sending a Bearer token believes they are
    signed in, and answering them with the anonymous tier instead of an
    error hides the expiry from the client entirely. That is not
    hypothetical — an expired session put the platform owner on the
    signed-out assistant (smallest model, navigate-only, no history) with
    nothing anywhere saying so; the turn "worked", investigated nothing,
    and could not understand "continue" because anonymous turns store no
    history (2026-08-28). Routes that truly require auth should keep
    using ``get_current_user``.

    Parses ``Authorization`` straight off the request rather than going
    through ``HTTPBearer``: doing so deliberately keeps the security
    primitive out of FastAPI's dependency-tree introspection, which is
    what populates the route's OpenAPI ``security`` block. Routes that
    use this dep are correctly emitted as "no auth required" in the
    spec — schemathesis and any other OpenAPI-driven client stop
    flagging the 2xx anonymous responses as "API accepts requests
    without authentication". The runtime semantics (anonymous → None,
    signed-in → User) are unchanged.
    """
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    credentials = HTTPAuthorizationCredentials(scheme=scheme, credentials=token)
    # No try/except: a token that fails to resolve propagates as 401 so the
    # client learns its session is gone and can re-authenticate, instead of
    # silently becoming an anonymous visitor mid-conversation.
    return await _resolve_user(credentials, user_repo)

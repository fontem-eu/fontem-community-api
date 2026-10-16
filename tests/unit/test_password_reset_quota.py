"""The password-reset quota: how many links one account can be sent.

Three in 24 h, five in 48 h, ten in a week, fifteen in 30 days. Over the
limit nothing is sent, and the caller is answered as for any address.
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.domain.user import User
from src.infra.memory.mem_auth_token_repo import InMemoryAuthTokenRepository
from src.infra.memory.mem_refresh_token_repo import InMemoryRefreshTokenRepository
from src.infra.memory.mem_user_repo import InMemoryUserRepository
from src.repositories.auth_token_repository import AuthToken
from src.services import passwords
from src.services.password_reset_service import QUOTA, PasswordResetService
from src.services.refresh_token_service import RefreshTokenService

EMAIL = "locked-out@test.com"


class _Outbox:
    """Stands in for MailService: keeps what would have been sent."""

    def __init__(self) -> None:
        self.sent = []

    async def send(self, msg) -> None:
        self.sent.append(msg)


@pytest.fixture()
def flow():
    users = InMemoryUserRepository()
    tokens = InMemoryAuthTokenRepository()
    outbox = _Outbox()
    service = PasswordResetService(
        tokens, users, outbox, RefreshTokenService(InMemoryRefreshTokenRepository()))
    user = asyncio.run(users.upsert(User(
        id=str(uuid4()), email=EMAIL, name="Locked Out",
        password_hash=passwords.hash_password("original-pass"))))
    return service, tokens, outbox, user


def _issued(tokens, user, ago: timedelta, n: int) -> None:
    """``n`` links sent to ``user`` ``ago``, already spent."""
    at = datetime.now(timezone.utc) - ago
    for _ in range(n):
        asyncio.run(tokens.create(AuthToken(
            id=str(uuid4()), user_id=user.id, token_hash=uuid4().hex,
            purpose="password_reset", expires_at=at + timedelta(hours=1),
            consumed_at=at, created_at=at)))


def _link_token(msg) -> str:
    return re.search(r"token=([A-Za-z0-9_-]+)", msg.text).group(1)


def test_the_quota_is_the_agreed_one():
    assert QUOTA == (
        (timedelta(hours=24), 3),
        (timedelta(hours=48), 5),
        (timedelta(days=7), 10),
        (timedelta(days=30), 15),
    )


def test_three_links_a_day_then_nothing(flow):
    service, _, outbox, _ = flow
    for _ in range(4):
        asyncio.run(service.request(EMAIL))
    assert len(outbox.sent) == 3


def test_a_refused_request_leaves_the_last_link_working(flow):
    service, _, outbox, _ = flow
    for _ in range(4):
        asyncio.run(service.request(EMAIL))
    last = _link_token(outbox.sent[-1])
    assert asyncio.run(service.reset(last, "brand-new-pass")) is True


@pytest.mark.parametrize(("ago", "n"), [
    (timedelta(hours=30), 5),   # nothing in the last 24 h, five in 48 h
    (timedelta(days=3), 10),    # ten in the week
    (timedelta(days=10), 15),   # fifteen in the month
])
def test_wider_windows_refuse_too(flow, ago, n):
    service, tokens, outbox, user = flow
    _issued(tokens, user, ago, n)
    asyncio.run(service.request(EMAIL))
    assert outbox.sent == []


@pytest.mark.parametrize(("ago", "n"), [
    (timedelta(hours=25), 3),   # yesterday's three have aged out of 24 h
    (timedelta(hours=30), 4),   # one short of five in 48 h
    (timedelta(days=3), 9),     # one short of ten in the week
    (timedelta(days=10), 14),   # one short of fifteen in the month
    (timedelta(days=31), 40),   # older than every window
])
def test_under_every_window_a_link_is_sent(flow, ago, n):
    service, tokens, outbox, user = flow
    _issued(tokens, user, ago, n)
    asyncio.run(service.request(EMAIL))
    assert len(outbox.sent) == 1


def test_refused_requests_do_not_count(flow):
    """Asking again while refused does not push the account further back."""
    service, tokens, outbox, user = flow
    _issued(tokens, user, timedelta(hours=23), 3)
    for _ in range(5):
        asyncio.run(service.request(EMAIL))
    assert outbox.sent == []
    issued = asyncio.run(tokens.issued_since(
        user.id, "password_reset", datetime.now(timezone.utc) - timedelta(days=30)))
    assert len(issued) == 3


def test_the_endpoint_answers_the_same_over_quota(client):
    client.post("/auth/register", json={
        "email": "quota@test.com", "password": "originalpass1", "name": "Q",
    })
    answers = [client.post("/auth/forgot", json={"email": "quota@test.com"}) for _ in range(5)]
    unknown = client.post("/auth/forgot", json={"email": "nobody-at-all@test.com"})
    assert {(r.status_code, r.text) for r in answers + [unknown]} == {(200, '{"ok":true}')}

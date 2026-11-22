"""Errors that name themselves, so the web can say them in the reader's language.

Before, every error answered an English `detail` and the web showed it as it
came in all 24 languages. An error a person can meet now also carries a
`code` (and `params`): the web says it as `errors.code.<code>` from its locale
files. The English `detail` is unchanged for the API's other callers.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import json
import time
import uuid

import bcrypt

from src.api.http_errors import CodedHTTPException, from_service
from src.assistant import tool_runtime
from src.domain.user import User
from src.services.authz.service import denial_code
from src.services.passwords import MAX_PASSWORD_BYTES
from src.services.exceptions import InvalidInput, NotFound, StoreUnavailable, TooSoon
from tests.conftest import make_headers, seed_user


def _user(user_repo, email: str, password: str) -> None:
    pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    user = User(id=str(uuid.uuid4()), email=email, name="Test", password_hash=pw_hash)
    asyncio.get_event_loop().run_until_complete(user_repo.upsert(user))


class TestTheBody:

    def test_a_named_error_says_its_code_and_params(self):
        err = InvalidInput("the caption is longer than 280 characters",
                           code="caption_too_long", params={"max": 280})
        assert err.body() == {"detail": "the caption is longer than 280 characters",
                              "code": "caption_too_long", "params": {"max": 280}}

    def test_an_unnamed_error_is_only_its_detail(self):
        assert NotFound("Issue 7 not found").body() == {"detail": "Issue 7 not found"}

    def test_an_outage_is_always_named(self):
        assert StoreUnavailable().body()["code"] == "store_unavailable"

    def test_a_wait_keeps_its_payload_and_retry(self):
        err = TooSoon("wait", payload={"reason": "pending"}, retry_after=5, code="posts_pending")
        assert (err.code, err.payload, err.retry_after) == ("posts_pending", {"reason": "pending"}, 5)

    def test_a_rewrapped_service_error_keeps_its_code(self):
        coded = from_service(400, InvalidInput("tag is required", code="tag_required"))
        assert isinstance(coded, CodedHTTPException) and coded.code == "tag_required"
        assert not isinstance(from_service(404, NotFound("x")), CodedHTTPException)


class TestOverHttp:

    def test_a_wrong_password(self, client, services):
        _user(services["user_repo"], "codes@test.com", "right-password")
        resp = client.post("/auth/login", json={"email": "codes@test.com", "password": "wrong"})
        assert resp.status_code == 401
        assert resp.json() == {"detail": "Invalid email or password", "code": "invalid_credentials"}

    def test_a_locked_account_says_for_how_long(self, client, services):
        _user(services["user_repo"], "locked@test.com", "right-password")
        for _ in range(5):
            client.post("/auth/login", json={"email": "locked@test.com", "password": "wrong"})
        body = client.post("/auth/login", json={"email": "locked@test.com",
                                                 "password": "right-password"}).json()
        assert body["code"] == "account_locked" and body["params"]["minutes"] > 0

    def test_a_password_too_long_for_bcrypt(self, client):
        body = client.post("/auth/register", json={"email": "long@test.com", "password": "é" * 60,
                                                    "name": "L"}).json()
        assert body["code"] == "password_too_long"
        assert body["params"] == {"max": MAX_PASSWORD_BYTES}

    def test_a_denial_by_the_policy(self, client, services):
        asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], "plain-1"))
        resp = client.get("/moderation/queue", headers=make_headers("plain-1"))
        assert resp.status_code == 403
        assert resp.json()["code"] == "trust_level_moderator"


class TestDenialCodes:

    def test_each_reason_names_what_the_reader_can_do(self):
        assert denial_code("unauthenticated") == "sign_in_required"
        assert denial_code("email not verified") == "email_not_verified"
        assert denial_code("banned: discussions.post") == "account_banned"
        assert denial_code("suspended: discussions.post") == "account_restricted"
        assert denial_code("sanctioned: mute") == "account_restricted"
        assert denial_code("trust_level<commenter") == "trust_level_commenter"
        assert denial_code("trust_level<admin") == "trust_level_admin"

    def test_anything_else_is_not_allowed(self):
        assert denial_code("not owner of story 42") == "not_allowed"
        assert denial_code("trust_level<wizard") == "not_allowed"


class TestTheAssistantsSteps:

    def test_a_step_names_its_subject_apart_from_the_english(self):
        status = tool_runtime.tool_use_status(
            "mcp__gmr__search_entities", {"query": "Siemens"}, {}, time.time())
        assert status["subject"] == "Siemens"
        assert status["detail"].endswith('"Siemens"')

    def test_a_step_without_one_has_none(self):
        status = tool_runtime.tool_use_status("mcp__gmr__run_calculation", {"x": 1}, {}, time.time())
        assert "subject" not in status

    def test_the_subject_is_the_name_when_the_turn_knows_it(self):
        status = tool_runtime.tool_use_status(
            "mcp__gmr__get_entity", {"entity_id": "abc-123"}, {"abc-123": "Metro Mondego"}, time.time())
        assert json.loads(json.dumps(status))["subject"] == "Metro Mondego"

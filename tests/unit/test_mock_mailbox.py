"""The e2e mailbox: where it exists, and what MailService sends it.

The mailbox lets the promotion gate follow the links in verification and
password-reset mail. Its safety argument is the same as the mock model's:
the code ships everywhere, the routes and the redirect exist only where
MAIL_MOCK is set, and these tests hold that.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
import asyncio

import pytest

from src.services import mail_service
from src.services.mail_service import MailMessage, MailService

MSG = MailMessage(to_email="a@example.com", to_name="A", subject="Reset your Dargle password",
                  html="<p>link</p>", text="link")


@pytest.fixture
def captured(monkeypatch):
    calls = []

    class _Resp:
        status_code = 201
        text = ""

    async def fake_post(self, url, json=None, headers=None):  # pylint: disable=unused-argument,redefined-outer-name
        calls.append({"url": url, "json": json, "headers": headers})
        return _Resp()

    monkeypatch.setattr(mail_service.httpx.AsyncClient, "post", fake_post)
    return calls


@pytest.fixture
def clean_env(monkeypatch):
    for k in ("MAIL_MOCK", "MAIL_MOCK_URL", "MAIL_SUPPRESS", "BREVO_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_with_the_flag_and_an_address_mail_goes_to_the_mailbox(clean_env, captured):
    clean_env.setenv("MAIL_MOCK", "true")
    clean_env.setenv("MAIL_MOCK_URL", "http://fontem-community-api.fontem-testing.svc.cluster.local:8001/mock-mail/")
    clean_env.setenv("MAIL_SUPPRESS", "true")       # the mailbox overrides suppression
    asyncio.run(MailService().send(MSG))
    (call,) = captured
    assert call["url"] == ("http://fontem-community-api.fontem-testing.svc.cluster.local:8001"
                           "/mock-mail/v3/smtp/email")
    # The same request production sends Brevo — that is the point.
    assert call["json"]["to"] == [{"email": "a@example.com", "name": "A"}]
    assert call["json"]["subject"] == "Reset your Dargle password"
    assert set(call["json"]) == {"sender", "replyTo", "to", "subject", "htmlContent", "textContent"}
    assert call["headers"]["api-key"] == "mock"


def test_without_the_flag_production_sends_to_brevo(clean_env, captured):
    clean_env.setenv("MAIL_SUPPRESS", "false")
    clean_env.setenv("BREVO_API_KEY", "real-key")
    clean_env.setenv("MAIL_MOCK_URL", "http://mailbox/mock-mail")   # an address alone is not enough
    asyncio.run(MailService().send(MSG))
    (call,) = captured
    assert call["url"] == "https://api.brevo.com/v3/smtp/email"
    assert call["headers"]["api-key"] == "real-key"


def test_the_flag_without_an_address_stays_suppressed(clean_env, captured):
    clean_env.setenv("MAIL_MOCK", "true")
    clean_env.setenv("MAIL_SUPPRESS", "true")
    asyncio.run(MailService().send(MSG))
    assert not captured


def test_the_mailbox_routes_exist_only_where_the_flag_is_set(clean_env):
    from src.api.routers import mock_mail  # pylint: disable=import-outside-toplevel
    assert mock_mail.enabled() is False
    clean_env.setenv("MAIL_MOCK", "true")
    assert mock_mail.enabled() is True


def test_the_app_mounts_the_mailbox_only_with_the_flag(clean_env):
    """Asked without a recipient: 404 where the mailbox does not exist, 422
    (the route, refusing the request) where it does."""
    from fastapi import FastAPI  # pylint: disable=import-outside-toplevel
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel
    from src.api.app import _mount_mock_mail  # pylint: disable=import-outside-toplevel
    off = FastAPI()
    _mount_mock_mail(off)
    assert TestClient(off).get("/mock-mail/messages").status_code == 404
    clean_env.setenv("MAIL_MOCK", "true")
    on = FastAPI()
    _mount_mock_mail(on)
    assert TestClient(on).get("/mock-mail/messages").status_code == 422

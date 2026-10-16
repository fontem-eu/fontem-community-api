"""Password recovery end to end through the API, with the e2e mailbox.

Real Postgres (testcontainers), the real auth routes and services, and the
mailbox standing in for Brevo: the reset mail is read back from the mailbox,
its link followed, and every property the flow promises is checked. The
browser-level version of this is the promotion gate (fontem-smoke-tests
tests/password-reset.spec.js); this one pins the server side without a
cluster.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
import os
import re
import uuid

import httpx
import pytest

PW = "Correct-Horse-1"
NEW_PW = "Battery-Staple-2"


@pytest.fixture(scope="module")
def mailbox_client(_postgres, _minio):  # pylint: disable=unused-argument
    """An app with the mailbox mounted, whose MailService posts back into it."""
    # pylint: disable=import-outside-toplevel
    from starlette.testclient import TestClient
    from src.api.app import build_app
    from src.services import mail_service

    saved = {k: os.environ.get(k) for k in ("MAIL_MOCK", "MAIL_MOCK_URL", "MAIL_SUPPRESS")}
    os.environ.update(MAIL_MOCK="true", MAIL_MOCK_URL="http://testserver/mock-mail",
                      MAIL_SUPPRESS="true")
    application = build_app(os.environ["DATABASE_URL"])
    real_client = mail_service.httpx.AsyncClient

    def in_process_client(*args, **kwargs):
        kwargs["transport"] = httpx.ASGITransport(app=application)
        return real_client(*args, **kwargs)

    mail_service.httpx.AsyncClient = in_process_client
    try:
        with TestClient(application, raise_server_exceptions=False) as c:
            yield c
    finally:
        mail_service.httpx.AsyncClient = real_client
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _register(client, email):
    r = client.post("/auth/register", json={"email": email, "password": PW, "name": "Reset Tester"})
    assert r.status_code in (200, 201), r.text


def _mail(client, email):
    r = client.get("/mock-mail/messages", params={"to": email})
    assert r.status_code == 200, r.text
    return r.json()


def _login(client, email, password):
    return client.post("/auth/login", json={"email": email, "password": password})


def test_a_forgotten_password_can_be_recovered_from_the_mail(mailbox_client):
    email = f"reset-{uuid.uuid4().hex[:10]}@example.com"
    _register(mailbox_client, email)
    assert _login(mailbox_client, email, PW).status_code == 200

    assert mailbox_client.post("/auth/forgot", json={"email": email}).status_code == 200
    resets = [m for m in _mail(mailbox_client, email) if m["subject"] == "Reset your Dargle password"]
    assert len(resets) == 1
    mail = resets[0]
    assert mail["from"] == {"email": "noreply@dargle.eu", "name": "Dargle"}
    token = re.search(r"/reset-password\?token=([A-Za-z0-9_-]+)", mail["text"]).group(1)
    assert token in mail["html"]

    assert mailbox_client.post("/auth/reset", json={"token": token, "new_password": NEW_PW}).status_code == 200
    assert _login(mailbox_client, email, PW).status_code == 401
    assert _login(mailbox_client, email, NEW_PW).status_code == 200
    # Single use.
    again = mailbox_client.post("/auth/reset", json={"token": token, "new_password": "Third-Try-3"})
    assert again.status_code == 400
    assert _login(mailbox_client, email, NEW_PW).status_code == 200


def test_a_second_request_retires_the_first_link(mailbox_client):
    email = f"reset-{uuid.uuid4().hex[:10]}@example.com"
    _register(mailbox_client, email)
    for _ in range(2):
        mailbox_client.post("/auth/forgot", json={"email": email})
    texts = [m["text"] for m in _mail(mailbox_client, email) if m["subject"].startswith("Reset")]
    newest, older = (re.search(r"token=([A-Za-z0-9_-]+)", t).group(1) for t in texts[:2])
    assert mailbox_client.post("/auth/reset", json={"token": older, "new_password": NEW_PW}).status_code == 400
    assert mailbox_client.post("/auth/reset", json={"token": newest, "new_password": NEW_PW}).status_code == 200


def test_an_unknown_address_gets_the_same_answer_and_no_mail(mailbox_client):
    email = f"nobody-{uuid.uuid4().hex[:10]}@example.com"
    assert mailbox_client.post("/auth/forgot", json={"email": email}).status_code == 200
    assert _mail(mailbox_client, email) == []


def test_registering_sends_a_confirmation_that_verifies_the_address(mailbox_client):
    email = f"verify-{uuid.uuid4().hex[:10]}@example.com"
    _register(mailbox_client, email)
    confirm = [m for m in _mail(mailbox_client, email) if m["subject"] == "Confirm your Dargle email"]
    assert len(confirm) == 1
    assert "token=" in confirm[0]["text"]


def test_three_links_a_day_and_no_more(mailbox_client):
    """The per-account quota, counted in Postgres: the fourth request in a
    day is answered like the others and sends nothing, and the third link
    still works."""
    email = f"quota-{uuid.uuid4().hex[:10]}@example.com"
    _register(mailbox_client, email)
    answers = [mailbox_client.post("/auth/forgot", json={"email": email}) for _ in range(4)]
    assert [r.status_code for r in answers] == [200] * 4
    resets = [m for m in _mail(mailbox_client, email) if m["subject"] == "Reset your Dargle password"]
    assert len(resets) == 3
    newest = re.search(r"token=([A-Za-z0-9_-]+)", resets[0]["text"]).group(1)
    assert mailbox_client.post("/auth/reset", json={"token": newest, "new_password": NEW_PW}).status_code == 200


def test_an_over_long_password_is_refused_and_the_link_survives(mailbox_client):
    email = f"long-{uuid.uuid4().hex[:10]}@example.com"
    _register(mailbox_client, email)
    mailbox_client.post("/auth/forgot", json={"email": email})
    mail = [m for m in _mail(mailbox_client, email) if m["subject"].startswith("Reset")][0]
    token = re.search(r"token=([A-Za-z0-9_-]+)", mail["text"]).group(1)
    long_pw = "correct horse battery staple " * 4
    refused = mailbox_client.post("/auth/reset", json={"token": token, "new_password": long_pw})
    assert refused.status_code == 400
    assert "too long" in refused.json()["detail"]
    assert mailbox_client.post("/auth/reset", json={"token": token, "new_password": NEW_PW}).status_code == 200
    assert _login(mailbox_client, email, long_pw).status_code == 401

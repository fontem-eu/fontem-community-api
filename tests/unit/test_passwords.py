"""Passwords: only bcrypt hashes are stored, and bcrypt's 72-byte limit
is handled instead of crashing (bcrypt 5 raises past it)."""
from __future__ import annotations

import asyncio
import logging
import re

import bcrypt
import pytest

from src.services import passwords

LONG = "correct horse battery staple " * 4  # 116 bytes


def test_round_trip():
    hashed = passwords.hash_password("s3cret-pass")
    assert hashed.startswith("$2b$12$")
    assert "s3cret-pass" not in hashed
    assert passwords.check_password("s3cret-pass", hashed)
    assert not passwords.check_password("s3cret-pasS", hashed)


@pytest.mark.parametrize(("password", "fits"), [
    ("a" * 72, True),
    ("a" * 73, False),
    ("é" * 36, True),    # two bytes each: 72
    ("é" * 37, False),
])
def test_the_limit_is_in_bytes(password, fits):
    assert passwords.fits(password) is fits


def test_an_over_long_password_is_not_hashed():
    with pytest.raises(ValueError, match="too long"):
        passwords.hash_password("a" * 73)


def test_accounts_hashed_before_bcrypt_5_still_sign_in():
    """bcrypt 4 hashed the first 72 bytes of a longer password."""
    legacy = bcrypt.hashpw(LONG.encode()[:72], bcrypt.gensalt(rounds=4)).decode()
    assert passwords.check_password(LONG, legacy)


def test_an_over_long_guess_is_just_wrong():
    hashed = passwords.hash_password("s3cret-pass")
    assert passwords.check_password("x" * 500, hashed) is False


class TestEndpoints:
    def test_registration_stores_only_the_hash(self, client, services):
        r = client.post("/auth/register", json={
            "email": "hashonly@test.com", "password": "plain-text-pass", "name": "H",
        })
        assert r.status_code == 201
        user = asyncio.run(services["user_repo"].get_by_email("hashonly@test.com"))
        assert user.password_hash.startswith("$2b$")
        assert "plain-text-pass" not in repr(vars(user))

    def test_registration_refuses_an_over_long_password(self, client):
        r = client.post("/auth/register", json={
            "email": "toolong@test.com", "password": LONG, "name": "T",
        })
        assert r.status_code == 400
        assert r.json()["detail"] == passwords.TOO_LONG

    def test_login_with_an_over_long_password_is_401(self, client):
        client.post("/auth/register", json={
            "email": "normal@test.com", "password": "normal-pass-1", "name": "N",
        })
        r = client.post("/auth/login", json={"email": "normal@test.com", "password": LONG})
        assert r.status_code == 401
        r = client.post("/auth/login", json={"email": "ghost@test.com", "password": LONG})
        assert r.status_code == 401

    def test_an_over_long_new_password_does_not_spend_the_link(self, client, caplog):
        client.post("/auth/register", json={
            "email": "keeplink@test.com", "password": "originalpass1", "name": "K",
        })
        caplog.set_level(logging.WARNING, logger="fontem.mail")
        client.post("/auth/forgot", json={"email": "keeplink@test.com"})
        token = None
        for rec in caplog.records:
            m = re.search(r"reset-password\?token=([A-Za-z0-9_-]+)", rec.getMessage())
            if m:
                token = m.group(1)
        assert token

        r = client.post("/auth/reset", json={"token": token, "new_password": LONG})
        assert r.status_code == 400
        assert r.json()["detail"] == passwords.TOO_LONG
        # Same link, a password that fits: it still works.
        r = client.post("/auth/reset", json={"token": token, "new_password": "fits-fine-99"})
        assert r.status_code == 200
        r = client.post("/auth/login", json={"email": "keeplink@test.com", "password": "fits-fine-99"})
        assert r.status_code == 200

"""Password hashing — the one place a plaintext password meets bcrypt.

Only the bcrypt hash is ever stored (``users.password_hash``); the
plaintext lives for the length of one request and is never logged or
persisted. Registration, login and the reset flow all go through here
so they cannot drift apart.

bcrypt reads at most 72 bytes of a password. Up to 4.x the library cut
longer input silently; 5.0 raises instead, which turned every password
over 72 bytes into a 500 — at registration, at login, and in the reset
flow after the emailed link had already been spent. So:

* a password being *set* must fit (``fits``); the endpoints refuse a
  longer one with a 400 that says so, rather than storing a hash of
  something other than what the person typed;
* a password being *checked* is cut to 72 bytes, exactly as bcrypt 4
  did when it hashed it, so an account created with a longer password
  before the upgrade still signs in, and an over-long guess is just a
  wrong password (401), not a crash.
"""
from __future__ import annotations

import bcrypt

#: bcrypt's input limit, in UTF-8 bytes (not characters: an accented
#: letter takes two, most emoji four).
MAX_PASSWORD_BYTES = 72

TOO_LONG = (
    f"Password is too long: at most {MAX_PASSWORD_BYTES} bytes "
    f"({MAX_PASSWORD_BYTES} plain letters or digits, fewer with accents or emoji)."
)


def fits(password: str) -> bool:
    """Whether bcrypt can hash ``password`` without losing any of it."""
    return len(password.encode()) <= MAX_PASSWORD_BYTES


def hash_password(password: str) -> str:
    """bcrypt hash of a password that ``fits``."""
    if not fits(password):
        raise ValueError(TOO_LONG)
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def check_password(password: str, hashed: str) -> bool:
    """Whether ``password`` matches the stored bcrypt hash."""
    return bcrypt.checkpw(password.encode()[:MAX_PASSWORD_BYTES], hashed.encode())

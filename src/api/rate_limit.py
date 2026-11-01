"""Per-endpoint IP rate limiter.

Defense in depth on top of nginx's general rate limiting (gmr-web's
rate-limit.conf — 2 req/s burst, 1 req/s sustained per IP on /capi/).
This layer adds tighter limits on auth endpoints specifically, so
brute-force and credential-stuffing get throttled before they can
exhaust account-level lockout retries.

Tests disable this limiter via ``limiter.enabled = False`` in
``tests/conftest.py`` so unit-test bursts don't trip it.
"""
from __future__ import annotations

import os

from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address


def _client_ip(request: Request) -> str:
    """Resolve the real client IP behind the gmr-web reverse proxy.

    Without this, ``slowapi.util.get_remote_address`` returns
    ``request.client.host`` — which behind nginx is the nginx pod's
    own IP. Every user in the cluster then shares the same per-route
    bucket, and any moderate concurrency (a smoke run + one human
    signing in at the same time) trips the 10/minute /auth/login
    limit *globally* rather than per-attacker. That's how STORY-12
    in the smoke suite started 404'ing on the read view: the test
    couldn't refresh its session under load, the SPA's 401-clears-
    token branch fired, and the follow-up GET went anonymous.

    nginx forwards the original client address via
    ``X-Forwarded-For``; the leftmost entry is the original
    client and each proxy in the chain appends to the right.
    We trust that header here because /capi/ is only reachable
    through nginx, which always sets it.
    """
    xff = request.headers.get("x-forwarded-for")
    if xff:
        first = xff.split(",", 1)[0].strip()
        if first:
            return first
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip
    return get_remote_address(request)


limiter = Limiter(key_func=_client_ip)

#: Multiplies every per-IP limit in this service. 1 in production, where the
#: limits are sized for a crowd of real users. testing, staging and dast set
#: it very high through the chart (`rateLimitMultiplier`): their traffic is
#: one e2e suite from one address, and hitting a limit there only ever meant
#: a flaky gate, never a stopped abuser.
RATE_LIMIT_MULTIPLIER = max(1, int(os.environ.get("RATE_LIMIT_MULTIPLIER", "1") or "1"))


def scaled(limit: str) -> str:
    """``"10/minute"`` times RATE_LIMIT_MULTIPLIER, in slowapi's syntax."""
    count, _, period = limit.partition("/")
    return f"{scaled_count(int(count))}/{period}"


def scaled_count(count: int) -> int:
    """A volume cap times RATE_LIMIT_MULTIPLIER.

    For the per-account caps too (photos a day, posts an hour): in those
    environments every gate run signs in as the same account, and on
    2026-10-29, a day of more than twenty runs, DISC-06's one photo a run
    met the twenty-a-day cap and failed the gate on 429 photos_daily.
    """
    return count * RATE_LIMIT_MULTIPLIER

#: What one IP may spend on the signed-out assistant per hour.
#:
#: Deliberately not a `@limiter.limit` decorator on the handler. That
#: decorator counts every call to the route, and the route also serves
#: signed-in users — including the smoke suite, which runs a whole battery
#: of assistant turns from one address. Rate-limiting them by IP is how
#: STORY-12 broke (see `_client_ip`); this is checked in the handler, on
#: the anonymous branch only.
#:
#: The number is set by what an anonymous turn actually costs: a turn on the
#: shared llama-server, which is memory-bound and has been OOMKilled by
#: ordinary load before now. Twenty is generous for finding your way around
#: a site and far too few to be worth pointing a script at.
ANONYMOUS_ASSIST_LIMIT = "20/hour"


def anonymous_assist_allowed(request: Request) -> bool:
    """Whether this IP may have another signed-out assistant turn.

    Returns True (and records the hit) when there is room, False when the
    caller has spent the hour's allowance. Honours ``limiter.enabled`` so
    the suite's bursts behave the same way they do for every other limit.
    """
    if not limiter.enabled:
        return True
    # Parsed per call rather than at import: `limits.parse` is cheap, and a
    # module-level parse would need the import to succeed before the app can
    # start, for a value that is only read on an anonymous request.
    from limits import parse  # pylint: disable=import-outside-toplevel
    return limiter.limiter.hit(
        parse(scaled(ANONYMOUS_ASSIST_LIMIT)), "anon-assist", _client_ip(request),
    )


#: What one address may ask the search bar to answer, signed out. A real
#: model run on the platform's account (MiniMax by default), so a handful a
#: day: enough to see what Dargle does, too few to be worth a script. Lookups
#: are free; only an answered route spends it.
ASK_ANON_LIMIT = os.environ.get("ASK_ANON_LIMIT") or "3/day"

#: A signed-in user's ceiling. Not a quota on use; a stop on a runaway client.
ASK_USER_LIMIT = os.environ.get("ASK_USER_LIMIT") or "30/hour"

#: Routing a query is an embedding and a lookup; this only stops a flood.
ASK_ROUTE_LIMIT = "120/minute"


def _ask_window(request: Request, user_id: str | None) -> tuple[str, str, str]:
    """(limit, namespace, key) for one caller's answers."""
    if user_id:
        return ASK_USER_LIMIT, "user-ask", user_id
    return ASK_ANON_LIMIT, "anon-ask", _client_ip(request)


def ask_allowed(request: Request, user_id: str | None) -> bool:
    """Spend one answer from the caller's allowance; False when there is none."""
    if not limiter.enabled:
        return True
    from limits import parse  # pylint: disable=import-outside-toplevel
    limit, namespace, key = _ask_window(request, user_id)
    return limiter.limiter.hit(parse(scaled(limit)), namespace, key)


def ask_allowance(request: Request, user_id: str | None) -> dict:
    """What is left of the caller's allowance, for the page to show."""
    from limits import parse  # pylint: disable=import-outside-toplevel
    limit, namespace, key = _ask_window(request, user_id)
    item = parse(scaled(limit))
    if not limiter.enabled:
        return {"limit": item.amount, "remaining": item.amount, "reset_at": None}
    reset_at, remaining = limiter.limiter.get_window_stats(item, namespace, key)
    return {"limit": item.amount, "remaining": max(0, remaining), "reset_at": int(reset_at)}


def ask_route_allowed(request: Request) -> bool:
    if not limiter.enabled:
        return True
    from limits import parse  # pylint: disable=import-outside-toplevel
    return limiter.limiter.hit(parse(scaled(ASK_ROUTE_LIMIT)), "ask-route", _client_ip(request))

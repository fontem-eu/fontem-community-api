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


def client_ip(request: Request) -> str:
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


limiter = Limiter(key_func=client_ip)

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

#: What one IP may spend on the signed-out assistant, per hour and per day.
#:
#: Deliberately not a `@limiter.limit` decorator on the handler. That
#: decorator counts every call to the route, and the route also serves
#: signed-in users — including the smoke suite, which runs a whole battery
#: of assistant turns from one address. Rate-limiting them by IP is how
#: STORY-12 broke (see `client_ip`); this is checked in the handler, on
#: the anonymous branch only.
#:
#: Signed-out turns run on the hosted model since 2026-11-17, with read-only tools
#: since 2026-11-18, at about 0.4 of a cent each. What bounds the bill is the visitors' daily cap
#: (src/assistant/spending.py VisitorSpend), shared by all of them; these keep one
#: address from spending all of it. Twenty an hour is generous for finding your
#: way around a site, and forty a day leaves the cap to many visitors, not one.
ANONYMOUS_ASSIST_LIMITS = ("20/hour", "40/day")


def anonymous_assist_allowed(request: Request) -> bool:
    """Whether this IP may have another signed-out assistant turn.

    Returns True (and records the hit against every window) when there is room
    in all of them, False when any is spent, recording nothing. Honours
    ``limiter.enabled`` so the suite's bursts behave the same way they do for
    every other limit.
    """
    if not limiter.enabled:
        return True
    # Parsed per call rather than at import: `limits.parse` is cheap, and a
    # module-level parse would need the import to succeed before the app can
    # start, for a value that is only read on an anonymous request.
    from limits import parse  # pylint: disable=import-outside-toplevel
    windows = [parse(scaled(limit)) for limit in ANONYMOUS_ASSIST_LIMITS]
    address = client_ip(request)
    # Tested first, then counted in every window: a turn refused by one window
    # must not spend the others.
    if not all(limiter.limiter.test(w, "anon-assist", address) for w in windows):
        return False
    for window in windows:
        limiter.limiter.hit(window, "anon-assist", address)
    return True


#: Routing a query is an embedding and a lookup; this only stops a flood.
ASK_ROUTE_LIMIT = "120/minute"


def ask_route_allowed(request: Request) -> bool:
    if not limiter.enabled:
        return True
    from limits import parse  # pylint: disable=import-outside-toplevel
    return limiter.limiter.hit(parse(scaled(ASK_ROUTE_LIMIT)), "ask-route", client_ip(request))

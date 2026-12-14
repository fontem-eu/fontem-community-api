"""Briefing items in the reader's language.

A briefing item keeps its own copy of the contract's or grant's title,
taken when the feed last refreshed it. Machine translations of that title
arrive later and separately (fontem-translator writes ``title_<lang>`` on
the graph node, hours after the contract appears), and a refresh only
re-reads recent days, so a translation can never be relied on to reach the
stored item. It is looked up when the item is SHOWN instead: one batched
call to fontem-api's ``POST /translations/titles`` for the items on the
page, keyed by what the item already names — a contract's ``contract_key``
(its item_id) or a grant's disclosure id (``cohesion:<id>``).

The original stays on the item as ``facets.headline_original`` so the card
can always show what the source published. Nothing here can fail a page:
an unreachable graph API serves the items as they are.

A contract card's buyer (``facets.from``) is the same story with one more
step: the item keeps only the buyer's name, as text, and translations are
kept per authority. fontem-api finds the buyer from the contract key, picked
as the public-contracts query picks it, and answers with the name it has
stored; the card's name is swapped only when that is the name it shows, and
the original stays as ``facets.from_original``.

A lobbying card names the registrant; what it lobbies for is the tweet-long
summary of its goals, looked up by its Transparency Register id (the item_id
is ``lobby:<id>:<last updated>``) and put on the card as
``facets.machine_summary``, in the reader's language or the goals' own
(``facets.machine_summary_lang``). It is machine-written; the card says so.

A debate's title is the Parliament's own in each of its languages: it takes
the headline's place with no original beside it, there being none.
"""
from __future__ import annotations

import copy
import os
import time
from functools import lru_cache
from typing import Any, Protocol

import httpx
from loguru import logger

from src.domain.feed import FeedItem
from src.services.query_executor import DEFAULT_BASE_URL

#: The 24 EU official languages, the only ones translations exist in.
EU_LANGS = frozenset({
    "bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "ga", "hr",
    "hu", "it", "lt", "lv", "mt", "nl", "pl", "pt", "ro", "sk", "sl", "sv",
})

COHESION_PREFIX = "cohesion:"
LOBBY_PREFIX = "lobby:"
#: fontem-api accepts at most this many keys per list per request.
MAX_KEYS = 500
#: A page waits on this at most; past it the items are shown untranslated.
TIMEOUT_S = 3.0
#: How long a looked-up title (or the absence of one) is reused. Bounds how
#: late a fresh translation shows, and spares the graph the anonymous landing
#: feed, which every visitor loads with the same few hundred items.
CACHE_TTL_S = 600.0
CACHE_MAX = 50_000


def clean_lang(value: str | None) -> str | None:
    """A whitelisted two-letter EU code, or None (``de-AT`` -> ``de``)."""
    if not value or not isinstance(value, str):
        return None
    code = value.strip()[:2].lower()
    return code if code in EU_LANGS else None


#: What a lookup is asked for, by keyword: contract keys, grant ids, the
#: contract keys whose buyer a card names, Transparency Register ids, debate
#: ids.
BUCKETS = ("contracts", "cohesion", "buyers", "lobbyists", "debates")


class TitleTranslator(Protocol):
    async def lookup(self, lang: str, **asked: list[str]) -> dict[str, dict[str, Any]]:
        """Asked by bucket (BUCKETS): ``{"contracts": {key: title},
        "cohesion": {id: title}, "buyers": {contract_key: (name, stored
        name)}, "lobbyists": {id: (summary, its language)}}``, only for what
        has a translation (or, for a lobbyist, a summary)."""


def _title(hit: Any) -> str | None:
    """A contract's or grant's translated title."""
    return hit["title"] if isinstance(hit, dict) and hit.get("title") else None


def _buyer(hit: Any) -> tuple[str, str] | None:
    """A buyer's translated name with the stored name beside it — the stored
    name is what decides whether the card shows this buyer."""
    if isinstance(hit, dict) and hit.get("title") and hit.get("original"):
        return hit["title"], hit["original"]
    return None


def _lobbyist(hit: Any) -> tuple[str, str | None] | None:
    """What a lobby works for, and the language that summary is in."""
    if isinstance(hit, dict) and hit.get("summary"):
        return hit["summary"], hit.get("summary_lang")
    return None


#: How each bucket of a fontem-api answer is read.
_READERS = {"contracts": _title, "cohesion": _title, "buyers": _buyer, "lobbyists": _lobbyist,
            "debates": _title}


def _absorb(body: dict, out: dict[str, dict[str, Any]]) -> None:
    """One fontem-api answer, added to ``out``, bucket by bucket."""
    for bucket, read in _READERS.items():
        for key, hit in (body.get(bucket) or {}).items():
            value = read(hit)
            if value is not None:
                out[bucket][key] = value


class HttpTitleTranslator:
    """Asks fontem-api, through the same internal address the query proxies
    use, and remembers the answers for a while."""

    def __init__(self, base_url: str | None = None, *, ttl: float = CACHE_TTL_S,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        # The same in-cluster address the query proxies are reached at.
        self._base = (base_url or os.environ.get("GMR_API_INTERNAL", DEFAULT_BASE_URL)).rstrip("/")
        self._ttl = ttl
        self._transport = transport  # tests only
        # (lang, bucket, key) -> (expires_at, what was found or None): a
        # title, or for a buyer its (name, stored name).
        self._cache: dict[tuple[str, str, str], tuple[float, Any]] = {}

    def _cached(self, lang: str, bucket: str, keys: list[str], now: float):
        hits, misses = {}, []
        for key in dict.fromkeys(keys):
            entry = self._cache.get((lang, bucket, key))
            if entry and entry[0] > now:
                if entry[1] is not None:
                    hits[key] = entry[1]
            else:
                misses.append(key)
        return hits, misses

    def _remember(self, lang: str, bucket: str, asked: list[str],
                  found: dict[str, Any]) -> None:
        if len(self._cache) > CACHE_MAX:
            self._cache.clear()
        expires = time.monotonic() + self._ttl
        for key in asked:
            self._cache[(lang, bucket, key)] = (expires, found.get(key))

    async def _fetch(self, lang: str, asked: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {bucket: {} for bucket in asked}
        longest = max(len(keys) for keys in asked.values())
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
            for start in range(0, longest, MAX_KEYS):
                resp = await client.post(f"{self._base}/translations/titles", json={
                    "lang": lang,
                    "contract_keys": asked["contracts"][start:start + MAX_KEYS],
                    "cohesion_ids": asked["cohesion"][start:start + MAX_KEYS],
                    "buyer_contract_keys": asked["buyers"][start:start + MAX_KEYS],
                    "lobbyist_ids": asked["lobbyists"][start:start + MAX_KEYS],
                    "debate_ids": asked["debates"][start:start + MAX_KEYS],
                })
                resp.raise_for_status()
                _absorb(resp.json(), out)
        return out

    async def lookup(self, lang: str, **asked: list[str]) -> dict[str, dict[str, Any]]:
        unknown = set(asked) - set(BUCKETS)
        if unknown:
            raise TypeError(f"lookup: unknown buckets {sorted(unknown)}")
        now = time.monotonic()
        asked = {bucket: list(asked.get(bucket) or ()) for bucket in BUCKETS}
        found, misses = {}, {}
        for bucket, keys in asked.items():
            found[bucket], misses[bucket] = self._cached(lang, bucket, keys, now)
        if any(misses.values()):
            try:
                fetched = await self._fetch(lang, misses)
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("title translations unavailable ({}): {}", lang, exc)
                return found
            for bucket in asked:
                self._remember(lang, bucket, misses[bucket], fetched[bucket])
                found[bucket].update(fetched[bucket])
        return found


@lru_cache(maxsize=1)
def shared_translator() -> HttpTitleTranslator:
    """The process's one translator. One, because it holds the cache of
    looked-up titles, which is the point of having it: the landing feed is
    the same few hundred items for every visitor."""
    return HttpTitleTranslator()


def _key(item: FeedItem) -> tuple[str, str] | None:
    """Which title an item shows: (bucket, key), or None for neither."""
    if item.item_id.startswith(COHESION_PREFIX):
        return "cohesion", item.item_id[len(COHESION_PREFIX):]
    if (item.facets or {}).get("kind") == "contract":
        return "contracts", item.item_id
    return None


def _localised(item: FeedItem, bucket: str, translated: str | None) -> FeedItem:
    """One item with its headline swapped for ``translated``, or the item
    itself when there is nothing to swap."""
    facets = item.facets or {}
    original = facets.get("headline") or item.summary
    if not translated or translated == original:
        return item
    out = copy.copy(item)
    # A contract's summary is its title too; a grant's is its programme.
    if bucket == "contracts" and item.summary == original:
        out.summary = translated
    out.facets = {**facets, "headline": translated, "headline_original": original}
    return out


def _buyer_key(item: FeedItem) -> str | None:
    """The contract key a card's buyer is looked up by, or None when the
    item names no buyer (grants, lobbying, a contract without a buyer)."""
    facets = item.facets or {}
    if facets.get("kind") == "contract" and facets.get("from") \
            and not item.item_id.startswith(COHESION_PREFIX):
        return item.item_id
    return None


def _with_buyer(item: FeedItem, buyer: tuple[str, str] | None) -> FeedItem:
    """The item with its buyer named in the reader's language — only when
    the buyer looked up carries the name the card shows."""
    facets = item.facets or {}
    if not buyer:
        return item
    name, original = buyer
    if facets.get("from") != original or name == original:
        return item
    out = copy.copy(item)
    out.facets = {**facets, "from": name, "from_original": original}
    return out


def _lobbyist_id(item: FeedItem) -> str | None:
    """The Transparency Register id a lobbying card is about, or None."""
    if (item.facets or {}).get("kind") == "lobby" and item.item_id.startswith(LOBBY_PREFIX):
        return item.item_id[len(LOBBY_PREFIX):].split(":", 1)[0] or None
    return None


def _with_summary(item: FeedItem, found: tuple[str, str | None] | None) -> FeedItem:
    """The lobbying card with what the lobby works for on it, when known."""
    if not found:
        return item
    summary, summary_lang = found
    out = copy.copy(item)
    out.facets = {**(item.facets or {}), "machine_summary": summary,
                  "machine_summary_lang": summary_lang}
    return out


def _debate_id(item: FeedItem) -> str | None:
    """The debate a card is about, or None."""
    return item.item_id if (item.facets or {}).get("kind") == "debate" else None


def _with_title(item: FeedItem, titles: dict[str, str]) -> FeedItem:
    """A debate's card under its official title in the reader's language;
    any other card as it is."""
    title = titles.get(_debate_id(item) or "")
    if not title:
        return item
    out = copy.copy(item)
    out.summary, out.facets = title, {**(item.facets or {}), "headline": title}
    return out


async def localise(items: list[FeedItem], lang: str | None,
                   translator: TitleTranslator | None) -> list[FeedItem]:
    """The items with their headline in ``lang`` where translated.

    Returns new items; the ones passed in are never changed. A contract's
    ``summary`` is its title too and follows the headline; a grant's is its
    programme and stays. ``title`` (the sentence an Atom reader shows) is
    left alone. A contract's buyer is swapped too, keeping the original as
    ``facets.from_original``; a lobbying card gets ``facets.machine_summary``.
    """
    if not lang or translator is None or not items:
        return items
    keys = [_key(item) for item in items]
    buyer_keys = [_buyer_key(item) for item in items]
    lobby_ids = [_lobbyist_id(item) for item in items]
    wanted: dict[str, list[str]] = {"contracts": [], "cohesion": []}
    for key in filter(None, keys):
        wanted[key[0]].append(key[1])
    buyers = [key for key in buyer_keys if key]
    lobbies = [key for key in lobby_ids if key]
    wanted["debates"] = [key for key in map(_debate_id, items) if key]
    if not any((*wanted.values(), buyers, lobbies)):
        return items
    found = await translator.lookup(lang, contracts=wanted["contracts"],
                                    cohesion=wanted["cohesion"], buyers=buyers,
                                    lobbyists=lobbies, debates=wanted["debates"])
    out = []
    for item, key, buyer_key, lobby_id in zip(items, keys, buyer_keys, lobby_ids):
        if key:
            item = _localised(item, key[0], found.get(key[0], {}).get(key[1]))
        if buyer_key:
            item = _with_buyer(item, found.get("buyers", {}).get(buyer_key))
        if lobby_id:
            item = _with_summary(item, found.get("lobbyists", {}).get(lobby_id))
        out.append(_with_title(item, found.get("debates", {})))
    return out

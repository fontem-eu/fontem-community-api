"""Achievements: the things a person has done on the platform, kept as badges.

They exist to show a newcomer what there is to do here. The first eight
make the "Getting started" checklist, in order; the rest are badges for
going further. What each one says is the web client's business (one line
per code, in every language) — the server only knows codes.

Most are awarded where the thing happens, by the service that does it.
Two are about looking around rather than making anything — a search, the
Atlas — and nothing server-side sees those, so the client reports them
itself (``CLIENT_REPORTED``). Nothing rides on a badge, so trusting the
client with those two costs nothing.

Most badges are private: that someone asked the assistant a question, or
follows a topic, is nobody else's business. The ones on a public profile
(``PUBLIC``) are things the public could already see — a published story,
a post in a discussion, a reader's flower.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

#: The checklist, in the order a newcomer meets them.
GETTING_STARTED = (
    "searched",
    "explored_map",
    "asked_assistant",
    "followed_tag",
    "first_story",
    "studio_query",
    "first_post",
    "published_story",
)

#: Badges past the checklist.
FURTHER = (
    "studio_chart",
    "briefing_watch",
    "profile_complete",
    "flower_received",
)

CODES = GETTING_STARTED + FURTHER

CLIENT_REPORTED = frozenset({"searched", "explored_map"})

PUBLIC = frozenset({"published_story", "first_post", "flower_received"})

#: The guided tours, and how one ended. A tour seen on any device is not
#: offered again on another; "Replay tours" forgets them all.
TOURS = ("welcome", "account", "story")
TOUR_STATUSES = ("done", "skipped")


@dataclass
class Achievement:
    user_id: str
    code: str
    awarded_at: datetime | None = None
    #: What earned it, when that is one thing: the story, the post.
    ref: str | None = None

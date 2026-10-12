"""Discussions: threads people start on an entity, and the posts inside them.

A discussion belongs to one thing on the platform — a data story, a company,
an authority, a lobbyist, a contract or a grant — named by ``entity_type`` and
the id that thing has in its own system. Its opening post carries the title
and the first words; every later post is a comment, optionally replying to
another comment (one level deep: a reply to a reply joins its parent).

Every post is checked before anyone else can read it. ``status`` is where it
stands:

  pending    written, waiting for the moderation check
  published  visible to everyone
  held       waiting for a moderator (the check was unsure, the check kept
             failing, enough people reported it, or the author appealed)
  blocked    rejected; the author sees why and may appeal once
  removed    taken down by its author or a moderator

A discussion's own status is its opening post's.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

ENTITY_TYPES = ("story", "company", "authority", "lobbyist", "contract", "grant")
STATUSES = ("pending", "published", "held", "blocked", "removed")

MAX_TITLE = 200
MAX_BODY = 5000
MAX_APPEAL = 1000


@dataclass
class Discussion:  # pylint: disable=too-many-instance-attributes
    id: str = ""
    entity_type: str = ""
    entity_id: str = ""
    entity_label: str = ""
    title: str = ""
    author_id: str = ""
    status: str = "pending"
    voice_count: int = 0
    comment_count: int = 0
    last_activity_at: datetime | None = None
    created_at: datetime | None = None
    # Read-side, filled in by the repository's joins.
    author_name: str = ""
    excerpt: str = ""
    voiced: bool = False


@dataclass
class Post:  # pylint: disable=too-many-instance-attributes
    id: str = ""
    discussion_id: str = ""
    author_id: str = ""
    body_md: str = ""
    is_opening: bool = False
    reply_to: str | None = None
    status: str = "pending"
    #: The check's answer: verdict, categories, reason, model, ms — plus
    #: ``error`` while it keeps failing. Shown to the author when blocked.
    moderation: dict = field(default_factory=dict)
    attempts: int = 0
    blocked_at: datetime | None = None
    decided_by: str | None = None
    appeal: str | None = None
    appealed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # Read-side, filled in by the repository's joins.
    author_name: str = ""
    open_reports: int = 0


PHOTO_STATUSES = ("pending", "approved", "rejected", "removed")
MAX_PHOTOS_PER_POST = 5
MAX_PHOTOS_PER_DAY = 20
MAX_CAPTION = 200


@dataclass
class Photo:  # pylint: disable=too-many-instance-attributes
    """A photo on a post — the works on a contract, a site, a document.

    The moderation model reads text only, so every photo waits for a person:
    ``pending`` until a moderator approves or rejects it. Until then only its
    author and the moderators can see it.
    """
    id: str = ""
    post_id: str = ""
    author_id: str = ""
    storage_key: str = ""
    content_type: str = ""
    bytes: int = 0
    caption: str = ""
    status: str = "pending"
    decided_by: str | None = None
    decided_at: datetime | None = None
    reason: str = ""
    created_at: datetime | None = None

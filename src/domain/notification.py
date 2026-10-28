"""Notifications: something happened that a person asked, by taking part, to hear about.

The first kind is a discussion post. Its reasons, strongest first — a
recipient is told once per post, for the strongest reason that applies:

* ``reply_to_you`` — somebody answered your comment;
* ``your_discussion`` — a comment in a discussion you started;
* ``joined_discussion`` — a comment in a discussion you commented in;
* ``following`` — a comment in a discussion you follow;
* ``story_discussion`` — a new discussion on a data story you own or edit.

The thread reasons go to the thread's followers only: starting or commenting
follows a discussion, and unfollowing is how a person says "enough".

Stored generically — a subject (the discussion) and an object (the post)
plus a small ``data`` dict for display — so the next kind needs no new
table, only a reason and a line of copy in the bell.

The second kind is an ``achievement``: a badge the person just earned
(src/domain/achievement.py). Its subject is the person, its object the
badge's code, so it can be had once.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

KINDS = ("discussion_post", "achievement")

REASONS = ("reply_to_you", "your_discussion", "joined_discussion", "following",
           "story_discussion")


@dataclass
# pylint: disable-next=too-many-instance-attributes
class Notification:
    user_id: str = ""
    kind: str = "discussion_post"
    reason: str = ""
    subject_type: str = "discussion"
    subject_id: str = ""
    object_id: str = ""
    actor_id: str | None = None
    #: Display fields captured when it was made: the discussion's title, what
    #: it is about, a line of the post. The post itself is re-read on open.
    data: dict = field(default_factory=dict)
    id: str | None = None
    created_at: datetime | None = None
    read_at: datetime | None = None

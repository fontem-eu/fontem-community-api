"""Live changes: what changed, for whom, and who has looked since.

A browser keeps one stream open (GET /live) and is told when something it
can see changed — a Data Studio query the assistant rewrote, a story a
co-author published — so it can fetch the new state instead of waiting for
a reload. The event says *that* something changed and where; the content
is always re-read through the ordinary endpoints, which check access.

Three records:

* ``LiveEvent`` — one change, in an append-only log the stream reads and
  a reconnecting browser replays from (``seq`` is the SSE event id). Kept
  for a fortnight; a browser that was away longer just reloads what it
  shows.
* ``EntityChange`` — the latest change to each entity. "Unseen" is
  computed from it, so it outlives the log.
* a seen mark per (user, entity): the change the user had seen when they
  last opened it.

The audience — the users an event may be shown to — is worked out when the
change is made, by the service that made it, from the same sources its
access policy reads (owner, investigation members, grants). The stream
then never has to ask the database who may see what.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

#: What an event belongs to: the thing whose access decides who hears of it.
#: A query belongs to its project; a discussion's notifications to the
#: discussion; a user's own bookkeeping (notifications read) to the user.
TOPIC_TYPES = ("data_project", "story", "discussion", "user")

#: What changed. Children name themselves so a view can update one row.
ENTITY_TYPES = ("data_project", "data_query", "data_plot", "story", "notification",
                "achievement")

#: The entities that carry an "unseen" mark. Notifications have read state
#: of their own, so they are streamed but not tracked as changes.
TRACKED_TYPES = ("data_project", "data_query", "data_plot", "story")

ACTIONS = ("created", "updated", "deleted")

#: Which part of a story changed. A story's published text moves on a
#: merge; its title and abstract on a metadata save; translations on their
#: own. The editor treats them differently.
STORY_PARTS = ("content", "meta", "translation")


@dataclass
# One row of the log carries this much; splitting it would only move it.
# pylint: disable-next=too-many-instance-attributes
class LiveEvent:
    topic_type: str = ""
    topic_id: str = ""
    entity_type: str = ""
    entity_id: str = ""
    action: str = ""
    part: str | None = None
    #: The person on whose behalf the change was made, and whether they made
    #: it themselves or the assistant did ("user" | "agent").
    actor_id: str | None = None
    actor_kind: str = "user"
    #: The browser tab that made it, so that tab can ignore its own echo.
    client_id: str | None = None
    audience: list[str] = field(default_factory=list)
    seq: int | None = None
    created_at: datetime | None = None

    def wire(self) -> dict:
        """What a browser is sent: no audience — that is for the server."""
        return {
            "seq": self.seq, "topic_type": self.topic_type, "topic_id": self.topic_id,
            "entity_type": self.entity_type, "entity_id": self.entity_id,
            "action": self.action, "part": self.part,
            "actor_id": self.actor_id, "actor_kind": self.actor_kind,
            "client_id": self.client_id,
            "at": self.created_at.isoformat() if self.created_at else None,
        }


@dataclass
# pylint: disable-next=too-many-instance-attributes
class EntityChange:
    """The latest change to one entity."""
    entity_type: str = ""
    entity_id: str = ""
    topic_type: str = ""
    topic_id: str = ""
    seq: int = 0
    actor_id: str | None = None
    actor_kind: str = "user"
    audience: list[str] = field(default_factory=list)
    changed_at: datetime | None = None

    def unseen_by(self, user_id: str, seen_seq: int) -> bool:
        """Changed since ``user_id`` last looked, by somebody other than them.

        The assistant acting for a user is "somebody other": a query it
        rewrote while they were away is exactly what the mark is for. What
        the user did with their own hands they have seen.
        """
        if self.seq <= seen_seq:
            return False
        return self.actor_kind == "agent" or self.actor_id != user_id

    def wire(self) -> dict:
        return {
            "entity_type": self.entity_type, "entity_id": self.entity_id,
            "topic_type": self.topic_type, "topic_id": self.topic_id,
            "seq": self.seq, "actor_id": self.actor_id, "actor_kind": self.actor_kind,
            "at": self.changed_at.isoformat() if self.changed_at else None,
        }

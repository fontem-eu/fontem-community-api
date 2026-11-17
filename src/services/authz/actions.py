"""The action catalog.

Every authorisation check names an action from this enum. Adding a
new platform capability means adding a new action here and a policy
clause in :mod:`policy`. The convention is ``namespace:verb`` so an
audit-log query for "all moderation activity" is just ``WHERE action
LIKE 'moderation:%'``.

The string values are stable — they end up in the ``authz_audit``
table and in audit reports. Renaming an action is a data-migration
event; renaming the enum member is fine.
"""
from __future__ import annotations

from enum import StrEnum


class Action(StrEnum):
    # ── Self-service on the caller's own account ────────────
    USERS_READ_SELF = "users:read_self"
    USERS_DELETE_SELF = "users:delete_self"
    USERS_READ_PUBLIC = "users:read_public"  # public projection of any user

    # ── Stories / reports ─────────────────────────────────────
    STORIES_CREATE = "stories:create"
    STORIES_READ = "stories:read"
    STORIES_EDIT = "stories:edit"           # body / sections — editor grant
    # Metadata changes (title / abstract / visibility) stay owner-only:
    # flipping a story to public is a content-disclosure decision that
    # shouldn't ride on a collaborator's editor seat.
    STORIES_EDIT_META = "stories:edit_meta"
    STORIES_DELETE = "stories:delete"
    STORIES_SHARE = "stories:share"           # manage collaborator grants
    STORIES_UPLOAD = "stories:upload"          # add an attachment
    STORIES_SET_TAGS = "stories:set_tags"
    STORIES_LOCK_SECTION = "stories:lock_section"

    # ── Groups ─────────────────────────────────────────────────
    # Two layers: creating a group is a global capability gated by
    # trust level (no group exists yet so there's no owner check);
    # everything else is gated by ownership of the specific group.
    GROUPS_CREATE = "groups:create"
    GROUPS_READ = "groups:read"               # see name/description
    GROUPS_READ_MEMBERS = "groups:read_members"
    GROUPS_MANAGE_MEMBERS = "groups:manage_members"
    GROUPS_DELETE = "groups:delete"

    # ── Investigations ────────────────────────────────────────
    # Aggregating workspace. READ is member-only; the cap-gated verbs
    # map to the investigation_members capability flags; DELETE is
    # owner-only. Owner invariants (>=1 owner, can't touch another
    # owner) are enforced in the service, not the policy.
    INVESTIGATIONS_CREATE = "investigations:create"
    INVESTIGATIONS_READ = "investigations:read"
    INVESTIGATIONS_EDIT_META = "investigations:edit_meta"
    INVESTIGATIONS_DELETE = "investigations:delete"
    INVESTIGATIONS_MANAGE_MEMBERS = "investigations:manage_members"
    INVESTIGATIONS_ADD_STORY = "investigations:add_story"
    INVESTIGATIONS_REMOVE_STORY = "investigations:remove_story"
    INVESTIGATIONS_ADD_VIZ = "investigations:add_viz"
    INVESTIGATIONS_REMOVE_VIZ = "investigations:remove_viz"
    INVESTIGATIONS_ADD_DATA_PROJECT = "investigations:add_data_project"
    INVESTIGATIONS_REMOVE_DATA_PROJECT = "investigations:remove_data_project"

    # ── Dossiers ──────────────────────────────────────────────
    # Thin tree-of-articles. Owned by the creator; all mutations are
    # owner-gated (M3 = personal dossiers). Adding/removing an article
    # structures it — the article keeps its own report_access permissions.
    DOSSIERS_CREATE = "dossiers:create"
    DOSSIERS_READ = "dossiers:read"
    DOSSIERS_EDIT = "dossiers:edit"
    DOSSIERS_DELETE = "dossiers:delete"
    DOSSIERS_ADD_ARTICLE = "dossiers:add_article"
    DOSSIERS_REMOVE_ARTICLE = "dossiers:remove_article"
    DOSSIERS_SHARE = "dossiers:share"

    # ── Visualizations ────────────────────────────────────────
    # Server-side saved viz (the pocket's successor). Owned by the creator;
    # attaching/detaching to an investigation reuses INVESTIGATIONS_ADD_VIZ /
    # REMOVE_VIZ (the contributor roleability).
    VISUALIZATIONS_CREATE = "visualizations:create"
    VISUALIZATIONS_READ = "visualizations:read"
    VISUALIZATIONS_EDIT = "visualizations:edit"
    VISUALIZATIONS_DELETE = "visualizations:delete"
    VISUALIZATIONS_SHARE = "visualizations:share"

    # ── Data Studio projects ──────────────────────────────────
    # Server-side saved query/plot recipes. Owned by the creator; attaching to
    # an investigation lets its members inherit access (viewer→read,
    # contributor→edit, owner→own) exactly like visualizations. EDIT covers the
    # project's queries + plots (sub-resources); DELETE is the whole project.
    DATA_PROJECTS_CREATE = "data_projects:create"
    DATA_PROJECTS_READ = "data_projects:read"
    DATA_PROJECTS_EDIT = "data_projects:edit"
    DATA_PROJECTS_DELETE = "data_projects:delete"
    DATA_PROJECTS_SHARE = "data_projects:share"

    # ── Issues + comments ─────────────────────────────────────
    ISSUES_CREATE = "issues:create"
    ISSUES_READ = "issues:read"
    ISSUES_COMMENT = "issues:comment"
    ISSUES_VOTE = "issues:vote"
    ISSUES_SET_STATUS = "issues:set_status"

    # ── Discussions ───────────────────────────────────────────
    # Threads on an entity and the posts in them. Reading needs no action:
    # published posts are public, and what else a reader may see (their own
    # pending or blocked posts) is decided in DiscussionService.
    DISCUSSIONS_POST = "discussions:post"         # start a thread, comment
    DISCUSSIONS_VOICE = "discussions:voice"       # give a thread a voice
    DISCUSSIONS_REPORT = "discussions:report"     # report a post
    DISCUSSIONS_APPEAL = "discussions:appeal"     # appeal a blocked post
    DISCUSSIONS_MODERATE = "discussions:moderate"  # the held queue, decisions

    # ── Structured answers (src/ask) ──────────────────────────
    # Reading, asking and acting on one's own answers is decided in
    # src/ask/answers.py; this is the administrators' power over all of
    # them: revise, remove, restore, delete, see what the check held.
    ANSWERS_MODERATE = "answers:moderate"

    # ── Moderation ────────────────────────────────────────────
    FLAGS_CREATE = "flags:create"
    FLAGS_READ_QUEUE = "flags:read_queue"
    FLAGS_RESOLVE = "flags:resolve"
    SANCTIONS_CREATE = "sanctions:create"
    # Bans get a separate action because banning is admin-only while
    # other sanction types (mute/suspend/warning) are moderator-level.
    # Keeping the split in the catalog means the policy table answers
    # "what does it take to ban?" in one grep.
    SANCTIONS_BAN = "sanctions:ban"
    SANCTIONS_REVOKE = "sanctions:revoke"
    MODERATION_READ_LOG = "moderation:read_log"

    # ── Tags ──────────────────────────────────────────────────
    TAGS_FOLLOW = "tags:follow"

    # ── Flowers (clap) ────────────────────────────────────────
    FLOWERS_GIVE = "flowers:give"

    # ── Feed-query catalogue ──────────────────────────────────
    # Editorially-curated named queries and the groups they sit in — the
    # substrate for the notable-events feed. Admin-only to write: a named
    # query is platform content that ends up published to every visitor,
    # and a bad one gets executed on a schedule for every subscriber.
    # Reading the catalogue is public (it is the feed picker).
    FEEDS_MANAGE_QUERIES = "feeds:manage_queries"
    FEEDS_MANAGE_GROUPS = "feeds:manage_groups"
    FEEDS_READ_CATALOG = "feeds:read_catalog"

    # ── Administration ────────────────────────────────────────
    # Platform-wide views of accounts. Each is its own action and admin
    # only: what they expose — every user's email, sign-ins and activity —
    # is nobody's to see by virtue of a broader role such as moderator.
    ADMIN_USERS_LIST = "admin:users_list"
    # Everything anyone asked the assistant and everything it said, signed in or
    # not: the platform answers for the assistant's words, so administrators
    # review them. Not moderators, for the reason the directory is not theirs.
    ADMIN_AI_AUDIT = "admin:ai_audit"

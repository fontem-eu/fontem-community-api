# Every table's ORM model in one module: tests/integration builds the schema
# from this metadata, and the foreign keys between tables read best together.
# pylint: disable=too-many-lines
from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Boolean,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_uuid() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class UserModel(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    trust_level: Mapped[str] = mapped_column(Text, nullable=False, default="new_user")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    failed_login_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    locked_until: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    email_verified_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    # Stamped by every successful sign-in (auth._issue_session); see
    # migration 026 for why this is its own column and has no backfill.
    last_login_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    roles: Mapped[list[UserRoleModel]] = relationship(
        "UserRoleModel", back_populates="user", cascade="all, delete-orphan"
    )


class UserRoleModel(Base):
    __tablename__ = "user_roles"
    __table_args__ = (PrimaryKeyConstraint("user_id", "role"),)

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    role: Mapped[str] = mapped_column(Text, nullable=False)

    user: Mapped[UserModel] = relationship("UserModel", back_populates="roles")


class GroupModel(Base):
    __tablename__ = "groups"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Anchors the authz policy: the creator gets owner-tier rights on
    # the group (manage members, delete). Nullable for legacy rows
    # that pre-date the authz service — the policy treats null-owner
    # rows as admin-only. ondelete=SET NULL so removing a user
    # doesn't cascade-delete every group they made.
    created_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )

    members: Mapped[list[GroupMemberModel]] = relationship(
        "GroupMemberModel", back_populates="group", cascade="all, delete-orphan"
    )


class GroupMemberModel(Base):
    __tablename__ = "group_members"
    __table_args__ = (PrimaryKeyConstraint("group_id", "user_id"),)

    group_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("groups.id"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )

    group: Mapped[GroupModel] = relationship("GroupModel", back_populates="members")


class ReportModel(Base):
    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    abstract: Mapped[str | None] = mapped_column(Text, nullable=True)
    visibility: Mapped[str] = mapped_column(Text, nullable=False, default="private")
    nuts_region: Mapped[str] = mapped_column(Text, nullable=False, default="")
    parent_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    dossier_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("dossiers.id", ondelete="SET NULL"), nullable=True
    )
    # A loose article can be linked straight to an investigation (M4), without
    # going through a dossier. SET NULL so deleting the investigation orphans it.
    investigation_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("investigations.id", ondelete="SET NULL"), nullable=True
    )
    language: Mapped[str] = mapped_column(Text, nullable=False, default="en")
    content_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # The story's cover (migration 045): an /uploads/ reference, or none.
    cover_image: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    sections: Mapped[list[SectionModel]] = relationship(
        "SectionModel", back_populates="report", cascade="all, delete-orphan"
    )
    access_grants: Mapped[list[ReportAccessModel]] = relationship(
        "ReportAccessModel", back_populates="report", cascade="all, delete-orphan"
    )


class ReportAccessModel(Base):
    __tablename__ = "report_access"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=True
    )
    group_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("groups.id"), nullable=True
    )
    level: Mapped[str] = mapped_column(Text, nullable=False, default="viewer")

    report: Mapped[ReportModel] = relationship("ReportModel", back_populates="access_grants")


class ReportTranslationModel(Base):
    __tablename__ = "report_translations"
    __table_args__ = (UniqueConstraint("report_id", "lang", name="uq_report_translation_lang"),)

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    lang: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    abstract: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class DocRevisionModel(Base):
    """An immutable snapshot of an article's document.

    Snapshots rather than stored deltas, deliberately: reading the current
    text is then one row instead of a fold over history, and a single bad
    delta cannot poison everything after it. Git works the same way — its
    object store holds whole snapshots and computes diffs on demand; delta
    compression only appears later, inside packfiles. At ~4 kB a revision,
    the space this trades away is a rounding error.
    """

    __tablename__ = "doc_revisions"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    parent_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("doc_revisions.id", ondelete="SET NULL"), nullable=True
    )
    content_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    # Nullable because backfilled history predates knowing who wrote it.
    author_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    author_kind: Mapped[str] = mapped_column(Text, nullable=False, default="human")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )

    __table_args__ = (
        Index("ix_doc_revisions_report_created", "report_id", "created_at"),
    )


class DocBranchModel(Base):
    """Where a branch currently points.

    ``owner_id`` NULL is main. Postgres will not put a NULL in a primary
    key, so the one-main-per-article and one-draft-per-editor rules are
    enforced by two partial unique indexes instead of a composite key.
    """

    __tablename__ = "doc_branches"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    owner_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    head_revision_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("doc_revisions.id"), nullable=False
    )
    base_revision_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("doc_revisions.id"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (
        Index("uq_doc_branches_main", "report_id",
              unique=True, postgresql_where=text("owner_id IS NULL")),
        Index("uq_doc_branches_draft", "report_id", "owner_id",
              unique=True, postgresql_where=text("owner_id IS NOT NULL")),
    )


class ReviewModel(Base):
    """A review of an article, in one of two kinds.

    ``change``: a draft proposed as the published text — read as a diff,
    merged when it is right. ``article``: one version read end to end and
    commented on, with nothing to merge.

    One table because it is one workflow with one difference. Two would
    have meant two comment tables, two reviewer tables and two "my
    reviews" queries.
    """

    __tablename__ = "reviews"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False, default="change")
    author_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: What is under review: a draft head for a change, the version being
    #: read for an article review.
    source_head: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("doc_revisions.id"), nullable=False
    )
    #: What it would be merged into. An article review has nothing to
    #: merge, so it has no base.
    target_base: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("doc_revisions.id"), nullable=True
    )
    state: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
    merged_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    merged_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    merged_revision_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("doc_revisions.id"), nullable=True
    )
    #: Recorded, not forbidden: an author may merge their own change, and
    #: the article's history says that nobody else read it.
    self_merged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        CheckConstraint("kind IN ('change', 'article')", name="ck_reviews_kind"),
        CheckConstraint("state IN ('open', 'merged', 'closed', 'completed')",
                        name="ck_reviews_state"),
        Index("ix_reviews_report_state", "report_id", "state"),
        Index("ix_reviews_author", "author_id"),
        Index("uq_reviews_open_change", "report_id", "author_id", unique=True,
              postgresql_where=text("state = 'open' AND kind = 'change'")),
    )


class ReviewReviewerModel(Base):
    """Somebody invited to read a review."""

    __tablename__ = "review_reviewers"

    review_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reviews.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    invited_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    invited_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )

    __table_args__ = (Index("ix_review_reviewers_user", "user_id"),)


class ReviewCommentModel(Base):
    """A comment, anchored to a block rather than a line, so it survives
    edits elsewhere in the document."""

    __tablename__ = "review_comments"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    review_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reviews.id", ondelete="CASCADE"),
        nullable=False,
    )
    author_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    anchor: Mapped[str | None] = mapped_column(Text, nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )

    __table_args__ = (Index("ix_review_comments_review", "review_id"),)


class SectionModel(Base):
    __tablename__ = "sections"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    lock_holder: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=True
    )
    lock_expires: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    report: Mapped[ReportModel] = relationship("ReportModel", back_populates="sections")
    versions: Mapped[list[SectionVersionModel]] = relationship(
        "SectionVersionModel", back_populates="section", cascade="all, delete-orphan"
    )


class SectionVersionModel(Base):
    __tablename__ = "section_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    section_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("sections.id", ondelete="CASCADE"), nullable=False
    )
    content_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    saved_by: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    saved_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )

    section: Mapped[SectionModel] = relationship("SectionModel", back_populates="versions")


class IssueModel(Base):
    __tablename__ = "issues"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    body_md: Mapped[str] = mapped_column(Text, nullable=False, default="")
    issue_type: Mapped[str] = mapped_column(Text, nullable=False, default="other")
    entity_type: Mapped[str] = mapped_column(Text, nullable=False, default="")
    entity_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    created_by: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class CommentModel(Base):
    __tablename__ = "comments"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    parent_type: Mapped[str] = mapped_column(Text, nullable=False, default="")
    parent_id: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=False)
    body_md: Mapped[str] = mapped_column(Text, nullable=False, default="")
    author_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class IssueVoteModel(Base):
    __tablename__ = "issue_votes"
    __table_args__ = (PrimaryKeyConstraint("issue_id", "user_id"),)

    issue_id: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=False)
    user_id: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=False)
    direction: Mapped[str] = mapped_column(Text, nullable=False)


class FlagModel(Base):
    __tablename__ = "flags"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    target_type: Mapped[str] = mapped_column(Text, nullable=False, default="")
    target_id: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="other")
    details: Mapped[str] = mapped_column(Text, nullable=False, default="")
    flagged_by: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class SanctionModel(Base):
    __tablename__ = "sanctions"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    type: Mapped[str] = mapped_column(Text, nullable=False, default="warning")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    starts_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    applied_by: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    lifted_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class ModerationLogModel(Base):
    __tablename__ = "moderation_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    actor_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


# ── Discussions ──────────────────────────────────────────────
#
# Threads on an entity, the posts inside them, and the "voices" people give
# a thread. Deleting an account deletes its threads (with every post in
# them), its posts and its voices: the cascade does it, so the account
# deletion in routers/users.py needs no statement of its own here.
#
# Counts are not stored. A thread's voices and comments are counted when
# read — a handful of index lookups per page — so nothing can drift when an
# account and everything it touched disappears in one cascade.


class DiscussionModel(Base):
    __tablename__ = "discussions"
    __table_args__ = (
        Index("ix_discussions_entity", "entity_type", "entity_id", "status",
              text("last_activity_at DESC")),
        Index("ix_discussions_recent", "status", text("last_activity_at DESC")),
        Index("ix_discussions_author", "author_id"),
        CheckConstraint(
            "entity_type IN ('story', 'company', 'authority', 'lobbyist', 'contract', 'grant')",
            name="ck_discussions_entity_type"),
        CheckConstraint(
            "status IN ('pending', 'published', 'held', 'blocked', 'removed')",
            name="ck_discussions_status"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    entity_label: Mapped[str] = mapped_column(Text, nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    author_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    last_activity_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class DiscussionPostModel(Base):
    __tablename__ = "discussion_posts"
    __table_args__ = (
        Index("ix_discussion_posts_thread", "discussion_id", "created_at"),
        Index("ix_discussion_posts_author", "author_id", "created_at"),
        # The moderation worker's queue: only pending rows, oldest first.
        Index("ix_discussion_posts_pending", "next_attempt_at",
              postgresql_where=text("status = 'pending'")),
        Index("ix_discussion_posts_held", "created_at",
              postgresql_where=text("status = 'held'")),
        CheckConstraint(
            "status IN ('pending', 'published', 'held', 'blocked', 'removed')",
            name="ck_discussion_posts_status"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    discussion_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("discussions.id", ondelete="CASCADE"), nullable=False
    )
    author_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    body_md: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_opening: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reply_to: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("discussion_posts.id", ondelete="CASCADE"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    moderation: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    blocked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    appeal: Mapped[str | None] = mapped_column(Text, nullable=True)
    appealed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class DiscussionPhotoModel(Base):
    """A photo on a discussion post. Every one waits for a moderator."""
    __tablename__ = "discussion_photos"
    __table_args__ = (
        Index("ix_discussion_photos_post", "post_id"),
        Index("ix_discussion_photos_author", "author_id", "created_at"),
        Index("ix_discussion_photos_pending", "created_at",
              postgresql_where=text("status = 'pending'")),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'removed')",
            name="ck_discussion_photos_status"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    post_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("discussion_posts.id", ondelete="CASCADE"),
        nullable=False,
    )
    author_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    caption: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    decided_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class DiscussionVoiceModel(Base):
    __tablename__ = "discussion_voices"
    __table_args__ = (PrimaryKeyConstraint("discussion_id", "user_id"),)

    discussion_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("discussions.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class DiscussionFollowModel(Base):
    """A reader following a discussion; ``last_seen_at`` is when they last
    opened it, so their list can say what is new since."""
    __tablename__ = "discussion_follows"
    __table_args__ = (
        PrimaryKeyConstraint("discussion_id", "user_id"),
        Index("ix_discussion_follows_user", "user_id"),
    )

    discussion_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("discussions.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class DiscussionReportModel(Base):
    """A reader's report of a post. One per reader per post."""
    __tablename__ = "discussion_reports"
    __table_args__ = (PrimaryKeyConstraint("post_id", "user_id"),)

    post_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("discussion_posts.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="other")
    details: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Set when a moderator has looked at the post since this report.
    resolved_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class ConversationModel(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=_new_uuid
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    messages: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


# ── Tags: per-story association + per-user follow list ────────
# Tags are slugs (lowercase, [a-z0-9-]); the alembic migration
# enforces this at the DB level via a CHECK constraint and the
# service layer pre-normalises before insert.

class StoryTagModel(Base):
    __tablename__ = "story_tags"

    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("reports.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


class UserFollowedTagModel(Base):
    __tablename__ = "user_followed_tags"

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag: Mapped[str] = mapped_column(Text, primary_key=True)
    followed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


# ── user_achievements / user_tours ───────────────────────────
# Badges a user has earned, and the guided tours they have been through.
# See src/domain/achievement.py. Both go with the user (ON DELETE CASCADE).

class UserAchievementModel(Base):
    __tablename__ = "user_achievements"

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    awarded_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    ref: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserTourModel(Base):
    __tablename__ = "user_tours"

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tour: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )


# ── flowers_given ────────────────────────────────────────────
# Medium-style clap. One row per (user, story) holding the count of
# flowers that user has given to that story. The service layer caps
# the count at MAX_FLOWERS_PER_USER (50) per row; the CHECK constraint
# in the alembic migration mirrors that cap at the DB level.
#
# Unique by (user_id, report_id) — composite PK is the obvious choice
# for an aggregate that's read both ways (mine for the signed-in user,
# total via SUM(count) across the report).

class FlowerGivenModel(Base):
    __tablename__ = "flowers_given"
    # Prod ships via create_all (no alembic in this repo's prod path),
    # so the CHECK + report_id index live here too — not just in
    # migration 004 — otherwise the cap's DB backstop and the
    # SUM(count) hot-path index never reach prod.
    __table_args__ = (
        CheckConstraint(
            "count >= 0 AND count <= 50",
            name="flowers_given_count_check",
        ),
        Index("ix_flowers_given_report_id", "report_id"),
    )

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    report_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("reports.id", ondelete="CASCADE"),
        primary_key=True,
    )
    count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False,
        default=_utcnow, onupdate=_utcnow,
    )


# ── authz_audit ──────────────────────────────────────────
# Central record of every authorization decision the
# AuthorizationService makes. See src/services/authz/audit.py for the
# write path. ``user_id`` intentionally NOT a FK so the row survives
# user deletion (an audit trail that gets deleted with the actor is
# useless). Plain-text ``action`` (not an enum) so adding a new Action
# doesn't require an ALTER TYPE on a hot table.

class AuthzAuditModel(Base):
    __tablename__ = "authz_audit"
    __table_args__ = (
        Index("ix_authz_audit_user_timestamp", "user_id", "timestamp"),
        Index("ix_authz_audit_action_timestamp", "action", "timestamp"),
    )

    id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=_new_uuid,
    )
    timestamp: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    user_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), nullable=True,
    )
    action: Mapped[str] = mapped_column(Text, nullable=False)
    resource_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    resource_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), nullable=True,
    )
    allowed: Mapped[bool] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)

class RefreshTokenFamilyModel(Base):
    """A *family* is one continuous chain of refresh tokens that belong
    to the same login session — created once at login, rotated on every
    refresh, killed on logout or refresh-token-reuse detection.

    The novel security property the family enables: if an attacker ever
    replays a stolen refresh token, the next legitimate refresh on the
    same family finds the chain already advanced and revokes the entire
    family. Pre-launch this protects against the "stolen JWT was used
    for a month" class of bug that the 2026-06-11 review (#6) flagged.

    Cleanup: rows are kept past ``revoked_at`` for forensics; a periodic
    job (out of scope here) can DELETE families whose ``expires_at`` is
    in the past. Until that ships, prune by hand if pg disk pressure
    forces it.
    """

    __tablename__ = "refresh_token_families"

    id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=_new_uuid,
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    # SHA-256 hash of the current refresh token's secret. Plaintext is
    # NEVER stored — a DB dump shouldn't hand attackers live sessions.
    current_token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    #: What `current_token_hash` was before the last rotation.
    #:
    #: Two jobs, told apart by `rotated_at`: inside the grace window a hit
    #: here is a second tab refreshing a moment late, and is answered
    #: normally; outside it, a hit is a replayed token and the family is
    #: revoked. Null until a family has rotated at least once.
    previous_token_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When the *current* token was minted. Combined with the per-family
    # TTL window this gives us "if no refresh in 14 days, expire."
    rotated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False,
    )
    # Non-null = family killed. Either user logout, reuse detection, or
    # "sign out everywhere." Once set, no further refresh succeeds.
    revoked_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True,
    )
    revoked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Loose forensic fingerprints — SHA-256 hashes so a DB leak doesn't
    # surface raw IPs. Help answer "did this family come from the same
    # browser as that one?" without storing PII.
    created_user_agent_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_ip_hash: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_refresh_token_families_user_id", "user_id"),
        # Hash lookup is the per-refresh hot path; without this every
        # refresh would be a sequential scan.
        Index(
            "ix_refresh_token_families_current_token_hash",
            "current_token_hash",
        ),
    )

class AuthTokenModel(Base):
    """Single-use, hashed tokens for email verification + password reset.

    One table, two purposes (``purpose`` column) so the verification
    and reset flows share the same single-use + expiry + hash
    machinery. Plaintext tokens are NEVER stored — only their SHA-256
    hash, so a DB dump can't be replayed into account takeover.

    ``consumed_at`` non-null = spent. A token is valid iff it exists,
    matches the offered hash, hasn't been consumed, and hasn't
    expired. The index on ``token_hash`` makes the consume path a
    single PK-equivalent lookup.
    """

    __tablename__ = "auth_tokens"

    id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), primary_key=True, default=_new_uuid,
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    # 'verify_email' | 'password_reset'
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False,
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )

    __table_args__ = (
        Index("ix_auth_tokens_token_hash", "token_hash"),
        Index("ix_auth_tokens_user_id_purpose", "user_id", "purpose"),
    )



# ── Investigations ───────────────────────────────────────────
# Aggregating workspace (M1). Ships via create_all (no alembic in this
# repo's prod path — same as the other models here). Membership is
# capability flags, not a linear role; created_by is the founding owner.

class InvestigationModel(Base):
    __tablename__ = "investigations"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # SET NULL (not CASCADE) so deleting a user doesn't wipe investigations
    # they founded — mirrors GroupModel.created_by.
    created_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    members: Mapped[list[InvestigationMemberModel]] = relationship(
        "InvestigationMemberModel",
        back_populates="investigation",
        cascade="all, delete-orphan",
    )


class InvestigationMemberModel(Base):
    __tablename__ = "investigation_members"
    __table_args__ = (
        PrimaryKeyConstraint("investigation_id", "user_id"),
        # "My investigations" filters on user_id; the primary key leads with
        # investigation_id and cannot serve it.
        Index("ix_investigation_members_user", "user_id"),
    )

    investigation_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("investigations.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(Text, nullable=False, default="viewer")

    investigation: Mapped[InvestigationModel] = relationship(
        "InvestigationModel", back_populates="members"
    )


# ── Dossiers ─────────────────────────────────────────────────
# Thin tree-of-articles structuring construct (M3). Articles point at a
# dossier via reports.dossier_id and arrange into a tree via reports.parent_id.
# Ships via create_all (this repo's prod path).

class DossierModel(Base):
    __tablename__ = "dossiers"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    investigation_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False),
        ForeignKey("investigations.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class VisualizationModel(Base):
    # Server-side saved visualization (the pocket's successor). `config` is the
    # client-side widget recipe (JSONB). New table -> create_all provisions it,
    # so no manual ALTER needed (unlike columns added to existing tables).
    __tablename__ = "visualizations"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    widget_type: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    investigation_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("investigations.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class ResourceGrantModel(Base):
    # Generic per-item access grant (Phase C) for dossiers + viz — the additive
    # override. New table -> create_all provisions it, no manual ALTER.
    __tablename__ = "resource_grants"
    __table_args__ = (
        Index("ix_resource_grants_lookup", "resource_type", "resource_id"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    resource_type: Mapped[str] = mapped_column(Text, nullable=False)
    resource_id: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=False)
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    level: Mapped[str] = mapped_column(Text, nullable=False, default="viewer")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class ActivityLogModel(Base):
    """A user's create/update/delete events, for the activity feed."""
    __tablename__ = "activity_log"
    __table_args__ = (
        Index("ix_activity_log_actor", "actor_id", "created_at"),
    )
    # Provenance. See migration 012 — nullable so the rows written before it
    # stay valid, and no FKs on the conversation/message references because
    # they are allowed to dangle when a conversation is deleted.
    actor_kind: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'user'"), default="user"
    )
    conversation_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), nullable=True
    )
    message_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), nullable=True
    )
    request_id: Mapped[str | None] = mapped_column(Text, nullable=True)

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    actor_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    action: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )


class DataProjectModel(Base):
    # Data Studio project — container for queries + plots. Owned by its creator;
    # optionally attached to an investigation so members inherit access. The
    # investigation_id column is added to the existing table via an explicit
    # ALTER in the app lifespan (create_all only creates new tables, it never
    # adds columns to existing ones) — see app.py.
    __tablename__ = "data_projects"
    __table_args__ = (
        # "My projects" is the Studio rail, drawn on every page: filter on the
        # owner, walk newest-first a page at a time. Matches the keyset order
        # in PgDataProjectRepository._page exactly, id included.
        Index("ix_data_projects_owner_page", "created_by",
              text("updated_at DESC"), text("id DESC")),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_by: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    investigation_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("investigations.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    queries: Mapped[list[DataQueryModel]] = relationship(
        "DataQueryModel", back_populates="project",
        cascade="all, delete-orphan", order_by="DataQueryModel.sort_order", lazy="selectin",
    )
    plots: Mapped[list[DataPlotModel]] = relationship(
        "DataPlotModel", back_populates="project",
        cascade="all, delete-orphan", order_by="DataPlotModel.sort_order", lazy="selectin",
    )


class DataQueryModel(Base):
    __tablename__ = "data_queries"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("data_projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lang: Mapped[str] = mapped_column(Text, nullable=False, default="cypher")
    query: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    project: Mapped[DataProjectModel] = relationship("DataProjectModel", back_populates="queries")


class DataPlotModel(Base):
    __tablename__ = "data_plots"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("data_projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    spec: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    project: Mapped[DataProjectModel] = relationship("DataProjectModel", back_populates="plots")


class UserProfileModel(Base):
    # Public-profile extras (summary + labelled links). Separate table so it
    # ships via create_all (a NEW table) rather than an ALTER on the users
    # table — this repo's prod path has no alembic.
    __tablename__ = "user_profiles"

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    links: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    avatar_x: Mapped[float] = mapped_column(Float, nullable=False, default=50.0)
    avatar_y: Mapped[float] = mapped_column(Float, nullable=False, default=50.0)
    show_email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    use_custom_email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    custom_email: Mapped[str] = mapped_column(Text, nullable=False, default="")
    home_nuts: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

class UserLLMCredentialModel(Base):
    """A user's own provider key, encrypted at rest.

    One row per (user, provider) so somebody can keep an Anthropic key and
    a Mistral key and switch between them without re-entering either.

    `secret_enc` is AEAD ciphertext; the master key arrives through the
    environment from Vault. A database dump on its own is therefore inert.
    Nothing reads this column out to a caller — only the turn that spends
    it. `fingerprint` exists so the UI can show *which* key is stored
    without showing any part of it.
    """

    __tablename__ = "user_llm_credentials"
    __table_args__ = (UniqueConstraint("user_id", "provider", name="uq_user_provider"),)

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    secret_enc: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True,
    )


class AssistantModelPrefModel(Base):
    """Which built-in model this user picked.

    Its own table, not a column on user_llm_credentials: that table stores
    secrets and this is a preference, and "using the built-in" is
    represented by having no credential row at all — so hanging the
    built-in's settings off a credential row would contradict itself.

    `model_id` is the curated id from src/assistant/local_models.py rather
    than a filename, so swapping the weights behind an option does not
    invalidate everyone's choice.
    """

    __tablename__ = "assistant_model_prefs"

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True, nullable=False,
    )
    model_id: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


class McpTokenModel(Base):
    """A personal access token for an external MCP client.

    Only the hash is stored — see src/assistant/mcp_tokens.py. Multi-use
    and long-lived, unlike auth_tokens, so it carries a label and
    last_used_at: revoking safely means knowing which token is which.
    """

    __tablename__ = "mcp_tokens"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    label: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True,
    )


# ── Feed-query catalogue ────────────────────────────────────────────
# Editorially-curated queries and the groups they sit in. Separate from
# data_queries (Data Studio), which is project-scoped and owner-private —
# a personal workspace artifact rather than platform content.


class NamedQueryModel(Base):
    __tablename__ = "named_queries"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    # The stable public reference. Subscriptions and feed URLs point at the
    # slug, not the uuid, so a query can be rewritten without breaking them.
    slug: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lang: Mapped[str] = mapped_column(Text, nullable=False, default="sql")
    query: Mapped[str] = mapped_column(Text, nullable=False, default="")
    params: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft")
    waivers: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    contract_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The full verdict, kept as written so a later reviewer can see which
    # checks passed and what each one cost, not just the boolean.
    contract_report: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    validated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True,
    )
    lag_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )


class QueryGroupModel(Base):
    __tablename__ = "query_groups"

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    slug: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    visibility: Mapped[str] = mapped_column(Text, nullable=False, default="public")
    default_volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )


class QueryGroupMemberModel(Base):
    """Many-to-many between groups and named queries.

    sort_order lives on the membership row, not on the query, so the same
    query can sit at a different position in each group it belongs to.
    """

    __tablename__ = "query_group_members"

    group_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("query_groups.id", ondelete="CASCADE"),
        primary_key=True, nullable=False,
    )
    query_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("named_queries.id", ondelete="CASCADE"),
        primary_key=True, nullable=False,
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


# ── Briefings: the materialised feed ────────────────────────────────


class FeedItemModel(Base):
    """One materialised result row of a published named query.

    ``first_seen_at`` is the system's only ingestion timestamp. Nothing
    upstream records when we learned a fact, so the unique constraint on
    (query_id, item_id) plus this column is what makes "new since you last
    looked" answerable at all.
    """

    __tablename__ = "feed_items"
    __table_args__ = (
        UniqueConstraint("query_id", "item_id", name="feed_items_query_item_unique"),
        Index("ix_feed_items_query_time", "query_id", "item_time"),
        Index("ix_feed_items_first_seen", "first_seen_at"),
        Index("ix_feed_items_nuts", "nuts", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    query_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("named_queries.id", ondelete="CASCADE"), nullable=False,
    )
    item_id: Mapped[str] = mapped_column(Text, nullable=False)
    item_time: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    nuts: Mapped[list] = mapped_column(ARRAY(Text), nullable=False, default=list)
    rank_value: Mapped[float | None] = mapped_column(Numeric, nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    link: Mapped[str] = mapped_column(Text, nullable=False, default="")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Structured detail for the card. Nullable, and `none_as_null` is not
    #: optional here: without it SQLAlchemy stores a Python None as the JSON
    #: value `null` rather than SQL NULL. Both read back as None in Python,
    #: so the difference is invisible from the application — but `facets IS
    #: NULL` is then false, and the fill in `upsert_items` silently matches
    #: nothing.
    facets: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True,
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


class FeedRunModel(Base):
    __tablename__ = "feed_runs"
    __table_args__ = (Index("ix_feed_runs_query_started", "query_id", "started_at"),)

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    query_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("named_queries.id", ondelete="CASCADE"), nullable=False,
    )
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True,
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default="running")
    partitions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_new: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    truncated_partitions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class WatchModel(Base):
    """Someone watching a briefing, in their regions, at their volume."""

    __tablename__ = "watches"
    # No uniqueness on (user_id, group_id): one person watching the same
    # briefing at three scopes — Coimbra, Portugal, the EU — is the ordinary
    # case, not an accident to be prevented.
    __table_args__ = (
        Index("ix_watches_user", "user_id"),
        Index("ix_watches_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    group_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("query_groups.id", ondelete="CASCADE"), nullable=False,
    )
    nuts: Mapped[list] = mapped_column(ARRAY(Text), nullable=False, default=lambda: ["EU"])
    volume_per_week: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    token: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    origin: Mapped[str] = mapped_column(
        Text, nullable=False, default="reader", server_default="reader")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )
    last_polled_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True,
    )


class MockMailMessageModel(Base):
    """A message the e2e mailbox received in place of Brevo.

    Written only where MAIL_MOCK is set (testing and staging), so the e2e
    suite can read the verification and password-reset links it triggers.
    The table exists everywhere (one schema), and stays empty in production.
    See src/api/routers/mock_mail.py.
    """

    __tablename__ = "mock_mail_messages"
    __table_args__ = (Index("ix_mock_mail_to_created", "to_email", "created_at"),)

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    to_email: Mapped[str] = mapped_column(Text, nullable=False)
    from_email: Mapped[str] = mapped_column(Text, nullable=False, default="")
    from_name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reply_to: Mapped[str] = mapped_column(Text, nullable=False, default="")
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    text_body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    html_body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


# ── Live changes + notifications (migration 033) ──────────────


class LiveEventModel(Base):
    """One change, for the live stream and its replays. See src/domain/live.py.

    ``audience`` is who may hear of it, fixed when the change was made.
    ``actor_id`` has no foreign key: the log outlives nothing, it is pruned
    after a fortnight, and account erasure removes a user from it by hand.
    """

    __tablename__ = "live_events"
    __table_args__ = (Index("ix_live_events_created", "created_at"),)

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    topic_type: Mapped[str] = mapped_column(Text, nullable=False)
    topic_id: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    part: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    actor_kind: Mapped[str] = mapped_column(Text, nullable=False, default="user")
    client_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    audience: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


class LiveEntityChangeModel(Base):
    """The latest change to each entity — what "unseen" is measured against."""

    __tablename__ = "live_entity_changes"
    __table_args__ = (
        PrimaryKeyConstraint("entity_type", "entity_id"),
        Index("ix_live_entity_changes_topic", "topic_type", "topic_id"),
        Index("ix_live_entity_changes_audience", "audience", postgresql_using="gin"),
    )

    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    topic_type: Mapped[str] = mapped_column(Text, nullable=False)
    topic_id: Mapped[str] = mapped_column(Text, nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    actor_kind: Mapped[str] = mapped_column(Text, nullable=False, default="user")
    audience: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    changed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


class LiveSeenMarkModel(Base):
    """The change a user had seen when they last opened an entity."""

    __tablename__ = "live_seen_marks"
    __table_args__ = (PrimaryKeyConstraint("user_id", "entity_type", "entity_id"),)

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    seen_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )


class NotificationModel(Base):
    """Something a user is told about in the bell. See src/domain/notification.py."""

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "object_id", name="uq_notifications_user_object"),
        Index("ix_notifications_user_created", "user_id", "created_at"),
        Index("ix_notifications_unread", "user_id",
              postgresql_where=text("read_at IS NULL")),
        Index("ix_notifications_object", "object_id"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    subject_type: Mapped[str] = mapped_column(Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(Text, nullable=False)
    object_id: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    data: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    read_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class AskQueryModel(Base):
    """One query answered from the search bar. See src/ask/service.py.

    Kept for three readers: the asker (an answer can still be turned into a
    story after the page is gone), the routing evaluation (what each layer
    decided, which queries it got wrong), and the data-gap log (what answers
    needed that Dargle does not hold). A signed-out visitor's query is kept
    without anything that identifies them: no user, no address.
    """

    __tablename__ = "ask_queries"
    __table_args__ = (
        Index("ix_ask_queries_user_created", "user_id", "created_at"),
        Index("ix_ask_queries_created", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    user_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=True,
    )
    query: Mapped[str] = mapped_column(Text, nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    route: Mapped[str] = mapped_column(Text, nullable=False)
    route_layer: Mapped[str] = mapped_column(Text, nullable=False)
    route_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="routed")
    conversation_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    answer: Mapped[str] = mapped_column(Text, nullable=False, default="")
    verdicts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    gaps: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    grounding: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    charts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    story_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("reports.id", ondelete="SET NULL"), nullable=True,
    )
    #: The structured answer this query produced, when it produced one.
    answer_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("answers.id", ondelete="SET NULL"), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class AssistDailySpendModel(Base):
    """What a user's turns cost us on one UTC day (src/assistant/spending.py)."""

    __tablename__ = "assist_daily_spend"

    user_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    micro_eur: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class AssistVisitorSpendModel(Base):
    """What every signed-out visitor's chat turns cost us on one UTC day, together
    (src/assistant/spending.py VisitorSpend)."""

    __tablename__ = "assist_visitor_spend"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    micro_eur: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class AskAllowanceSpendModel(Base):
    """One question or new version a visitor spent (src/ask/allowance.py)."""

    __tablename__ = "ask_allowance_spends"
    __table_args__ = (
        Index("ix_ask_allowance_subject_spent", "subject", "spent_at"),
        Index("ix_ask_allowance_spent", "spent_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: A keyed hash of the address, never the address.
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    spent_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()"))


class AnswerModel(Base):
    """A structured answer: a question answered by the assistant, and kept.

    Written by the assistant alone. Its asker can publish it, unpublish it,
    and ask for a revision with feedback; nobody edits its text. It starts
    private. A visitor's answer has no owner: it belongs to whoever holds the
    key behind `visitor_key_hash`. See src/ask/answers.py for who may do what,
    and AnswerRevisionModel for the text itself.

    The id is a random UUID (version 4): the permanent address of the answer,
    /answers/<id>, and unguessable, which is what keeps a private answer
    private.
    """

    __tablename__ = "answers"
    __table_args__ = (
        Index("ix_answers_owner_updated", "owner_id", "updated_at"),
        Index("ix_answers_visibility_published", "visibility", "published_at"),
        Index("ix_answers_visitor_updated", "visitor_key_hash", "updated_at",
              postgresql_where=text("visitor_key_hash IS NOT NULL")),
        Index("ix_answers_anonymous_created", "created_at",
              postgresql_where=text("owner_id IS NULL")),
        CheckConstraint("visibility IN ('private', 'pending', 'public', 'removed')",
                        name="ck_answers_visibility"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    #: None for a visitor's answer.
    owner_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=True,
    )
    #: A visitor's answer: the hash of the key their browser holds, which is
    #: all that makes it theirs. Cleared when they claim it by signing in.
    visitor_key_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    route: Mapped[str] = mapped_column(Text, nullable=False)
    #: private (its owner only), pending (held for an administrator),
    #: public, removed (taken down by an administrator).
    visibility: Mapped[str] = mapped_column(Text, nullable=False, default="private")
    #: answering, revising, ready, failed.
    status: Mapped[str] = mapped_column(Text, nullable=False, default="answering")
    #: The current revision's number; 0 until the first one is written.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: The current revision's opening, for lists and link previews.
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The question check's last verdict (src/ask/question_check.py).
    check_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    check_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    check_categories: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    removed_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    removed_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    #: Whether administrators may read it while it is private. False for answers
    #: written before the privacy policy said they would (migration 042).
    reviewable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true"),
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    published_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class AnswerRevisionModel(Base):
    """One version of an answer's text. Never changed once written.

    Revision 1 answers the question; each later one answers the question
    again with the feedback that asked for it (``instruction``). Because a
    revision never changes, /answers/<id>?revision=<n> always shows what was
    there when someone linked to it.
    """

    __tablename__ = "answer_revisions"
    __table_args__ = (PrimaryKeyConstraint("answer_id", "n"),)

    answer_id: Mapped[str] = mapped_column(
        UUID(as_uuid=False), ForeignKey("answers.id", ondelete="CASCADE"), nullable=False,
    )
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    body_md: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: [{id, name, spec}]: each chart the text places with [[chart: name]].
    charts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    verdicts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    gaps: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    grounding: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    #: The feedback this revision answers; empty for the first.
    instruction: Mapped[str] = mapped_column(Text, nullable=False, default="")
    requested_by: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    #: asker, owner or admin.
    requested_as: Mapped[str] = mapped_column(Text, nullable=False, default="asker")
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )


class AiInteractionModel(Base):
    """One exchange with the assistant, kept for the administrators.

    Every chat turn (signed in or not), every question put to Ask Dargle and
    every new version of an answer: who asked, what they asked, what the
    assistant said, which tools it ran and what it cost. Written apart from the
    conversation and answer tables, which their owners can delete: this record
    stays for its retention period (src/assistant/audit_log.py) whatever happens
    to them, because the platform answers for what the assistant says.

    `answer_id` and `ask_id` are plain columns, not foreign keys: the answer may
    be deleted, and the record should still say which one it was. The user link
    is cleared when the account is deleted; the record itself stays.
    """

    __tablename__ = "ai_interactions"
    __table_args__ = (
        Index("ix_ai_interactions_created", text("created_at DESC"), text("id DESC")),
        Index("ix_ai_interactions_user_created", "user_id", "created_at"),
        Index("ix_ai_interactions_surface_created", "surface", "created_at"),
        CheckConstraint("surface IN ('chat', 'ask', 'ask_revision')",
                        name="ck_ai_interactions_surface"),
        CheckConstraint("asker IN ('user', 'visitor')", name="ck_ai_interactions_asker"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow,
    )
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    #: chat, ask (a question from the search bar or the extension), ask_revision.
    surface: Mapped[str] = mapped_column(Text, nullable=False)
    #: user (signed in) or visitor.
    asker: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[str | None] = mapped_column(
        UUID(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    #: What the person wrote: the chat message, the question, or the feedback
    #: that asked for a new version.
    question: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: What else came with it: a quote and its page, the route the question was
    #: sent down, the question check's verdict.
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    #: What the assistant said: the kept answer for an answer, the streamed text
    #: for a chat turn.
    reply: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: [{tool, args, elapsed, error}] in the order they ran. Results are not kept
    #: here: they are data Dargle already holds, and the bulk of any turn.
    tools: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    locale: Mapped[str | None] = mapped_column(Text, nullable=True)
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_cached: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_micro_eur: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: ok, empty (no text and no error), error, cancelled (the reader left),
    #: routed (sent to search results, no model run), refused (the question
    #: check turned it down).
    status: Mapped[str] = mapped_column(Text, nullable=False, default="ok")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    conversation_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    answer_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    ask_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)


class ParliamentSpeechModel(Base):
    """A European Parliament speech the fact checks have read
    (src/parliament_checks): the claims step ran on it, whatever it found. A
    speech with no claims is kept too, so a run does not read it again."""

    __tablename__ = "parliament_checked_speeches"
    __table_args__ = (
        Index("ix_parliament_checked_speeches_date", "sitting_date"),
    )

    #: fontem-api's Speech.speech_id ("MTG-PL-2026-12-15-OTH-…").
    speech_id: Mapped[str] = mapped_column(Text, primary_key=True)
    debate_id: Mapped[str] = mapped_column(Text, nullable=False)
    sitting_date: Mapped[date] = mapped_column(Date, nullable=False)
    #: The speaker's person_id in fontem-api, when the speech names one.
    person_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The Parliament's verbatim report of the debate: where it was said.
    report_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: What the debate was about: part of the context a check is given.
    debate_title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    claims: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    listed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow)


class ParliamentClaimModel(Base):
    """One claim in a speech, and what the fact check made of it.

    `quote` is the speaker's words as they stand in the speech, `quote_en` the
    same words in the Parliament's English, so a page can mark either text.
    `status`: listed (waiting for its check), checking, checked, failed, or
    out_of_scope (Dargle's data could not settle it, so it was not checked).
    """

    __tablename__ = "parliament_claims"
    __table_args__ = (
        UniqueConstraint("speech_id", "position", name="uq_parliament_claims_speech_position"),
        Index("ix_parliament_claims_debate", "debate_id"),
        Index("ix_parliament_claims_person", "person_id", "sitting_date"),
        Index("ix_parliament_claims_status", "status", "sitting_date"),
        CheckConstraint(
            "status IN ('listed', 'checking', 'checked', 'failed', 'out_of_scope')",
            name="ck_parliament_claims_status"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    speech_id: Mapped[str] = mapped_column(
        Text, ForeignKey("parliament_checked_speeches.speech_id", ondelete="CASCADE"),
        nullable=False)
    debate_id: Mapped[str] = mapped_column(Text, nullable=False)
    sitting_date: Mapped[date] = mapped_column(Date, nullable=False)
    person_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Its place in the speech's list, the most checkable first.
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False, default="")
    quote_en: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The passage the claim stands in, without who said it (context.py): what
    #: its check is given to understand it.
    context: Mapped[str] = mapped_column(Text, nullable=False, default="")
    claim: Mapped[str] = mapped_column(Text, nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    in_scope: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="listed")
    verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The fact check's answer page, and whether it is public.
    answer_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    checked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    #: The setup the verdict came from (src/parliament_checks/audit.py `Setup.key`):
    #: model, provider and prompts. A run that re-checks takes the claims checked
    #: with another one. "" before the audit log (2026-12-18).
    checked_with: Mapped[str] = mapped_column(Text, nullable=False, default="")


class LlmPromptModel(Base):
    """A prompt as it was sent, kept once by its hash, so the audit log can say
    exactly which text a speech or a claim was processed with."""

    __tablename__ = "llm_prompts"

    sha256: Mapped[str] = mapped_column(Text, primary_key=True)
    #: What it is: fact_check_system, record_tool, review_system, claims_system...
    name: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow)


class ParliamentLogModel(Base):
    """The audit log of the Parliament checks: one row per claims step and per
    check, never changed afterwards (owner, 2026-12-18: "the model and prompts
    used to process the debates and the claims are kept in an audit log").

    What ran (the provider's name for the model and ours, the provider, its
    address and prices, the prompts by hash, the code's version), what it was
    given and what it found. A check that is done again adds a row: the claim's
    earlier verdicts stay here when the claim itself shows the newest.
    `claim_id` and `answer_id` are plain columns: the log outlives them.
    """

    __tablename__ = "parliament_processing_log"
    __table_args__ = (
        Index("ix_parliament_log_claim", "claim_id", "created_at"),
        Index("ix_parliament_log_speech", "speech_id", "created_at"),
        Index("ix_parliament_log_created", text("created_at DESC")),
        CheckConstraint("step IN ('claims', 'check')", name="ck_parliament_log_step"),
    )

    id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True, default=_new_uuid)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, default=_utcnow)
    step: Mapped[str] = mapped_column(Text, nullable=False)
    speech_id: Mapped[str] = mapped_column(Text, nullable=False)
    claim_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    #: The provider's name for the model, and ours.
    model: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model_id: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The model of the run's small calls: the claims step, a verdict's review.
    helper_model: Mapped[str] = mapped_column(Text, nullable=False, default="")
    provider: Mapped[str] = mapped_column(Text, nullable=False, default="")
    base_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Dollars per million tokens: input, cached input, output.
    prices: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    #: name -> sha256 in llm_prompts.
    prompts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    code_version: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The setup's key, as parliament_claims.checked_with keeps it.
    setup: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="")
    verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    answer_id: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: What the model was given: a check's message (the claim, its date and
    #: setting); empty for the claims step, whose text is the speech itself.
    request: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: What it found: a check's every record of its claim (the refused ones with
    #: the refusal), the claims step's list.
    result: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


# ── domain dataclass: each attribute is a column on the reports table.
@dataclass
class Report:  # pylint: disable=too-many-instance-attributes
    id: str | None = None
    title: str = ""
    abstract: str | None = None
    visibility: str = "private"  # private, group, public_auth, public_open
    # Optional NUTS region this story is about (any level, e.g. PT / PT17).
    nuts_region: str = ""
    parent_id: str | None = None  # tree position within a dossier (None = root)
    dossier_id: str | None = None  # which dossier this article belongs to
    investigation_id: str | None = None  # direct investigation link (M4)
    language: str = "en"  # language of the original text (ISO 639-1)
    # Monotonic counter bumped on every translatable change (document save,
    # title/abstract edit). Translations pin the version they were made
    # against; translation.source_version < content_version = maybe outdated.
    content_version: int = 1
    created_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None
    #: The ``/uploads/<report_id>/<file>`` image of one of the story's
    #: charts that its cards show; None for none.
    cover_image: str | None = None


# ── domain dataclass: each attribute is a column on the report_translations table.
@dataclass
class ReportTranslation:  # pylint: disable=too-many-instance-attributes
    id: str | None = None
    report_id: str = ""
    lang: str = ""  # ISO 639-1 of the translation
    title: str = ""
    abstract: str | None = None
    content_json: dict = field(default_factory=dict)  # same v2 tiptap shape as sections
    source_version: int = 1  # report.content_version this translation tracked
    #: None once the translator's account is erased: the translation stays.
    created_by: str | None = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


# ── domain dataclass: each attribute is a column on the doc_revisions table.
@dataclass
class DocRevision:  # pylint: disable=too-many-instance-attributes
    """One immutable state of an article's document.

    Content-addressed: two saves that produce the same document produce
    the same hash, so an autosave that changed nothing costs no revision.
    ``parent_id`` is the revision this one was written on top of, which
    is what makes the history a chain rather than a pile.
    """

    id: str | None = None
    report_id: str = ""
    parent_id: str | None = None
    content_json: dict = field(default_factory=dict)
    content_hash: str = ""
    author_id: str | None = None
    #: "human" or "assistant" — an assistant edit is a commit you can see
    #: and drop, not an invisible mutation of your document.
    author_kind: str = "human"
    created_at: datetime | None = None


@dataclass
class DocBranch:
    """A moving pointer into an article's revisions.

    ``owner_id`` NULL is main — the published text. Any other owner is
    that editor's draft, and there is at most one per editor per article.
    """

    id: str | None = None
    report_id: str = ""
    owner_id: str | None = None
    head_revision_id: str = ""
    base_revision_id: str | None = None
    updated_at: datetime | None = None


# ── domain dataclass: each attribute is a column on the reviews table.
@dataclass
class Review:  # pylint: disable=too-many-instance-attributes
    """A review of an article: a proposed change, or a read of one version.

    ``kind`` is "change" (a draft proposed as the published text, read as
    a diff and merged) or "article" (one version read end to end, with
    inline comments and nothing to merge).
    """

    id: str | None = None
    report_id: str = ""
    kind: str = "change"
    author_id: str = ""
    title: str = ""
    body: str = ""
    source_head: str = ""
    target_base: str | None = None
    state: str = "open"
    created_at: datetime | None = None
    updated_at: datetime | None = None
    merged_at: datetime | None = None
    merged_by: str | None = None
    merged_revision_id: str | None = None
    self_merged: bool = False


@dataclass
class ReviewReviewer:
    """Somebody asked to read a review."""

    review_id: str = ""
    user_id: str = ""
    #: None once the inviter's account is erased: the invitation stays.
    invited_by: str | None = ""
    invited_at: datetime | None = None


@dataclass
class ReviewComment:
    """A comment anchored to a block of the document."""

    id: str | None = None
    review_id: str = ""
    author_id: str = ""
    anchor: str | None = None
    body: str = ""
    resolved: bool = False
    created_at: datetime | None = None


@dataclass
class Section:
    id: str | None = None
    report_id: str = ""
    sort_order: int = 0
    content_json: dict = field(default_factory=dict)
    lock_holder: str | None = None
    lock_expires: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class SectionVersion:
    id: str | None = None
    section_id: str = ""
    content_json: dict = field(default_factory=dict)
    saved_by: str = ""
    saved_at: datetime | None = None


@dataclass
class AccessGrant:
    id: str | None = None
    report_id: str = ""
    user_id: str | None = None
    group_id: str | None = None
    level: str = "viewer"  # owner, editor, commenter, viewer

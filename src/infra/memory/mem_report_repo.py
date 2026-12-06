from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from src.domain.report import (
    DocBranch,
    DocRevision,
    Review,
    ReviewComment,
    ReviewReviewer,
    Report,
    ReportTranslation,
    Section,
    SectionVersion,
)
from src.repositories.report_repository import ReportRepository, search_words


# One dict per entity is what an in-memory fake IS; collapsing them
# into a nested structure would make it less like the thing it stands
# in for, not more.
# pylint: disable-next=too-many-instance-attributes
class InMemoryReportRepository(ReportRepository):  # pylint: disable=too-many-public-methods
    # The repo mirrors the report aggregate (report + sections + versions
    # + locks + tags + translations); splitting it would split one
    # transaction boundary across classes.
    def __init__(self) -> None:
        self._reports: dict[str, Report] = {}
        self._sections: dict[str, Section] = {}
        self._versions: dict[str, list[SectionVersion]] = {}
        self._tags: dict[str, list[str]] = {}
        self._translations: dict[tuple[str, str], ReportTranslation] = {}
        self._revisions: dict[str, DocRevision] = {}
        # Keyed (report_id, owner_id); owner None is main.
        self._branches: dict[tuple[str, str | None], DocBranch] = {}
        self._reviews: dict[str, Review] = {}
        self._reviewers: list[ReviewReviewer] = []
        self._review_comments: dict[str, ReviewComment] = {}

    async def create(self, report: Report) -> Report:
        if report.id is None:
            report.id = str(uuid4())
        now = datetime.now(timezone.utc)
        report.created_at = report.created_at or now
        report.updated_at = report.updated_at or now
        self._reports[report.id] = deepcopy(report)
        return deepcopy(report)

    async def get_by_id(self, report_id: str) -> Report | None:
        report = self._reports.get(report_id)
        return deepcopy(report) if report else None

    async def update(self, report: Report) -> Report:
        report.updated_at = datetime.now(timezone.utc)
        self._reports[report.id] = deepcopy(report)
        return deepcopy(report)

    async def set_cover(self, report_id: str, cover_image: str | None) -> None:
        if report_id in self._reports:
            self._reports[report_id].cover_image = cover_image

    async def delete(self, report_id: str) -> None:
        self._reports.pop(report_id, None)
        self._tags.pop(report_id, None)
        to_remove = [sid for sid, s in self._sections.items() if s.report_id == report_id]
        for sid in to_remove:
            self._sections.pop(sid, None)
            self._versions.pop(sid, None)

    async def list_for_user(self, user_id: str, limit: int, offset: int) -> list[Report]:
        results = [deepcopy(r) for r in self._reports.values() if r.created_by == user_id]
        results.sort(key=lambda r: r.updated_at or r.created_at or datetime.min, reverse=True)
        return results[offset : offset + limit]

    # Signature fixed by the ReportRepository contract.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def list_public(
        self, limit: int, offset: int, authenticated: bool = False,
        tag: str | None = None, author_id: str | None = None,
    ) -> list[Report]:
        allowed = ("public_open",) if not authenticated else ("public_open", "public_auth")
        results = [
            deepcopy(r)
            for r in self._reports.values()
            if r.visibility in allowed
            and (tag is None or tag in self._tags.get(r.id, []))
            and (author_id is None or r.created_by == author_id)
        ]
        results.sort(key=lambda r: r.updated_at or r.created_at or datetime.min, reverse=True)
        return results[offset : offset + limit]

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def search_public(
        self, query: str, limit: int, offset: int,
        authenticated: bool = False,
        date_from=None, date_to=None,
    ) -> list[Report]:
        allowed = ("public_open",) if not authenticated else ("public_open", "public_auth")
        words = [w.lower() for w in search_words(query)]
        if not words:
            return []

        def _matches(r):
            hay = f"{r.title or ''} {r.abstract or ''}".lower()
            if not all(w in hay for w in words):
                return False
            if date_from is not None and (r.created_at or datetime.min) < date_from:
                return False
            if date_to is not None and (r.created_at or datetime.min) > date_to:
                return False
            return True

        results = [
            deepcopy(r) for r in self._reports.values()
            if r.visibility in allowed and _matches(r)
        ]
        results.sort(key=lambda r: r.updated_at or r.created_at or datetime.min, reverse=True)
        # Stories with every word in the title first (a stable sort keeps
        # the newest first within each group), as in the Postgres repo.
        results.sort(key=lambda r: not all(w in (r.title or "").lower() for w in words))
        return results[offset : offset + limit]

    # ── Tags ──────────────────────────────────────────────────

    async def get_story_tags(self, report_id: str) -> list[str]:
        return sorted(self._tags.get(report_id, []))

    async def set_story_tags(self, report_id: str, tags: list[str]) -> None:
        # Plain replace; service layer enforces the cap + slug.
        self._tags[report_id] = list(tags)

    async def list_distinct_tags(self) -> list[tuple[str, int]]:
        # Public-only — match the Pg implementation so the in-memory
        # tests catch any "private tag leaked into the public chip
        # strip" regression.
        public_ids = {
            r.id for r in self._reports.values()
            if r.visibility in ("public_open", "public_auth")
        }
        counts: dict[str, int] = {}
        for rid, tags in self._tags.items():
            if rid not in public_ids:
                continue
            for t in tags:
                counts[t] = counts.get(t, 0) + 1
        # desc count, then alphabetical
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    async def add_section(self, report_id: str, section: Section) -> Section:
        if section.id is None:
            section.id = str(uuid4())
        section.report_id = report_id
        section.updated_at = datetime.now(timezone.utc)
        existing = [s for s in self._sections.values() if s.report_id == report_id]
        if section.sort_order == 0:
            section.sort_order = len(existing) + 1
        self._sections[section.id] = deepcopy(section)
        return deepcopy(section)

    async def update_section(self, section: Section) -> Section:
        section.updated_at = datetime.now(timezone.utc)
        self._sections[section.id] = deepcopy(section)
        return deepcopy(section)

    async def delete_section(self, section_id: str) -> None:
        self._sections.pop(section_id, None)
        self._versions.pop(section_id, None)

    async def get_section(self, section_id: str) -> Section | None:
        section = self._sections.get(section_id)
        return deepcopy(section) if section else None

    async def get_sections(self, report_id: str) -> list[Section]:
        results = [deepcopy(s) for s in self._sections.values() if s.report_id == report_id]
        results.sort(key=lambda s: s.sort_order)
        return results

    # ── document revisions ─────────────────────────────────────

    async def add_revision(self, revision: DocRevision) -> DocRevision:
        stored = deepcopy(revision)
        stored.id = stored.id or str(uuid4())
        stored.created_at = stored.created_at or datetime.now(timezone.utc)
        self._revisions[stored.id] = stored
        return deepcopy(stored)

    async def get_revision(self, revision_id: str) -> DocRevision | None:
        found = self._revisions.get(revision_id)
        return deepcopy(found) if found else None

    async def get_revisions(self, revision_ids: list[str]) -> dict[str, DocRevision]:
        return {rid: deepcopy(self._revisions[rid])
                for rid in revision_ids if rid in self._revisions}

    async def list_revisions(self, report_id: str, limit: int) -> list[DocRevision]:
        found = [r for r in self._revisions.values() if r.report_id == report_id]
        found.sort(key=lambda r: r.created_at or datetime.min, reverse=True)
        return [deepcopy(r) for r in found[:limit]]

    async def get_branch(
        self, report_id: str, owner_id: str | None,
    ) -> DocBranch | None:
        found = self._branches.get((report_id, owner_id))
        return deepcopy(found) if found else None

    async def set_branch_head(  # pylint: disable=too-many-arguments
        self, report_id: str, owner_id: str | None,
        head_revision_id: str, base_revision_id: str | None = None,
        *, expected_head: str | None = None, cas: bool = False,
    ) -> DocBranch | None:
        existing = self._branches.get((report_id, owner_id))
        if cas:
            # Mirrors the WHERE clause the postgres repo relies on. An
            # in-memory repo enforces nothing by itself, so the rule has
            # to be written here too or the unit tests pass on a promise
            # the real database is the only one keeping.
            current = existing.head_revision_id if existing else None
            if current != expected_head:
                return None
        if existing is None:
            existing = DocBranch(
                id=str(uuid4()), report_id=report_id, owner_id=owner_id,
                head_revision_id=head_revision_id,
                base_revision_id=base_revision_id or head_revision_id,
            )
        else:
            existing.head_revision_id = head_revision_id
            if base_revision_id is not None:
                existing.base_revision_id = base_revision_id
        existing.updated_at = datetime.now(timezone.utc)
        self._branches[(report_id, owner_id)] = existing
        return deepcopy(existing)

    # ── reviews ────────────────────────────────────────────────

    async def add_review(self, review: Review) -> Review:
        stored = deepcopy(review)
        stored.id = stored.id or str(uuid4())
        now = datetime.now(timezone.utc)
        stored.created_at = stored.created_at or now
        stored.updated_at = now
        self._reviews[stored.id] = stored
        return deepcopy(stored)

    async def get_review(self, review_id: str) -> Review | None:
        found = self._reviews.get(review_id)
        return deepcopy(found) if found else None

    async def list_reviews(
        self, report_id: str, state: str | None = None,
        kind: str | None = None,
    ) -> list[Review]:
        found = [r for r in self._reviews.values()
                 if r.report_id == report_id
                 and (not state or r.state == state)
                 and (not kind or r.kind == kind)]
        found.sort(key=lambda r: r.created_at or datetime.min, reverse=True)
        return [deepcopy(r) for r in found]

    async def update_review(self, review: Review) -> Review:
        stored = deepcopy(review)
        stored.updated_at = datetime.now(timezone.utc)
        self._reviews[stored.id] = stored
        return deepcopy(stored)

    async def reviews_for_user(
        self, user_id: str, *, limit: int | None = None,
        before: tuple[datetime, str] | None = None,
    ) -> list[Review]:
        """Mirrors PgReportRepository.reviews_for_user: (updated_at, id)
        descending, ``before`` exclusive."""
        invited = {r.review_id for r in self._reviewers
                   if r.user_id == user_id}
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        found = [r for r in self._reviews.values()
                 if r.author_id == user_id or r.id in invited]
        found.sort(key=lambda r: (r.updated_at or epoch, r.id or ""), reverse=True)
        if before is not None:
            found = [r for r in found if (r.updated_at or epoch, r.id or "") < before]
        if limit is not None:
            found = found[:limit]
        return [deepcopy(r) for r in found]

    async def add_reviewer(self, reviewer: ReviewReviewer) -> ReviewReviewer:
        if any(r.review_id == reviewer.review_id and r.user_id == reviewer.user_id
               for r in self._reviewers):
            return deepcopy(reviewer)
        stored = deepcopy(reviewer)
        stored.invited_at = stored.invited_at or datetime.now(timezone.utc)
        self._reviewers.append(stored)
        return deepcopy(stored)

    async def list_reviewers(self, review_id: str) -> list[ReviewReviewer]:
        return [deepcopy(r) for r in self._reviewers
                if r.review_id == review_id]

    async def reviewers_of(
        self, review_ids: list[str],
    ) -> dict[str, list[ReviewReviewer]]:
        wanted = set(review_ids)
        out: dict[str, list[ReviewReviewer]] = {}
        for r in self._reviewers:
            if r.review_id in wanted:
                out.setdefault(r.review_id, []).append(deepcopy(r))
        return out

    async def titles_of(self, report_ids: list[str]) -> dict[str, str]:
        return {rid: self._reports[rid].title
                for rid in report_ids if rid in self._reports}

    async def add_review_comment(self, comment: ReviewComment) -> ReviewComment:
        stored = deepcopy(comment)
        stored.id = stored.id or str(uuid4())
        stored.created_at = stored.created_at or datetime.now(timezone.utc)
        self._review_comments[stored.id] = stored
        return deepcopy(stored)

    async def list_review_comments(self, review_id: str) -> list[ReviewComment]:
        found = [c for c in self._review_comments.values()
                 if c.review_id == review_id]
        found.sort(key=lambda c: c.created_at or datetime.min)
        return [deepcopy(c) for c in found]

    async def get_review_comment(self, comment_id: str) -> ReviewComment | None:
        found = self._review_comments.get(comment_id)
        return deepcopy(found) if found else None

    async def update_review_comment(self, comment: ReviewComment) -> ReviewComment:
        self._review_comments[comment.id] = deepcopy(comment)
        return deepcopy(comment)

    async def save_version(self, section_id: str, content: dict, user_id: str) -> None:
        version = SectionVersion(
            id=str(uuid4()),
            section_id=section_id,
            content_json=deepcopy(content),
            saved_by=user_id,
            saved_at=datetime.now(timezone.utc),
        )
        self._versions.setdefault(section_id, []).append(version)

    async def get_versions(self, section_id: str, limit: int) -> list[SectionVersion]:
        versions = self._versions.get(section_id, [])
        sorted_v = sorted(versions, key=lambda v: v.saved_at or datetime.min, reverse=True)
        return [deepcopy(v) for v in sorted_v[:limit]]

    async def set_dossier(
        self, report_id: str, dossier_id: str | None, parent_id: str | None,
    ) -> None:
        r = self._reports.get(report_id)
        if r is not None:
            r.dossier_id = dossier_id
            r.parent_id = parent_id

    async def list_by_dossier(self, dossier_id: str) -> list[Report]:
        results = [deepcopy(r) for r in self._reports.values() if r.dossier_id == dossier_id]
        results.sort(key=lambda r: r.created_at or datetime.min)
        return results

    async def set_investigation(self, report_id: str, investigation_id: str | None) -> None:
        r = self._reports.get(report_id)
        if r is not None:
            r.investigation_id = investigation_id

    async def list_by_investigation(self, investigation_id: str) -> list[Report]:
        results = [deepcopy(r) for r in self._reports.values()
                   if r.investigation_id == investigation_id]
        results.sort(key=lambda r: r.created_at or datetime.min)
        return results

    async def list_children(self, parent_id: str) -> list[Report]:
        results = [deepcopy(r) for r in self._reports.values() if r.parent_id == parent_id]
        results.sort(key=lambda r: r.created_at or datetime.min)
        return results

    async def get_translation(self, report_id: str, lang: str) -> ReportTranslation | None:
        t = self._translations.get((report_id, lang))
        return deepcopy(t) if t else None

    async def list_translations(self, report_id: str) -> list[ReportTranslation]:
        out = [deepcopy(t) for (rid, _), t in self._translations.items() if rid == report_id]
        out.sort(key=lambda t: t.lang)
        return out

    async def upsert_translation(self, translation: ReportTranslation) -> ReportTranslation:
        key = (translation.report_id, translation.lang)
        now = datetime.now(timezone.utc)
        existing = self._translations.get(key)
        if existing is None:
            translation.id = translation.id or str(uuid4())
            translation.created_at = now
        else:
            translation.id = existing.id
            translation.created_at = existing.created_at
        translation.updated_at = now
        self._translations[key] = deepcopy(translation)
        return deepcopy(translation)

    async def delete_translation(self, report_id: str, lang: str) -> None:
        self._translations.pop((report_id, lang), None)

    async def get_translation_summaries(
        self, report_ids: list[str], lang: str
    ) -> list[ReportTranslation]:
        wanted = set(report_ids)
        return [deepcopy(t) for (rid, l), t in self._translations.items()
                if l == lang and rid in wanted]

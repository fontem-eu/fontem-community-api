"""The asking user's stories, for the assistant: find, create, read, write.

The assistant was asked to "rewrite this draft" while nothing in its tool
surface could read a draft: `propose_edit` could only append, and the model
reasonably declined to revise a document it could not see. Reading came
first, bound per turn to the user and the story open in their editor.

That binding was the next wall. "Write a story for World Children's Day with
these charts" (2026-11-19) needed a story to exist AND be open before the
assistant could touch it, and then every edit was a card the user had to
accept before the next read could see it. The assistant re-proposed edits it
could not see, wrote markers for charts that were still cards, and the cards
saved over each other. So: any story the user can open, by id, and edits that
are saved rather than proposed — to the user's own DRAFT, never the published
text, under the assistant's name in the history.

Cards remain for one case: the story open in the user's editor, while
"accept all" is off. There the user is looking at a buffer the server has
not seen, and an edit they did not ask to review would land under their
cursor. `proposes()` is that decision, in one place.

Every call goes through ReportService as the asking user, so the assistant
reads and writes exactly what its user can, and nothing else.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from src.assistant import doc_edit, tool_budget
from src.services.exceptions import Conflict

#: One document read may not eat the whole turn's tool budget: the body is
#: the largest thing the tool surface can return, and a 90k-character story
#: would starve every later call. Same ceiling as any single tool result.
MAX_DOC_CHARS = tool_budget.MAX_TOOL_RESULT_CHARS

TRUNCATED_MARKER = (
    '\n\n[... document truncated: {dropped} of {total} characters omitted ...]'
)

#: What a call without a story_id is told when no story is open.
NO_OPEN_STORY = "no story is open, so name one"

#: Stories a listing returns at most.
MAX_LISTED = 50

#: A save is retried this many times when another save moved the draft
#: between our read and our write. Each retry re-reads and re-applies the
#: change, so nothing anyone else saved is overwritten.
SAVE_ATTEMPTS = 3

_MARKER_NOTE = (
    " `[[chart N: label]]` IS chart N: keep it to keep the chart, move it to "
    "move the chart, drop it to remove the chart. `[[chart: label]]` with no "
    "number is a PLACEHOLDER: the place a chart belongs that the story does "
    "not have yet; insert_studio_plot fills the placeholder named after its "
    "plot."
)


def _empty() -> dict:
    return {"tiptap": {"type": "doc", "content": []}, "version": 2}


def _stored(doc: Any) -> dict:
    """A document in the shape save_document stores."""
    if isinstance(doc, dict) and isinstance(doc.get("tiptap"), dict):
        return {"version": 2, **doc}
    if isinstance(doc, dict) and doc.get("type") == "doc":
        return {"tiptap": doc, "version": 2}
    blocks = [b for b in doc if isinstance(b, dict)] if isinstance(doc, list) else []
    return {"tiptap": {"type": "doc", "content": blocks}, "version": 2}


def _error(message: str, hint: str | None = None) -> dict:
    out = {"error": message}
    if hint:
        out["hint"] = hint
    return out


class DocOps:
    """The story verbs, bound to one user for one turn.

    `report_id` is the story open in the user's editor, or None. `direct` is
    the user's "accept all": edits to the open story are then saved like any
    other, and the editor reloads them.
    """

    def __init__(self, report_service, user_id: str, report_id: str | None = None,
                 *, direct: bool = False) -> None:
        self._svc = report_service
        self._user = user_id
        self._report = report_id or None
        self._direct = direct

    @property
    def open_id(self) -> str | None:
        """The story in the user's editor, if any."""
        return self._report

    def target(self, story_id: Any = None) -> str | None:
        """The story a call addresses: the one it names, else the open one."""
        return str(story_id or "").strip() or self._report

    def proposes(self, story_id: Any = None) -> bool:
        """Whether an edit to this story is a card rather than a save.

        Only the open story, and only while the user reviews edits. A story
        that is not open has no buffer to protect and no editor to apply a
        card in: a card for it could only be applied to the wrong story.
        """
        return (self._report is not None and not self._direct
                and self.target(story_id) == self._report)

    async def _head(self, report_id: str):
        """This user's draft head, else the published one, else None."""
        return (await self._svc.draft_head(self._user, report_id)
                or await self._svc.document_head(report_id))

    async def content(self, story_id: Any = None):
        """The stored TipTap document itself, for the editing verbs.

        `read` returns the model-facing JSON string; this returns the
        structure the character-addressed edits are computed against, so
        the offsets a model got from one are the offsets the other
        applies. Returns None when the document cannot be read at all,
        which the caller reports rather than treating as empty — an edit
        against a document we could not load is an edit against nothing.
        """
        report_id = self.target(story_id)
        if not report_id:
            return None
        try:
            await self._svc.get(self._user, report_id)
            head = await self._head(report_id)
        except Exception:  # pylint: disable=broad-except
            return None
        return head.content_json if head else []

    async def read(self, story_id: Any = None) -> str:
        """Title, abstract and body of a story.

        Access control is the report service's: the same STORIES_READ check
        the user's own page load goes through, so the agent can read exactly
        what its user can and nothing else.
        """
        report_id = self.target(story_id)
        if not report_id:
            return json.dumps(_error(
                NO_OPEN_STORY,
                "pass story_id: list_stories finds the user's stories, "
                "create_story makes a new one"))
        try:
            report = await self._svc.get(self._user, report_id)
            # The user's own draft, not the published text: that is the
            # document they have open and the one an edit lands on.
            head = await self._head(report_id)
        except Exception as exc:  # pylint: disable=broad-except
            # Whatever the service refused (missing, not yours, deleted),
            # the model gets a reason it can act on rather than a stack.
            return json.dumps(_error(f"cannot read story {report_id}: {exc}",
                                     "list_stories shows the ones you can open"))

        # An article with nothing saved is EMPTY, not unreadable. Writing
        # its first draft is a normal thing to be asked for.
        content = head.content_json if head else []
        # The coordinate space for find_in_document, replace_part and the
        # at_char on the insert verbs. Charts appear in it as markers.
        text = doc_edit.body_text(content)
        if len(text) > MAX_DOC_CHARS:
            dropped = len(text) - MAX_DOC_CHARS
            text = text[:MAX_DOC_CHARS] + TRUNCATED_MARKER.format(
                dropped=dropped, total=len(text) + dropped)

        proposes = self.proposes(report_id)
        if proposes:
            note = ("This is the user's last SAVED draft; their editor may hold "
                    "newer unsaved text. This story is open in the user's "
                    "editor, so your edits to it are shown as cards for the "
                    "user to accept and do NOT appear here until they do. Do "
                    "not re-propose something you proposed this turn: it is "
                    "pending, not lost.")
        else:
            note = ("This is the user's draft of this story. Your edits to it "
                    "are SAVED to that draft as you make them, so a read after "
                    "an edit shows the edit. The published version changes only "
                    "when the user publishes the draft.")
        if not head:
            note += (" There is no saved text yet: what you write is its "
                     "first draft.")
        return json.dumps({
            "story_id": report_id,
            # The old name, kept for conversations and tests that read it.
            "report_id": report_id,
            "title": report.title,
            "abstract": getattr(report, "abstract", None),
            "open_in_editor": report_id == self._report,
            "edits": "proposed" if proposes else "saved",
            # ONE representation of the article: everything the model can
            # do -- find, replace_part, at_char, after_text -- is measured in
            # this text.
            "body_text": text,
            "body_text_length": len(text),
            "placeholders": doc_edit.placeholders(content),
            "revision": head.id if head else None,
            "note": note + _MARKER_NOTE,
        })

    async def list_stories(self, query: str = "", limit: int = 20) -> str:
        """The user's own stories and the ones shared with them, newest first."""
        try:
            limit = max(1, min(int(limit or 20), MAX_LISTED))
        except (TypeError, ValueError):
            limit = 20
        needle = " ".join(str(query or "").split()).casefold()
        # Filtering happens here, so fetch past the limit when filtering.
        rows = await self._svc.list_my_reports(
            self._user, MAX_LISTED * 4 if needle else limit, 0)
        stories = []
        for r in rows:
            if needle and needle not in (r.title or "").casefold():
                continue
            stories.append({
                "story_id": r.id,
                "title": r.title,
                "visibility": r.visibility,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                "open_in_editor": r.id == self._report,
                "path": f"/stories/{r.id}/edit",
            })
            if len(stories) >= limit:
                break
        return json.dumps({"stories": stories, "count": len(stories),
                           "open_story_id": self._report})

    async def create_story(self, title: str = "", abstract: str = "") -> str:
        """A new, private story owned by the user."""
        title = " ".join(str(title or "").split())
        if not title:
            return json.dumps(_error("title is required"))
        try:
            report = await self._svc.create(
                self._user, title=title,
                abstract=str(abstract or "").strip() or None)
        except Exception as exc:  # pylint: disable=broad-except
            return json.dumps(_error(f"cannot create a story: {exc}"))
        return json.dumps({
            "created": True,
            "story_id": report.id,
            "title": report.title,
            "visibility": report.visibility,
            "path": f"/stories/{report.id}/edit",
            "note": ("Private until the user changes that. Write it with "
                     "story_id; navigate to the path to show it to the user."),
        })

    async def set_meta(self, story_id: Any = None, *, title: str | None = None,
                       abstract: str | None = None) -> str:
        """A new title or abstract, saved."""
        report_id = self.target(story_id)
        if not report_id:
            return json.dumps(_error(NO_OPEN_STORY, "pass story_id"))
        try:
            report = await self._svc.update(self._user, report_id,
                                            title=title, abstract=abstract)
        except Exception as exc:  # pylint: disable=broad-except
            return json.dumps(_error(f"cannot update story {report_id}: {exc}"))
        return json.dumps({"saved": True, "story_id": report_id,
                           "title": report.title,
                           "abstract": getattr(report, "abstract", None)})

    async def _save_once(self, report_id: str,
                         change: Callable[[Any], Any]) -> dict | None:
        """One attempt at `write`: the receipt, an error, or None when
        another save moved the draft first and the change must be redone."""
        try:
            await self._svc.get(self._user, report_id)
            head = await self._head(report_id)
        except Exception as exc:  # pylint: disable=broad-except
            return _error(f"cannot read story {report_id}: {exc}")
        revised = change(head.content_json if head else _empty())
        if isinstance(revised, dict) and "error" in revised:
            return revised
        revised = _stored(revised)
        try:
            # On top of the head just read: the draft's, else the published
            # one -- the same baseline the editor's own saves are checked
            # against.
            saved = await self._svc.save_document(
                self._user, report_id, revised, head.id if head else None,
                author_kind="assistant")
        except Conflict:
            return None
        except Exception as exc:  # pylint: disable=broad-except
            return _error(f"cannot save story {report_id}: {exc}")
        return {
            "saved": True,
            "story_id": report_id,
            "open_in_editor": report_id == self._report,
            "revision": saved.id,
            "body_text_length": len(doc_edit.body_text(revised)),
            "charts": [doc_edit.marker_for(i + 1, w) for i, w in
                       enumerate(doc_edit.widgets_of(revised))],
            "placeholders": doc_edit.placeholders(revised),
        }

    async def write(self, story_id: Any, change: Callable[[Any], Any], *,
                    retry: bool = True) -> str:
        """Apply `change` to the story's current text and save it.

        `change` takes the stored document and returns the new one, or a
        dict with an "error". It runs against the head as it is at save time
        and again after a conflict, so an edit computed against text that
        moved is recomputed rather than written over the move -- unless
        `retry` is off, for a change measured in offsets the model read: those
        offsets mean nothing in text that has moved since.
        """
        report_id = self.target(story_id)
        if not report_id:
            return json.dumps(_error(NO_OPEN_STORY, "pass story_id"))
        for _ in range(SAVE_ATTEMPTS if retry else 1):
            out = await self._save_once(report_id, change)
            if out is not None:
                return json.dumps(out)
        return json.dumps(_error(
            f"story {report_id} changed while this edit was being saved",
            "read it again and redo the edit against what it says now"))

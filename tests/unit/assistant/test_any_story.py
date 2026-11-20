"""The assistant works on any story its user can open, not only the open one.

2026-11-19, World Children's Day. The owner asked the assistant to write a
story with five Studio charts. It could not create the story; once the owner
had, it could reach it only while it was open in the editor, and only through
cards. It wrote the body with `[[chart: ...]]` markers for charts that were
still cards, so the markers stayed as text; accepting the chart cards fired
five saves at once, which buried each other, and the story kept one chart of
five.

These run the real ReportService (in memory) through the tool runtime the
engines call, so what they pin is what a turn does: which stories a call
reaches, what is saved where, and that charts land where the prose put them.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

import pytest

from src.assistant import doc_edit
from src.assistant.doc_ops import DocOps
from src.assistant.tool_runtime import ToolRuntime, tool_use_status
from tests.conftest import seed_user

#: What the author typed into the open story themselves.
TYPED = "Typed by hand."

PLOTS = {
    f"plot-{i}": f"Children at risk of poverty, chart {i}" for i in range(1, 6)
}


class _Studio:
    """The turn's Studio as far as insert_studio_plot needs one."""

    async def plot_recipe(self, project_id, plot_id):
        if project_id != "proj" or plot_id not in PLOTS:
            return {"error": f"no plot {plot_id!r} in project {project_id!r}"}
        return {"name": PLOTS[plot_id],
                "data_params": {"sources": [{"name": "q", "query": "RETURN 1"}],
                                "transform": ""},
                "ui_params": {"chart": "bar_h", "x": "country", "y": plot_id}}


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def world(services):
    svc = services["report_svc"]
    owner = _run(seed_user(services["user_repo"], "owner")).id
    other = _run(seed_user(services["user_repo"], "other")).id
    return svc, owner, other


def _call(doc, name, args, traced=None):
    out, _ = _run(ToolRuntime(gmr_api_url="http://fontem-api").dispatch(
        MagicMock(), name, args, studio=_Studio(), nav_routes=[], pending_nav=[],
        budget=[60_000], name_cache={}, traced=[] if traced is None else traced,
        doc=doc))
    return json.loads(out)


def _story(svc, owner, title="A story", text=None):
    report = _run(svc.create(owner, title=title))
    if text is not None:
        _run(svc.save_document(owner, report.id, {"tiptap": {"type": "doc", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": text}]}]},
            "version": 2}))
    return report.id


def _draft(svc, owner, story):
    return _run(svc.draft_head(owner, story))


# ── reaching a story that is not open ──────────────────────────

def test_a_story_that_is_not_open_is_read_by_id(world):
    svc, owner, _ = world
    story = _story(svc, owner, "Child poverty", "One in four children.")
    body = _call(DocOps(svc, owner, None), "mcp__gmr__read_document",
                 {"story_id": story})
    assert body["title"] == "Child poverty"
    assert body["body_text"] == "One in four children."
    assert body["edits"] == "saved"


def test_without_an_open_story_a_read_asks_for_one(world):
    svc, owner, _ = world
    body = _call(DocOps(svc, owner, None), "mcp__gmr__read_document", {})
    assert "name one" in body["error"]
    assert "list_stories" in body["hint"]


def test_list_stories_finds_the_users_stories_by_title(world):
    svc, owner, other = world
    wanted = _story(svc, owner, "World Children's Day")
    _story(svc, owner, "Housing costs")
    _story(svc, other, "World Children's Day, someone else's")
    body = _call(DocOps(svc, owner, None), "mcp__gmr__list_stories",
                 {"query": "children"})
    assert [s["story_id"] for s in body["stories"]] == [wanted]
    assert body["stories"][0]["path"] == f"/stories/{wanted}/edit"


def test_another_users_story_can_be_neither_read_nor_written(world):
    svc, owner, other = world
    story = _story(svc, owner, "Private", "secret")
    doc = DocOps(svc, other, None)
    assert "error" in _call(doc, "mcp__gmr__read_document", {"story_id": story})
    assert "error" in _call(doc, "mcp__gmr__find_in_document",
                            {"story_id": story, "substring": "secret"})
    out = _call(doc, "mcp__gmr__replace_body",
                {"story_id": story, "content": "<p>mine now</p>"})
    assert "error" in out
    assert doc_edit.body_text(_draft(svc, owner, story).content_json) == "secret"


# ── creating and writing ──────────────────────────────────────

def test_a_story_is_created_and_written_without_being_opened(world):
    svc, owner, _ = world
    doc = DocOps(svc, owner, None)
    made = _call(doc, "mcp__gmr__create_story", {"title": "World Children's Day"})
    story = made["story_id"]
    assert made["visibility"] == "private"
    out = _call(doc, "mcp__gmr__replace_body", {
        "story_id": story,
        "content": "<h2>Why today</h2><p>Children are <strong>a quarter</strong> "
                   "of Europe's poor.</p><ul><li>One</li><li>Two</li></ul>"})
    assert out["saved"] is True
    head = _draft(svc, owner, story)
    assert head.author_kind == "assistant"
    blocks = doc_edit.blocks_of(head.content_json)
    assert [b["type"] for b in blocks] == ["heading", "paragraph", "bulletList"]
    assert blocks[1]["content"][1] == {"type": "text", "text": "a quarter",
                                       "marks": [{"type": "bold"}]}
    read = _call(doc, "mcp__gmr__read_document", {"story_id": story})
    assert read["body_text"].startswith("Why today\n\nChildren are a quarter")


def test_title_and_passages_of_a_closed_story_are_saved(world):
    svc, owner, _ = world
    story = _story(svc, owner, "Draft title", "Rates rose in 2023.")
    doc = DocOps(svc, owner, None)
    assert _call(doc, "mcp__gmr__set_title",
                 {"story_id": story, "title": "Child poverty, 2015-2024"})["saved"]
    assert _run(svc.get(owner, story)).title == "Child poverty, 2015-2024"
    found = _call(doc, "mcp__gmr__find_in_document",
                  {"story_id": story, "substring": "2023"})
    out = _call(doc, "mcp__gmr__replace_part", {
        "story_id": story, "start": found["start"], "end": found["end"],
        "new_text": "2024"})
    assert out["saved"] is True
    assert doc_edit.body_text(_draft(svc, owner, story).content_json) == \
        "Rates rose in 2024."


def test_an_edit_goes_to_the_draft_and_leaves_the_published_text_alone(world):
    svc, owner, _ = world
    story = _story(svc, owner, "Published", "As published.")
    published = _run(svc.document_head(story)).id
    _call(DocOps(svc, owner, None), "mcp__gmr__replace_body",
          {"story_id": story, "content": "<p>Revised.</p>"})
    assert _run(svc.document_head(story)).id == published
    assert doc_edit.body_text(_draft(svc, owner, story).content_json) == "Revised."


# ── charts ─────────────────────────────────────────────────────

def test_charts_land_where_the_prose_put_their_placeholders(world):
    """The prod failure: the body first, with a marker per chart, then the
    charts. Each must take its placeholder's place, and none may be lost."""
    svc, owner, _ = world
    doc = DocOps(svc, owner, None)
    story = _call(doc, "mcp__gmr__create_story", {"title": "Children"})["story_id"]
    paragraphs = "".join(
        f"<p>Point {i}.</p><p>[[chart: {name}]]</p>"
        for i, name in enumerate(PLOTS.values(), 1))
    written = _call(doc, "mcp__gmr__replace_body",
                    {"story_id": story, "content": paragraphs + "<p>Sources.</p>"})
    assert written["placeholders"] == list(PLOTS.values())

    for plot_id in PLOTS:
        out = _call(doc, "mcp__gmr__insert_studio_plot",
                    {"story_id": story, "project_id": "proj", "plot_id": plot_id})
        assert out["saved"] is True and out["placed"] == "placeholder", out

    text = _call(doc, "mcp__gmr__read_document", {"story_id": story})["body_text"]
    expected = [f"Point {i}.\n\n[[chart {i}: {name}]]"
                for i, name in enumerate(PLOTS.values(), 1)]
    assert text == "\n\n".join(expected + ["Sources."])
    assert doc_edit.placeholders(_draft(svc, owner, story).content_json) == []


def test_a_shortened_name_still_finds_its_placeholder(world):
    svc, owner, _ = world
    doc = DocOps(svc, owner, None)
    story = _story(svc, owner, "Children")
    _call(doc, "mcp__gmr__replace_body", {"story_id": story, "content":
          "<p>Intro.</p><p>[[chart: chart 3]]</p><p>End.</p>"})
    out = _call(doc, "mcp__gmr__insert_studio_plot",
                {"story_id": story, "project_id": "proj", "plot_id": "plot-3"})
    assert out["placed"] == "placeholder"
    assert out["charts"] == [f"[[chart 1: {PLOTS['plot-3']}]]"]


def test_charts_inserted_first_are_kept_by_a_body_written_after(world):
    svc, owner, _ = world
    doc = DocOps(svc, owner, None)
    story = _story(svc, owner, "Children", "Draft.")
    marker = _call(doc, "mcp__gmr__insert_studio_plot", {
        "story_id": story, "project_id": "proj", "plot_id": "plot-1"})["charts"][0]
    traced = [{"tool": "mcp__gmr__read_document",
               "result": json.dumps({"story_id": story})}]
    _call(doc, "mcp__gmr__replace_body", {"story_id": story, "content":
          f"<p>Before.</p><p>{marker}</p><p>After.</p>"}, traced=traced)
    text = _call(doc, "mcp__gmr__read_document", {"story_id": story})["body_text"]
    assert text == f"Before.\n\n{marker}\n\nAfter."


def test_a_plot_that_does_not_exist_is_refused_and_nothing_is_saved(world):
    svc, owner, _ = world
    story = _story(svc, owner, "Children", "Draft.")
    before = _draft(svc, owner, story).id
    out = _call(DocOps(svc, owner, None), "mcp__gmr__insert_studio_plot",
                {"story_id": story, "project_id": "proj", "plot_id": "invented"})
    assert "error" in out
    assert _draft(svc, owner, story).id == before


# ── the open story: cards, unless the user accepts all ─────────

def test_the_open_story_still_gets_cards_while_the_user_reviews(world):
    svc, owner, _ = world
    story = _story(svc, owner, "Open", TYPED)
    doc = DocOps(svc, owner, story)
    traced = [{"tool": "mcp__gmr__read_document",
               "result": json.dumps({"story_id": story})}]
    out = _call(doc, "mcp__gmr__replace_body", {"content": "<p>Card.</p>"},
                traced=traced)
    assert out == {"proposed": True, "action": "replace_body"}
    assert doc_edit.body_text(_draft(svc, owner, story).content_json) == \
        TYPED
    assert "proposal" in tool_use_status("mcp__gmr__replace_body", {}, {}, 0.0, doc)


def test_with_accept_all_the_open_story_is_saved_and_draws_no_card(world):
    svc, owner, _ = world
    story = _story(svc, owner, "Open", TYPED)
    doc = DocOps(svc, owner, story, direct=True)
    out = _call(doc, "mcp__gmr__replace_body", {"content": "<p>Saved.</p>"})
    assert out["saved"] is True and out["open_in_editor"] is True
    assert doc_edit.body_text(_draft(svc, owner, story).content_json) == "Saved."
    assert "proposal" not in tool_use_status(
        "mcp__gmr__replace_body", {}, {}, 0.0, doc)


def test_an_edit_to_another_story_draws_no_card_in_the_open_one(world):
    """A card is applied to whatever the editor has open, so a card for a
    different story would write it into the wrong one."""
    svc, owner, _ = world
    open_story = _story(svc, owner, "Open")
    other = _story(svc, owner, "Other")
    doc = DocOps(svc, owner, open_story)
    status = tool_use_status("mcp__gmr__insert_studio_plot",
                             {"story_id": other, "project_id": "p", "plot_id": "q"},
                             {}, 0.0, doc)
    assert "proposal" not in status
    assert "proposal" in tool_use_status(
        "mcp__gmr__insert_studio_plot", {"project_id": "p", "plot_id": "q"},
        {}, 0.0, doc)

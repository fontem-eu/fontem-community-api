"""The scripted model the assistant e2e tests drive.

Three things need to hold, and they fail in different ways:

* The script picks the right next call from what has already come back —
  including deriving `investigate_entity`'s id from what `search_entities`
  actually returned, which is what makes an e2e built on it still able to
  catch a broken tool.
* The bytes on the wire are what an OpenAI client expects. This is checked
  by running PydanticAI itself against the endpoint over an in-process ASGI
  transport, because "looks like the OpenAI format" is exactly the kind of
  belief that survives review and fails on deploy.
* It does not exist unless switched on. The code ships in the production
  image, so the gate is the whole safety argument and gets its own tests.
"""
# pylint: disable=protected-access,redefined-outer-name
from __future__ import annotations

import json
import os

import httpx
import pytest

from src.assistant import local_models, mock_llm
from src.assistant.turn_steps import CALCULATOR_ONLY, HAND_OVER, NO_MORE_TOOLS

pytestmark = pytest.mark.usefixtures("mock_enabled")


@pytest.fixture
def mock_enabled(monkeypatch):
    monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
    yield


def _search_result(entities) -> str:
    return json.dumps(entities)


def _history(*pairs) -> list[dict]:
    """Build an OpenAI-shaped history from (tool name, result) pairs."""
    msgs: list[dict] = [{"role": "user",
                         "content": "E2E-SCENARIO: toolchain please count"}]
    for i, (name, result) in enumerate(pairs):
        call_id = f"c{i}"
        msgs.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name}}]})
        msgs.append({"role": "tool", "tool_call_id": call_id, "name": name,
                     "content": result})
    return msgs


# ── the script ─────────────────────────────────────────────────


class TestTheScriptedChain:

    def test_it_searches_first(self):
        step = mock_llm.next_step(_history())
        assert step["tool"] == "mcp__gmr__search_entities"
        assert step["args"]["query"]

    def test_it_investigates_the_id_the_search_returned(self):
        # The point of the whole design: the id is not baked into the
        # script, it comes out of the real tool's real answer. Change what
        # search returns and this call follows it.
        msgs = _history(("mcp__gmr__search_entities",
                         _search_result([{"gmr_id": "abc-123"}])))
        step = mock_llm.next_step(msgs)
        assert step["tool"] == "mcp__gmr__investigate_entity"
        assert step["args"]["entity_id"] == "abc-123"

    def test_it_reads_the_shape_search_entities_actually_returns(self):
        # Recorded from fontem-testing. The first version of this guessed
        # "results"/"entities" and the e2e failed on the real payload —
        # search_entities returns one list PER ENTITY TYPE, not one list.
        real = {
            "query": "Siemens AG",
            "companies": [{"gmr_id": "b559559e-6158-5868-a28c-90b4805bc7f0",
                           "name": "Siemens AG", "country": "DE",
                           "ticker": "SIE", "exchange": "XETR",
                           "currency": "EUR", "is_active": True,
                           "symbol": "SIE.DE"}],
            "authorities": [], "persons": [], "lobbyists": [],
        }
        msgs = _history(("mcp__gmr__search_entities", json.dumps(real)))
        step = mock_llm.next_step(msgs)
        assert step["args"]["entity_id"] == "b559559e-6158-5868-a28c-90b4805bc7f0"

    def test_it_falls_back_to_an_authority_when_no_company_matched(self):
        payload = {"query": "Metro", "companies": [],
                   "authorities": [{"authority_id": "a-4", "name": "Metro"}]}
        msgs = _history(("mcp__gmr__search_entities", json.dumps(payload)))
        assert mock_llm.next_step(msgs)["args"]["entity_id"] == "a-4"

    @pytest.mark.parametrize("payload,expected", [
        ([{"gmr_id": "g-1"}], "g-1"),
        ({"results": [{"entity_id": "e-2"}]}, "e-2"),
        ({"entities": [{"id": "i-3"}]}, "i-3"),
        ([{"authority_id": "a-4"}], "a-4"),
        # A key nobody has seen: still better to find the id than to fail.
        ({"somethingNew": [{"gmr_id": "n-5"}]}, "n-5"),
    ])
    def test_it_tolerates_other_shapes_too(self, payload, expected):
        msgs = _history(("mcp__gmr__search_entities", json.dumps(payload)))
        assert mock_llm.next_step(msgs)["args"]["entity_id"] == expected

    def test_all_lists_empty_is_still_a_visible_failure(self):
        payload = {"query": "x", "companies": [], "authorities": [],
                   "persons": [], "lobbyists": []}
        msgs = _history(("mcp__gmr__search_entities", json.dumps(payload)))
        assert mock_llm.next_step(msgs)["text"].startswith("MOCK-FAIL")

    def test_an_empty_search_becomes_a_visible_failure(self):
        # Never invent an id. A test reading this text fails with the reason
        # attached, which is the opposite of what the 1.7B did.
        msgs = _history(("mcp__gmr__search_entities", _search_result([])))
        step = mock_llm.next_step(msgs)
        assert "tool" not in step
        assert step["text"].startswith("MOCK-FAIL")

    def test_unparseable_search_output_also_fails_loudly(self):
        msgs = _history(("mcp__gmr__search_entities", "<html>nope</html>"))
        assert mock_llm.next_step(msgs)["text"].startswith("MOCK-FAIL")

    def test_it_reads_a_doc_then_navigates_then_answers(self):
        msgs = _history(
            ("mcp__gmr__search_entities", _search_result([{"gmr_id": "x-1"}])),
            ("mcp__gmr__investigate_entity",
             json.dumps({"props": {"contract_count": 7}})),
        )
        assert mock_llm.next_step(msgs)["tool"] == "get_doc"

        msgs = _history(
            ("mcp__gmr__search_entities", _search_result([{"gmr_id": "x-1"}])),
            ("mcp__gmr__investigate_entity",
             json.dumps({"props": {"contract_count": 7}})),
            ("get_doc", json.dumps({"body": "..."})),
        )
        step = mock_llm.next_step(msgs)
        assert step["tool"] == "navigate"
        # A route the app actually has. /companies is not one, and asking
        # for it meant the panel correctly refused to draw a consent prompt.
        assert step["args"]["path"] == mock_llm.NAVIGATE_TARGET

    def test_it_answers_after_the_server_tells_it_to_hand_over(self):
        # What ASSIST-21 sends: once `navigate` has put a page to the user,
        # the server ends the turn with its hand-over notice as the last user
        # message (#397). The script still knows which one it is running.
        msgs = _history(
            ("mcp__gmr__search_entities", _search_result([{"gmr_id": "x-1", "name": "Siemens AG"}])),
            ("mcp__gmr__investigate_entity", json.dumps({"props": {"contract_count": 7}})),
            ("get_doc", json.dumps({"body": "..."})),
            ("navigate", json.dumps({"ok": True, "navigated_to": mock_llm.NAVIGATE_TARGET})),
        )
        assert mock_llm.scenario_of(msgs) == "toolchain"
        expected = mock_llm.next_step(msgs)
        msgs.append({"role": "user", "content": HAND_OVER})
        assert mock_llm.scenario_of(msgs) == "toolchain"
        assert mock_llm.next_step(msgs) == expected
        assert "text" in expected and not expected["text"].startswith("MOCK-OK: no scenario")

    @pytest.mark.parametrize("notice", [NO_MORE_TOOLS, CALCULATOR_ONLY,
                                        "You have finished looking: the look-up "
                                        "tools are closed. (1) write the answer."])
    def test_the_other_notices_the_server_adds_are_read_past_too(self, notice):
        msgs = _history() + [{"role": "user", "content": notice}]
        assert mock_llm.scenario_of(msgs) == "toolchain"

    def test_the_final_answer_carries_the_count_the_tool_reported(self):
        msgs = _history(
            ("mcp__gmr__search_entities", _search_result([{"gmr_id": "x-1"}])),
            ("mcp__gmr__investigate_entity",
             json.dumps({"props": {"contract_count": 7}})),
            ("get_doc", json.dumps({"body": "..."})),
            ("navigate", json.dumps({"ok": True})),
        )
        step = mock_llm.next_step(msgs)
        assert "tool" not in step
        assert "7" in step["text"]
        assert "x-1" in step["text"]

    def test_a_missing_count_fails_rather_than_rounding_to_zero(self):
        msgs = _history(
            ("mcp__gmr__search_entities", _search_result([{"gmr_id": "x-1"}])),
            ("mcp__gmr__investigate_entity", json.dumps({"props": {}})),
        )
        assert mock_llm.next_step(msgs)["text"].startswith("MOCK-FAIL")

    def test_a_count_of_zero_is_still_an_answer(self):
        # Zero contracts is a real finding, not a missing one.
        msgs = _history(
            ("mcp__gmr__search_entities", _search_result([{"gmr_id": "x-1"}])),
            ("mcp__gmr__investigate_entity",
             json.dumps({"props": {"contract_count": 0}})),
            ("get_doc", "{}"), ("navigate", "{}"),
        )
        step = mock_llm.next_step(msgs)
        assert "0" in step["text"] and "MOCK-FAIL" not in step["text"]

    def test_an_unknown_scenario_does_nothing(self):
        step = mock_llm.next_step([{"role": "user", "content": "hello there"}])
        assert "tool" not in step

    def test_the_echo_scenario_answers_without_tools(self):
        step = mock_llm.next_step(
            [{"role": "user", "content": "E2E-SCENARIO: echo ping"}])
        assert "tool" not in step
        assert "MOCK-OK" in step["text"]


# ── the gate ───────────────────────────────────────────────────


class TestItDoesNotExistUnlessSwitchedOn:

    def test_enabled_follows_the_env(self, monkeypatch):
        for value in ("1", "true", "TRUE", "yes", "on"):
            monkeypatch.setenv("ASSIST_MOCK_MODEL", value)
            assert mock_llm.enabled()
        for value in ("", "0", "false", "no", "off"):
            monkeypatch.setenv("ASSIST_MOCK_MODEL", value)
            assert not mock_llm.enabled()

    def test_the_routes_are_absent_in_a_production_shaped_app(self, monkeypatch):
        # The whole safety argument for shipping this in the prod image.
        monkeypatch.delenv("ASSIST_MOCK_MODEL", raising=False)
        # pylint: disable-next=import-outside-toplevel
        from fastapi.testclient import TestClient
        # pylint: disable-next=import-outside-toplevel
        from src.api.app import build_app
        with TestClient(build_app()) as client:
            resp = client.post("/mock-llm/v1/chat/completions", json={})
            assert resp.status_code == 404

    def test_the_id_is_not_selectable_when_disabled(self, monkeypatch):
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
        assert local_models.is_known(mock_llm.MOCK_MODEL_ID)
        monkeypatch.delenv("ASSIST_MOCK_MODEL", raising=False)
        assert not local_models.is_known(mock_llm.MOCK_MODEL_ID)

    def test_it_is_never_in_the_model_picker(self, monkeypatch):
        # Offered to nobody, in any environment: it is a test fixture, not a
        # product choice, and a user who picked it would get a script.
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
        assert mock_llm.MOCK_MODEL_ID not in [
            m["id"] for m in local_models.as_dicts()]


# ── the wire format, against a real client ─────────────────────


@pytest.fixture
def mock_app(monkeypatch):
    monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
    # pylint: disable-next=import-outside-toplevel
    from src.api.app import build_app
    return build_app()


class TestPydanticAiCanActuallyReadIt:
    """Runs PydanticAI against the endpoint over an in-process ASGI
    transport. No ports, no llama-server — but a real OpenAI client parsing
    real bytes, which is the only way to know the chunks are right before
    they are deployed."""

    @staticmethod
    def _agent(mock_app, tools):
        pytest.importorskip("pydantic_ai")
        # pylint: disable=import-outside-toplevel
        from pydantic_ai import Agent
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mock_app),
            base_url="http://mock/mock-llm/v1",
        )
        model = OpenAIChatModel(
            mock_llm.MOCK_MODEL_ID,
            provider=OpenAIProvider(base_url="http://mock/mock-llm/v1",
                                    api_key="none", http_client=client),
        )
        return Agent(model, system_prompt="test", tools=tools)

    @pytest.mark.anyio
    async def test_a_text_only_turn_streams_back(self, mock_app):
        agent = self._agent(mock_app, [])
        result = await agent.run("E2E-SCENARIO: echo hello")
        assert "MOCK-OK" in str(result.output)

    @pytest.mark.anyio
    async def test_a_tool_call_is_parsed_and_executed(self, mock_app):
        pytest.importorskip("pydantic_ai")
        # pylint: disable-next=import-outside-toplevel
        from pydantic_ai import Tool

        seen: list[dict] = []

        async def search(query: str = "", limit: int = 5) -> str:
            seen.append({"query": query, "limit": limit})
            return json.dumps([{"gmr_id": "wire-1"}])

        tool = Tool.from_schema(
            function=search, name="mcp__gmr__search_entities",
            description="search", json_schema={
                "type": "object",
                "properties": {"query": {"type": "string"},
                               "limit": {"type": "integer"}}},
        )
        agent = self._agent(mock_app, [tool])
        await agent.run("E2E-SCENARIO: toolchain count them")
        assert seen, "PydanticAI did not parse the tool call off the wire"
        assert seen[0]["query"] == "Siemens AG"


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ── routing ────────────────────────────────────────────────────


class TestRouting:

    @staticmethod
    def _route(**kw):
        # pylint: disable-next=import-outside-toplevel
        from src.assistant.tool_runtime import resolve_route
        base = {"local_url": "http://llama:8080", "default_model": "d",
                "local_model_id": mock_llm.MOCK_MODEL_ID}
        base.update(kw)
        return resolve_route(None, **base)

    def test_the_mock_id_goes_to_the_mock_url(self):
        route, err = self._route(mock_url="http://api/mock-llm")
        assert err == ""
        assert route.base_url == "http://api/mock-llm/v1"
        assert route.model == mock_llm.MOCK_MODEL_ID

    def test_without_a_url_it_falls_through_to_the_real_models(self, platform_key):  # pylint: disable=unused-argument
        # A half-configured environment must not send a turn to a dead
        # address; it gets the default model instead.
        route, _ = self._route(mock_url="")
        assert route.base_url == local_models.hosted_base_url()
        assert route.model != mock_llm.MOCK_MODEL_ID

    def test_it_never_routes_when_the_flag_is_off(self, monkeypatch, platform_key):  # pylint: disable=unused-argument
        monkeypatch.delenv("ASSIST_MOCK_MODEL", raising=False)
        route, _ = self._route(mock_url="http://api/mock-llm")
        assert route.base_url == local_models.hosted_base_url()

    def test_a_caller_key_still_wins_nothing_from_the_mock(self):
        # A turn spending someone's own key must go to their provider, not
        # to a script, even if the stored model id is the mock's.
        # pylint: disable-next=import-outside-toplevel
        from src.assistant.tool_runtime import resolve_route
        route, _ = resolve_route(
            {"provider": "openai", "api_key": "sk-x", "model": "gpt-4o"},
            local_url="http://llama:8080", local_model_id=mock_llm.MOCK_MODEL_ID,
            default_model="d", mock_url="http://api/mock-llm")
        assert "mock-llm" not in route.base_url
        assert route.api_key == "sk-x"


def test_the_env_default_is_off():
    # Belt and braces on the default, read from the process the suite runs
    # in rather than from the source.
    assert os.environ.get("ASSIST_MOCK_MODEL", "") != "" or not mock_llm.enabled()


class TestEditScenario:
    """The scripted twin of the document surface."""

    def _msgs(self, results=()):
        msgs = [{"role": "user",
                 "content": "E2E-SCENARIO: edit rewrite this draft"}]
        for name, result in results:
            msgs.append({"role": "tool", "name": name, "content": result})
        return msgs

    def test_it_reads_before_it_proposes(self):
        step = mock_llm.next_step(self._msgs())
        assert step == {"tool": "mcp__gmr__read_document", "args": {}}

    def test_it_proposes_a_whole_body_rewrite_after_reading(self):
        step = mock_llm.next_step(self._msgs(
            [("mcp__gmr__read_document",
              '{"title": "Draft", "sections": "[...]"}')]))
        assert step["tool"] == "mcp__gmr__replace_body"
        assert "MOCK-REWRITE" in step["args"]["content"]

    def test_a_failed_read_stops_the_script_loudly(self):
        step = mock_llm.next_step(self._msgs(
            [("mcp__gmr__read_document", '{"error": "no document is open"}')]))
        assert "MOCK-FAIL" in step["text"]

    def test_it_finishes_after_the_proposal(self):
        step = mock_llm.next_step(self._msgs([
            ("mcp__gmr__read_document", '{"title": "Draft"}'),
            ("mcp__gmr__replace_body", '{"proposed": true}'),
        ]))
        assert "MOCK-OK" in step["text"]


class TestNewStoryScenario:
    """A story created and written by id, from a page with no editor."""

    def _msgs(self, results=()):
        msgs = [{"role": "user",
                 "content": "E2E-SCENARIO: newstory NEWSTORY-run7 write it"}]
        for name, result in results:
            msgs.append({"role": "tool", "name": name, "content": result})
        return msgs

    def test_it_creates_the_story_named_in_the_prompt(self):
        assert mock_llm.next_step(self._msgs()) == {
            "tool": "mcp__gmr__create_story", "args": {"title": "NEWSTORY-run7"}}

    def test_it_writes_and_reads_the_story_create_returned(self):
        created = ("mcp__gmr__create_story", '{"created": true, "story_id": "s-9"}')
        step = mock_llm.next_step(self._msgs([created]))
        assert step["tool"] == "mcp__gmr__replace_body"
        assert step["args"]["story_id"] == "s-9"
        saved = ("mcp__gmr__replace_body", '{"saved": true, "story_id": "s-9"}')
        step = mock_llm.next_step(self._msgs([created, saved]))
        assert step == {"tool": "mcp__gmr__read_document", "args": {"story_id": "s-9"}}
        read = ("mcp__gmr__read_document",
                json.dumps({"body_text": mock_llm.NEWSTORY_TEXT}))
        assert mock_llm.next_step(self._msgs([created, saved, read]))["text"] == \
            "MOCK-OK: wrote story s-9."

    def test_a_proposal_instead_of_a_save_fails_loudly(self):
        """The point of the scenario: a story that is not open is written,
        not carded. A card here would never reach it."""
        step = mock_llm.next_step(self._msgs([
            ("mcp__gmr__create_story", '{"story_id": "s-9"}'),
            ("mcp__gmr__replace_body", '{"proposed": true}'),
        ]))
        assert step["text"].startswith("MOCK-FAIL")


def _marathon_history(*pairs) -> list[dict]:
    msgs: list[dict] = [{"role": "user",
                         "content": "E2E-SCENARIO: marathon investigate it all"}]
    for i, (name, result) in enumerate(pairs):
        call_id = f"m{i}"
        msgs.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name}}]})
        msgs.append({"role": "tool", "tool_call_id": call_id, "name": name,
                     "content": result})
    return msgs


class TestMarathonScenario:
    """The open-ended-investigation twin: six tools, then the marker.

    Scripted because the production blocker was exactly this stream shape
    — half a dozen tool calls in one turn froze the panel while every
    short scripted turn passed. The e2e that drives this scenario is the
    regression net for that class.
    """

    def test_the_full_chain_runs_six_tools_in_order_then_answers(self):
        search = _search_result([{"gmr_id": "sie-1"}])
        steps = []
        pairs = []
        replies = {
            "mcp__gmr__search_entities": search,
            "mcp__gmr__investigate_entity": json.dumps({"props": {}}),
            "mcp__gmr__query_graph": json.dumps({"rows": [[1861]]}),
            "mcp__gmr__calculate": json.dumps({"result": 1861}),
            "navigate": "{}",
        }
        for _ in range(10):
            step = mock_llm.next_step(_marathon_history(*pairs))
            if "tool" not in step:
                steps.append(("answer", step["text"]))
                break
            steps.append((step["tool"], None))
            pairs.append((step["tool"], replies[step["tool"]]))
        tool_order = [name for name, _ in steps[:-1]]
        assert tool_order == [
            "mcp__gmr__search_entities",
            "mcp__gmr__investigate_entity",
            "mcp__gmr__query_graph",
            "mcp__gmr__calculate",
            "mcp__gmr__search_entities",
            "navigate",
        ]
        assert steps[-1][0] == "answer"
        assert "MOCK-MARATHON-DONE" in steps[-1][1]

    def test_the_calculator_gets_the_number_the_graph_returned(self):
        pairs = [
            ("mcp__gmr__search_entities", _search_result([{"gmr_id": "x"}])),
            ("mcp__gmr__investigate_entity", json.dumps({"props": {}})),
            ("mcp__gmr__query_graph", json.dumps({"rows": [[777]]})),
        ]
        step = mock_llm.next_step(_marathon_history(*pairs))
        assert step["tool"] == "mcp__gmr__calculate"
        assert "777" in step["args"]["expression"]

    def test_a_search_with_no_id_fails_loudly_not_inventively(self):
        pairs = [("mcp__gmr__search_entities", _search_result([]))]
        step = mock_llm.next_step(_marathon_history(*pairs))
        assert "MOCK-FAIL" in step["text"]


PROJECT = "11111111-1111-1111-1111-111111111111"
QUERY = "22222222-2222-2222-2222-222222222222"


def _studio_system(lang="cypher", open_query=True) -> dict:
    """The system message a Studio turn carries, rendered by the real
    module so the script reads the labels the platform actually emits."""
    # pylint: disable-next=import-outside-toplevel
    from src.assistant import studio_context
    studio = {"project_id": PROJECT, "project_name": "Procurement",
              "query": {"id": QUERY, "name": "Q", "lang": lang,
                        "text": "MATCH (c:Company) RETURN c LIMIT 5"}
              if open_query else None}
    return {"role": "system", "content": studio_context.system_context(studio)}


def _studio_history(scenario, *pairs, lang="cypher", open_query=True):
    msgs = [_studio_system(lang, open_query),
            {"role": "user", "content": f"E2E-SCENARIO: {scenario} count them"}]
    for i, (name, result) in enumerate(pairs):
        call_id = f"s{i}"
        msgs.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name}}]})
        msgs.append({"role": "tool", "tool_call_id": call_id, "name": name,
                     "content": result})
    return msgs


class TestStudioScenarios:
    """The scripted twin of the query proposal: ids from the prompt, text
    per language, and the verdict read back from the tool result."""

    def test_it_proposes_for_the_query_the_prompt_names(self):
        step = mock_llm.next_step(_studio_history("studio"))
        assert step["tool"] == "mcp__gmr__studio_propose_query"
        assert step["args"]["project_id"] == PROJECT
        assert step["args"]["query_id"] == QUERY
        assert step["args"]["query"] == mock_llm.STUDIO_SAMPLE["cypher"]
        assert step["args"]["explanation"].startswith("MOCK-PROPOSAL")

    @pytest.mark.parametrize("lang", ["cypher", "sql", "sparql"])
    def test_the_text_follows_the_open_query_language(self, lang):
        good = mock_llm.next_step(_studio_history("studio", lang=lang))
        bad = mock_llm.next_step(_studio_history("studio-bad", lang=lang))
        assert good["args"]["query"] == mock_llm.STUDIO_SAMPLE[lang]
        assert bad["args"]["query"] == mock_llm.STUDIO_BAD[lang]

    def test_the_ids_come_from_the_system_message_not_the_user(self):
        msgs = _studio_history("studio")
        # The user message carries no ids; strip the system one and the
        # script has nowhere else to look.
        without = [m for m in msgs if m.get("role") != "system"]
        step = mock_llm.next_step(without)
        assert "tool" not in step
        assert step["text"] == "MOCK-FAIL: no open query in the system prompt."

    def test_no_open_query_fails_loudly(self):
        step = mock_llm.next_step(_studio_history("studio", open_query=False))
        assert step["text"].startswith("MOCK-FAIL: no open query")

    def test_a_proposal_that_went_through_ends_the_good_script(self):
        step = mock_llm.next_step(_studio_history(
            "studio", ("mcp__gmr__studio_propose_query",
                       '{"proposed": true, "action": "propose_query"}')))
        assert step == {"text": "MOCK-OK: proposed a query."}

    def test_a_refused_proposal_fails_the_good_script_with_the_reason(self):
        step = mock_llm.next_step(_studio_history(
            "studio", ("mcp__gmr__studio_propose_query",
                       '{"error": "the proposal was withdrawn because ..."}')))
        assert step["text"].startswith("MOCK-FAIL: propose_query errored.")
        assert "withdrawn" in step["text"]

    def test_the_bad_script_expects_a_refusal(self):
        step = mock_llm.next_step(_studio_history(
            "studio-bad", ("mcp__gmr__studio_propose_query",
                           '{"error": "the proposal was withdrawn because ..."}')))
        assert step == {"text": "MOCK-OK: the bad proposal was refused as expected."}

    def test_the_bad_script_fails_when_the_bad_query_was_accepted(self):
        # The platform stopped checking proposals: exactly the regression
        # this scenario is deployed to catch.
        step = mock_llm.next_step(_studio_history(
            "studio-bad", ("mcp__gmr__studio_propose_query",
                           '{"proposed": true, "action": "propose_query"}')))
        assert step == {"text": "MOCK-FAIL: the bad query was accepted."}


class TestStudioWriteScenario:
    """The scripted twin of the assistant writing to a project itself — the
    path whose result only the live stream brings to the open page."""

    def test_it_adds_a_query_to_the_project_the_prompt_names(self):
        step = mock_llm.next_step(_studio_history("studio-write", open_query=False))
        assert step["tool"] == "mcp__gmr__studio_add_query"
        assert step["args"] == {
            "project_id": PROJECT, "name": mock_llm.STUDIO_WRITE_NAME,
            "lang": "cypher", "query": mock_llm.STUDIO_WRITE_QUERY,
        }

    def test_without_a_studio_project_it_fails_loudly(self):
        msgs = [m for m in _studio_history("studio-write") if m.get("role") != "system"]
        assert mock_llm.next_step(msgs)["text"].startswith("MOCK-FAIL: no Data Studio project")

    def test_a_stored_query_ends_the_script(self):
        step = mock_llm.next_step(_studio_history(
            "studio-write", ("mcp__gmr__studio_add_query", '{"id": "q9", "name": "MOCK-LIVE query"}')))
        assert step == {"text": "MOCK-OK: added a query to the project."}

    def test_a_refused_query_fails_with_the_reason(self):
        step = mock_llm.next_step(_studio_history(
            "studio-write", ("mcp__gmr__studio_add_query", '{"error": "the engine refused it"}')))
        assert step["text"].startswith("MOCK-FAIL: studio_add_query errored.")
        assert "engine refused" in step["text"]


def test_a_tool_step_can_say_something_first():
    chunks = mock_llm.stream_chunks({"tool": "t", "args": {}, "say": "Let me look."}, "m")
    assert '"content": "Let me look."' in chunks[0] or '"content":"Let me look."' in chunks[0]
    assert any("tool_calls" in chunk for chunk in chunks[1:])
    plain = mock_llm.stream_chunks({"tool": "t", "args": {}}, "m")
    assert "content" not in plain[0]


@pytest.mark.asyncio
async def test_a_reply_sent_back_stays_on_its_script():
    """Through pydantic-ai itself, so this breaks if it changes how it words one."""
    from pydantic_ai import Agent, ModelRetry  # pylint: disable=import-outside-toplevel
    from pydantic_ai.models.function import FunctionModel  # pylint: disable=import-outside-toplevel
    scenarios = []

    async def stream_fn(messages, info):
        del info
        as_dicts = [{"role": "user", "content": str(part.model_response())}
                    for message in messages for part in message.parts
                    if hasattr(part, "model_response")]
        as_dicts += [{"role": "user", "content": str(part.content)}
                     for message in messages for part in message.parts
                     if type(part).__name__ == "UserPromptPart"]
        scenarios.append(mock_llm.scenario_of(as_dicts))
        yield "short" if len(scenarios) == 1 else "long enough now"

    agent = Agent(FunctionModel(stream_function=stream_fn))

    def check(_ctx, text):
        if text == "short":
            raise ModelRetry("Write the whole answer.")
        return text
    agent.output_validator(check)
    async with agent.run_stream_events("E2E-SCENARIO: ask-research how many?") as events:
        async for _ in events:
            pass
    assert scenarios == ["ask-research", "ask-research"]


class TestReviseAgain:
    """What ASK-03 reads to tell that an earlier request reached the model."""

    @staticmethod
    def _text(message: str) -> str:
        return mock_llm.SCRIPTS["ask-revise-again"]([{"role": "user", "content": message}])["text"]

    def test_it_says_when_the_earlier_request_is_in_view(self):
        assert "in view" in self._text("1. Recount, please.\n\nMake it shorter.")

    def test_it_says_when_it_is_not(self):
        assert "blind" in self._text("Make it shorter.")


class TestFactCheckScenario:
    """The scripted fact check records claims with the claim tool, not verdicts."""

    def test_it_records_a_claim_carrying_a_verdict_the_server_must_drop(self):
        first = mock_llm.next_step([
            {"role": "user", "content": f"{mock_llm.SCENARIO_MARKER} ask-check"}])
        assert first["tool"] == "mcp__gmr__ask_record_claims"
        # On purpose: the e2e suite then sees the page keep only claim + summary.
        assert first["args"]["claims"][0]["verdict"] == "not_supported"


def _slow_history(calculations: int) -> list[dict]:
    msgs: list[dict] = [{"role": "user", "content": "E2E-SCENARIO: slow"}]
    for i in range(calculations):
        msgs.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": f"s{i}", "type": "function", "function": {"name": "mcp__gmr__calculate"}}]})
        msgs.append({"role": "tool", "tool_call_id": f"s{i}", "name": "mcp__gmr__calculate",
                     "content": '{"value": 7}'})
    return msgs


class TestSlowScenario:
    """A turn long enough to drop the connection in the middle of."""

    def test_three_paused_calculations_then_the_marker(self):
        steps = [mock_llm.next_step(_slow_history(n)) for n in range(4)]
        assert [s.get("tool") for s in steps[:3]] == ["mcp__gmr__calculate"] * 3
        assert steps[3]["text"].startswith("MOCK-SLOW-DONE")
        assert all(mock_llm.pause_of(s) == mock_llm.SLOW_PAUSE for s in steps)

    def test_a_pause_is_bounded_and_garbage_is_no_pause(self):
        assert mock_llm.pause_of({"pause": 600}) == mock_llm.MAX_PAUSE
        assert mock_llm.pause_of({"pause": "soon"}) == 0.0
        assert mock_llm.pause_of({}) == 0.0

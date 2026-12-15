"""The administrators' record of every turn (src/assistant/audit_log.py).

Read off the stream: what was asked, what was said, which tools ran, what it
cost, and how it ended — including a turn whose reader walked away, and a
visitor's chat turn, which leaves nothing anywhere else.
"""
# pylint: disable=missing-function-docstring,protected-access
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest

from src.assistant import audit_log, local_models, spending
from src.assistant.audit_log import AuditLog, Interaction
from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService, ChatRequest
from src.assistant.tokens import TokenUsage
from src.infra.memory.mem_ai_audit_repo import InMemoryAiAudit


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _priced():
    """The model a turn is billed on, as the provider's configuration prices it."""
    return local_models.resolve(local_models.HOSTED_DEFAULT_ID)


async def drain(gen) -> list[str]:
    return [line async for line in gen]


class Proxy:
    def __init__(self, *lines: str, fail_after: int | None = None) -> None:
        self.lines = list(lines)
        self.fail_after = fail_after
        self.calls: list[dict] = []

    async def stream(self, payload: dict):
        self.calls.append(payload)
        for i, line in enumerate(self.lines):
            if self.fail_after is not None and i == self.fail_after:
                raise RuntimeError("upstream went away")
            yield line


def service(proxy: Proxy, record: InMemoryAiAudit) -> AssistantService:
    return AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy,
        base_system_prompt="Test.", turn_limits=TurnLimits(max_turns=10, max_chars=5000),
        context_char_budget=3000, audit=AuditLog(record))


# ── reading a turn ──────────────────────────────────────────────

def test_a_chat_turn_is_kept_with_its_text_tools_and_cost():
    turn = Interaction(surface="chat", user_id="u1", question="Who won?", model=_priced().id)
    for line in (sse("chunk", {"text": "Acme "}), sse("chunk", {"delta": {"text": "won."}}),
                 sse("tool_result", {"call_id": "c1", "tool": "search_entities",
                                     "args": {"q": "x" * 2000}, "result": "{...}",
                                     "bytes": 99, "truncated": True, "elapsed": 0.4}),
                 sse("usage", {"input_tokens": 1000, "output_tokens": 200, "cached_tokens": 400}),
                 "not an event at all"):
        turn.observe(line)
    row = turn.close()
    assert (row["status"], row["reply"], row["asker"], row["question"]) == (
        "ok", "Acme won.", "user", "Who won?")
    [tool] = row["tools"]
    assert tool["tool"] == "search_entities" and tool["call_id"] == "c1" and tool["truncated"]
    assert len(tool["args"]) <= audit_log.TOOL_ARGS_CHARS + 1 and "result" not in tool
    assert (row["tokens_in"], row["tokens_out"], row["tokens_cached"]) == (1000, 200, 400)
    assert row["cost_micro_eur"] == spending.cost_micro_eur(
        _priced(), TokenUsage(input_tokens=1000, output_tokens=200, cached_tokens=400)) > 0
    assert row["duration_ms"] >= 0 and row["finished_at"] >= row["created_at"]


def test_nothing_is_charged_on_the_askers_own_key_or_a_free_model(monkeypatch):
    # The scripted e2e model is the free one left since the local model was
    # retired (2026-11-17); visitors are answered by DeepSeek, which is priced.
    monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
    usage = sse("usage", {"input_tokens": 1000, "output_tokens": 200})
    for turn in (Interaction("chat", "u1", "q", model=_priced().id, own_key=True),
                 Interaction("chat", None, "q", model="mock-e2e")):
        turn.observe(usage)
        assert turn.close()["cost_micro_eur"] == 0


def test_how_a_turn_ended():
    errored = Interaction("chat", None, "q")
    errored.observe(sse("chunk", {"text": "Part"}))
    errored.observe(sse("error", {"error": "the model timed out"}))
    assert (errored.close()["status"], errored.error) == ("error", "the model timed out")
    assert Interaction("chat", None, "q").close()["status"] == "empty"
    assert Interaction("chat", None, "q").close(cancelled=True)["status"] == "cancelled"
    failed = Interaction("chat", None, "q").close(failure=ValueError("boom"))
    assert (failed["status"], failed["error"]) == ("error", "ValueError: boom")


def test_a_question_sent_to_search_is_kept_as_routed():
    turn = Interaction("ask", None, "acme")
    turn.observe(sse("ask_route", {"route": "lookup", "confidence": 0.95, "layer": "rules",
                                   "ask_id": "q-1", "answers": False}))
    turn.observe(sse("ask_done", {"ask_id": "q-1", "answered": False}))
    row = turn.close()
    assert (row["status"], row["ask_id"], row["asker"]) == ("routed", "q-1", "visitor")
    assert row["details"] == {"route": "lookup", "route_layer": "rules", "route_confidence": 0.95}


def test_a_refused_question_keeps_what_the_check_said():
    turn = Interaction("ask", None, "something vile")
    turn.observe(sse("ask_refused", {"reason": "check", "message": "Abusive.",
                                     "categories": ["abuse"]}))
    turn.observe(sse("ask_done", {"answered": False, "refused": True}))
    row = turn.close()
    assert row["status"] == "refused"
    assert row["details"]["check"] == {"message": "Abusive.", "categories": ["abuse"],
                                       "reason": "check"}


def test_an_answer_keeps_the_text_the_page_shows_not_the_raw_stream():
    turn = Interaction("ask", "u1", "How many?")
    turn.observe(sse("ask_started", {"answer_id": "a-1", "model": _priced().id}))
    turn.observe(sse("chunk", {"text": "Let me look. "}))
    turn.observe(sse("chunk", {"text": "There were 3."}))
    turn.observe(sse("ask_done", {"answer_id": "a-1", "answered": True, "body": "There were 3."}))
    row = turn.close()
    assert (row["status"], row["reply"], row["answer_id"], row["model"]) == (
        "ok", "There were 3.", "a-1", _priced().id)


def test_a_runaway_turn_is_still_one_bounded_record():
    turn = Interaction("chat", None, "q")
    for _ in range(audit_log.MAX_TOOLS + 10):
        turn.observe(sse("tool_result", {"tool": "t", "args": {}}))
    assert len(turn.close()["tools"]) == audit_log.MAX_TOOLS


# ── keeping it ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_finished_turn_is_kept_before_the_stream_closes():
    record = InMemoryAiAudit()
    lines = [sse("chunk", {"text": "Hi"})]

    async def stream():
        for line in lines:
            yield line

    out = await drain(AuditLog(record).recorded(Interaction("chat", None, "hello"), stream()))
    assert out == lines
    [row] = record.rows
    assert (row["question"], row["reply"], row["status"]) == ("hello", "Hi", "ok")


@pytest.mark.asyncio
async def test_a_turn_the_reader_walked_away_from_is_kept_too():
    record = InMemoryAiAudit()

    async def endless():
        yield sse("chunk", {"text": "Partly "})
        yield sse("chunk", {"text": "said"})
        await asyncio.sleep(3600)

    gen = AuditLog(record).recorded(Interaction("chat", "u1", "q"), endless())
    assert "Partly" in await gen.__anext__()
    await gen.aclose()
    await audit_log.settle()
    [row] = record.rows
    assert (row["status"], row["reply"]) == ("cancelled", "Partly ")


@pytest.mark.asyncio
async def test_a_failing_stream_is_kept_as_an_error_and_still_raises():
    record = InMemoryAiAudit()

    async def broken():
        yield sse("chunk", {"text": "a"})
        raise RuntimeError("engine died")

    with pytest.raises(RuntimeError):
        await drain(AuditLog(record).recorded(Interaction("chat", None, "q"), broken()))
    assert record.rows[0]["status"] == "error" and "engine died" in record.rows[0]["error"]


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_written_never_breaks_the_answer(caplog):
    record = InMemoryAiAudit()
    record.fails = True

    async def stream():
        yield sse("chunk", {"text": "fine"})

    out = await drain(AuditLog(record).recorded(Interaction("chat", None, "q"), stream()))
    assert out == [sse("chunk", {"text": "fine"})]
    assert "could not keep the record" in caplog.text


@pytest.mark.asyncio
async def test_a_line_it_cannot_read_never_breaks_the_answer(monkeypatch, caplog):
    def explode(self, line):
        raise KeyError(line)
    monkeypatch.setattr(Interaction, "observe", explode)

    async def stream():
        yield "event: chunk\ndata: {}\n\n"

    record = InMemoryAiAudit()
    assert len(await drain(AuditLog(record).recorded(Interaction("chat", None, "q"), stream()))) == 1
    assert len(record.rows) == 1 and "could not read a line" in caplog.text


@pytest.mark.asyncio
async def test_expired_records_are_deleted_at_most_hourly():
    record = InMemoryAiAudit()
    log = AuditLog(record, days=30)
    old = Interaction("chat", None, "old")
    old.started_at -= timedelta(days=31)
    record.rows.append({**old.close(), "id": "old"})
    await log.keep(Interaction("chat", None, "new").close())
    assert [r["question"] for r in record.rows] == ["new"]
    record.rows.append({**old.close(), "id": "old-again"})
    await log.keep(Interaction("chat", None, "newer").close())
    assert len(record.rows) == 3  # the next purge is an hour away


@pytest.mark.parametrize("raw, days", [(None, 365), ("90", 90), ("0", 365), ("-5", 365),
                                       ("a year", 365)])
def test_the_retention_period_never_reads_as_forever_or_nothing(monkeypatch, raw, days):
    if raw is None:
        monkeypatch.delenv(audit_log.KEPT_DAYS_ENV, raising=False)
    else:
        monkeypatch.setenv(audit_log.KEPT_DAYS_ENV, raw)
    assert audit_log.kept_days() == days


# ── through the assistant ───────────────────────────────────────

@pytest.mark.asyncio
async def test_a_visitors_chat_turn_is_kept_although_nothing_else_is():
    record = InMemoryAiAudit()
    proxy = Proxy(sse("chunk", {"text": "The map is under Explore."}), sse("done", {}))
    svc = service(proxy, record)
    await drain(svc.turn(ChatRequest(user_id=None, conversation_key="standalone:x",
                                     message="Where is the map?", context_block="",
                                     locale="pt")))
    [row] = record.rows
    assert (row["surface"], row["asker"], row["user_id"], row["question"]) == (
        "chat", "visitor", None, "Where is the map?")
    assert (row["reply"], row["model"], row["locale"], row["conversation_key"]) == (
        "The map is under Explore.", local_models.anonymous_model_id(), "pt", "standalone:x")
    assert row["status"] == "ok" and row["cost_micro_eur"] == 0


@pytest.mark.asyncio
async def test_a_signed_in_chat_turn_is_kept_beside_its_conversation():
    record = InMemoryAiAudit()
    proxy = Proxy(sse("chunk", {"text": "Two."}),
                  sse("usage", {"input_tokens": 10, "output_tokens": 2}), sse("done", {}))
    svc = service(proxy, record)
    await drain(svc.turn(ChatRequest(user_id="u1", conversation_key="standalone:y",
                                     message="How many?", context_block="",
                                     local_model_id=_priced().id)))
    [row] = record.rows
    assert (row["asker"], row["user_id"], row["reply"], row["model"]) == (
        "user", "u1", "Two.", _priced().id)
    assert row["cost_micro_eur"] == spending.cost_micro_eur(
        _priced(), TokenUsage(input_tokens=10, output_tokens=2))


@pytest.mark.asyncio
async def test_an_assistant_without_an_audit_log_records_nothing_and_still_answers():
    proxy = Proxy(sse("chunk", {"text": "Hi"}))
    svc = AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy, base_system_prompt="Test.",
        turn_limits=TurnLimits(max_turns=10, max_chars=5000), context_char_budget=3000)
    out = await drain(svc.turn(ChatRequest(user_id=None, conversation_key="k",
                                           message="hi", context_block="")))
    assert any("Hi" in line for line in out)

"""Small models get the verbs a task needs, not the instrument panel.

The staging gate caught the regression this exists to prevent: the tool
surface grew past sixteen with the tooling rework, and the 1.7B stopped
selecting `navigate` — the repo had already measured that width breaking a
4B outright. The boundary reuses the schema tier: a model too small to
carry the schema in prefill is too small to choose among twenty tools.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from src.assistant import calc_tools, engine_tools, schema_context
from src.assistant.engine_tools import compact_for, turn_tool_specs

ROUTES = [{"path": "/map", "description": "Atlas"}]


def _names(specs):
    return [t["function"]["name"] for t in specs]


def test_the_compact_surface_is_at_most_the_width_that_worked():
    # ~12 tools navigated fine for months; sixteen broke a 4B. The compact
    # surface must stay at or under the proven width, editor or not.
    assert len(turn_tool_specs([], False, ROUTES, compact=True)) <= 12
    assert len(turn_tool_specs([], True, ROUTES, compact=True)) <= 14
    # One more with a Studio query open: the only way to change that query
    # is the proposal verb, and a small model without it reaches for
    # update_query and is refused.
    assert len(turn_tool_specs([], False, ROUTES, compact=True,
                               studio_editor=True)) <= 13
    assert len(turn_tool_specs([], True, ROUTES, compact=True,
                               studio_editor=True)) <= 15


def test_compact_keeps_every_loop_closable():
    names = _names(turn_tool_specs([], True, ROUTES, compact=True))
    # The discovery chain, the document loop, arithmetic, and the Studio
    # loop from create to RUN. Dropping a verb that closes a loop would
    # trade the navigation regression for a thrash regression.
    for needed in ("navigate", "mcp__gmr__search_entities",
                   "mcp__gmr__read_document", "mcp__gmr__replace_body",
                   "mcp__gmr__calculate", "mcp__gmr__studio_create_project",
                   "mcp__gmr__studio_add_query", "mcp__gmr__studio_run_query"):
        assert needed in names, needed


def test_full_surface_is_unchanged_by_default():
    assert "mcp__gmr__query_graph" in _names(turn_tool_specs([], False, ROUTES))
    assert "mcp__gmr__query_graph" not in _names(
        turn_tool_specs([], False, ROUTES, compact=True))


def test_the_boundary_is_the_schema_tier(small_local_model):
    assert compact_for({"local_model_id": small_local_model.id}) is True
    assert compact_for({"local_model_id": "deepseek-v4.1-flash"}) is False
    assert compact_for({"local_model_id": "gpt-oss-120b"}) is False
    assert compact_for({"local_model_id": "minimax-m3"}) is False


def test_the_mock_model_gets_the_full_surface_where_it_exists(monkeypatch):
    # The scripted e2e model stands in for the frontier models; `resolve`
    # falling back to the smallest local model quietly gave it the compact
    # tier, which trimmed query_graph out of the marathon scenario and
    # failed the ASSIST-27 gate on a five-call chain.
    monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
    assert compact_for({"local_model_id": "mock-e2e"}) is False
    monkeypatch.delenv("ASSIST_MOCK_MODEL")
    # Outside an e2e environment the id is just a stale preference row and
    # falls back with the default model's tier: DeepSeek's, the full one.
    assert compact_for({"local_model_id": "mock-e2e"}) is False


def test_a_byok_credential_always_gets_the_full_surface(small_local_model):
    payload = {"local_model_id": small_local_model.id,
               "credential": {"provider": "mistral", "api_key": "k"}}
    assert compact_for(payload) is False


def test_the_two_tiers_share_one_boundary(small_local_model):
    # If the schema threshold ever moves, the surface moves with it —
    # deliberately one decision, not two that can drift.
    assert engine_tools.compact_for(
        {"local_model_id": small_local_model.id}) == (
        small_local_model.context_tokens < schema_context.SCHEMA_MIN_CONTEXT_TOKENS)


def _calculate(specs):
    return next(t["function"] for t in specs if t["function"]["name"] == calc_tools.CALC_TOOL_NAME)


def test_only_a_model_off_the_compact_surface_is_told_about_python(monkeypatch):
    monkeypatch.setattr(calc_tools, "SANDBOX_URL", "http://sandbox:8002")
    small = engine_tools.turn_tool_specs([], False, [], compact=True)
    large = engine_tools.turn_tool_specs([], False, [], compact=False)
    assert "read_csv" not in _calculate(small)["description"]
    assert "read_csv" in _calculate(large)["description"]


def test_without_the_sandbox_no_model_is(monkeypatch):
    monkeypatch.setattr(calc_tools, "SANDBOX_URL", "")
    assert "read_csv" not in _calculate(engine_tools.turn_tool_specs([], False, []))["description"]

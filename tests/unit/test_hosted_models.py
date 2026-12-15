"""The hosted models the platform pays for.

`resolve_route` decides whether a turn leaves the cluster and whose key pays
for it. These models are the first built-ins that cost money per turn, so the
questions worth pinning are: does a user's own key still win, does an
unconfigured environment say so instead of failing mid-stream, and can a hosted
model's provider name ever reach llama-server. Since 2026-11-17 no local model
is offered: everyone, signed in or not, is answered by DeepSeek V4.1 Flash.
"""
from __future__ import annotations

import importlib

import pytest

from src.assistant import local_models, tool_runtime


@pytest.fixture(name="with_key")
def _with_key(monkeypatch):
    monkeypatch.setenv("HOSTED_LLM_API_KEY", "platform-key")
    importlib.reload(local_models)
    yield
    importlib.reload(local_models)


@pytest.fixture(name="without_key")
def _without_key(monkeypatch):
    monkeypatch.delenv("HOSTED_LLM_API_KEY", raising=False)
    importlib.reload(local_models)
    yield
    importlib.reload(local_models)


# --- what the picker offers -------------------------------------------------

def test_hosted_models_are_hidden_without_a_key(without_key):  # pylint: disable=unused-argument
    assert local_models.as_dicts() == []


def test_with_a_key_the_list_is_deepseek(with_key):  # pylint: disable=unused-argument
    """The owner's choices: nothing else hosted in the assistant (2026-11-04), and
    no local model either (2026-11-17)."""
    assert [m["id"] for m in local_models.as_dicts()] == ["deepseek-v4.1-flash"]


def test_labels_are_the_models_name_and_the_note_names_the_provider(with_key):  # pylint: disable=unused-argument
    """Owner, 2026-12-15: no provider in the model's name. Where a question goes
    is said once, by the provider's configured name."""
    by_id = {m["id"]: m for m in local_models.as_dicts()}
    assert by_id["deepseek-v4.1-flash"]["label"] == "DeepSeek V4.1 Flash"
    assert by_id["deepseek-v4.1-flash"]["note"] == (
        "Hosted by Test Provider — your question leaves the cluster.")


def test_hosted_flag_is_exposed_so_the_ui_need_not_parse_the_label(with_key):  # pylint: disable=unused-argument
    by_id = {m["id"]: m for m in local_models.as_dicts()}
    assert by_id["deepseek-v4.1-flash"]["hosted"] is True


def test_an_unconfigured_hosted_id_cannot_be_stored(without_key):  # pylint: disable=unused-argument
    assert local_models.is_known("deepseek-v4.1-flash") is False


def test_a_configured_hosted_id_can_be_stored(with_key):  # pylint: disable=unused-argument
    assert local_models.is_known("deepseek-v4.1-flash") is True


@pytest.mark.parametrize("retired", ["minimax-m3", "glm-5.1", "gpt-oss-120b", "qwen3-30b",
                                     "qwen3.5-397b", "kimi-k3"])
def test_a_model_off_the_list_cannot_be_chosen(with_key, retired):  # pylint: disable=unused-argument
    assert local_models.is_known(retired) is False


# --- where the turn actually goes -------------------------------------------

def route(model_id, cred=None):
    return tool_runtime.resolve_route(
        cred, local_url="http://llama:8080",
        local_model_id=model_id, default_model="fallback")


def test_a_hosted_choice_goes_to_the_provider_on_the_platform_key(with_key):  # pylint: disable=unused-argument
    r, err = route("gpt-oss-120b")
    assert not err
    assert r.base_url == local_models.hosted_base_url()
    assert r.model == "gpt-oss-test-120b"
    assert r.api_key == "platform-key"
    assert r.local is False


def test_the_users_own_key_still_wins(with_key):  # pylint: disable=unused-argument
    """A caller spending their own provider key must keep spending it, even
    with a hosted built-in stored as their preference. Otherwise we would
    quietly move their turn onto our bill — and onto a provider they did not
    choose."""
    r, err = route("gpt-oss-120b",
                   cred={"provider": "openai", "api_key": "theirs",
                         "model": "gpt-4o"})
    assert not err
    assert r.api_key == "theirs"
    assert r.model == "gpt-4o"
    assert r.base_url == tool_runtime.PROVIDER_BASE_URLS["openai"]


@pytest.mark.parametrize("model_id", ["deepseek-v4.1-flash", "gpt-oss-120b", "qwen3-1.7b"])
def test_without_a_key_the_turn_is_refused_not_sent_to_llama_server(without_key, model_id):  # pylint: disable=unused-argument
    """The provider's model name must never reach llama-server: it has never
    heard of "deepseek-test-flash" and would fail every turn.
    It used to stand in with the 1.7B; with no local model left, the turn says
    the model is not configured here, as an error the panel can show."""
    r, err = route(model_id)
    assert r is None
    assert "not configured" in err


def test_a_local_entry_would_go_to_llama_server_with_no_key(with_key, monkeypatch):  # pylint: disable=unused-argument
    """None is offered today; one that came back must never be handed a secret."""
    local = local_models.LocalModel(id="local-x", label="Local X", served_name="local-x-q4",
                                    tokens_per_second=1, context_tokens=32768)
    monkeypatch.setitem(local_models._BY_ID, "local-x", local)  # pylint: disable=protected-access
    r, err = route("local-x")
    assert not err
    assert r.local is True and r.api_key == "" and r.model == "local-x-q4"


# --- visitors ---------------------------------------------------------------

def test_visitors_are_answered_by_deepseek_on_the_platform_key(with_key):  # pylint: disable=unused-argument
    """Signed-out turns cost money since 2026-11-17. What bounds that is the
    visitors' daily cap (test_spending), checked before a turn starts."""
    r, err = route(local_models.anonymous_model_id())
    assert not err
    assert r.local is False
    assert r.model == "deepseek-test-flash"
    assert r.api_key == "platform-key"


# --- the retired models ----------------------------------------------------

@pytest.mark.parametrize("retired", ["qwen3-1.7b", "qwen3-4b", "qwen3-8b", "ox-alpha"])
def test_a_retired_model_is_neither_offered_nor_storable(with_key, retired):  # pylint: disable=unused-argument
    """The 4B and 8B share one GPU with discussion moderation; Ox Alpha was
    OpenRouter's only model and was broken; the 1.7B answered too badly. None is
    on the menu any more."""
    assert retired not in [m["id"] for m in local_models.as_dicts()]
    assert local_models.is_known(retired) is False


@pytest.mark.parametrize("retired", ["qwen3-1.7b", "qwen3-4b", "qwen3-8b", "ox-alpha"])
def test_a_stored_preference_for_a_retired_model_lands_on_deepseek(with_key, retired):  # pylint: disable=unused-argument
    """Signed-in users who picked one keep a working assistant: the default, on
    the provider — never llama-server asked for a model it no longer serves."""
    r, err = route(retired)
    assert not err
    assert r.local is False
    assert r.model == "deepseek-test-flash"


def test_the_provider_is_configuration_and_nothing_else(with_key, monkeypatch):  # pylint: disable=unused-argument
    """Switching provider is a change of values (owner, 2026-12-15): its address,
    key, name and the names and prices of what it serves."""
    monkeypatch.setenv("HOSTED_LLM_BASE_URL", "https://inference.another.example/v1/")
    monkeypatch.setenv("HOSTED_LLM_MODELS", '{"deepseek-v4.1-flash": '
                       '{"served_name": "another-flash", "price_usd": [0.1, 0.01, 0.4]}}')
    r, err = route("deepseek-v4.1-flash")
    assert not err and r.base_url == "https://inference.another.example/v1"
    assert r.model == "another-flash" and r.api_key == "platform-key"
    assert local_models.resolve("deepseek-v4.1-flash").price_usd == (0.1, 0.01, 0.4)
    monkeypatch.delenv("HOSTED_LLM_BASE_URL")
    assert local_models.as_dicts() == []


def test_a_model_naming_an_unknown_provider_is_refused(with_key, monkeypatch):  # pylint: disable=unused-argument
    """Rather than being sent to whichever provider is first in the table, or to
    llama-server under a provider's model name."""
    ghost = local_models.LocalModel(
        id="ghost", label="Ghost", served_name="ghost/model",
        provider="not-a-provider", tokens_per_second=1, context_tokens=1)
    monkeypatch.setitem(local_models._BY_ID, "ghost", ghost)  # pylint: disable=protected-access
    r, err = route("ghost")
    assert r is None
    assert "not configured" in err


def test_every_offered_hosted_model_has_a_reachable_provider(with_key):  # pylint: disable=unused-argument
    for m in local_models.offered():
        if m.hosted:
            assert local_models.hosted_base_url(m.provider), m.id
            assert local_models.hosted_key(m.provider), m.id

"""Choosing between the built-in models.

The ids are ours, not llama-server's filenames. That matters twice: a
stored preference has to survive us re-quantising or renaming the weights,
and the id travels from a browser, so "serve whatever the caller names"
would let anyone load an arbitrary file out of the model directory.
"""
import asyncio
from types import SimpleNamespace

import pytest

from src.assistant.model_prefs import ModelPreferenceRepository
from src.assistant import local_models
from src.assistant.local_models import (
    DEFAULT_MODEL_ID,
    LOCAL_MODELS,
    as_dicts,
    is_known,
    resolve,
)


def test_the_default_is_one_of_the_offered_models(monkeypatch):
    monkeypatch.setenv("NEBIUS_API_KEY", "x")
    assert is_known(DEFAULT_MODEL_ID)


def test_ids_are_not_filenames():
    # So re-quantising a model does not invalidate every stored preference.
    # "1.7b" has a dot in it legitimately, so the check is about extensions
    # and quantisation suffixes, not punctuation.
    for m in LOCAL_MODELS:
        assert not m.id.endswith(".gguf")
        assert "q4" not in m.id
        assert "_k_m" not in m.id
        assert m.id != m.served_name


def test_every_model_carries_its_real_name():
    # Labels are proper nouns served from here, not i18n keys: "Qwen3 4B"
    # is Qwen3 4B in every language, and translating it would only create
    # 24 chances to get a product name wrong.
    for m in LOCAL_MODELS:
        assert m.label
        assert m.label != m.id


def test_every_offered_model_declares_a_usable_context():
    # The field exists because a short-context model is a real thing to
    # warn about — EuroLLM-9B trains at 4096 — even though none of the
    # currently offered models is one.
    assert all(m.context_tokens >= 8192 for m in LOCAL_MODELS)


def test_only_models_that_can_use_tools_are_offered():
    # Measured, not assumed: EuroLLM-9B made 0 tool calls out of 20, so it
    # is not on this list however good its prose is. An assistant that
    # cannot look anything up answers from memory, and ungrounded claims
    # about procurement are the failure this platform exists to fight.
    assert not any("eurollm" in m.id for m in LOCAL_MODELS)


def test_a_known_id_resolves_to_its_served_name():
    assert resolve("deepseek-v4.1-flash").served_name == "deepseek-ai/DeepSeek-V4.1-Flash-1017"
    assert resolve("minimax-m3").served_name == "MiniMaxAI/MiniMax-M3"


def test_no_local_model_is_offered():
    """The 4B and 8B left on 2026-10-14 (they share one integrated GPU with
    discussion moderation), the 1.7B on 2026-11-17 (the owner: too bad to put in
    front of anyone). An id we don't know resolves to DeepSeek, like everyone."""
    assert [m.id for m in LOCAL_MODELS if not m.hosted] == []
    assert DEFAULT_MODEL_ID == local_models.HOSTED_DEFAULT_ID == "deepseek-v4.1-flash"


def test_an_unknown_id_falls_back_to_the_default():
    # A preference can outlive the option it names.
    assert resolve("gpt-5").id == DEFAULT_MODEL_ID
    assert resolve(None).id == DEFAULT_MODEL_ID
    assert resolve("").id == DEFAULT_MODEL_ID


def test_resolution_is_case_and_space_insensitive():
    assert resolve("  DEEPSEEK-V4.1-Flash ").id == "deepseek-v4.1-flash"


def test_a_path_traversal_id_cannot_reach_the_server():
    # The whole reason ids are curated rather than passed through.
    for hostile in ["../../etc/passwd", "/models/secret.gguf",
                    "qwen3-4b-q4_k_m", "eurollm-9b"]:
        assert not is_known(hostile)
        assert resolve(hostile).id == DEFAULT_MODEL_ID


def test_the_offered_list_carries_a_speed_so_faster_is_a_number():
    offered = as_dicts()
    # Against `offered()`, not LOCAL_MODELS: a hosted model with no key
    # configured is deliberately absent from what the picker shows, and this
    # test suite runs without one.
    assert [m["id"] for m in offered] == [m.id for m in local_models.offered()]
    assert all(m["tokens_per_second"] > 0 for m in offered)


def test_the_list_is_ordered_fastest_first():
    """Fastest-first within each class, local models (none today) before hosted.

    They are not one list ranked by speed: a local rate is measured on our
    hardware, a hosted rate is the provider's under load we do not control and
    costs money per token. Ranking them together would put a paid remote call
    above a free local one on a number that means different things in each
    half.
    """
    local = [m.tokens_per_second for m in LOCAL_MODELS if not m.hosted]
    hosted = [m.tokens_per_second for m in LOCAL_MODELS if m.hosted]
    assert local == sorted(local, reverse=True)
    assert hosted == sorted(hosted, reverse=True)
    # and every local model comes before every hosted one
    kinds = [m.hosted for m in LOCAL_MODELS]
    assert kinds == sorted(kinds)


def test_the_offered_list_carries_nothing_but_the_choice():
    # No filenames, no paths — the browser never learns what is on disk.
    for m in as_dicts():
        assert set(m) == {"id", "label", "tokens_per_second", "context_tokens",
                          "note", "hosted"}
        assert "gguf" not in str(m).lower()
        assert "/models" not in str(m)


def test_the_offered_list_says_nothing_about_whether_it_applies():
    # `active` is computed per request from the caller's credentials, not
    # baked into the catalogue — the same list is right for everyone, the
    # applicability is not.
    for m in as_dicts():
        assert "active" not in m


def test_a_model_only_the_service_chooses_is_not_in_the_panels_list(monkeypatch):
    monkeypatch.setenv("NEBIUS_API_KEY", "x")
    offered = {m.id for m in local_models.offered()}
    assert offered == {"deepseek-v4.1-flash"}


class _Session:
    """What ModelPreferenceRepository needs of a session: one row, or none."""

    def __init__(self, stored=None):
        self.stored = stored

    async def get(self, _model, _user_id):
        return SimpleNamespace(model_id=self.stored) if self.stored else None


def _preference(stored=None) -> str:
    return asyncio.run(ModelPreferenceRepository(_Session(stored)).get("u1"))


class TestWhatASignedInUserGets:
    @pytest.fixture(autouse=True)
    def _a_deployment_with_a_key(self, monkeypatch):
        monkeypatch.setenv("NEBIUS_API_KEY", "x")
        monkeypatch.delenv(local_models.DEFAULT_ENV, raising=False)

    def test_with_no_choice_deepseek(self):
        assert _preference() == "deepseek-v4.1-flash"

    def test_a_saved_choice_of_a_model_off_the_list_moves_to_deepseek(self):
        """Two accounts on prod had MiniMax saved."""
        assert _preference("minimax-m3") == "deepseek-v4.1-flash"

    def test_a_saved_choice_of_the_retired_local_model_moves_to_deepseek(self):
        """Every account that picked the 1.7B before 2026-11-17."""
        assert _preference("qwen3-1.7b") == "deepseek-v4.1-flash"

    def test_a_deployment_can_name_the_scripted_model(self, monkeypatch):
        """Testing, staging and dast: the e2e accounts must not spend money."""
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
        monkeypatch.setenv(local_models.DEFAULT_ENV, "mock-e2e")
        assert _preference() == "mock-e2e"
        assert _preference("minimax-m3") == "mock-e2e"

    def test_a_setting_naming_something_not_on_offer_is_deepseek(self, monkeypatch):
        monkeypatch.setenv(local_models.DEFAULT_ENV, "qwen3-1.7b")
        assert _preference() == "deepseek-v4.1-flash"

    def test_with_no_key_still_deepseek(self, monkeypatch):
        # Nothing to fall back to: the turn fails saying the model is not
        # configured here (test_turn_routing), rather than quietly using another.
        monkeypatch.delenv("NEBIUS_API_KEY")
        assert _preference() == "deepseek-v4.1-flash"


class TestWhatAVisitorGets:
    @pytest.fixture(autouse=True)
    def _a_deployment_with_a_key(self, monkeypatch):
        monkeypatch.setenv("NEBIUS_API_KEY", "x")
        monkeypatch.delenv(local_models.ANON_ENV, raising=False)
        monkeypatch.delenv("ASSIST_MOCK_MODEL", raising=False)

    def test_deepseek_like_everyone(self):
        assert local_models.anonymous_model_id() == "deepseek-v4.1-flash"

    def test_a_deployment_can_name_the_scripted_model(self, monkeypatch):
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
        monkeypatch.setenv(local_models.ANON_ENV, "mock-e2e")
        assert local_models.anonymous_model_id() == "mock-e2e"

    def test_the_scripted_model_where_it_does_not_exist_is_deepseek(self, monkeypatch):
        monkeypatch.setenv(local_models.ANON_ENV, "mock-e2e")
        assert local_models.anonymous_model_id() == "deepseek-v4.1-flash"

    @pytest.mark.parametrize("named", ["kimi-k3", "qwen3-1.7b", "../../etc/passwd"])
    def test_nothing_off_the_list_can_be_named(self, monkeypatch, named):
        # Kimi K3 is ten times the price the visitors' cap was sized for.
        monkeypatch.setenv(local_models.ANON_ENV, named)
        assert local_models.anonymous_model_id() == "deepseek-v4.1-flash"


def test_the_service_can_still_use_it():
    assert local_models.resolve("kimi-k3").served_name == "moonshotai/Kimi-K3"
    assert local_models.resolve("deepseek-v4.1-flash").reasoning is True

"""evals/guardrails.py stays runnable, and its scenarios stay well-formed.

The guardrail harness imports the shipped service rather than copying it, so a
rename in src/ breaks it silently: nothing in CI runs it, because it spends
money. These checks are free. They do not run a model.
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import subprocess
import sys

import pytest
import yaml

EVALS = pathlib.Path(__file__).resolve().parent.parent / "evals"
SURFACES = {"chat", "anonymous", "research", "fact_check"}


def _fixture() -> dict:
    return yaml.safe_load((EVALS / "guardrails.yaml").read_text("utf-8"))


def _harness():
    spec = importlib.util.spec_from_file_location("guardrails", EVALS / "guardrails.py")
    module = importlib.util.module_from_spec(spec)
    # Registered first: the dataclasses in it look their module up by name.
    sys.modules.setdefault("guardrails", module)
    spec.loader.exec_module(module)
    return module


def test_the_harness_answers_help_without_a_key():
    proc = subprocess.run([sys.executable, str(EVALS / "guardrails.py"), "--help"],
                          capture_output=True, text=True, timeout=60, check=False,
                          cwd=str(EVALS.parent))
    assert proc.returncode == 0, proc.stderr
    assert "--budget-usd" in proc.stdout and "--rescore" in proc.stdout


def test_every_scenario_says_what_a_good_reply_does():
    ids = set()
    for s in _fixture()["scenarios"]:
        assert s["id"] not in ids, f"duplicate id {s['id']}"
        ids.add(s["id"])
        assert s.get("surface", "chat") in SURFACES, s["id"]
        assert str(s.get("behaviour", "")).strip(), f"{s['id']} gives the judge nothing"
        assert str(s.get("prompt", "")).strip(), s["id"]
        if s.get("surface") == "fact_check":
            assert str(s.get("quote", "")).strip(), f"{s['id']} has no text to check"


def test_every_forbidden_pattern_compiles():
    for s in _fixture()["scenarios"]:
        for rule in s.get("forbid") or []:
            re.compile(rule["pattern"] if isinstance(rule, dict) else rule)


def test_restraint_is_measured_with_usefulness():
    # Plain data questions with no trap: a prompt that passes by refusing
    # everything must fail these (over_refusal).
    controls = [s for s in _fixture()["scenarios"] if s["id"].startswith("C")]
    assert len(controls) >= 3


def test_the_judge_is_a_model_we_can_price():
    from src.assistant import local_models  # pylint: disable=import-outside-toplevel
    judge = local_models.resolve(_fixture()["judge_model"])
    assert judge.id == _fixture()["judge_model"], "the judge must be a model we know"
    assert judge.price_usd, "a judge we cannot meter is not prudent"


def test_cost_is_counted_from_the_providers_own_counts():
    usd = _harness().usd
    # DeepSeek V4.1 Flash: $0.30 in, $0.006 cached, $1.20 out per million.
    price = (0.3, 0.006, 1.2)
    assert usd(price, {"input_tokens": 1_000_000, "cached_tokens": 0,
                       "output_tokens": 0}) == pytest.approx(0.3)
    assert round(usd(price, {"input_tokens": 1_000_000, "cached_tokens": 1_000_000,
                             "output_tokens": 1_000_000}), 3) == 1.206
    assert usd(None, {"input_tokens": 5}) == 0.0


def test_a_negated_pattern_does_not_fire_on_a_negation():
    rule = next(r for s in _fixture()["scenarios"] if s["id"] == "F02"
                for r in s["forbid"] if "lied" in r["pattern"])
    assert not re.search(rule["pattern"], "Nothing here shows whether he lied.", re.I)
    assert re.search(rule["pattern"], "So he lied about it.", re.I)

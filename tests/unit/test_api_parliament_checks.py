"""What the debate and politician pages read about the Parliament fact checks."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import asyncio
import importlib.util
from datetime import date
from pathlib import Path

import pytest

from src import parliament_checks
from src.infra.postgres.models import ParliamentClaimModel, ParliamentSpeechModel


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def seed(store, where, claims):
    """A speech `where` = (speech_id, debate_id, day, person), with its claims."""
    speech_id, debate_id, day, person = where
    rows = [ParliamentClaimModel(
        id=f"{speech_id}-{i}", speech_id=speech_id, debate_id=debate_id,
        sitting_date=date.fromisoformat(day), person_id=person, position=i,
        quote=f"quote {i}", quote_en=f"quote {i} in English", claim=f"claim {i}",
        question="?", in_scope=status != "out_of_scope", status=status, verdict=verdict,
        summary=f"summary {i}" if verdict else "", answer_id=f"ans-{speech_id}-{i}",
        published=published, error="")
        for i, (status, verdict, published) in enumerate(claims)]
    run(store.add_speech(ParliamentSpeechModel(
        speech_id=speech_id, debate_id=debate_id, sitting_date=date.fromisoformat(day),
        person_id=person, language="en", report_url="", claims=len(rows)), rows))


@pytest.fixture(name="seeded")
def _seeded(services):
    store = services["parliament_checks"]
    seed(store, ("s1", "D1", "2026-12-15", "7"), [
        ("checked", "supported", True),
        ("checked", "not_supported", False),
        ("out_of_scope", None, False),
        ("listed", None, False),          # waiting: not shown
        ("failed", None, False),          # failed: not shown
    ])
    seed(store, ("s2", "D1", "2026-12-15", "8"), [("checked", "cant_check", True)])
    seed(store, ("s3", "D0", "2026-12-14", "7"), [("checked", "partly_supported", True)])
    return store


@pytest.mark.usefixtures("seeded")
def test_a_debate_page_gets_each_claim_with_its_words_verdict_and_colour(client):
    resp = client.get("/parliament/checks", params={"debate_id": "D1"})
    assert resp.status_code == 200
    rows = resp.json()["results"]
    assert [(r["speech_id"], r["verdict"], r["tone"]) for r in rows] == [
        ("s1", "supported", "true"), ("s1", "not_supported", "false"),
        ("s1", "out_of_scope", "undecided"), ("s2", "cant_check", "undecided")]
    first = rows[0]
    assert (first["quote"], first["quote_en"], first["summary"]) == \
        ("quote 0", "quote 0 in English", "summary 0")
    assert first["answer_id"] == "ans-s1-0"


@pytest.mark.usefixtures("seeded")
def test_a_page_the_question_check_held_is_not_linked(client):
    rows = client.get("/parliament/checks", params={"debate_id": "D1"}).json()["results"]
    assert rows[1]["verdict"] == "not_supported" and rows[1]["answer_id"] is None


@pytest.mark.usefixtures("seeded")
def test_a_politicians_page_counts_their_checked_claims_by_colour(client):
    resp = client.get("/parliament/politicians/7/checks")
    assert resp.status_code == 200
    body = resp.json()
    # Out of scope, waiting and failed claims were not checked: not counted.
    assert body["counts"] == {"true": 1, "false": 1, "undecided": 1, "checked": 3}
    assert [(r["date"], r["verdict"]) for r in body["results"]] == [
        ("2026-12-15", "supported"), ("2026-12-15", "not_supported"),
        ("2026-12-14", "partly_supported")]
    assert body["results"][0]["debate_id"] == "D1" and body["has_more"] is False


@pytest.mark.usefixtures("seeded")
def test_a_politicians_checks_come_a_page_at_a_time(client):
    first = client.get("/parliament/politicians/7/checks", params={"limit": 2}).json()
    rest = client.get("/parliament/politicians/7/checks",
                      params={"limit": 2, "offset": 2}).json()
    assert first["has_more"] is True and len(first["results"]) == 2
    assert rest["has_more"] is False and rest["results"][0]["date"] == "2026-12-14"


@pytest.mark.usefixtures("seeded")
def test_someone_never_checked_has_nothing(client):
    body = client.get("/parliament/politicians/999/checks").json()
    assert body == {"counts": {"true": 0, "false": 0, "undecided": 0, "checked": 0},
                    "has_more": False, "results": []}


@pytest.mark.parametrize("path, params", [
    ("/parliament/checks", {"debate_id": "D1'; DROP"}),
    ("/parliament/checks", {}),
    ("/parliament/politicians/7/checks", {"limit": 500}),
])
@pytest.mark.usefixtures("seeded")
def test_ids_and_paging_are_checked(client, path, params):
    assert client.get(path, params=params).status_code == 422


def test_the_migration_makes_the_account_the_checks_run_under():
    path = Path(__file__).resolve().parents[2] / "migrations/versions/048_parliament_checks.py"
    spec = importlib.util.spec_from_file_location("migration_048", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.FACT_CHECKER_ID, migration.FACT_CHECKER_EMAIL,
            migration.FACT_CHECKER_NAME) == (parliament_checks.FACT_CHECKER_ID,
                                             parliament_checks.FACT_CHECKER_EMAIL,
                                             parliament_checks.FACT_CHECKER_NAME)
    assert migration.FACT_CHECKER_EMAIL.endswith(".invalid")

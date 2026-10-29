"""The test-data sweep's guards and its account pattern (src/jobs/sweep_test_data).

What it deletes is tested against a real Postgres in
tests/integration/test_sweep_test_data_integration.py; here, what keeps it
away from production and from the accounts the suite signs in as.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import pytest

from src.jobs import sweep_test_data
from src.jobs.sweep_test_data import FIXTURE_ACCOUNTS, SEED_ACCOUNTS, is_ephemeral, main


@pytest.mark.parametrize("email", [
    "inv-1790000000000@example.com",          # investigations.spec
    "chatiso-1790000000000-r0@example.com",   # assist-conversations.spec, retry 0
    "chatiso2-1790000000000-r2@example.com",
    "password-reset-1790000000000@example.com",
    "race-b85d0eb14a@example.com",            # a random hex id
])
def test_an_account_registered_for_one_run_is_ephemeral(email):
    assert is_ephemeral(email)


@pytest.mark.parametrize("email", [
    *FIXTURE_ACCOUNTS, *SEED_ACCOUNTS,
    "loadtest-social-01@example.com",         # the load test's standing accounts
    "inv-1790000000000@example.org",          # not the suite's domain
    "prov-probe-1786696344@fontem.eu",
    "someone@gmail.com",
    "inv-1790000000000@example.com.evil",
])
def test_anything_else_is_not(email):
    assert not is_ephemeral(email)


@pytest.mark.parametrize("namespace", ["", "fontem-prod", "fontem-shared", "default"])
def test_it_refuses_any_namespace_but_testing_and_staging(monkeypatch, namespace):
    monkeypatch.setenv("POD_NAMESPACE", namespace)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nowhere/none")
    monkeypatch.setattr(sweep_test_data, "run", _must_not_run)
    assert main([]) == 2


@pytest.mark.parametrize("email", [*FIXTURE_ACCOUNTS, *SEED_ACCOUNTS])
def test_it_refuses_to_erase_an_account_the_suite_needs(monkeypatch, email):
    monkeypatch.setenv("POD_NAMESPACE", "fontem-testing")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nowhere/none")
    monkeypatch.setattr(sweep_test_data, "run", _must_not_run)
    assert main(["--erase", email]) == 2


def test_it_refuses_without_a_database(monkeypatch):
    monkeypatch.setenv("POD_NAMESPACE", "fontem-testing")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(sweep_test_data, "run", _must_not_run)
    assert main([]) == 2


def test_in_a_test_namespace_it_sweeps_what_it_was_asked_to(monkeypatch):
    calls = []

    async def run(database_url, **kwargs):
        calls.append((database_url, kwargs))
        return 0

    monkeypatch.setenv("POD_NAMESPACE", "fontem-staging")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://db/app")
    monkeypatch.setattr(sweep_test_data, "run", run)
    assert main(["--older-than", "6", "--dry-run", "--erase", "asd@asd.asd"]) == 0
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == "postgresql+asyncpg://db/app"
    assert kwargs["older_than"].total_seconds() == 6 * 3600
    assert kwargs["dry_run"] is True
    assert kwargs["erase"] == ("asd@asd.asd",)


async def _must_not_run(*_args, **_kwargs):
    raise AssertionError("the sweep ran where it must refuse")

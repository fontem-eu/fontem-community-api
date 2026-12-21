"""The job's settings and what its exit code says."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from datetime import date, datetime, timezone

from src.jobs import check_parliament
from src.parliament_checks.pipeline import Report


def test_by_default_it_checks_this_month_so_far_without_a_limit(monkeypatch):
    for name in ("SINCE", "UNTIL", "CONCURRENCY", "RPM", "MAX_CHECKS"):
        monkeypatch.delenv(f"PARLIAMENT_CHECKS_{name}", raising=False)
    args = check_parliament._arguments([])  # pylint: disable=protected-access
    today = datetime.now(timezone.utc).date()
    assert (args.since, args.until) == (today.replace(day=1), today)
    assert (args.concurrency, args.rpm, args.max_checks, args.claims_only, args.retry_failed) == \
        (2, 15.0, 0, False, False)


def test_the_cronjob_sets_it_through_the_environment(monkeypatch):
    monkeypatch.setenv("PARLIAMENT_CHECKS_SINCE", "2026-12-01")
    monkeypatch.setenv("PARLIAMENT_CHECKS_UNTIL", "2026-12-31")
    monkeypatch.setenv("PARLIAMENT_CHECKS_MAX_CHECKS", "200")
    args = check_parliament._arguments([])  # pylint: disable=protected-access
    assert (args.since, args.until, args.max_checks) == (date(2026, 12, 1), date(2026, 12, 31), 200)
    args = check_parliament._arguments(["--until", "2026-12-15"])  # pylint: disable=protected-access
    assert args.until == date(2026, 12, 15)


def test_a_standing_schedule_looks_back_a_while_but_never_before_its_start(monkeypatch):
    monkeypatch.setenv("PARLIAMENT_CHECKS_SINCE", "2026-12-15")
    monkeypatch.setenv("PARLIAMENT_CHECKS_LOOKBACK_DAYS", "60")
    monkeypatch.setenv("PARLIAMENT_CHECKS_RETRY_FAILED", "true")
    monkeypatch.delenv("PARLIAMENT_CHECKS_UNTIL", raising=False)
    args = check_parliament._arguments(["--until", "2027-01-20"])  # pylint: disable=protected-access
    assert (args.since, args.retry_failed) == (date(2026, 12, 15), True)
    args = check_parliament._arguments(["--until", "2027-06-30"])  # pylint: disable=protected-access
    assert args.since == date(2027, 5, 1)


def test_a_recheck_of_one_setup_names_it_by_key_or_none_for_before_the_audit_log(monkeypatch):
    monkeypatch.delenv("PARLIAMENT_CHECKS_RECHECK", raising=False)
    args = check_parliament._arguments([])  # pylint: disable=protected-access
    assert args.recheck_setup is None
    args = check_parliament._arguments(  # pylint: disable=protected-access
        ["--recheck-setup", "none"])
    assert (args.recheck, args.recheck_setup) == (False, "")
    args = check_parliament._arguments(  # pylint: disable=protected-access
        ["--recheck-setup", "936610437f56b069"])
    assert args.recheck_setup == "936610437f56b069"


def test_it_fails_only_when_every_check_it_tried_failed():
    assert check_parliament.exit_code(Report(checked=0, failed=3)) == 1
    assert check_parliament.exit_code(Report(checked=5, failed=3)) == 0
    assert check_parliament.exit_code(Report()) == 0

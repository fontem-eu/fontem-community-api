"""A visitor's allowance: three a day, ten a week, twenty a month, rolling."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.ask.allowance import (
    QUESTION, REVISION, Allowance, Window, status_from, subject_of, windows_from_env,
)
from tests.ask_fakes import InMemoryAllowanceRepository

DAY, WEEK, MONTH = timedelta(days=1), timedelta(days=7), timedelta(days=30)
WINDOWS = (Window("day", DAY, 3), Window("week", WEEK, 10), Window("month", MONTH, 20))
START = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture(name="clock")
def _clock():
    return Clock()


@pytest.fixture(name="allowance")
def _allowance(clock):
    return Allowance(InMemoryAllowanceRepository(), WINDOWS, now=clock)


def spend(allowance, n=1, subject="a"):
    return [run(allowance.spend(subject, QUESTION)) for _ in range(n)]


def test_a_new_visitor_has_three_today(allowance):
    status = run(allowance.status("a"))
    assert (status.window.name, status.window.limit, status.remaining) == ("day", 3, 3)
    assert status.reset_at is None and not status.spent


def test_the_fourth_of_a_day_is_refused_and_says_when_one_comes_back(allowance, clock):
    assert spend(allowance, 3) == [None, None, None]
    refused = run(allowance.spend("a", QUESTION))
    assert refused.spent and refused.window.name == "day"
    assert refused.reset_at == clock.now + DAY
    assert len(allowance._repo.spends) == 3  # pylint: disable=protected-access


def test_one_comes_back_when_the_oldest_leaves_the_day(allowance, clock):
    spend(allowance)
    clock.now += timedelta(hours=1)
    spend(allowance, 2)
    assert run(allowance.spend("a", QUESTION)).spent
    clock.now = START + DAY + timedelta(seconds=1)
    assert run(allowance.spend("a", QUESTION)) is None
    assert run(allowance.spend("a", QUESTION)).spent


def test_the_week_binds_after_three_good_days(allowance, clock):
    for _ in range(3):
        assert spend(allowance, 3) == [None, None, None]
        clock.now += DAY + timedelta(seconds=1)
    assert spend(allowance) == [None]  # the tenth
    refused = run(allowance.spend("a", QUESTION))
    assert refused.spent and refused.window.name == "week"
    assert refused.reset_at == START + WEEK


def test_the_month_binds_after_two_good_weeks(allowance, clock):
    spent = 0
    while spent < 20:
        for _ in range(3):
            if spent < 20 and run(allowance.spend("a", QUESTION)) is None:
                spent += 1
        clock.now += DAY + timedelta(seconds=1)
        if spent % 10 == 0:
            clock.now += WEEK
    refused = run(allowance.spend("a", QUESTION))
    assert refused.spent and refused.window.name == "month"
    assert refused.reset_at == START + MONTH


def test_when_two_windows_are_spent_it_names_the_one_that_frees_last(clock):
    times = [clock.now - timedelta(hours=1)] * 3 + [clock.now - timedelta(days=2)] * 7
    status = status_from(times, WINDOWS, clock.now)
    assert status.spent and status.window.name == "week"


def test_the_window_shown_is_the_one_with_least_left(clock):
    times = [clock.now - timedelta(days=2)] * 9
    status = status_from(times, WINDOWS, clock.now)
    assert (status.window.name, status.remaining) == ("week", 1)
    assert [(w.name, left) for w, left in status.windows] == [("day", 3), ("week", 1), ("month", 11)]


def test_a_new_version_spends_like_a_question(allowance):
    assert run(allowance.spend("a", REVISION)) is None
    assert run(allowance.spend("a", QUESTION)) is None
    assert run(allowance.status("a")).remaining == 1
    kinds = [kind for _, kind, _ in allowance._repo.spends]  # pylint: disable=protected-access
    assert kinds == [REVISION, QUESTION]


def test_each_address_has_its_own(allowance):
    spend(allowance, 3, subject="a")
    assert run(allowance.spend("a", QUESTION)).spent
    assert run(allowance.spend("b", QUESTION)) is None


def test_nothing_is_kept_past_the_longest_window(allowance, clock):
    spend(allowance)
    clock.now += MONTH + timedelta(days=1)
    spend(allowance)
    assert len(allowance._repo.spends) == 1  # pylint: disable=protected-access


def test_the_status_for_the_page(allowance, clock):
    spend(allowance, 3)
    out = run(allowance.status("a")).as_dict()
    assert out == {"window": "day", "limit": 3, "remaining": 0,
                   "reset_at": int((clock.now + DAY).timestamp()),
                   "windows": [{"window": "day", "limit": 3, "remaining": 0},
                               {"window": "week", "limit": 10, "remaining": 7},
                               {"window": "month", "limit": 20, "remaining": 17}]}


def test_the_address_is_never_kept():
    subject = subject_of("203.0.113.5", "secret")
    assert "203.0.113.5" not in subject and len(subject) == 64
    assert subject == subject_of("203.0.113.5", "secret")
    assert subject != subject_of("203.0.113.5", "another")
    assert subject != subject_of("203.0.113.6", "secret")


class TestLimitsFromTheEnvironment:
    def test_the_defaults(self, monkeypatch):
        monkeypatch.delenv("ASK_ANON_LIMITS", raising=False)
        assert [(w.name, w.limit) for w in windows_from_env()] == [
            ("day", 3), ("week", 10), ("month", 20)]

    def test_set_by_the_chart(self, monkeypatch):
        monkeypatch.setenv("ASK_ANON_LIMITS", "1,2,3")
        assert [w.limit for w in windows_from_env()] == [1, 2, 3]

    def test_non_production_scales_them_like_every_other_limit(self, monkeypatch):
        monkeypatch.delenv("ASK_ANON_LIMITS", raising=False)
        monkeypatch.setattr("src.api.rate_limit.RATE_LIMIT_MULTIPLIER", 1000)
        assert [w.limit for w in windows_from_env()] == [3000, 10000, 20000]

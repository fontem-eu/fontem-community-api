"""How fast the checks may ask the model provider."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import asyncio

from src.parliament_checks.pacing import Pacer


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class Clock:
    """A clock that moves only when someone sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def test_requests_are_spread_evenly_over_the_minute():
    clock = Clock()
    pacer = Pacer(60, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        run(pacer.take(1))
    assert clock.slept == [1.0, 1.0]


def test_a_check_takes_the_share_of_all_its_requests():
    clock = Clock()
    pacer = Pacer(30, clock=clock, sleep=clock.sleep)
    run(pacer.take(7))
    run(pacer.take(1))
    assert clock.slept == [14.0]


def test_time_that_passed_on_its_own_counts():
    clock = Clock()
    pacer = Pacer(60, clock=clock, sleep=clock.sleep)
    run(pacer.take(5))
    clock.now += 10
    run(pacer.take(1))
    assert not clock.slept


def test_no_rate_means_no_waiting():
    clock = Clock()
    pacer = Pacer(0, clock=clock, sleep=clock.sleep)
    for _ in range(5):
        run(pacer.take(7))
    assert not clock.slept

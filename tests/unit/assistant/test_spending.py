"""What a user's turns cost us, and the daily cap on it."""
from datetime import date, datetime, timedelta, timezone

import pytest

from src.assistant import local_models, spending
from src.assistant.spending import (
    DailySpend, VisitorSpend, cost_micro_eur, spend_cap_refusal, visitor_cap_refusal,
)
from src.assistant.tokens import TokenUsage, parse_sse_usage
from tests.ask_fakes import InMemorySpendRepository

DEEPSEEK = local_models.HOSTED_DEFAULT_ID
MOCK = "mock-e2e"
NOON = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
TWO_EUR = 2_000_000


def _spend(spent_today=0, **repo_args):
    repo = InMemorySpendRepository({("u", NOON.date()): spent_today}, **repo_args)
    return DailySpend(repo, cap=TWO_EUR, now=lambda: NOON), repo


class TestCost:
    def test_prices_a_measured_answer_turn(self):
        # A real DeepSeek answer: 30k fresh input, 200k cached, 6k output tokens.
        model = local_models.resolve(DEEPSEEK)
        usage = TokenUsage(input_tokens=230_000, output_tokens=6_000, cached_tokens=200_000)
        # $0.009 fresh + $0.0012 cached + $0.0072 output = $0.0174, at 0.9.
        assert cost_micro_eur(model, usage) == pytest.approx(15_660, abs=2)

    def test_a_local_model_costs_nothing(self, small_local_model):
        usage = TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000)
        assert cost_micro_eur(small_local_model, usage) == 0

    def test_more_cached_than_input_never_goes_negative(self):
        usage = TokenUsage(input_tokens=10, output_tokens=0, cached_tokens=99)
        assert cost_micro_eur(local_models.resolve(DEEPSEEK), usage) >= 0

    @pytest.mark.parametrize("model", [m for m in local_models.LOCAL_MODELS if m.hosted],
                             ids=lambda m: m.id)
    def test_every_model_we_pay_for_has_a_price(self, model):
        """One without a price would run uncounted and past the cap: the provider's
        configuration gives each model it serves a price, or it is not served."""
        assert local_models.configured(model).price_usd is not None

    def test_a_model_the_provider_does_not_price_is_not_served(self, monkeypatch):
        monkeypatch.setenv("HOSTED_LLM_MODELS",
                           '{"deepseek-v4.1-flash": {"served_name": "x"}, "kimi-k3": 3}')
        assert not local_models.hosted_served_models()
        assert not local_models.available(local_models.resolve(DEEPSEEK))
        assert not local_models.offered()


class TestCap:
    @pytest.mark.parametrize(("value", "expected"), [
        (None, TWO_EUR), ("", TWO_EUR), ("5", 5_000_000), ("0.5", 500_000),
        ("two euros", TWO_EUR),
    ])
    def test_reads_the_setting(self, monkeypatch, value, expected):
        monkeypatch.delenv(spending.CAP_ENV, raising=False)
        if value is not None:
            monkeypatch.setenv(spending.CAP_ENV, value)
        assert spending.cap_micro_eur() == expected


class TestAdmission:
    @pytest.mark.asyncio
    async def test_under_the_cap_may_start(self):
        spend, _ = _spend(TWO_EUR - 1)
        assert await spend.refusal("u", None, DEEPSEEK) is None

    @pytest.mark.asyncio
    async def test_at_the_cap_is_refused_until_the_next_utc_day(self):
        spend, _ = _spend(TWO_EUR)
        assert await spend.refusal("u", None, DEEPSEEK) == datetime(
            2026, 11, 5, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    async def test_yesterdays_spend_does_not_count(self):
        repo = InMemorySpendRepository({("u", NOON.date() - timedelta(days=1)): TWO_EUR * 3})
        spend = DailySpend(repo, cap=TWO_EUR, now=lambda: NOON)
        assert await spend.refusal("u", None, DEEPSEEK) is None

    @pytest.mark.asyncio
    async def test_one_users_spend_is_not_anothers(self):
        spend, _ = _spend(TWO_EUR)
        assert await spend.refusal("someone else", None, DEEPSEEK) is None

    @pytest.mark.asyncio
    async def test_their_own_key_is_their_own_money(self):
        spend, _ = _spend(TWO_EUR * 10)
        assert await spend.refusal("u", ("nebius", "key", "m"), DEEPSEEK) is None

    @pytest.mark.asyncio
    async def test_the_scripted_model_stays_available_over_the_cap(self, monkeypatch):
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
        spend, _ = _spend(TWO_EUR * 10)
        assert await spend.refusal("u", None, MOCK) is None

    @pytest.mark.asyncio
    async def test_where_there_is_no_scripted_model_its_id_is_billed(self, monkeypatch):
        # It falls back to DeepSeek there, and that is what answers the turn.
        monkeypatch.delenv("ASSIST_MOCK_MODEL", raising=False)
        spend, _ = _spend(TWO_EUR * 10)
        assert await spend.refusal("u", None, MOCK) is not None

    @pytest.mark.asyncio
    async def test_a_retired_local_preference_is_billed_as_deepseek(self):
        """A stored qwen3-1.7b answers on DeepSeek now, so it counts."""
        spend, _ = _spend(TWO_EUR * 10)
        assert await spend.refusal("u", None, "qwen3-1.7b") is not None


class TestCharging:
    USAGE = TokenUsage(input_tokens=1_000_000, output_tokens=0)

    @pytest.mark.asyncio
    async def test_adds_to_todays_spend(self):
        spend, repo = _spend(100)
        await spend.charge("u", None, DEEPSEEK, self.USAGE)
        assert repo.spent[("u", NOON.date())] == 100 + 270_000  # $0.30, at 0.9
        assert repo.commits == 1

    @pytest.mark.asyncio
    async def test_forgets_what_is_past_keeping(self):
        spend, repo = _spend()
        await spend.charge("u", None, DEEPSEEK, self.USAGE)
        assert repo.forgotten == [("u", date(2026, 10, 4))]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("credential", "model"), [
        (("nebius", "key", "m"), DEEPSEEK), (None, MOCK),
    ])
    async def test_charges_nothing_for_what_costs_us_nothing(self, credential, model,
                                                            monkeypatch):
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
        spend, repo = _spend()
        await spend.charge("u", credential, model, self.USAGE)
        assert repo.spent[("u", NOON.date())] == 0
        assert repo.commits == 0

    @pytest.mark.asyncio
    async def test_a_failure_to_count_does_not_touch_the_turn(self):
        spend, _ = _spend(fails=True)
        await spend.charge("u", None, DEEPSEEK, self.USAGE)


class TestRefusal:
    def test_tells_the_client_what_it_is_and_when_it_ends(self):
        reset_at = datetime(2026, 11, 5, tzinfo=timezone.utc)
        refusal = spend_cap_refusal(reset_at)
        assert refusal.status_code == 429
        assert refusal.detail["reason"] == "spend_cap"
        assert refusal.detail["reset_at"] == int(reset_at.timestamp())


class TestUsageEvent:
    def test_reads_cached_tokens(self):
        usage = parse_sse_usage(
            "usage", '{"input_tokens": 10, "output_tokens": 2, "cached_tokens": 7}')
        assert usage == TokenUsage(input_tokens=10, output_tokens=2, cached_tokens=7)

    @pytest.mark.parametrize("data", [
        '{"input_tokens": 10, "output_tokens": 2}',
        '{"input_tokens": 10, "output_tokens": 2, "cached_tokens": null}',
        '{"input_tokens": 10, "output_tokens": 2, "cached_tokens": -1}',
    ])
    def test_cached_tokens_are_optional(self, data):
        assert parse_sse_usage("usage", data).cached_tokens == 0


class TestVisitors:
    """Every signed-out visitor's turns, together, against one cap (1 EUR a day)."""

    USAGE = TokenUsage(input_tokens=1_000_000, output_tokens=0)
    ONE_EUR = 1_000_000

    def _visitors(self, spent_today=0):
        repo = InMemorySpendRepository({(spending.VISITORS, NOON.date()): spent_today})
        return VisitorSpend(repo, cap=self.ONE_EUR, now=lambda: NOON), repo

    def test_the_default_cap_is_one_euro(self, monkeypatch):
        monkeypatch.delenv(spending.VISITOR_CAP_ENV, raising=False)
        assert VisitorSpend(InMemorySpendRepository())._cap == self.ONE_EUR  # pylint: disable=protected-access

    def test_a_bad_setting_keeps_the_cap(self, monkeypatch):
        monkeypatch.setenv(spending.VISITOR_CAP_ENV, "lots")
        assert VisitorSpend(InMemorySpendRepository())._cap == self.ONE_EUR  # pylint: disable=protected-access

    @pytest.mark.asyncio
    async def test_admitted_under_the_cap(self):
        visitors, _ = self._visitors(self.ONE_EUR - 1)
        assert await visitors.refusal_for(DEEPSEEK) is None

    @pytest.mark.asyncio
    async def test_refused_at_the_cap_until_tomorrow(self):
        visitors, _ = self._visitors(self.ONE_EUR)
        assert await visitors.refusal_for(DEEPSEEK) == datetime(2026, 11, 5, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    async def test_a_turn_is_charged_to_all_visitors_together(self):
        visitors, repo = self._visitors(100)
        await visitors.charge_for(DEEPSEEK, self.USAGE)
        assert repo.spent[(spending.VISITORS, NOON.date())] == 100 + 270_000

    @pytest.mark.asyncio
    async def test_the_scripted_model_is_free_for_visitors_too(self, monkeypatch):
        monkeypatch.setenv("ASSIST_MOCK_MODEL", "true")
        visitors, repo = self._visitors(self.ONE_EUR * 5)
        assert await visitors.refusal_for(MOCK) is None
        await visitors.charge_for(MOCK, self.USAGE)
        assert repo.spent[(spending.VISITORS, NOON.date())] == self.ONE_EUR * 5

    def test_the_refusal_offers_signing_in(self):
        exc = visitor_cap_refusal(datetime(2026, 11, 5, tzinfo=timezone.utc))
        assert exc.status_code == 429
        assert exc.detail["reason"] == "visitor_cap"
        assert "Sign in" in exc.detail["message"]
        assert exc.detail["reset_at"] == int(datetime(2026, 11, 5, tzinfo=timezone.utc).timestamp())

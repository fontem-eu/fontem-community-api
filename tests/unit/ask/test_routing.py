"""Which harness a search-bar query goes to (src/ask/routing.py)."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from src.ask.routing import (
    AskRouter, ExampleRouter, LinguisticsEmbedder, ModelRouter, Route, by_rules,
    load_examples, looks_like_question,
)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class TestRules:
    def test_a_short_name_is_a_lookup(self):
        assert by_rules("Siemens AG").route is Route.LOOKUP
        assert by_rules("Câmara Municipal Lisboa").route is Route.LOOKUP

    def test_a_short_question_is_not_decided_by_rule(self):
        assert by_rules("who is Northvolt?") is None

    def test_a_long_query_is_left_to_the_examples(self):
        assert by_rules("how much does a gigafactory cost these days") is None

    def test_selected_text_is_checked_unless_context_is_asked_for(self):
        assert by_rules("Is this correct?", quote="Hungary got €22bn").route is Route.FACT_CHECK
        assert by_rules("give me context", quote="Hungary got €22bn").route is Route.RESEARCH

    def test_greetings_and_account_chores_are_not_data(self):
        for q in ("hi there", "good morning", "bom dia", "merci beaucoup", "danke schön",
                  "forgot my password", "Thank you!"):
            assert by_rules(q).route is Route.OUT_OF_SCOPE, q
        assert by_rules("Hello Kitty GmbH") is not None  # still short: a name
        assert by_rules("Hello Kitty GmbH").route is Route.LOOKUP

    def test_questions_in_the_languages_people_write(self):
        for q in ("Quanto custa uma gigafábrica", "Wie viel kostet das", "¿Cuánto cuesta",
                  "Ile kosztuje", "Combien coûte", "is it true", "what?"):
            assert looks_like_question(q), q
        assert not looks_like_question("Siemens Energy contracts")


class FakeEmbedder:
    """Bag-of-words vectors: queries sharing words with a route's examples
    land near them, the way LaBSE does with meaning."""

    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail
        self.vocab: dict[str, int] = {}

    async def __call__(self, texts):
        self.calls += 1
        if self.fail:
            raise httpx.ConnectError("down")
        out = []
        for text in texts:
            vec = [0.0] * 64
            for word in text.lower().replace("?", "").split():
                vec[self.vocab.setdefault(word, len(self.vocab) % 64)] += 1.0
            out.append(vec)
        return out


EXAMPLES = {
    Route.LOOKUP: ["siemens ag", "northvolt", "city of lisbon"],
    Route.RESEARCH: ["how much did hungary get", "how many contracts did siemens win",
                     "which companies get most contracts"],
    Route.FACT_CHECK: ["it is true that hungary got billions", "most contracts have one bidder",
                       "is this claim correct"],
    Route.OUT_OF_SCOPE: ["hello", "tell me a joke", "reset my password"],
}


class TestExamples:
    def test_the_nearest_examples_decide(self):
        router = ExampleRouter(FakeEmbedder(), EXAMPLES)
        decision = run(router.decide("how many contracts did northvolt win"))
        assert decision.route is Route.RESEARCH
        assert decision.layer == "examples"

    def test_examples_are_embedded_once(self):
        embed = FakeEmbedder()
        router = ExampleRouter(embed, EXAMPLES)
        run(router.decide("hello there"))
        run(router.decide("tell me a joke please"))
        # Four routes once, then one call per query.
        assert embed.calls == 4 + 2

    def test_the_shipped_examples_cover_every_route(self):
        examples = load_examples()
        assert set(examples) == set(Route)
        assert all(len(texts) >= 20 for texts in examples.values())


class TestDecision:
    def test_rules_first(self):
        embed = FakeEmbedder()
        decision = run(AskRouter(ExampleRouter(embed, EXAMPLES)).decide("Siemens AG"))
        assert decision.layer == "rules"
        assert embed.calls == 0

    def test_without_the_embedder_a_question_is_still_answered(self):
        router = AskRouter(ExampleRouter(FakeEmbedder(fail=True), EXAMPLES))
        decision = run(router.decide("how much does a gigafactory cost these days?"))
        assert (decision.route, decision.layer) == (Route.RESEARCH, "fallback")

    def test_without_the_embedder_a_long_name_stays_a_lookup(self):
        router = AskRouter(ExampleRouter(FakeEmbedder(fail=True), EXAMPLES))
        decision = run(router.decide("Assistance Publique Hôpitaux de Paris contracts"))
        assert decision.route is Route.LOOKUP

    def test_the_model_breaks_a_tie(self):
        def reply(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["response_format"] == {"type": "json_object"}
            return httpx.Response(200, json={"choices": [{"message": {
                "content": '{"route": "fact_check"}'}}]})
        model = ModelRouter("http://llm", "qwen", transport=httpx.MockTransport(reply))
        tie = {Route.RESEARCH: ["same words here"], Route.FACT_CHECK: ["same words here"],
               Route.LOOKUP: ["x"], Route.OUT_OF_SCOPE: ["y"]}
        router = AskRouter(ExampleRouter(FakeEmbedder(), tie), model)
        decision = run(router.decide("same words here again today"))
        assert (decision.route, decision.layer) == (Route.FACT_CHECK, "model")

    def test_a_model_answer_that_is_not_a_route_is_ignored(self):
        model = ModelRouter("http://llm", "qwen", transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})))
        router = AskRouter(None, model)
        decision = run(router.decide("what about the weather in Lisbon"))
        assert decision.layer == "fallback"



class TestWarm:
    def test_warming_embeds_the_examples_before_the_first_query(self):
        embed = FakeEmbedder()
        router = AskRouter(ExampleRouter(embed, EXAMPLES))
        assert run(router.warm()) is True
        assert embed.calls == 4
        run(router.decide("how many contracts did northvolt win"))
        # Only the query itself is embedded now.
        assert embed.calls == 5

    def test_a_cold_service_is_retried_then_left_to_the_first_query(self):
        embed = FakeEmbedder(fail=True)
        router = AskRouter(ExampleRouter(embed, EXAMPLES))
        assert run(router.warm(attempts=3, pause=0)) is False
        assert embed.calls == 3
        embed.fail = False
        decision = run(router.decide("how many contracts did northvolt win"))
        assert decision.layer == "examples"

    def test_without_examples_there_is_nothing_to_warm(self):
        assert run(AskRouter(None).warm()) is False


@pytest.mark.parametrize("count", [3, 300])
def test_the_embedder_batches_to_the_service_limit(count):
    seen = []

    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(len(body["texts"]))
        assert body["backend"] == "labse-local"
        return httpx.Response(200, json={"results": [{"vector": [1.0]} for _ in body["texts"]]})

    embed = LinguisticsEmbedder("http://ling", transport=httpx.MockTransport(reply))
    vectors = run(embed([f"t{i}" for i in range(count)]))
    assert len(vectors) == count
    assert all(n <= 256 for n in seen)

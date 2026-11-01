"""How well the search-bar router routes: accuracy on the held-out set.

Runs the real router (rules, then LaBSE examples from fontem-linguistics, then
the small model when ASK_ROUTER_LLM_URL is set) over tests/fixtures/ask_eval.yaml
and prints accuracy per route, the confusion table, the misses with their
margins, and how accuracy and the share sent past the examples move with
AskRouter.MIN_MARGIN, which is what the threshold is calibrated from.

    LINGUISTICS_URL=http://localhost:8080 python -m scripts.ask_router_eval
    LINGUISTICS_URL=... ASK_ROUTER_LLM_URL=http://localhost:8081 python -m scripts.ask_router_eval
"""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from pathlib import Path

import yaml

from src.ask.routing import AskRouter, Route, by_rules

EVAL_SET = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "ask_eval.yaml"


def load(path: Path = EVAL_SET) -> list[tuple[str, Route]]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [(str(q), Route(route)) for route, queries in raw.items() for q in queries]


async def evaluate(router: AskRouter, cases: list[tuple[str, Route]]) -> list[dict]:
    rows = []
    for query, expected in cases:
        decision = await router.decide(query)
        scores = None
        examples = getattr(router, "_examples", None)  # pylint: disable=protected-access
        if by_rules(query) is None and examples is not None:
            try:
                scores = await examples.decide(query)
            except Exception:  # pylint: disable=broad-exception-caught
                scores = None
        rows.append({"query": query, "expected": expected, "got": decision.route,
                     "layer": decision.layer,
                     "margin": scores.confidence if scores else None,
                     "example_route": scores.route if scores else None})
    return rows


def report(rows: list[dict]) -> None:
    total = len(rows)
    right = sum(r["got"] is r["expected"] for r in rows)
    print(f"accuracy {right}/{total} = {right / total:.0%}")
    print("by layer:", dict(Counter(r["layer"] for r in rows)))
    for route in Route:
        mine = [r for r in rows if r["expected"] is route]
        if mine:
            ok = sum(r["got"] is route for r in mine)
            print(f"  {route.value:<13} {ok}/{len(mine)}")
    print("confusion (expected -> got):",
          dict(Counter((r["expected"].value, r["got"].value) for r in rows
                       if r["got"] is not r["expected"])))
    print("misses:")
    for r in rows:
        if r["got"] is not r["expected"]:
            margin = f"{r['margin']:.3f}" if r["margin"] is not None else "-"
            print(f"  [{r['layer']}, margin {margin}] {r['query']!r}: "
                  f"{r['expected'].value} -> {r['got'].value}")
    graded = [r for r in rows if r["margin"] is not None]
    if graded:
        print("examples alone, by MIN_MARGIN (accuracy of what they decide / share left to the model):")
        for threshold in (0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.075, 0.1):
            decided = [r for r in graded if r["margin"] >= threshold]
            ok = sum(r["example_route"] is r["expected"] for r in decided)
            share = 1 - len(decided) / len(graded)
            accuracy = ok / len(decided) if decided else 0.0
            print(f"  {threshold:>5}: {accuracy:.0%} of {len(decided)} decided, "
                  f"{share:.0%} left to the model")


def main() -> int:
    rows = asyncio.run(evaluate(AskRouter.from_env(), load()))
    report(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())

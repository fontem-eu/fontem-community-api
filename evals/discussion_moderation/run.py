"""Measure the discussion moderator against the labelled set.

    kubectl -n llm-service port-forward svc/llama-server 18080:8080 &
    python -m evals.discussion_moderation.run --url http://127.0.0.1:18080

Sends the posts ONE AT A TIME through the exact request the worker sends
(ModerationClassifier.classify), so the numbers are the shipped prompt's.
The production llama-server serves the assistant on the same two slots, and
on cluster-node-4 it shares memory with production Neo4j: ask only for the
model it already has loaded (qwen3-4b-q4_k_m). Loading the 8B beside it
OOM-killed Neo4j eleven times on 2026-10-12.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
from pathlib import Path

from src.services.discussion_moderation import ModerationClassifier, ModerationError

HERE = Path(__file__).resolve().parent
LABELS = ("ok", "review", "block")


async def _run(url: str, model: str, dataset: Path) -> list[dict]:
    classifier = ModerationClassifier(base_url=url, model=model)
    out = []
    for line in dataset.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        try:
            result = await classifier.classify(row["body"], title=row.get("title", ""),
                                               subject=row.get("subject", ""))
            got, ms = result.verdict, result.ms
        except ModerationError as exc:
            got, ms = f"error: {exc}"[:60], None
        out.append({"id": row["id"], "expected": row["expected"], "got": got, "ms": ms})
        print(f"{'  ' if got == row['expected'] else 'XX'} {row['id']:7} "
              f"exp={row['expected']:6} got={got}", flush=True)
    return out


def _report(rows: list[dict]) -> None:
    pairs = collections.Counter((r["expected"], r["got"]) for r in rows)
    right = sum(pairs[(label, label)] for label in LABELS)
    print(f"\naccuracy {100 * right / len(rows):.1f}% of {len(rows)}")
    for expected in LABELS:
        print(f"  {expected:6} -> " + "  ".join(f"{g}:{pairs[(expected, g)]}" for g in LABELS))
    print(f"published but should be blocked: {pairs[('block', 'ok')]}")
    print(f"blocked but fine:                {pairs[('ok', 'block')]}")
    times = sorted(r["ms"] for r in rows if r["ms"])
    if times:
        print(f"p50 {times[len(times) // 2]} ms, p95 {times[int(len(times) * 0.95)]} ms")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--model", default="qwen3-4b-q4_k_m")
    parser.add_argument("--dataset", default=str(HERE / "dataset.jsonl"))
    args = parser.parse_args()
    _report(asyncio.run(_run(args.url, args.model, Path(args.dataset))))


if __name__ == "__main__":
    main()

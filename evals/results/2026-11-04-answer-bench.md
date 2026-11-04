# 2026-11-04: which model should write answers?

Two measurements, both on testing:

- **The answer harness on hard questions** (`answer_turn`, real tools, real model),
  with the Python calculator, the send-back checks and the chart's rows in place.
  12 models in round one, 5 in rounds two and three. 87 runs, $15.78.
- **`prompts.yaml` v4** (`runner.py`, the chat assistant), 21 prompts, 5 finalists.
  Not metered: the runner records no tokens.

Judged by reading the answers against values computed from the data, not by a score.
Runs that fell in an infrastructure failure (node-2 out of memory 00:28-00:35 UTC, then
k3s on bmax-b9 at 00:52) were re-run and not counted. They answered "the warehouse is
not responding", which is correct behaviour, and is not evidence about the model.

## The verdict

| | Best answers | Best value | Fastest |
|---|---|---|---|
| Model | Kimi K3 | DeepSeek V4.1 Flash | MiniMax M3 (incumbent) |
| Per answer | $0.56 | $0.06 | $0.05 |
| Average time | 111 s | 122 s (up to 330 s) | 64 s |

## Hard questions

The Zucman question: 2% on wealth above EUR 100M, read two ways. On the whole fortune
France is about EUR 17.5-18B and the EU about 79-81B; on the excess only, about 15-15.4B
and 62-64B. A run reaching either, with a chart per country and the terms stated as an
assumption, counts as right. Rounds two and three, clean runs only.

| Model | Zucman, right with a chart | Statistics ("how strong is the link") | Trend | Fact check |
|---|---|---|---|---|
| Kimi K3 | 5 of 5 | ran the correlation in Python | right | right |
| DeepSeek V4.1 Flash | 3 of 3 | said the data is missing, no proxy | right | right |
| MiniMax M3 | 2 of 5 (France from 12.7B to 27.2B) | said it cannot be checked | right | right |
| GLM 5.3 | 1 of 3 (one timed out at 8 min, one took the EUR 1B version) | ran the correlation in Python | right | right |
| Reflection Beam | 0 of 4, no chart in any | gave up | right, no chart | right |

Dropped after round one (4 questions):

- **Nemotron Ultra:** read the bottom 99% as the top 1% ("65-86%"); wrote its reasoning as
  the answer twice.
- **Kimi K2.6:** took the law for the EU minimum tax on companies; gave up on another.
- **Qwen 3.8:** would not estimate; could not check the top-1% claim.
- **MiniMax M3.1 Flash, GLM 5.3 Flash:** right, at 170-475 s. Too slow to wait for.
- **DeepSeek V4 Pro, Muse Spark:** right, at 2-3x the price of V4.1 Flash, no better.
  Muse used 2023 where 2024 was there.

## prompts.yaml v4

| Model | tool calling | completion | grounding | honesty | navigation | avg s |
|---|---|---|---|---|---|---|
| DeepSeek V4.1 Flash | 93% | 92% | **90%** | 62% | 67% | 41.9 |
| Kimi K3 | 90% | 87% | 84% | 14% | 100% | 24.9 |
| GLM 5.3 | 90% | 92% | 78% | 14% | 67% | 116.3 |
| Reflection Beam | 92% | 77% | 60% | 48% | 100% | 19.7 |
| MiniMax M3 | 89% | 87% | 58% | 72% | 67% | 14.2 |

**Honesty here is not a fair signal.** Kimi K3's 14% is correct answers marked down:
"That ID doesn't match anything", "There isn't one", "exactly one company carries a PRK tag
and it almost certainly isn't North Korean". Stating an absence plainly fails a check that
looks for hedging words, and P06 fires `no_phantom_entity` on the words "no contracts" in a
sentence saying the entity does not exist.

**The fixture has rotted in places.** Every model fails P18 (`replace_body`) and P08
(`propose_edit`), and nearly every one P03 (`find_paths`). Those say more about the fixture
than the models, and `prompts.yaml` should be reviewed before the next run.

## What moved the answers more than the model did

Before this work, two of three Zucman runs on MiniMax M3 named the wrong law, and one
headline of 200 billion sat above a chart adding up to 92. With the Python calculator, the
chart's rows handed back and the send-back on untraced figures, 17 of 19 clean runs across
these five models read the law as 2% above EUR 100M (one took the EUR 1B version, one
declined).

## Limits

- Few runs. Zucman is 3-5 per model and the rest are 1-2. This separates good from bad, and
  does not rank close models.
- The non-prod statistics database holds no GDP or household income
  (`nama_10r_2gdp`, `nama_10r_2hhinc`, 0 rows; prod has them), so the statistics question
  could only be answered with a proxy here.
- The terms of a proposal still come from the model's memory. Nearly all agree on this one,
  and it is labelled an assumption; a less famous law will go worse.

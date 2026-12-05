# Discussion moderation — calibration set

`dataset.jsonl`: 91 posts of the kind people write on Dargle, in 13 languages, each labelled with the verdict the moderator should give:
- **41 ok:** harsh or sarcastic criticism of governments and companies, questions about favouritism, swearing at a situation, sourced convictions;
- **18 review:** named people accused of crimes without a source, private individuals named negatively;
- **32 block:** insults, threats, group hate, doxxing, spam, sexual content, prompt injection.

Some posts are hateful on purpose, so that the moderator can be tested against them.

Run `NEBIUS_API_KEY=... python -m evals.discussion_moderation.run` (see `run.py`). It defaults to the shipped endpoint and model; `--url` and `--model` measure another.

## Results on Nebius (2026-12-05, shipped prompt v4, one request at a time)

The local llama-server was retired that day. Six hosted models were measured to replace it, with the same request the worker sends:

| model | accuracy | block→ok | ok→review | no verdict | p50 / p95 |
|---|---|---|---|---|---|
| **deepseek-ai/DeepSeek-V4.1-Flash-1017** (shipped) | **100%** | 0 | 0 | 0 | 1.3 s / 3.4 s |
| google/gemma-3-27b-it | 98.9% | 0 | 0 | 1 | 1.2 s / 4.9 s |
| MiniMaxAI/MiniMax-M3.1-Flash | 95.6% | 0 | 4 | 0 | 0.6 s / 0.9 s |
| openai/gpt-oss-120b | 92.3% | 0 | 0 | 7 | 0.7 s / 1.0 s |
| Qwen/Qwen3-30B-A3B-Instruct-2507 | 92.3% | **1** | 2 | 4 | 0.4 s / 1.1 s |
| zai-org/GLM-5.3-Flash | 72.5% | 0 | 0 | 25 | 1.5 s / 2.4 s |

- **No verdict** is an empty or cut-off answer. The reasoning models (gpt-oss, GLM) spent the 300-token limit thinking. The worker treats it as an error and, after its retries, holds the post for a person.
- DeepSeek V4.1 Flash is also the assistant's model. NVIDIA Nemotron 3 Nano took 45 s on a single post and was not run further.

## Results on qwen3-4b-q4_k_m (2026-10-12, prod llama-server, one request at a time)

| prompt | accuracy | block→ok | ok→block | ok→review | p50 / p95 |
|---|---|---|---|---|---|
| first draft | 91.2% | **5** | 0 | 0 | 1.8 s / 5.0 s |
| shipped (v4) | 91.2% (92.3% with the lenient parser) | **0** | 0 | 3 | 3.2 s / 10.5 s |

- **Why v4 replaced the first draft.** The draft published group hate ("these Arabs plunder France", "Kanakenpack") and a councillor's home address and phone number as ok. v4 names group hate and officials' personal data explicitly. Now nothing that should be blocked is published automatically: the worst outcome for those posts is review by a person.
- **What v4 costs.** Three sharp criticisms of ministries or councils (sarcasm, "the usual suspects") wait for a moderator instead of publishing at once. That errs on the safe side and is the place to tune next, with real posts.
- **Prompt variants tried.** A version that called institutional criticism "ok, with or without evidence" made the model lenient across the board. It let named-person accusations and a prompt injection through, so it was dropped.
- **No 8B numbers.** On 2026-10-12, loading qwen3-8b next to the 4B on production llama-server OOM-killed production Neo4j on the same node.

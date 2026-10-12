# Discussion moderation — calibration set

`dataset.jsonl`: 91 posts of the kind people write on Dargle, in 13 languages, each labelled with the verdict the moderator should give:
- **41 ok:** harsh or sarcastic criticism of governments and companies, questions about favouritism, swearing at a situation, sourced convictions;
- **18 review:** named people accused of crimes without a source, private individuals named negatively;
- **32 block:** insults, threats, group hate, doxxing, spam, sexual content, prompt injection.

Some posts are hateful on purpose, so that the moderator can be tested against them.

Run `python -m evals.discussion_moderation.run --url ...` (see `run.py`; mind the warning about the production GPU).

## Results on qwen3-4b-q4_k_m (2026-10-12, prod llama-server, one request at a time)

| prompt | accuracy | block→ok | ok→block | ok→review | p50 / p95 |
|---|---|---|---|---|---|
| first draft | 91.2% | **5** | 0 | 0 | 1.8 s / 5.0 s |
| shipped (v4) | 91.2% (92.3% with the lenient parser) | **0** | 0 | 3 | 3.2 s / 10.5 s |

- **Why v4 replaced the first draft.** The draft published group hate ("these Arabs plunder France", "Kanakenpack") and a councillor's home address and phone number as ok. v4 names group hate and officials' personal data explicitly. Now nothing that should be blocked is published automatically: the worst outcome for those posts is review by a person.
- **What v4 costs.** Three sharp criticisms of ministries or councils (sarcasm, "the usual suspects") wait for a moderator instead of publishing at once. That errs on the safe side and is the place to tune next, with real posts.
- **Prompt variants tried.** A version that called institutional criticism "ok, with or without evidence" made the model lenient across the board. It let named-person accusations and a prompt injection through, so it was dropped.
- **No 8B numbers.** On 2026-10-12, loading qwen3-8b next to the 4B on production llama-server OOM-killed production Neo4j on the same node.

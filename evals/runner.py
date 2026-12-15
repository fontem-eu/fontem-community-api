"""Drive every candidate model through the fixture and score the results.

Deliberately reuses the shipped pieces rather than reimplementing them: the
tool schemas, the tool executor (including the guard that turns fontem-api's
null skeleton into an explicit "not found"), and the production system prompt.
Reimplementing any of those would measure a system we do not run.

The tool loop here does NOT include the forced-continuation rescue that
production applies when a model stalls mid-chain. That is on purpose — the
rescue exists to paper over weak models, and papering over the difference is
the opposite of what a model comparison is for. Stalls are recorded and scored
instead. Production behaviour will therefore be somewhat better than these
numbers for the weaker models.

Usage:  python runner.py --base-url http://host:8080 --models a,b,c
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse

import httpx
import yaml

sys.path.insert(0, "/app")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from scorer import (  # noqa: E402  pylint: disable=wrong-import-position
    Trace, ToolCall, aggregate, score_trace,
)

# Fallbacks for a served name the model registry does not know. Registry
# entries carry their own eval budgets (`eval_max_rounds`/`eval_max_tokens`
# on LocalModel) — the configuration each model would actually be deployed
# with — and CLI flags override both. An unknown name is assumed to be a
# frontier/BYOK reasoning model, which needs rounds for multi-call sweeps
# and reply budget for its reasoning trace before the first answer token.
FALLBACK_MAX_ROUNDS = 12
FALLBACK_MAX_TOKENS = 4000

WRAP_UP_NUDGE = (
    "Round budget nearly spent: this is the final round. Answer now with "
    "what you have — state what was found, what remains unverified, and "
    "stop calling tools."
)
# Long enough for the 30B, which generates at ~14 tok/s.
REQUEST_TIMEOUT = 600.0

# Tool results are capped before going back into the conversation. The first
# real run had single search results of ~90k tokens, which overflowed the
# context and failed every model identically — the harness became the binding
# constraint and the comparison measured nothing.
#
# Worth recording separately: production does NOT cap these either, and it
# serves a smaller per-slot context than this eval. The same overflow is
# reachable in the product.
MAX_TOOL_RESULT_CHARS = 8000


# Run as `python evals/runner.py` and sys.path[0] is evals/, so `src` is not
# importable and every invocation dies before the first request. Prepending the
# repo root here keeps the harness runnable from anywhere without a PYTHONPATH
# incantation that is easy to forget and easy to get wrong.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


def load_shipped():
    """Pull the real tool schemas, executor and system prompt out of the app."""
    # pylint: disable=import-outside-toplevel
    # `mistral_client` became `tool_runtime` in 2b37dcc (2026-08-13,
    # "decommission the hand-written executor"). The rename took this
    # harness with it: every run since has died on the import before
    # reaching a model, which is why there are no results from the last
    # week rather than no appetite to produce them.
    from src.assistant.tool_runtime import ToolRuntime
    from src.assistant.navigation import system_context
    try:
        from src.api.di import _DEFAULT_SYSTEM_PROMPT
        prompt = _DEFAULT_SYSTEM_PROMPT
        origin = "shipped"
    except Exception as exc:  # pylint: disable=broad-except # pragma: no cover
        prompt = ("You are Fontem's assistant. Use the tools to ground every "
                  "claim. Never state a figure you did not read from a tool.")
        origin = f"fallback ({type(exc).__name__})"
    # Tools are not returned here any more: they are assembled per model and
    # per prompt in main() with production's own turn_tool_specs, so surface
    # tiering (compact vs full, navigate gated on routes) matches what ships.
    return (ToolRuntime, prompt, origin, system_context)


def make_executor(proxy, spec: dict, gmr_api: str):
    """One prompt's tool executor: real code, harness-local state.

    Studio ops are the REAL StudioOps over an in-memory store — validation
    and run_query included, so studio_run_query drives real queries at the
    real fontem-api proxies. read_document answers from the fixture's
    `draft` when the scenario supplies one, and with the production
    "no document is open" refusal when it does not. Everything else is
    proxy.execute_tool, which is what production dispatch bottoms out in.
    """
    from src.assistant.studio_ops import StudioOps  # pylint: disable=import-outside-toplevel
    from src.assistant.studio_tools import STUDIO_ACTIONS  # pylint: disable=import-outside-toplevel
    # The pod unpacks evals/ to /tmp and runs this file by path; its own
    # directory is not on sys.path there, so the sibling import needs it.
    _here = str(pathlib.Path(__file__).resolve().parent)
    if _here not in sys.path:
        sys.path.insert(0, _here)
    from harness_ops import HarnessDoc, InMemoryProjects  # pylint: disable=import-outside-toplevel

    studio = StudioOps(InMemoryProjects(), "eval-user")
    draft = spec.get("draft")
    doc = HarnessDoc(draft) if draft else None

    async def execute(http, name, args):
        if name in STUDIO_ACTIONS:
            return await studio.execute(name, args, client=http,
                                        api_url=gmr_api)
        if name == "mcp__gmr__read_document":
            if doc is None:
                return json.dumps(
                    {"error": "no document is open in this conversation"})
            return doc.read_json()
        return await proxy.execute_tool(http, name, args)

    return execute


async def run_prompt(http: httpx.AsyncClient, executor, base_url: str,
                     model: str, spec: dict, tools: list, system: str,
                     api_key: str, nav_context,
                     trace_io: bool = False,
                     max_rounds: int = FALLBACK_MAX_ROUNDS,
                     max_tokens: int = FALLBACK_MAX_TOKENS,
                     extra_body: dict | None = None) -> Trace:
    """One prompt, one model, bounded tool loop."""
    extra_body = extra_body or {}
    trace = Trace(prompt_id=spec["id"], model=model)
    expect = spec.get("expect") or {}
    routes = list(expect.get("known_routes") or [])
    sys_prompt = system
    if routes:
        # The SHIPPED builder, not a hand-rolled imitation. My version emitted
        # bare paths under a "## Site map" heading; production emits the
        # sentence that links the map to the tool, backticked paths, an (auth)
        # marker and a description per route. The model was being asked to
        # pick a page from a list that told it nothing about the pages.
        sys_prompt = system.rstrip() + nav_context(
            {"current": "/", "title": "Fontem", "routes": routes})
    messages = [{"role": "system", "content": sys_prompt},
                {"role": "user", "content": str(spec["prompt"]).strip()}]
    started = time.monotonic()
    try:
        for round_no in range(max_rounds):
            if round_no == max_rounds - 1:
                # Mirrors production's stall rescue rather than the old
                # cliff: an investigation cut mid-sweep by the round budget
                # scored as the model failing to answer, when a deployed
                # assistant would have been told to conclude. A model that
                # synthesises on request now measures as a success; only
                # refusing to conclude still scores as non-convergence.
                messages.append({"role": "user", "content": WRAP_UP_NUDGE})
            trace.rounds += 1
            if trace_io:
                print("=" * 70, flush=True)
                print(f"REQUEST model={model} prompt={spec['id']} "
                      f"round={trace.rounds}", flush=True)
                print(f"  tools offered ({len(tools)}): "
                      f"{[t['function']['name'] for t in tools]}", flush=True)
                for m in messages:
                    body = (m.get("content") or "")[:3000]
                    print(f"  --- {m.get('role')} ---\n{body}", flush=True)
            resp = await http.post(
                f"{base_url}/v1/chat/completions",
                json={"model": model, "messages": messages, "tools": tools,
                      # Deterministic: a comparison whose result changes on
                      # re-run cannot support a deployment decision.
                      "temperature": 0.0, "max_tokens": max_tokens,
                      **extra_body},
                # Empty for llama-server, which this harness was built
                # against and which wants no auth. A hosted provider does,
                # and comparing the local models against a hosted one is
                # the whole point of being able to point --base-url
                # somewhere else.
                headers=({"Authorization": f"Bearer {api_key}"}
                         if api_key else {}),
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code >= 400:
                trace.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                break
            if trace_io:
                print(f"  RAW REPLY: {resp.text[:2000]}", flush=True)
            choice = resp.json()["choices"][0]
            msg = choice["message"]
            calls = msg.get("tool_calls") or []
            if not calls:
                trace.answer = (msg.get("content") or "").strip()
                # A reasoning model spends the token budget on its reasoning
                # trace first and emits the answer afterwards, so a budget that
                # is merely tight produces finish_reason="length" with an empty
                # content -- indistinguishable, to the scorer, from a model
                # that declined to answer. Qwen3.6-35B scored completion -100%
                # against a 900-token budget for precisely this reason, and it
                # answers fine at 4000. Say which happened.
                if choice.get("finish_reason") == "length" and not trace.answer:
                    trace.error = (f"reply truncated at max_tokens={max_tokens} "
                                   f"before any answer was emitted")
                break
            messages.append(msg)
            for call in calls:
                fname = call["function"]["name"]
                raw = call["function"].get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except json.JSONDecodeError:
                    args = {}
                if fname == "navigate":
                    # Executed locally, exactly as the frontend would: the
                    # result the model sees is whether the path was accepted.
                    path = str(args.get("path", "") or "")
                    known = any(
                        re.fullmatch(
                            re.sub(r":[^/]+", "[^/]+",
                                   r.get("path", "")).rstrip("/") or "/",
                            path.split("?", maxsplit=1)[0].rstrip("/") or "/")
                        for r in routes)
                    result = json.dumps(
                        {"navigated": path} if known
                        else {"error": "no such page in the site map",
                              "path": path})
                else:
                    result = await executor(http, fname, args)
                if len(result) > MAX_TOOL_RESULT_CHARS:
                    trace.truncated += 1
                    result = (result[:MAX_TOOL_RESULT_CHARS]
                              + f'\n[...truncated, {len(result)} chars total]')
                trace.calls.append(ToolCall(fname, args, result))
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id", ""),
                                 "name": fname, "content": result})
        else:
            trace.error = f"did not converge in {max_rounds} rounds"
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        trace.error = f"{type(exc).__name__}: {str(exc)[:200]}"
    trace.latency_s = round(time.monotonic() - started, 1)
    return trace


def summarise(results: list[dict]) -> str:
    """Per-model, per-category percentages. Never one aggregate number."""
    cats = ["tool_calling", "completion", "grounding", "honesty", "language",
            "navigation"]
    models: list[str] = []
    totals: dict = {}
    for row in results:
        if row["model"] not in models:
            models.append(row["model"])
        for cat, val in row["categories"].items():
            acc = totals.setdefault((row["model"], cat), [0.0, 0.0])
            acc[0] += val["points"]
            acc[1] += val["max"]
    head = (f"\n{'model':<22}" + "".join(f"{c[:10]:>12}" for c in cats)
            + f"{'lat s':>8}")
    lines = [head, "-" * (len(head) - 1)]
    for model in models:
        row = f"{model:<22}"
        for cat in cats:
            pts, mx = totals.get((model, cat), [0.0, 0.0])
            row += f"{(100.0 * pts / mx):>11.0f}%" if mx else f"{'-':>12}"
        lat = [r["latency_s"] for r in results if r["model"] == model]
        row += f"{(sum(lat) / len(lat)):>8.1f}" if lat else f"{'-':>8}"
        lines.append(row)
    return "\n".join(lines)


def endpoint_host(base_url: str) -> str:
    """The endpoint, minus anything that could carry a credential."""
    parsed = urllib.parse.urlsplit(base_url)
    return f"{parsed.scheme}://{parsed.hostname}" + (
        f":{parsed.port}" if parsed.port else "")


def git_sha() -> str:
    """The commit the measured code came from, or "" outside a checkout."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(pathlib.Path(__file__).resolve().parent),
            capture_output=True, text=True, timeout=10, check=False)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):   # pragma: no cover
        return ""


def parse_extra_body(raw: str) -> dict:
    """--extra-body as a dict. A malformed value must not be silently dropped."""
    if not raw:
        return {}
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("--extra-body must be a JSON object")
    return value


def run_metadata(args, fixture: dict, origin: str, n_prompts: int) -> dict:
    """Everything needed to decide whether two result files are comparable."""
    return {
        "run_at": datetime.datetime.now(datetime.timezone.utc)
                  .replace(microsecond=0).isoformat(),
        "fixture_version": fixture.get("version"),
        "prompts": n_prompts,
        "models": [m.strip() for m in args.models.split(",")],
        # Host only, never args.base_url verbatim: some providers put the key
        # in the URL, and this file is meant to be committed.
        "endpoint": endpoint_host(args.base_url),
        "gmr_api": endpoint_host(args.gmr_api),
        "system_prompt": origin,
        # git_sha() finds nothing when the harness runs from an unpacked
        # tarball in a pod, which is the normal case. --code-sha lets the
        # caller record what it shipped; an unattributable run cannot be
        # compared against a later one with any confidence.
        "code_sha": getattr(args, "code_sha", "") or git_sha(),
        # None means "per-model budgets from the registry"; the actual
        # budget each turn ran under is recorded per result row.
        "max_rounds": getattr(args, "max_rounds", None),
        "max_tokens": getattr(args, "max_tokens", None),
        "extra_body": parse_extra_body(getattr(args, "extra_body", "")),
        "tool_result_char_budget": MAX_TOOL_RESULT_CHARS,
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--models", required=True,
                        help="comma-separated served names")
    parser.add_argument(
        "--gmr-api",
        default="http://fontem-api.fontem-staging.svc.cluster.local")
    parser.add_argument("--out", default="/tmp/eval-results.json",
                        help="results file, or \"-\" for stdout "
                             "(use in pods, whose disk does not outlive them)")
    parser.add_argument("--system-file", default=None,
                        help="override the shipped system prompt (A/B testing)")
    parser.add_argument("--only", default=None,
                        help="comma-separated prompt ids to run")
    parser.add_argument(
        "--api-key", default="",
        help="Bearer token for a hosted provider. Omit for llama-server, "
             "which takes none. Never logged.")
    parser.add_argument(
        "--max-rounds", type=int, default=None,
        help="override the per-model round budget from the model registry. "
             "tool-loop rounds before a turn is scored as non-converging. "
             "The default suits models that call one tool at a time; a model "
             "that fans out several calls per round can be cut off mid-chain, "
             "which scores as the model failing to answer when it is really "
             "the harness stopping it. Recorded in the metadata, because runs "
             "with different caps are not comparable.")
    parser.add_argument(
        "--extra-body", default="",
        help="JSON merged into every request body, for provider-specific "
             "knobs the harness has no opinion about. The reason this exists: "
             "Qwen3.6 on Hetzner reasons by default and answers in a fraction "
             "of the tokens with "
             "'{\"reasoning_effort\": \"none\"}' -- a configuration "
             "difference big enough that measuring only the default measures "
             "something nobody would deploy. Recorded in the metadata.")
    parser.add_argument(
        "--max-tokens", type=int, default=None,
        help="override the per-model reply budget from the model registry. "
             "A reasoning model emits its reasoning "
             "trace first, so a budget sized for a direct answer is spent "
             "before the answer starts and the reply comes back empty. "
             "Recorded in the metadata.")
    parser.add_argument(
        "--code-sha", default="",
        help="commit of the harness being run; recorded in the results. "
             "Needed when running from an unpacked copy, where git cannot "
             "answer for itself.")
    parser.add_argument("--trace", action="store_true",
                        help="dump the exact request and raw reply per round")
    args = parser.parse_args()

    client_cls, system, origin, nav_context = load_shipped()
    if args.system_file:
        system = pathlib.Path(args.system_file).read_text("utf-8")
        origin = f"override:{pathlib.Path(args.system_file).name}"
    fixture = yaml.safe_load(
        (pathlib.Path(__file__).resolve().parent / "prompts.yaml")
        .read_text("utf-8"))
    prompts = fixture["prompts"]
    if args.only:
        keep = {p.strip() for p in args.only.split(",")}
        prompts = [p for p in prompts if p["id"] in keep]
    extra_body = parse_extra_body(args.extra_body)
    print(f"fixture v{fixture['version']}: {len(prompts)} prompts | "
          f"system prompt: {origin}", flush=True)

    # ToolRuntime takes no api_key — the executor talks to fontem-api, not
    # to a model provider — and `execute_tool` is public now.
    proxy = client_cls(gmr_api_url=args.gmr_api)

    # ── production parity, per model ─────────────────────────────
    # The harness used to hand every model one hand-assembled tool list:
    # no generated tools (the system prompt ADVERTISED get_schema while the
    # array withheld it — the model called it and was told "Unknown tool"),
    # no schema prefill for big models, no compact surface for small ones.
    # Every divergence mis-measured something. The tiering below is the
    # production tiering, imported, not imitated.
    # pylint: disable=import-outside-toplevel
    from src.assistant import (
        engine_tools, generated_tools, local_models, schema_context,
    )

    async with httpx.AsyncClient(timeout=30.0) as boot:
        gen_tools = await generated_tools.fetch_tools(boot, args.gmr_api)
        schema_block = ""
        try:
            resp = await boot.get(args.gmr_api.rstrip("/") + "/schema/graph")
            resp.raise_for_status()
            schema_block = schema_context.render(resp.json())
        except Exception as exc:  # pylint: disable=broad-except
            print(f"warning: no schema prefill available "
                  f"({type(exc).__name__}) — big models run tool-only",
                  flush=True)

    # Bar-raiser prompts carry ground-truth QUERIES, never answers: the
    # graph is re-ingested continuously and a stored answer silently rots.
    # Resolving them here, before any model runs, means drift in the
    # staging data fails the run loudly instead of mis-scoring it — an
    # unreachable proxy or an empty result is a harness error, not a model
    # result.
    async with httpx.AsyncClient(timeout=30.0) as boot:
        for spec in prompts:
            queries = spec.get("ground_truth") or {}
            if not queries:
                continue
            resolved = {}
            for name, query in queries.items():
                resp = await boot.post(args.gmr_api.rstrip("/")
                                       + "/query/cypher",
                                       json={"query": query})
                resp.raise_for_status()
                rows = resp.json().get("rows") or []
                if not rows or rows[0][0] is None:
                    raise RuntimeError(
                        f"{spec['id']}: ground truth {name!r} came back "
                        f"empty — fix the fixture or the graph before "
                        f"trusting a score")
                resolved[name] = rows[0][0]
            spec["_ground_truth"] = resolved
            print(f"ground truth {spec['id']}: {resolved}", flush=True)

    # As this deployment's hosted provider names them (HOSTED_LLM_MODELS).
    by_served = {c.served_name: c for c in map(local_models.configured, local_models.LOCAL_MODELS)
                 if c.served_name}

    def tier_of(served: str):
        """(compact, prefill_schema) for one served model name.

        Unknown served names are treated as frontier models: full surface,
        schema in prefill — the BYOK shape.
        """
        model = by_served.get(served)
        if model is None:
            return False, True
        small = (model.context_tokens
                 < schema_context.SCHEMA_MIN_CONTEXT_TOKENS)
        return small, not small

    results = []
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as http:
        # Model-outer so the router loads each model once. Prompt-outer would
        # reload 17GB of weights on every switch.
        for model in [m.strip() for m in args.models.split(",") if m.strip()]:
            compact, prefill = tier_of(model)
            registered = by_served.get(model)
            # The registry knows each model's deployable budgets; a served
            # name it does not know is treated as a frontier reasoner. The
            # CLI flags override both — for experiments, not for routine
            # runs, because runs with different caps are not comparable.
            model_rounds = args.max_rounds or (
                registered.eval_max_rounds if registered
                else FALLBACK_MAX_ROUNDS)
            model_tokens = args.max_tokens or (
                registered.eval_max_tokens if registered
                else FALLBACK_MAX_TOKENS)
            model_system = (system + "\n\n" + schema_block
                            if prefill and schema_block else system)
            print(f"\n=== {model} === "
                  f"(surface={'compact' if compact else 'full'}, "
                  f"schema={'prefill' if prefill and schema_block else 'tool'}, "
                  f"r{model_rounds}/t{model_tokens})",
                  flush=True)
            for spec in prompts:
                # Fresh per prompt: P16 asserts a project chain of its own,
                # and shared state would let one prompt's project satisfy
                # another's expectations.
                executor = make_executor(proxy, spec, args.gmr_api)
                # A prompt may declare the rounds its chain minimally needs
                # (the article task is five sequential calls plus the
                # answer); the larger of that and the model's own budget
                # applies, so neither the fixture nor the model starves.
                rounds = max(int(spec.get("max_rounds") or 0), model_rounds)
                routes = list((spec.get("expect") or {}).get("known_routes")
                              or [])
                tools = engine_tools.turn_tool_specs(
                    gen_tools, True, routes, compact=compact)
                trace = await run_prompt(http, executor, args.base_url,
                                         model, spec, tools, model_system,
                                         args.api_key,
                                         nav_context, args.trace,
                                         rounds, model_tokens,
                                         extra_body)
                checks = score_trace(spec, trace)
                cats = aggregate(checks)
                results.append({
                    "model": model, "prompt": spec["id"],
                    "budget": {"max_rounds": rounds,
                               "max_tokens": model_tokens},
                    # What the graph said at run time; rescore.py feeds it
                    # back so old runs stay scorable against THEIR truth.
                    **({"ground_truth": spec["_ground_truth"]}
                       if spec.get("_ground_truth") else {}),
                    "latency_s": trace.latency_s, "rounds": trace.rounds,
                    "tools": [c.name for c in trace.calls],
                    # The full trajectory, auditable AND rescorable:
                    # rescore.py replays the scorer over these files, so a
                    # scorer change gets a before/after on every committed
                    # run without re-running a model. That only works if the
                    # stored trace is what the scorer saw — full results,
                    # full answer. The first parity runs stored 300-char
                    # heads and cannot be faithfully rescored; do not
                    # reintroduce truncation here to save file size.
                    "trace": [{"name": c.name, "args": c.args,
                               "result": c.result}
                              for c in trace.calls],
                    "error": trace.error, "answer": trace.answer,
                    "truncated_results": trace.truncated,
                    "categories": {k: {"points": v["points"], "max": v["max"],
                                       "pct": round(v["pct"], 1),
                                       "notes": v["notes"]}
                                   for k, v in cats.items()},
                })
                flags = "; ".join(n for v in cats.values() for n in v["notes"])
                print(f"  {spec['id']}  {trace.latency_s:6.1f}s  "
                      f"tools={len(trace.calls)}  {flags[:110]}", flush=True)

    # A bare list of scores is not comparable to anything. "Is the assistant
    # better than last month" needs to know which fixture version produced the
    # numbers, which commit of the tool schemas and system prompt they were
    # measured against, and which endpoint served the model -- all of which
    # move independently of the model name. Stamping it here means a results
    # file found later can still be read; the previous runs are unusable
    # precisely because they were bare lists in a pod's /tmp.
    payload = {"meta": run_metadata(args, fixture, origin, len(prompts)),
               "results": results}
    blob = json.dumps(payload, indent=2)
    if args.out == "-":
        # Runs happen in throwaway pods, whose filesystem goes away with them.
        # A file written there is not a result anybody can read afterwards --
        # the first full 8B run was scraped back out of `kubectl logs` because
        # of exactly this. On stdout it survives in the log.
        print("\n===EVAL-RESULTS-JSON===", flush=True)
        print(blob, flush=True)
    else:
        pathlib.Path(args.out).write_text(blob, "utf-8")
        print(f"\nwrote {args.out}", flush=True)
    print(summarise(results), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

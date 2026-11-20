"""The mock model's HTTP surface: OpenAI chat-completions, scripted.

Served by this app rather than by a service of its own so that the e2e
environments need no extra deployment, image or ArgoCD application to run a
deterministic assistant turn. The cost of that convenience is that the code
ships in the production image, so the gate is explicit and tested: without
``ASSIST_MOCK_MODEL`` the routes are not mounted at all and the model id is
not selectable.

Unauthenticated, and cluster-internal. The only caller is this same pod's
assistant turn over the service address, so requiring a token would mean
minting one for the agent to call itself.

That argument only holds if the outside cannot reach it, and at first it
could: fontem-web proxies /capi/ to this service, so the endpoint was
answering 200 on the public testing host until an nginx block was added for
`/capi/mock-llm` (fontem-web nginx.conf, asserted by a smoke test). It reads
nothing, writes nothing, and can answer no question that was not already in
the request body — but an unauthenticated POST endpoint on a public host is
not something to leave standing on those grounds alone.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from src.assistant import mock_llm

router = APIRouter(prefix="/mock-llm", tags=["mock-llm"], include_in_schema=False)


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """Answer one turn the way the script says.

    Mirrors the subset of the OpenAI contract the engines actually use:
    `messages`, `tools`, `stream`. Anything else in the body is ignored
    rather than rejected — this stands in for a server we do not control,
    and being stricter than the real one would make the mock the thing that
    fails when a client adds a parameter.
    """
    body = await request.json()
    messages = body.get("messages") or []
    model = body.get("model") or mock_llm.MOCK_MODEL_ID
    step = mock_llm.next_step(messages)
    # A model takes time; a script that needs a slow turn says how long.
    pause = mock_llm.pause_of(step)
    if pause:
        await asyncio.sleep(pause)

    if not body.get("stream"):
        return JSONResponse(mock_llm.completion(step, model))

    def generate():
        yield from mock_llm.stream_chunks(step, model)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/moderation/v1/chat/completions")
async def moderation_completions(request: Request):
    """The discussion moderator, scripted: the verdict a test's post asks for
    (mock_llm.MODERATION_MARKER), so the e2e gate can drive a post to each
    outcome. testing and staging point the moderation worker here."""
    body = await request.json()
    answer = mock_llm.moderation_answer(body.get("messages") or [])
    return JSONResponse(mock_llm.completion({"text": answer}, body.get("model") or "mock-moderation"))


@router.get("/v1/models")
async def models():
    """Some clients list models before using one."""
    return {"object": "list",
            "data": [{"id": mock_llm.MOCK_MODEL_ID, "object": "model",
                      "owned_by": "fontem-e2e"}]}

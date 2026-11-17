"""The /assist/credentials `builtin` field.

Worth its own test because the failure is silent: without it the frontend
renders "no provider configured" while the assistant is in fact working,
and nothing in the backend errors. That is exactly what shipped — the
field was written and then not committed, and only an e2e assertion on
the rendered page caught it.

Asked of the endpoint itself. The earlier version re-implemented the
endpoint's expression and tested its own copy, which went on passing while
the endpoint named a model nobody was answered by (the local 1.7B, after
signed-in users had moved to DeepSeek).
"""
import asyncio

from tests.conftest import make_headers, seed_user


def _builtin(client, services):
    asyncio.get_event_loop().run_until_complete(seed_user(services["user_repo"], "user-1"))
    res = client.get("/assist/credentials", headers=make_headers("user-1"))
    assert res.status_code == 200
    return res.json()["builtin"]


def test_reports_the_model_people_are_answered_by(client, services, platform_key):  # pylint: disable=unused-argument
    # By its label, served from the model registry: changing the model needs no
    # web release.
    assert _builtin(client, services) == {"model": "DeepSeek V4.1 Flash [nebius]"}


def test_null_when_no_built_in_model_is_configured(client, services, monkeypatch):
    # The frontend's signal to go back to "a key is required" — which is
    # still the honest message in a deployment without one.
    monkeypatch.delenv("NEBIUS_API_KEY", raising=False)
    assert _builtin(client, services) is None

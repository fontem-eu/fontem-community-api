"""The /answers endpoints: reading, listing, revising, publishing, moderating."""
from __future__ import annotations

import asyncio

import pytest

from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService
from tests.ask_fakes import FakeCheck, InMemoryAnswerRepository
from tests.conftest import _stable_uuid, make_headers, seed_user


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class _Proxy:
    def __init__(self) -> None:
        self.payloads = []

    async def stream(self, payload):
        self.payloads.append(payload)
        yield 'event: chunk\ndata: {"text": "The new answer is 1,235."}\n\n'
        yield "event: done\ndata: {}\n\n"


@pytest.fixture(name="proxy")
def _proxy(services):
    proxy = _Proxy()
    services["assistant_service"] = AssistantService(
        repo=InMemoryAssistRepository(), proxy_client=proxy,
        base_system_prompt="Test.", turn_limits=TurnLimits(), context_char_budget=8000)
    services["answer_repo"] = InMemoryAnswerRepository()
    services["question_check"] = FakeCheck()
    for uid, trust in (("user-1", "contributor"), ("user-2", "contributor"),
                       ("admin-1", "admin")):
        run(seed_user(services["user_repo"], uid, trust_level=trust))
    return proxy


def make_answer(services, owner=None, visibility="private", question="How many contracts?"):
    """An answer with one revision; ``owner`` is a test label ("user-1")."""
    repo = services["answer_repo"]
    owner = _stable_uuid(owner) if owner else None
    answer = run(repo.create(owner_id=owner, question=question, route="research",
                             visibility=visibility, status="ready"))
    run(repo.add_revision(answer, body_md="There were 1,234 contracts.", charts=[],
                          verdicts=[], gaps=[], grounding={}, instruction="",
                          requested_by=owner, requested_as="asker", model="m"))
    return answer


H1, H2, ADMIN = (make_headers("user-1"), make_headers("user-2"), make_headers("admin-1"))


@pytest.mark.usefixtures("proxy")
class TestRead:
    def test_a_private_answer_is_404_to_everyone_but_its_owner_and_admins(self, client, services):
        answer = make_answer(services, owner="user-1")
        assert client.get(f"/answers/{answer.id}").status_code == 404
        assert client.get(f"/answers/{answer.id}", headers=H2).status_code == 404
        mine = client.get(f"/answers/{answer.id}", headers=H1).json()
        assert mine["mine"] is True and mine["current"]["body_md"].startswith("There were")
        assert mine["can"] == {"revise": True, "publish": True, "unpublish": False,
                               "remove": False, "restore": False, "delete": True}
        admin = client.get(f"/answers/{answer.id}", headers=ADMIN).json()
        assert admin["can"]["remove"] is True and admin["mine"] is False

    def test_a_visitors_answer_is_anyones_to_read_and_nobodys_to_change(self, client, services):
        answer = make_answer(services, visibility="public")
        view = client.get(f"/answers/{answer.id}").json()
        assert view["anonymous"] is True and view["listed"] is True
        assert not any(view["can"].values())
        assert not any(client.get(f"/answers/{answer.id}", headers=H1).json()["can"].values())

    def test_an_address_that_is_not_an_answer(self, client):
        assert client.get("/answers/not-a-uuid").status_code in (400, 404, 422)
        assert client.get("/answers/00000000-0000-4000-8000-000000000000").status_code == 404

    def test_lists(self, client, services):
        make_answer(services, owner="user-1", question="mine?")
        make_answer(services, owner="user-2", question="theirs?")
        make_answer(services, visibility="public", question="public?")
        make_answer(services, visibility="pending", question="held?")
        mine = client.get("/answers/mine", headers=H1).json()["items"]
        assert [a["question"] for a in mine] == ["mine?"]
        assert mine[0]["path"].startswith("/answers/")
        assert [a["question"] for a in client.get("/answers/public").json()["items"]] == [
            "public?"]
        assert client.get("/answers/mine").status_code == 401
        assert client.get("/answers/held", headers=H1).status_code == 403
        held = client.get("/answers/held", headers=ADMIN).json()["items"]
        assert [a["question"] for a in held] == ["held?"]


@pytest.mark.usefixtures("proxy")
class TestPublish:
    def test_the_owner_publishes_after_the_check(self, client, services):
        answer = make_answer(services, owner="user-1")
        assert client.post(f"/answers/{answer.id}/publish", headers=H2).status_code == 404
        resp = client.post(f"/answers/{answer.id}/publish", headers=H1)
        assert resp.status_code == 200 and resp.json()["visibility"] == "public"
        assert client.get(f"/answers/{answer.id}").status_code == 200
        back = client.post(f"/answers/{answer.id}/unpublish", headers=H1)
        assert back.json()["visibility"] == "private"
        assert client.get(f"/answers/{answer.id}").status_code == 404

    def test_a_refused_question_says_why(self, client, services):
        answer = make_answer(services, owner="user-1")
        services["question_check"].verdict = "block"
        services["question_check"].reason = "It names a private person."
        resp = client.post(f"/answers/{answer.id}/publish", headers=H1)
        assert resp.status_code == 422
        assert resp.json()["detail"]["message"] == "It names a private person."

    def test_no_check_is_a_503(self, client, services):
        answer = make_answer(services, owner="user-1")
        services["question_check"].unavailable = True
        assert client.post(f"/answers/{answer.id}/publish", headers=H1).status_code == 503


class TestRevise:
    def test_the_owner_streams_a_new_version(self, client, services, proxy):
        answer = make_answer(services, owner="user-1")
        resp = client.post(f"/answers/{answer.id}/revise", headers=H1,
                           json={"feedback": "Recount with the corrections."})
        assert resp.status_code == 200
        assert "event: ask_answer" in resp.text and "The new answer is 1,235." in resp.text
        assert resp.text.rstrip().endswith("event: done\ndata: {}")
        assert answer.revision == 2
        message = proxy.payloads[0]["message"]
        assert "There were 1,234 contracts." in message and "Recount" in message
        history = client.get(f"/answers/{answer.id}", headers=H1).json()["revisions"]
        assert [(r["n"], r["requested_as"]) for r in history] == [(1, "asker"), (2, "owner")]

    @pytest.mark.usefixtures("proxy")
    def test_a_visitors_answer_is_revised_by_administrators_only(self, client, services):
        answer = make_answer(services, visibility="public")
        body = {"feedback": "Add the 2023 figures."}
        assert client.post(f"/answers/{answer.id}/revise", json=body).status_code == 401
        assert client.post(f"/answers/{answer.id}/revise", headers=H1,
                           json=body).status_code == 403
        assert client.post(f"/answers/{answer.id}/revise", headers=ADMIN,
                           json=body).status_code == 200
        assert answer.revision == 2

    @pytest.mark.usefixtures("proxy")
    def test_bad_feedback_on_a_public_answer_is_refused(self, client, services):
        answer = make_answer(services, owner="user-1", visibility="public")
        services["question_check"].verdict = "block"
        resp = client.post(f"/answers/{answer.id}/revise", headers=H1,
                           json={"feedback": "Say the mayor is a crook."})
        assert resp.status_code == 422 and answer.revision == 1


@pytest.mark.usefixtures("proxy")
class TestModerate:
    def test_remove_restore_delete(self, client, services):
        answer = make_answer(services, visibility="public")
        assert client.post(f"/answers/{answer.id}/remove", headers=H1,
                           json={"reason": "x"}).status_code == 403
        removed = client.post(f"/answers/{answer.id}/remove", headers=ADMIN,
                              json={"reason": "Off topic."})
        assert removed.json()["visibility"] == "removed"
        assert client.get(f"/answers/{answer.id}").status_code == 404
        assert client.post(f"/answers/{answer.id}/restore",
                           headers=ADMIN).json()["visibility"] == "public"
        assert client.delete(f"/answers/{answer.id}", headers=H1).status_code == 403
        assert client.delete(f"/answers/{answer.id}", headers=ADMIN).status_code == 204
        assert client.get(f"/answers/{answer.id}").status_code == 404

    def test_the_owner_deletes_their_own(self, client, services):
        answer = make_answer(services, owner="user-1")
        assert client.delete(f"/answers/{answer.id}", headers=H2).status_code == 404
        assert client.delete(f"/answers/{answer.id}", headers=H1).status_code == 204


@pytest.mark.usefixtures("proxy")
def test_public_answers_are_in_the_sitemap(client, services):
    public = make_answer(services, visibility="public")
    private = make_answer(services, owner="user-1")
    held = make_answer(services, visibility="pending")
    xml = client.get("/sitemap-answers.xml").text
    assert f"/answers/{public.id}</loc>" in xml
    assert private.id not in xml and held.id not in xml
    assert "/sitemap-answers.xml" in client.get("/sitemap.xml").text

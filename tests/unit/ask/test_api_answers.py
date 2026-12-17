"""The /answers endpoints: reading, listing, revising, publishing, moderating."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from src.assistant import spending
from src.assistant.context import TurnLimits
from src.assistant.repository import InMemoryAssistRepository
from src.assistant.service import AssistantService
from src.ask.answers import visitor_hash
from tests.ask_fakes import FakeCheck, InMemoryAnswerRepository, InMemorySpendRepository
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


KEY = "k" * 40
AS_VISITOR = {"X-Visitor-Key": KEY}
AS_OTHER_VISITOR = {"X-Visitor-Key": "z" * 40}


def make_answer(services, owner=None, visibility="private", question="How many contracts?",
                key=KEY):
    """An answer with one revision; ``owner`` is a test label ("user-1"), and
    with none it is a visitor's, the one holding ``key``."""
    repo = services["answer_repo"]
    owner = _stable_uuid(owner) if owner else None
    answer = run(repo.create(owner_id=owner, question=question, route="research",
                             visibility=visibility, status="ready",
                             visitor_key_hash=None if owner else visitor_hash(key)))
    run(repo.add_revision(answer, body_md="There were 1,234 contracts.", charts=[],
                          verdicts=[], gaps=[], grounding={}, instruction="",
                          requested_by=owner, requested_as="asker", model="m"))
    return answer


H1, H2, ADMIN = (make_headers("user-1"), make_headers("user-2"), make_headers("admin-1"))


@pytest.mark.usefixtures("proxy")
class TestRead:
    def test_a_private_answer_is_404_to_everyone_but_its_owner_and_admins(self, client, services):
        answer = make_answer(services, owner="user-1")
        for headers in (None, H2, AS_VISITOR):
            assert client.get(f"/answers/{answer.id}", headers=headers).status_code == 404
        theirs = client.get(f"/answers/{answer.id}", headers=ADMIN).json()
        assert theirs["mine"] is False and theirs["current"]["body_md"].startswith("There were")
        assert not any(theirs["can"].values())
        mine = client.get(f"/answers/{answer.id}", headers=H1).json()
        assert mine["mine"] is True and mine["current"]["body_md"].startswith("There were")
        assert mine["can"] == {"revise": True, "publish": True, "unpublish": False,
                               "remove": False, "restore": False, "delete": True}

    def test_a_claims_verdict_is_served_and_an_unknown_one_is_not(self, client, services):
        """Each claim leaves with its verdict (since 2026-12-15); a label outside
        the known set, or none (answers of 2026-11-17 to 12-15), with none."""
        answer = make_answer(services, owner="user-1")
        rev = run(services["answer_repo"].revision(answer.id, 1))
        rev.verdicts = [{"claim": "It is 90%.", "verdict": "not_supported", "summary": "It is 24%."},
                        {"claim": "It is red.", "verdict": "lie", "summary": "s"},
                        {"claim": "It rose.", "summary": "From 3 to 4."}]
        view = client.get(f"/answers/{answer.id}", headers=H1).json()
        assert view["current"]["verdicts"] == [
            {"claim": "It is 90%.", "summary": "It is 24%.", "verdict": "not_supported"},
            {"claim": "It is red.", "summary": "s"},
            {"claim": "It rose.", "summary": "From 3 to 4."}]

    def test_an_admin_only_reads_a_users_private_answer(self, client, services):
        answer = make_answer(services, owner="user-1")
        url = f"/answers/{answer.id}"
        assert client.get(url, headers=ADMIN).status_code == 200
        assert client.post(f"{url}/remove", headers=ADMIN, json={"reason": "x"}).status_code == 403
        assert client.post(f"{url}/restore", headers=ADMIN).status_code == 403
        assert client.post(f"{url}/publish", headers=ADMIN).status_code == 403
        assert client.post(f"{url}/revise", headers=ADMIN,
                           json={"feedback": "Recount it."}).status_code == 403
        assert client.delete(url, headers=ADMIN).status_code == 403
        assert services["answer_repo"].answers[answer.id].visibility == "private"
        for path in ("mine", "public", "held", "anonymous"):
            items = client.get(f"/answers/{path}", headers=ADMIN).json()["items"]
            assert answer.id not in [a["id"] for a in items], path

    def test_a_visitors_answer_is_theirs_and_the_admins(self, client, services):
        answer = make_answer(services)
        for headers in (None, H1, AS_OTHER_VISITOR):
            assert client.get(f"/answers/{answer.id}", headers=headers).status_code == 404
        view = client.get(f"/answers/{answer.id}", headers=AS_VISITOR).json()
        assert view["anonymous"] is True and view["mine"] is True and view["listed"] is False
        assert view["can"]["publish"] is True and view["can"]["revise"] is True
        admin = client.get(f"/answers/{answer.id}", headers=ADMIN).json()
        assert admin["mine"] is False and admin["can"]["publish"] is False

    def test_a_public_answer_is_anyones_to_read_and_only_its_owners_to_change(self, client, services):
        answer = make_answer(services, visibility="public")
        view = client.get(f"/answers/{answer.id}").json()
        assert view["anonymous"] is True and view["listed"] is True
        assert not any(view["can"].values())
        assert not any(client.get(f"/answers/{answer.id}", headers=H1).json()["can"].values())
        assert client.get(f"/answers/{answer.id}",
                          headers=AS_VISITOR).json()["can"]["unpublish"] is True

    def test_a_malformed_key_is_no_key(self, client, services):
        answer = make_answer(services, key="k" * 40)
        for key in ("short", "k" * 40 + "!"):
            assert client.get(f"/answers/{answer.id}",
                              headers={"X-Visitor-Key": key}).status_code == 404

    def test_an_address_that_is_not_an_answer(self, client):
        assert client.get("/answers/not-a-uuid").status_code in (400, 404, 422)
        assert client.get("/answers/00000000-0000-4000-8000-000000000000").status_code == 404

    def test_lists(self, client, services):
        make_answer(services, owner="user-1", question="mine?")
        make_answer(services, owner="user-2", question="theirs?")
        make_answer(services, visibility="public", question="public?")
        make_answer(services, owner="user-2", visibility="pending", question="held?")
        make_answer(services, question="a visitor's?")
        mine = client.get("/answers/mine", headers=H1).json()["items"]
        assert [a["question"] for a in mine] == ["mine?"]
        assert mine[0]["path"].startswith("/answers/")
        assert [a["question"] for a in client.get("/answers/public").json()["items"]] == [
            "public?"]
        assert client.get("/answers/mine").json()["items"] == []
        visitor = client.get("/answers/mine", headers=AS_VISITOR).json()["items"]
        assert {a["question"] for a in visitor} == {"public?", "a visitor's?"}
        assert client.get("/answers/held", headers=H1).status_code == 403
        held = client.get("/answers/held", headers=ADMIN).json()["items"]
        assert [a["question"] for a in held] == ["held?"]

    def test_only_administrators_browse_what_visitors_asked(self, client, services):
        make_answer(services, owner="user-1", question="a user's?")
        make_answer(services, question="a visitor's?")
        make_answer(services, visibility="public", question="a visitor's, published?")
        assert client.get("/answers/anonymous").status_code == 401
        assert client.get("/answers/anonymous", headers=H1).status_code == 403
        items = client.get("/answers/anonymous", headers=ADMIN).json()["items"]
        assert {a["question"] for a in items} == {"a visitor's?", "a visitor's, published?"}


@pytest.mark.usefixtures("proxy")
class TestClaim:
    def test_signing_in_makes_what_you_asked_yours(self, client, services):
        answer = make_answer(services, question="asked before signing up?")
        other = make_answer(services, question="someone else's?", key="z" * 40)
        assert client.post("/answers/claim", headers=AS_VISITOR).status_code == 401
        done = client.post("/answers/claim", headers={**H1, **AS_VISITOR})
        assert done.json() == {"claimed": 1}
        assert answer.visitor_key_hash is None
        assert other.visitor_key_hash == visitor_hash("z" * 40) and other.owner_id is None
        mine = client.get("/answers/mine", headers=H1).json()["items"]
        assert [a["id"] for a in mine] == [answer.id]
        # The key no longer opens it. An administrator still reads it.
        assert client.get(f"/answers/{answer.id}", headers=AS_VISITOR).status_code == 404
        assert client.get(f"/answers/{answer.id}", headers=ADMIN).status_code == 200

    def test_claiming_with_no_key_claims_nothing(self, client, services):
        make_answer(services)
        assert client.post("/answers/claim", headers=H1).json() == {"claimed": 0}


@pytest.mark.usefixtures("proxy")
class TestPublish:
    def test_a_visitor_publishes_and_withdraws_their_own(self, client, services):
        answer = make_answer(services)
        assert client.post(f"/answers/{answer.id}/publish",
                           headers=AS_OTHER_VISITOR).status_code == 404
        done = client.post(f"/answers/{answer.id}/publish", headers=AS_VISITOR)
        assert done.status_code == 200 and done.json()["visibility"] == "public"
        assert client.get(f"/answers/{answer.id}").status_code == 200
        back = client.post(f"/answers/{answer.id}/unpublish", headers=AS_VISITOR)
        assert back.json()["visibility"] == "private"
        assert client.get(f"/answers/{answer.id}").status_code == 404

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

    def test_at_the_cap_a_new_version_is_refused_and_the_answer_left_alone(
            self, client, services, proxy):
        answer = make_answer(services, owner="user-1")
        services["spend_repo"] = InMemorySpendRepository(
            {(_stable_uuid("user-1"), datetime.now(timezone.utc).date()): spending.cap_micro_eur()})
        refused = client.post(f"/answers/{answer.id}/revise", headers=H1,
                              json={"feedback": "Recount with the corrections."})
        assert refused.status_code == 429
        assert refused.json()["detail"]["reason"] == "spend_cap"
        assert not proxy.payloads
        assert answer.revision == 1

    @pytest.mark.usefixtures("proxy")
    def test_a_visitor_revises_their_own_answer_and_nobody_elses(self, client, services):
        answer = make_answer(services)
        body = {"feedback": "Add the 2023 figures."}
        assert client.post(f"/answers/{answer.id}/revise", json=body).status_code == 404
        assert client.post(f"/answers/{answer.id}/revise", headers=H1,
                           json=body).status_code == 404
        assert client.post(f"/answers/{answer.id}/revise", headers=AS_OTHER_VISITOR,
                           json=body).status_code == 404
        assert client.post(f"/answers/{answer.id}/revise", headers=AS_VISITOR,
                           json=body).status_code == 200
        assert answer.revision == 2
        assert client.post(f"/answers/{answer.id}/revise", headers=ADMIN,
                           json=body).status_code == 200
        assert answer.revision == 3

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

    def test_a_visitor_deletes_their_own(self, client, services):
        answer = make_answer(services)
        assert client.delete(f"/answers/{answer.id}", headers=AS_OTHER_VISITOR).status_code == 404
        assert client.delete(f"/answers/{answer.id}", headers=AS_VISITOR).status_code == 204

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


@pytest.mark.usefixtures("proxy")
def test_the_parliament_fact_checks_are_public_but_not_in_the_public_list(client, services):
    """Hundreds of them a sitting day would bury the answers people asked for:
    they are found from the debates they check, and from the sitemap."""
    from src.parliament_checks import FACT_CHECKER_ID  # pylint: disable=import-outside-toplevel
    asked = make_answer(services, visibility="public", question="a person's?")
    repo = services["answer_repo"]
    checked = run(repo.create(owner_id=FACT_CHECKER_ID, question="What was EU unemployment?",
                              route="fact_check", visibility="public", status="ready",
                              visitor_key_hash=None))
    run(repo.add_revision(checked, body_md="5.9% in 2025.", charts=[], verdicts=[], gaps=[],
                          grounding={}, instruction="", requested_by=FACT_CHECKER_ID,
                          requested_as="asker", model="m"))
    listed = client.get("/answers/public").json()["items"]
    assert [a["id"] for a in listed] == [asked.id]
    assert client.get(f"/answers/{checked.id}").status_code == 200
    assert f"/answers/{checked.id}</loc>" in client.get("/sitemap-answers.xml").text

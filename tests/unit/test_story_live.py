"""What a data story announces, and to whom."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import pytest

from src.domain.group import Group
from tests.conftest import seed_user


@pytest.fixture()
async def story(services):
    s = services
    owner = await seed_user(s["user_repo"], "owner")
    editor = await seed_user(s["user_repo"], "editor")
    viewer = await seed_user(s["user_repo"], "viewer")
    member = await seed_user(s["user_repo"], "member")
    await seed_user(s["user_repo"], "stranger")
    report = await s["report_svc"].create(owner.id, "A story")
    await s["permission_repo"].set_user_access(report.id, editor.id, "editor")
    await s["permission_repo"].set_user_access(report.id, viewer.id, "viewer")
    group = await s["group_repo"].create(Group(name="Desk", created_by=owner.id))
    await s["group_repo"].add_member(group.id, member.id)
    await s["permission_repo"].set_group_access(report.id, group.id, "editor")
    return report, {"owner": owner, "editor": editor, "viewer": viewer, "member": member}


def _story_events(services, report_id):
    return [e for e in services["live_repo"].all_events() if e.topic_id == report_id]


async def test_the_storys_people_are_its_audience_and_its_public_is_not(services, story):
    report, people = story
    access = await services["report_svc"].access_levels(report)
    assert access == {people["owner"].id: "owner", people["editor"].id: "editor",
                      people["viewer"].id: "viewer", people["member"].id: "editor"}
    assert await services["report_svc"].editors(report.id) == sorted(
        [people["owner"].id, people["editor"].id, people["member"].id])


async def test_a_real_metadata_change_is_announced_and_a_resave_is_not(services, story):
    report, people = story
    svc = services["report_svc"]
    await svc.update(people["owner"].id, report.id, title="A story")  # the editor re-sending it
    assert _story_events(services, report.id) == []

    await svc.update(people["owner"].id, report.id, title="A better story")
    [event] = _story_events(services, report.id)
    assert (event.entity_type, event.action, event.part) == ("story", "updated", "meta")
    assert sorted(event.audience) == sorted(p.id for p in people.values())


async def test_draft_saves_are_private_and_the_first_publish_is_not(services, story):
    report, people = story
    svc = services["report_svc"]
    first = await svc.save_document(people["owner"].id, report.id, {"text": "v1"}, None)
    [published] = _story_events(services, report.id)
    assert published.part == "content"

    # Later saves land on the owner's own draft: nobody else can read them.
    await svc.save_document(people["owner"].id, report.id, {"text": "v2"}, first.id)
    assert len(_story_events(services, report.id)) == 1


async def test_translations_are_announced(services, story):
    report, people = story
    await services["report_svc"].upsert_translation(
        people["editor"].id, report.id, "pt", "Uma história", None, {"text": "olá"})
    [event] = _story_events(services, report.id)
    assert (event.part, event.actor_id) == ("translation", people["editor"].id)


async def test_a_deleted_story_is_announced_to_who_could_see_it(services, story):
    report, people = story
    await services["report_svc"].delete(people["owner"].id, report.id)
    [event] = _story_events(services, report.id)
    assert event.action == "deleted"
    assert people["editor"].id in event.audience

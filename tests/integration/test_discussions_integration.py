"""Discussions against a real Postgres: the SQL the unit tests cannot reach —
the worker's claim (SKIP LOCKED and the lease), the counted reads, the
cooldown query, and the cascade when an account is deleted.

The graph lookup is patched (there is no fontem-api here); the moderation
model is scripted.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
import sqlalchemy as sa

from src.api.di import make_container
from src.repositories.discussion_repository import DiscussionRepository
from src.services.discussion_moderation import ModerationResult
from src.services.discussion_service import DiscussionService
from src.services.entity_directory import EntityDirectory
from src.services.moderation_worker import run_once
from tests.integration.conftest import make_headers

ENTITY = {"entity_type": "company", "entity_id": "gmr-integration"}


class _Model:
    def __init__(self, verdict="ok"):
        self.verdict = verdict

    async def classify(self, body, *, title="", subject=""):  # pylint: disable=unused-argument
        categories = ["insult"] if self.verdict == "block" else []
        return ModerationResult(self.verdict, categories, "x" if self.verdict != "ok" else "",
                       model="scripted")


@pytest.fixture(autouse=True)
def _graph(monkeypatch):
    async def label(_self, entity_type, entity_id):
        return f"{entity_type} {entity_id}"
    monkeypatch.setattr(EntityDirectory, "label", label)


def _check(verdict="ok") -> bool:
    async def step():
        container = make_container(os.environ["DATABASE_URL"])
        try:
            async with container() as rc:
                repo = await rc.get(DiscussionRepository)
                service = await rc.get(DiscussionService)
                return await run_once(repo, service, _Model(verdict))
        finally:
            await container.close()
    return asyncio.run(step())


def _sql(statement: str, **params):
    url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            result = conn.execute(sa.text(statement), params)
            return result.fetchall() if result.returns_rows else []
    finally:
        engine.dispose()


def _drain():
    """Leave no pending post from an earlier test for this one's worker."""
    _sql("UPDATE discussion_posts SET status = 'removed' WHERE status = 'pending'")


def _start(client, uid, title="Same winner every time?", **entity):
    body = {**ENTITY, **entity, "title": title, "body": "One firm won all twelve."}
    return client.post("/discussions", json=body, headers=make_headers(uid))


def test_a_discussion_from_start_to_voices(client, user_id, user2_id):
    _drain()
    entity = {"entity_id": f"gmr-{user_id[:8]}"}
    created = _start(client, user_id, **entity)
    assert created.status_code == 201, created.text
    thread_id = created.json()["id"]
    assert client.get(f"/discussions/{thread_id}").status_code == 404
    assert _check("ok") is True
    assert _check("ok") is False  # nothing left

    thread = client.get(f"/discussions/{thread_id}").json()
    assert thread["status"] == "published"
    assert thread["entity_label"] == f"company gmr-{user_id[:8]}"

    comment = client.post(f"/discussions/{thread_id}/posts", json={"body": "Agreed"},
                          headers=make_headers(user2_id))
    assert comment.status_code == 201
    _check("ok")
    voiced = client.post(f"/discussions/{thread_id}/voice", headers=make_headers(user2_id))
    assert voiced.json() == {"voices": 1, "voiced": True}

    listed = client.get("/discussions", params={**ENTITY, **entity}).json()["items"]
    assert [(d["voices"], d["comments"]) for d in listed] == [(1, 1)]
    assert listed[0]["excerpt"] == "One firm won all twelve."
    counts = client.get("/discussions/counts", params={"entity_type": "company",
                                                       "ids": entity["entity_id"]}).json()
    assert counts == {"counts": {entity["entity_id"]: 1}}
    assert thread_id in [d["id"] for d in client.get("/discussions/recent").json()["items"]]


def test_two_workers_never_take_the_same_post(client, user_id, user2_id):
    _drain()
    _start(client, user_id, title="First question")
    _start(client, user2_id, title="Second question")

    async def claim_twice():
        container = make_container(os.environ["DATABASE_URL"])
        try:
            async with container() as a, container() as b:
                repo_a = await a.get(DiscussionRepository)
                repo_b = await b.get(DiscussionRepository)
                first, second = await asyncio.gather(repo_a.claim_next(timedelta(minutes=3)),
                                                     repo_b.claim_next(timedelta(minutes=3)))
                third = await repo_a.claim_next(timedelta(minutes=3))
                return first, second, third
        finally:
            await container.close()

    first, second, third = asyncio.run(claim_twice())
    assert first and second
    assert first[0].id != second[0].id
    assert {first[0].attempts, second[0].attempts} == {1}
    # Both are leased: a third claim finds nothing due.
    assert third is None


def test_a_block_pauses_its_author_until_a_moderator_overturns_it(client, user_id, user2_id):
    _drain()
    created = _start(client, user_id).json()
    _check("block")
    again = _start(client, user_id, title="Another go")
    assert again.status_code == 429
    assert again.json()["reason"] == "cooldown"

    moderator = user2_id
    client.get("/discussions/posting-status", headers=make_headers(moderator))  # creates the row
    _sql("UPDATE users SET trust_level = 'moderator' WHERE id = CAST(:id AS uuid)", id=moderator)
    opening = created["posts"][0]["id"]
    queue = client.get("/discussions/moderation/queue", headers=make_headers(moderator))
    assert queue.status_code == 200
    decided = client.post(f"/discussions/moderation/posts/{opening}",
                          json={"decision": "publish", "reason": "fair criticism"},
                          headers=make_headers(moderator))
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "published"
    assert _start(client, user_id, title="Now allowed").status_code == 201
    logged = _sql("SELECT action FROM moderation_log WHERE details->>'post_id' = :p", p=opening)
    assert [r.action for r in logged] == ["discussion_post_published"]


def test_deleting_an_account_takes_its_discussions_with_it(client, user_id, user2_id):
    _drain()
    thread_id = _start(client, user_id).json()["id"]
    _check("ok")
    client.post(f"/discussions/{thread_id}/posts", json={"body": "Mine"},
                headers=make_headers(user2_id))
    client.post(f"/discussions/{thread_id}/voice", headers=make_headers(user2_id))
    assert client.delete("/users/me", headers=make_headers(user2_id)).status_code == 204
    left = _sql("SELECT count(*) AS n FROM discussion_posts WHERE author_id = CAST(:u AS uuid)",
                u=user2_id)
    assert left[0].n == 0
    assert client.get(f"/discussions/{thread_id}").json()["voices"] == 0

    assert client.delete("/users/me", headers=make_headers(user_id)).status_code == 204
    assert client.get(f"/discussions/{thread_id}").status_code == 404


def test_a_photo_is_cleaned_stored_and_waits(client, user_id, _minio):
    # pylint: disable-next=import-outside-toplevel
    import io

    # pylint: disable-next=import-outside-toplevel
    from PIL import Image

    _drain()
    thread = _start(client, user_id, title="Works on site").json()
    _check("ok")
    image = Image.new("RGB", (40, 30), (10, 120, 30))
    raw = io.BytesIO()
    exif = Image.Exif()
    exif[0x8825] = {1: "N", 2: (38.0, 42.0, 0.0)}
    image.save(raw, "JPEG", exif=exif)
    r = client.post(f"/discussions/posts/{thread['posts'][0]['id']}/photos",
                    files={"file": ("site.jpg", raw.getvalue(), "image/jpeg")},
                    data={"caption": "North gate"}, headers=make_headers(user_id))
    assert r.status_code == 201, r.text
    photo = r.json()
    assert photo["status"] == "pending"

    stored = _sql("SELECT storage_key FROM discussion_photos WHERE id = CAST(:p AS uuid)",
                  p=photo["id"])[0].storage_key
    obj = _minio.get_client().get_object(os.environ["MINIO_BUCKET"], stored).read()
    assert 0x8825 not in Image.open(io.BytesIO(obj)).getexif()
    assert client.get(f"/discussions/{thread['id']}").json()["posts"][0]["photos"] == []


def test_following_counts_what_others_posted_since_the_last_visit(client, user_id, user2_id):
    _drain()
    thread = _start(client, user_id, title="Who follows this?").json()
    _check("ok")
    client.post(f"/discussions/{thread['id']}/posts", json={"body": "News"},
                headers=make_headers(user2_id))
    _check("ok")
    [item] = [i for i in client.get("/discussions/following", headers=make_headers(user_id)).json()["items"]
              if i["id"] == thread["id"]]
    assert item["new_posts"] == 1
    client.get(f"/discussions/{thread['id']}", headers=make_headers(user_id))
    [item] = [i for i in client.get("/discussions/following", headers=make_headers(user_id)).json()["items"]
              if i["id"] == thread["id"]]
    assert item["new_posts"] == 0


def test_the_photo_cap_scales_with_the_rate_limit_multiplier(client, user_id, _minio, monkeypatch):
    # The container sizes the per-account caps with RATE_LIMIT_MULTIPLIER:
    # testing and staging sign every gate run in as one account, and a day of
    # more than twenty runs met the twenty-photos-a-day cap (DISC-06, 429).
    # pylint: disable-next=import-outside-toplevel
    import io

    # pylint: disable-next=import-outside-toplevel
    from PIL import Image

    # pylint: disable-next=import-outside-toplevel
    from src.api import rate_limit
    # pylint: disable-next=import-outside-toplevel
    from src.domain.discussion import MAX_PHOTOS_PER_DAY

    _drain()
    thread = _start(client, user_id, title="Many photos").json()
    _check("ok")
    post = thread["posts"][0]["id"]
    for i in range(MAX_PHOTOS_PER_DAY):
        _sql("INSERT INTO discussion_photos (id, post_id, author_id, storage_key, content_type, "
             "bytes, caption, status, reason, created_at) VALUES (gen_random_uuid(), "
             "CAST(:p AS uuid), CAST(:u AS uuid), :k, 'image/jpeg', 1, '', 'removed', '', now())",
             p=post, u=user_id, k=f"cap/{post}/{i}")
    raw = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 120, 30)).save(raw, "JPEG")

    def upload():
        return client.post(f"/discussions/posts/{post}/photos",
                           files={"file": ("site.jpg", raw.getvalue(), "image/jpeg")},
                           headers=make_headers(user_id)).status_code

    assert upload() == 429
    monkeypatch.setattr(rate_limit, "RATE_LIMIT_MULTIPLIER", 2)
    assert upload() == 201

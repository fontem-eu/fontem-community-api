"""Photos on discussion posts: upload, the human approval every one waits
for, who sees what, and the limits."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import asyncio
import io

import pytest
from PIL import Image

from src.domain.discussion import MAX_PHOTOS_PER_DAY, MAX_PHOTOS_PER_POST, Photo
from src.services.discussion_photo_service import DiscussionPhotoService
from src.services.exceptions import TooSoon
from src.services.discussion_moderation import ModerationResult
from src.services.moderation_worker import run_once
from tests.conftest import make_headers, seed_user


class _Ok:
    async def classify(self, body, *, title="", subject=""):  # pylint: disable=unused-argument
        return ModerationResult("ok", model="scripted")


def _check(services):
    asyncio.run(run_once(services["discussion_repo"], services["discussion_svc"], _Ok()))


def _jpeg(gps: bool = False) -> bytes:
    image = Image.new("RGB", (32, 24), (120, 140, 90))
    out = io.BytesIO()
    if gps:
        exif = Image.Exif()
        exif[0x8825] = {1: "N", 2: (38.0, 42.0, 0.0), 3: "W", 4: (9.0, 8.0, 0.0)}
        image.save(out, "JPEG", exif=exif)
    else:
        image.save(out, "JPEG")
    return out.getvalue()


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'


@pytest.fixture()
def people(services):
    repo = services["user_repo"]
    return {name: asyncio.run(seed_user(repo, name, trust_level=level))
            for name, level in (("ana", "new_user"), ("bea", "new_user"), ("mod", "moderator"))}


@pytest.fixture()
def thread(client, services, people):  # pylint: disable=unused-argument
    created = client.post("/discussions", json={
        "entity_type": "company", "entity_id": "gmr-acme", "title": "Works stopped?",
        "body": "Nothing has moved on site since March."}, headers=make_headers("ana"))
    assert created.status_code == 201, created.text
    _check(services)
    return created.json()


def _upload(client, post_id, who="ana", data=None, caption="North gate, 12 October"):
    return client.post(f"/discussions/posts/{post_id}/photos",
                       files={"file": ("site.jpg", data if data is not None else _jpeg(), "image/jpeg")},
                       data={"caption": caption}, headers=make_headers(who))


def test_a_photo_waits_for_a_moderator(client, services, thread):
    opening = thread["posts"][0]["id"]
    r = _upload(client, opening)
    assert r.status_code == 201, r.text
    photo = r.json()
    assert photo["status"] == "pending"
    assert photo["caption"] == "North gate, 12 October"
    assert photo["url"].startswith("https://test-presigned/discussions/")

    # Its author sees it, marked as waiting; nobody else sees it at all.
    mine = client.get(f"/discussions/{thread['id']}", headers=make_headers("ana")).json()
    assert [p["status"] for p in mine["posts"][0]["photos"]] == ["pending"]
    anon = client.get(f"/discussions/{thread['id']}").json()
    assert anon["posts"][0]["photos"] == []

    queue = client.get("/discussions/moderation/queue", headers=make_headers("mod")).json()
    [waiting] = queue["photos"]
    assert waiting["photo"]["id"] == photo["id"]
    assert waiting["discussion"]["title"] == "Works stopped?"

    approved = client.post(f"/discussions/moderation/photos/{photo['id']}",
                           json={"decision": "approve"}, headers=make_headers("mod"))
    assert approved.json()["status"] == "approved"
    anon = client.get(f"/discussions/{thread['id']}").json()
    assert [p["id"] for p in anon["posts"][0]["photos"]] == [photo["id"]]
    assert services["discussion_repo"].log_lines[-1]["action"] == "discussion_photo_approved"


def test_a_rejected_photo_tells_its_author_why(client, thread):
    photo = _upload(client, thread["posts"][0]["id"]).json()
    client.post(f"/discussions/moderation/photos/{photo['id']}",
                json={"decision": "reject", "reason": "Shows a person's face."},
                headers=make_headers("mod"))
    mine = client.get(f"/discussions/{thread['id']}", headers=make_headers("ana")).json()
    assert mine["posts"][0]["photos"][0]["reason"] == "Shows a person's face."
    assert client.get(f"/discussions/{thread['id']}").json()["posts"][0]["photos"] == []


def test_the_location_is_stripped_before_storage(client, services, thread):
    _upload(client, thread["posts"][0]["id"], data=_jpeg(gps=True))
    [(stored, mime)] = services["photo_storage"].objects.values()
    assert mime == "image/jpeg"
    assert 0x8825 not in Image.open(io.BytesIO(stored)).getexif()


def test_only_raster_images_up_to_five_per_post(client, thread):
    opening = thread["posts"][0]["id"]
    assert _upload(client, opening, data=SVG).status_code == 400
    assert _upload(client, opening, data=b"not an image at all").status_code == 400
    for _ in range(MAX_PHOTOS_PER_POST):
        assert _upload(client, opening).status_code == 201
    assert _upload(client, opening).status_code == 400


def test_a_daily_cap(client, services, thread):
    opening = thread["posts"][0]["id"]
    repo = services["discussion_repo"]
    for i in range(MAX_PHOTOS_PER_DAY):
        asyncio.run(repo.add_photo(Photo(
            post_id=opening, author_id=thread["author"]["id"], storage_key=f"k{i}",
            content_type="image/jpeg", status="removed")))
    r = _upload(client, opening)
    assert r.status_code == 429
    assert r.json()["reason"] == "photos_daily"


def test_the_daily_cap_is_the_one_the_service_was_given(services, thread):
    # The container gives it MAX_PHOTOS_PER_DAY times the rate-limit
    # multiplier (tests/integration/test_discussions_integration.py).
    service = DiscussionPhotoService(services["discussion_repo"], services["authz_svc"],
                                     services["photo_storage"],
                                     max_per_day=MAX_PHOTOS_PER_DAY + 1)
    opening = thread["posts"][0]["id"]
    author = thread["author"]["id"]
    for i in range(MAX_PHOTOS_PER_DAY):
        asyncio.run(services["discussion_repo"].add_photo(Photo(
            post_id=opening, author_id=author, storage_key=f"k{i}",
            content_type="image/jpeg", status="removed")))
    assert asyncio.run(service.upload(author, opening, _jpeg()))["status"] == "pending"
    with pytest.raises(TooSoon):
        asyncio.run(service.upload(author, opening, _jpeg()))


def test_only_the_author_adds_photos_and_not_to_a_blocked_post(client, services, thread):
    opening = thread["posts"][0]["id"]
    assert _upload(client, opening, who="bea").status_code == 404
    asyncio.run(services["discussion_repo"].update_post(opening, status="blocked"))
    assert _upload(client, opening).status_code == 400


def test_a_caption_with_markup_is_refused(client, thread):
    r = _upload(client, thread["posts"][0]["id"], caption="<img src=x onerror=alert(1)>")
    assert r.status_code == 422


def test_removing_a_photo_deletes_the_object(client, services, thread):
    photo = _upload(client, thread["posts"][0]["id"]).json()
    assert client.delete(f"/discussions/photos/{photo['id']}", headers=make_headers("bea")).status_code == 403
    r = client.delete(f"/discussions/photos/{photo['id']}", headers=make_headers("ana"))
    assert r.json()["status"] == "removed"
    assert services["photo_storage"].objects == {}
    assert client.delete(f"/discussions/photos/{photo['id']}", headers=make_headers("ana")).status_code == 404


def test_only_moderators_decide(client, thread):
    photo = _upload(client, thread["posts"][0]["id"]).json()
    r = client.post(f"/discussions/moderation/photos/{photo['id']}", json={"decision": "approve"},
                    headers=make_headers("ana"))
    assert r.status_code == 403
    r = client.post(f"/discussions/moderation/photos/{photo['id']}", json={"decision": "frame"},
                    headers=make_headers("mod"))
    assert r.status_code == 400

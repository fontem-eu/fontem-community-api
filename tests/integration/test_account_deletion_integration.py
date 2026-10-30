"""Integration test for DELETE /users/me — GDPR Art. 17 right to erasure.

Verifies that the deletion endpoint cleans up all user-referencing
tables in the right order without leaving orphans.
"""
from __future__ import annotations

import io
import logging
import os
import uuid

import sqlalchemy as sa
from PIL import Image

from tests.integration.conftest import make_headers


class TestAccountDeletion:
    """USERS-DEL-I01..I04: Self-service account deletion."""

    def test_delete_me_returns_204(self, client, user_id):
        """Happy path: a user with no data can delete their account."""
        h = make_headers(user_id)
        # Auto-create
        client.get("/users/me", headers=h)

        resp = client.delete("/users/me", headers=h)
        assert resp.status_code == 204

    def test_deletion_removes_all_user_data(self, client, user_id, user2_id):
        """A user with reports, comments, issues, sanctions, etc. is fully wiped."""
        h = make_headers(user_id)
        h2 = make_headers(user2_id)

        # Create the second user (auto-create)
        client.get("/users/me", headers=h2)

        # User1 creates a report
        report = client.post(
            "/reports", json={"title": "ToDelete"}, headers=h,
        ).json()
        # User1 saves a document version (creates a section + version)
        client.put(
            f"/reports/{report['id']}/content",
            json={"tiptap": {"type": "doc", "content": []}, "version": 1},
            headers=h,
        )
        # User1 flags something (any target — flags are open to all users)
        client.post("/flags", json={
            "target_type": "report",
            "target_id": report["id"],
            "reason": "spam",
        }, headers=h)

        # Now delete user1's account
        resp = client.delete("/users/me", headers=h)
        assert resp.status_code == 204

        # User1's report is gone — user2 trying to fetch it gets 404 or 403
        r = client.get(f"/reports/{report['id']}", headers=h2)
        assert r.status_code in (403, 404)

        # The user record itself is gone — user2 looking up user1's profile gets 404
        r = client.get(f"/users/{user_id}", headers=h2)
        assert r.status_code == 404

    def test_deletion_does_not_affect_other_users(self, client, user_id, user2_id):
        """User2's data must survive when user1 deletes their account."""
        h = make_headers(user_id)
        h2 = make_headers(user2_id)

        # Both users exist
        client.get("/users/me", headers=h)
        client.get("/users/me", headers=h2)

        # User2 creates a report
        report2 = client.post(
            "/reports", json={"title": "User2Report"}, headers=h2,
        ).json()

        # User1 deletes themselves
        resp = client.delete("/users/me", headers=h)
        assert resp.status_code == 204

        # User2's report still exists
        r = client.get(f"/reports/{report2['id']}", headers=h2)
        assert r.status_code == 200
        assert r.json()["title"] == "User2Report"

    def test_deletion_leaves_no_error_behind(self, client, user_id, caplog):
        """The erasure is not followed by an audit entry for the erased user.

        It used to be: the request middleware saw a successful DELETE that
        nothing had recorded and wrote its generic entry — under the id of
        the user just removed, whose activity history the erasure had also
        removed. The foreign key refused it, the failed flush left the
        request's session unusable, and closing the session logged a second
        traceback ("unhandled exception on DELETE /users/me").
        """
        h = make_headers(user_id)
        client.get("/users/me", headers=h)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert client.delete("/users/me", headers=h).status_code == 204
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == []
        assert client.get(f"/users/{user_id}", headers=make_headers()).status_code == 404

    def test_deletion_requires_auth(self, client):
        """Anonymous DELETE /users/me must return 401."""
        resp = client.delete("/users/me")
        assert resp.status_code in (401, 403)


def _sql(statement: str, **params):
    url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            result = conn.execute(sa.text(statement), params)
            return result.fetchall() if result.returns_rows else []
    finally:
        engine.dispose()


def _doc(text):
    return {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


def _png() -> bytes:
    raw = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 30, 30)).save(raw, "PNG")
    return raw.getvalue()


def _stored(minio, prefix: str) -> list[str]:
    return [o.object_name for o in
            minio.get_client().list_objects(os.environ["MINIO_BUCKET"], prefix=prefix,
                                            recursive=True)]


# pylint: disable-next=too-many-locals,too-many-statements
def test_a_contributor_to_someone_elses_story_can_be_erased(client, user_id, user2_id, _minio):
    """USERS-DEL-I05: erasing a person who worked on someone else's story.

    The erasure used to end in a 500 for them: six references to users had
    no rule. Now what was only theirs goes and the other person's story keeps
    their work, credited to nobody (migration 035).
    """
    owner, me = make_headers(user2_id), make_headers(user_id)
    other_id, reader_id = str(uuid.uuid4()), str(uuid.uuid4())
    other, reader = make_headers(other_id), make_headers(reader_id)
    for h in (me, other, reader):
        client.get("/users/me", headers=h)
    story = client.post("/data-stories", json={"title": "Theirs"}, headers=owner).json()["id"]
    first = client.put(f"/data-stories/{story}/content", json={"tiptap": _doc("start")},
                       headers=owner).json()["revision"]
    for uid in (user_id, other_id):
        assert client.post(f"/reports/{story}/access", json={"user_id": uid, "level": "editor"},
                           headers=owner).status_code in (200, 201)

    def head():
        return client.get(f"/data-stories/{story}", headers=owner).json()["head_revision"]

    def propose(h, base, text):
        saved = client.put(f"/data-stories/{story}/content",
                           json={"tiptap": _doc(text), "base_revision": base}, headers=h)
        assert saved.status_code == 200, saved.text
        r = client.post(f"/data-stories/{story}/reviews", json={}, headers=h)
        assert r.status_code == 201, r.text
        return r.json()["id"], saved.json()["revision"]

    # Mine, published by the owner: my revision is now part of the story.
    mine, my_revision = propose(me, first, "my published change")
    assert client.post(f"/data-stories/{story}/reviews/{mine}/publish",
                       headers=owner).status_code == 200
    # Another editor's: I invite a reader to it, comment on it and publish it.
    theirs, _ = propose(other, head(), "their change")
    assert client.post(f"/data-stories/{story}/reviews/{theirs}/reviewers",
                       json={"user_id": reader_id}, headers=me).status_code == 200
    assert client.post(f"/data-stories/{story}/reviews/{theirs}/comments",
                       json={"body": "mine"}, headers=me).status_code in (200, 201)
    assert client.post(f"/data-stories/{story}/reviews/{theirs}/publish",
                       headers=me).status_code == 200
    # Mine, never published: a draft nothing reaches once I am gone.
    draft, draft_revision = propose(me, my_revision, "my unpublished draft")
    # A translation of their story.
    assert client.put(f"/data-stories/{story}/translations/pt",
                      json={"title": "Deles", "tiptap": _doc("começo")},
                      headers=me).status_code == 200
    # My files: an avatar, and an image in a story of my own.
    assert client.post("/users/me/avatar", files={"file": ("me.png", _png(), "image/png")},
                       headers=me).status_code == 200
    own = client.post("/reports", json={"title": "Mine"}, headers=me).json()["id"]
    assert client.post(f"/reports/{own}/upload", files={"file": ("x.png", _png(), "image/png")},
                       headers=me).status_code == 200
    assert _stored(_minio, f"{user_id}/") and _stored(_minio, f"{own}/")

    assert client.delete("/users/me", headers=me).status_code == 204

    assert client.get(f"/users/{user_id}", headers=owner).status_code == 404
    # Only mine: gone.
    reviews = {r.id for r in _sql(
        "SELECT id::text FROM reviews WHERE report_id = CAST(:s AS uuid)", s=story)}
    assert mine not in reviews and draft not in reviews and theirs in reviews
    assert not _sql("SELECT 1 FROM review_comments WHERE review_id = CAST(:r AS uuid)", r=theirs)
    assert not _sql("SELECT 1 FROM doc_revisions WHERE id = CAST(:r AS uuid)", r=draft_revision)
    assert not _stored(_minio, f"{user_id}/") and not _stored(_minio, f"{own}/")
    # Theirs, with my part in it: kept, credited to nobody.
    assert _sql("SELECT author_id FROM doc_revisions WHERE id = CAST(:r AS uuid)",
                r=my_revision)[0].author_id is None
    [(merged_by, invited_by)] = _sql(
        "SELECT r.merged_by, rr.invited_by FROM reviews r JOIN review_reviewers rr "
        "ON rr.review_id = r.id WHERE r.id = CAST(:r AS uuid)", r=theirs)
    assert merged_by is None and invited_by is None
    assert _sql("SELECT created_by FROM report_translations WHERE report_id = CAST(:s AS uuid) "
                "AND lang = 'pt'", s=story)[0].created_by is None
    text = str(client.get(f"/data-stories/{story}", headers=owner).json())
    assert "their change" in text

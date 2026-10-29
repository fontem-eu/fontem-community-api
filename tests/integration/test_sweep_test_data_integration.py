"""The test-data sweep against a real Postgres (src/jobs/sweep_test_data).

The SQL is the whole of the job, so it runs here on the real schema. Every
test backdates only what it means to be swept: the session's database is
shared, and the rest of it is newer than the cutoff, which is the property
the job relies on to leave a run in progress alone.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import asyncio
import io
import os
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from minio.error import S3Error

from src.jobs import sweep_test_data
from src.services.entity_directory import EntityDirectory
from tests.integration.conftest import make_headers

#: The CronJob's default.
CUTOFF = timedelta(hours=24)


def _sql(statement: str, **params):
    url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            result = conn.execute(sa.text(statement), params)
            return result.fetchall() if result.returns_rows else []
    finally:
        engine.dispose()


def _sweep(*, dry_run: bool = False, erase: tuple[str, ...] = ()) -> int:
    return asyncio.run(sweep_test_data.run(
        os.environ["DATABASE_URL"], older_than=CUTOFF, dry_run=dry_run, erase=erase))


def _age(table: str, row_id: str, column: str = "created_at") -> None:
    """Make a row three days old: past the cutoff."""
    _sql(f"UPDATE {table} SET {column} = now() - interval '3 days' "
         "WHERE id = CAST(:id AS uuid)", id=row_id)


def _exists(table: str, row_id: str) -> bool:
    return bool(_sql(f"SELECT 1 FROM {table} WHERE id = CAST(:id AS uuid)", id=row_id))


def _run_stamp() -> str:
    """A 13-digit number, the shape of the suite's Date.now() run stamp."""
    return str(uuid.uuid4().int)[:13]


class _Account:
    def __init__(self, client, email: str):
        self.id = str(uuid.uuid4())
        self.email = email
        self.headers = make_headers(self.id, email=email)
        assert client.get("/users/me", headers=self.headers).status_code == 200


def _create(client, account: _Account, path: str, body: dict) -> str:
    r = client.post(path, json=body, headers=account.headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _chat(account: _Account, *, old: bool = False) -> str:
    when = "now() - interval '3 days'" if old else "now()"
    return str(_sql(
        "INSERT INTO assist_conversations (id, user_id, conversation_key, created_at, updated_at) "
        f"VALUES (gen_random_uuid(), CAST(:u AS uuid), :k, {when}, {when}) RETURNING id",
        u=account.id, k=f"chat-{uuid.uuid4()}")[0].id)


@pytest.fixture(scope="module")
def researcher(_test_client):
    """The account the suite signs in as on every run."""
    return _Account(_test_client, "researcher@fontem.eu")


def test_a_dry_run_changes_nothing(client, researcher):
    old = _Account(client, f"inv-{_run_stamp()}@example.com")
    _age("users", old.id)
    story = _create(client, researcher, "/reports", {"title": "Smoke Story dry run"})
    _age("reports", story)

    assert _sweep(dry_run=True) == 0

    assert _exists("users", old.id)
    assert _exists("reports", story)


def test_old_one_run_accounts_are_erased_and_no_other_account_is(client):
    old = _Account(client, f"inv-{_run_stamp()}@example.com")
    old_story = _create(client, old, "/reports", {"title": "Untitled article"})
    old_chat = _chat(old)
    new = _Account(client, f"chatiso-{_run_stamp()}-r0@example.com")
    standing = _Account(client, "loadtest-social-01@example.com")
    seed = _Account(client, "e2e-briefings-fixture@fontem.internal")
    one_off = _Account(client, f"probe-{uuid.uuid4().hex[:6]}@asd.asd")
    for account in (old, standing, seed, one_off):
        _age("users", account.id)

    assert _sweep(erase=(one_off.email,)) == 0

    assert not _exists("users", old.id)
    assert not _exists("reports", old_story)
    assert not _exists("assist_conversations", old_chat)
    assert not _exists("users", one_off.id)
    for kept in (new, standing, seed):
        assert _exists("users", kept.id), kept.email


def test_the_suite_accounts_stay_and_lose_only_their_old_content(client, researcher):
    other = _Account(client, f"someone-{uuid.uuid4().hex[:6]}@fontem.internal")
    old = {
        "reports": _create(client, researcher, "/reports", {"title": "Smoke Story old"}),
        "investigations": _create(client, researcher, "/investigations", {"name": "Smoke Inv old"}),
        "dossiers": _create(client, researcher, "/dossiers", {"name": "Old dossier"}),
        "data_projects": _create(client, researcher, "/studio/projects", {"name": "probe old"}),
    }
    for table, row_id in old.items():
        _age(table, row_id)
    _sql("INSERT INTO resource_grants (id, resource_type, resource_id, user_id, level, created_at) "
         "VALUES (gen_random_uuid(), 'data_project', CAST(:p AS uuid), CAST(:u AS uuid), 'view', now())",
         p=old["data_projects"], u=other.id)
    old_chat = _chat(researcher, old=True)
    new_chat = _chat(researcher)
    new_story = _create(client, researcher, "/reports", {"title": "Smoke Story new"})
    _sql("UPDATE reports SET investigation_id = CAST(:i AS uuid) WHERE id = CAST(:r AS uuid)",
         i=old["investigations"], r=new_story)
    others_old_story = _create(client, other, "/reports", {"title": "Not the suite's"})
    _age("reports", others_old_story)
    _age("users", other.id)

    assert _sweep() == 0

    for table, row_id in old.items():
        assert not _exists(table, row_id), table
    assert not _exists("assist_conversations", old_chat)
    assert not _sql("SELECT 1 FROM resource_grants WHERE resource_id = CAST(:p AS uuid)",
                    p=old["data_projects"])
    assert _exists("assist_conversations", new_chat)
    assert _sql("SELECT investigation_id FROM reports WHERE id = CAST(:r AS uuid)",
                r=new_story)[0].investigation_id is None
    assert _exists("reports", others_old_story)
    assert _exists("users", researcher.id)


def test_a_swept_discussion_takes_its_photos_out_of_storage(client, researcher, _minio, monkeypatch):
    async def label(_self, entity_type, entity_id):
        return f"{entity_type} {entity_id}"
    monkeypatch.setattr(EntityDirectory, "label", label)
    r = client.post("/discussions", headers=researcher.headers, json={
        "entity_type": "company", "entity_id": "gmr-sweep", "title": "Works on site",
        "body": "One firm won all twelve."})
    assert r.status_code == 201, r.text
    thread = r.json()
    post = thread["posts"][0]["id"]
    key = f"discussions/{post}/{uuid.uuid4()}.jpg"
    bucket = os.environ["MINIO_BUCKET"]
    _minio.get_client().put_object(bucket, key, io.BytesIO(b"jpeg"), 4)
    photo = str(_sql(
        "INSERT INTO discussion_photos (id, post_id, author_id, storage_key, content_type, bytes, "
        "caption, status, reason, created_at) VALUES (gen_random_uuid(), CAST(:p AS uuid), "
        "CAST(:u AS uuid), :k, 'image/jpeg', 4, '', 'approved', '', now()) RETURNING id",
        p=post, u=researcher.id, k=key)[0].id)
    _age("discussions", thread["id"])
    _age("discussion_posts", post)

    assert _sweep() == 0

    assert not _exists("discussions", thread["id"])
    assert not _exists("discussion_photos", photo)
    with pytest.raises(S3Error):
        _minio.get_client().stat_object(bucket, key)


def test_logs_older_than_the_cutoff_go(client):  # pylint: disable=unused-argument
    def mail(when):
        return str(_sql("INSERT INTO mock_mail_messages (id, to_email, from_email, from_name, "
                        "reply_to, subject, text_body, html_body, created_at) VALUES "
                        f"(gen_random_uuid(), 'x@example.com', '', '', '', 's', '', '', {when}) "
                        "RETURNING id")[0].id)

    def audit(when):
        return str(_sql("INSERT INTO authz_audit (id, timestamp, action, allowed, reason) VALUES "
                        f"(gen_random_uuid(), {when}, 'stories.read', true, 'owner') "
                        "RETURNING id")[0].id)

    old_mail, new_mail = mail("now() - interval '3 days'"), mail("now()")
    old_audit, new_audit = audit("now() - interval '3 days'"), audit("now()")

    assert _sweep() == 0

    assert not _exists("mock_mail_messages", old_mail)
    assert not _exists("authz_audit", old_audit)
    assert _exists("mock_mail_messages", new_mail)
    assert _exists("authz_audit", new_audit)


def test_an_account_the_erasure_cannot_remove_is_reported_and_the_rest_still_go(client):
    blocked = _Account(client, f"inv-{_run_stamp()}@example.com")
    erasable = _Account(client, f"inv-{_run_stamp()}@example.com")
    story = _create(client, erasable, "/reports", {"title": "Untitled Analysis"})
    # A translation they made of someone else's story: report_translations
    # .created_by has no ON DELETE rule and the erasure does not clear it.
    owner = _Account(client, f"owner-{uuid.uuid4().hex[:6]}@fontem.internal")
    theirs = _create(client, owner, "/reports", {"title": "Someone else's"})
    translation = str(_sql(
        "INSERT INTO report_translations (id, report_id, lang, title, content_json, "
        "source_version, created_by, created_at, updated_at) VALUES (gen_random_uuid(), "
        "CAST(:r AS uuid), 'pt', 't', '{}', 1, CAST(:u AS uuid), now(), now()) RETURNING id",
        r=theirs, u=blocked.id)[0].id)
    for account in (blocked, erasable):
        _age("users", account.id)
    try:
        assert _sweep() == 1

        assert _exists("users", blocked.id)
        assert not _exists("users", erasable.id)
        assert not _exists("reports", story)
    finally:
        # Leave nothing that would fail the next test's sweep.
        _sql("DELETE FROM report_translations WHERE id = CAST(:t AS uuid)", t=translation)
    assert _sweep() == 0
    assert not _exists("users", blocked.id)

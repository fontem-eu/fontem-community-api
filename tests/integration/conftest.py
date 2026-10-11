"""
Integration test fixtures — in-process API against a testcontainers Postgres.

No cluster dependency. The FastAPI app runs via Starlette TestClient against
a disposable Postgres container spun up once per test session.
"""
# pylint: disable=redefined-outer-name
# ── pytest fixtures shadow the fixture-name parameter on every test
#    that consumes them; that's the canonical pytest pattern. Disable
#    module-wide rather than per-line on every fixture.
# pylint: disable=protected-access
# ── _storage on the reports module is a lazily-initialised cache that
#    has to be cleared from outside the module so the test MinIO env
#    wins. Reaching through is intentional.
from __future__ import annotations

import os
import uuid

import pytest
import jwt
from testcontainers.minio import MinioContainer
from testcontainers.postgres import PostgresContainer

# Disable per-endpoint rate limiting in tests so bursts don't trip auth limits.
from src.api.rate_limit import limiter as _limiter
from tests.integration.images import POSTGRES_IMAGE, MINIO_IMAGE

# ── JWT helpers ──────────────────────────────────────────────

# Must match src/api/auth.py default
JWT_SECRET = os.environ.get("JWT_SECRET", "dev-secret-do-not-use-in-production")
JWT_ALGORITHM = "HS256"

_limiter.enabled = False


def make_token(user_id: str | None = None, email: str | None = None,
               name: str = "Test User") -> str:
    uid = user_id or str(uuid.uuid4())
    if email is None:
        email = f"{uid[:8]}@test.gmr"
    return jwt.encode(
        {"sub": uid, "email": email, "name": name},
        JWT_SECRET, algorithm=JWT_ALGORITHM,
    )


def make_headers(user_id: str | None = None, **kwargs) -> dict:
    return {"Authorization": f"Bearer {make_token(user_id, **kwargs)}"}


# ── Postgres + App (session-scoped) ──────────────────────────

@pytest.fixture(scope="session")
def _postgres():
    """Disposable Postgres container for the test session."""
    # Local imports: SQLAlchemy + ORM-model load is expensive and
    # not needed unless the integration tests actually run (the unit
    # suite doesn't reach this fixture).
    # pylint: disable-next=import-outside-toplevel
    from sqlalchemy import create_engine
    # pylint: disable-next=import-outside-toplevel
    from src.infra.postgres.models import Base

    pg = PostgresContainer(POSTGRES_IMAGE)
    pg.start()
    sync_url = pg.get_connection_url()
    async_url = sync_url.replace("psycopg2", "asyncpg")

    # Create schema from ORM models
    engine = create_engine(sync_url)
    Base.metadata.create_all(engine)
    engine.dispose()

    # Set env so the app (imported by tests/conftest.py) picks it up.
    # This only works if integration tests are collected AFTER the
    # global conftest, which pytest guarantees for sub-directory conftest.
    os.environ["DATABASE_URL"] = async_url

    yield pg
    pg.stop()


@pytest.fixture(scope="session")
def _minio():
    """Disposable MinIO container for the test session.

    Sets MINIO_* env vars **before** the app is built so MinioStorage
    (which reads them in __init__) gets the right values. The bucket
    used by upload code is created here so first upload doesn't 404.
    """
    container = MinioContainer(MINIO_IMAGE)
    container.start()

    config = container.get_config()
    endpoint = config["endpoint"]  # e.g. "127.0.0.1:32789"
    access_key = config["access_key"]
    secret_key = config["secret_key"]
    bucket = "gmr-uploads"

    # Create bucket
    client = container.get_client()
    if not client.bucket_exists(bucket):
        client.make_bucket(bucket)

    os.environ["MINIO_ENDPOINT"] = endpoint
    os.environ["MINIO_ACCESS_KEY"] = access_key
    os.environ["MINIO_SECRET_KEY"] = secret_key
    os.environ["MINIO_BUCKET"] = bucket

    yield container
    container.stop()


@pytest.fixture(scope="session")
def _test_client(_postgres, _minio):
    """Session-scoped TestClient — lifespan fires once, not per test."""
    # Local imports: TestClient + build_app are heavy (fast-api + dishka
    # + sqlalchemy graph). Skip the cost when only unit tests run.
    # pylint: disable-next=import-outside-toplevel
    from starlette.testclient import TestClient
    # pylint: disable-next=import-outside-toplevel
    from src.api.app import build_app
    # Reset the lazy-initialized storage cache so the test MinIO env wins.
    # pylint: disable-next=import-outside-toplevel
    import src.api.routers.reports as reports_module
    reports_module._storage = None
    application = build_app(os.environ["DATABASE_URL"])
    with TestClient(application, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture()
def client(_test_client):
    """Per-test alias — shares the session-scoped TestClient."""
    return _test_client


@pytest.fixture()
def user_id():
    """Fresh UUID for test user isolation."""
    return str(uuid.uuid4())


@pytest.fixture()
def user2_id():
    """Second user for permission tests."""
    return str(uuid.uuid4())

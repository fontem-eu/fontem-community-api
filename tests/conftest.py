"""
Shared fixtures for unit tests.
All tests use InMemory repositories — 0 I/O, sub-millisecond.
"""
# pylint: disable=redefined-outer-name
# ── pytest fixtures shadow the fixture-name parameter on every test
#    that consumes them; that's the canonical pytest pattern, not a
#    name-collision bug. Disable module-wide rather than per-line.
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone

import jwt
import pytest
from dishka.integrations.fastapi import setup_dishka
from starlette.testclient import TestClient

from src.api.app import app
from src.api.auth import JWT_ALGORITHM, JWT_SECRET
from src.api.rate_limit import limiter
from src.domain.user import User
from src.infra.memory.mem_parliament_checks import InMemoryParliamentChecks
from src.infra.memory.mem_group_repo import InMemoryGroupRepository
from src.infra.memory.mem_investigation_repo import InMemoryInvestigationRepository
from src.infra.memory.mem_dossier_repo import InMemoryDossierRepository
from src.infra.memory.mem_visualization_repo import InMemoryVisualizationRepository
from src.infra.memory.mem_data_project_repo import InMemoryDataProjectRepository
from src.infra.memory.mem_named_query_repo import InMemoryNamedQueryRepository
from src.infra.memory.mem_feed_repo import InMemoryFeedRepository
from src.infra.memory.mem_resource_grant_repo import InMemoryResourceGrantRepository
from src.infra.memory.mem_issue_repo import InMemoryIssueRepository
from src.infra.memory.mem_activity_repo import InMemoryActivityRepository
from src.infra.memory.mem_moderation_repo import InMemoryModerationRepository
from src.infra.memory.mem_permission_repo import InMemoryPermissionRepository
from src.infra.memory.mem_authz_audit_repo import InMemoryAuthzAuditRepository
from src.infra.memory.mem_report_repo import InMemoryReportRepository
from src.infra.memory.mem_flower_repo import InMemoryFlowerRepository
from src.infra.memory.mem_discussion_repo import InMemoryDiscussionRepository
from src.infra.memory.mem_refresh_token_repo import InMemoryRefreshTokenRepository
from src.infra.memory.mem_auth_token_repo import InMemoryAuthTokenRepository
from src.infra.memory.mem_tag_follow_repo import InMemoryTagFollowRepository
from src.infra.memory.mem_user_repo import InMemoryUserRepository
from src.infra.memory.mem_ai_audit_repo import InMemoryAiAudit
from src.infra.memory.mem_user_directory_repo import InMemoryUserDirectoryRepository
from src.services.ai_audit_service import AiAuditService
from src.services.user_directory_service import UserDirectoryService
from src.infra.memory.mem_user_profile_repo import InMemoryUserProfileRepository
from src.services.issue_service import IssueService
from src.services.activity_service import ActivityService
from src.services.moderation_service import ModerationService
from src.services.permission_service import PermissionService
from src.services.authz import AuthorizationService
from src.services.authz.audit import AuditLogger
from src.services.group_service import GroupService
from src.services.investigation_service import InvestigationService
from src.services.dossier_service import DossierService
from src.services.access_inheritance import AccessInheritance
from src.services.visualization_service import VisualizationService
from src.services.data_project_service import DataProjectService
from src.services.named_query_service import NamedQueryService
from src.services.briefing_service import BriefingService
from src.services.feed_runner import FeedRunner
from src.services.report_service import ReportService
from src.services.profile_service import ProfileService
from src.services.flower_service import FlowerService
from src.services.discussion_service import DiscussionService
from src.infra.memory.mem_live_repo import InMemoryLiveRepository
from src.infra.memory.mem_live_source import MemoryLiveSource
from src.infra.memory.mem_notification_repo import InMemoryNotificationRepository
from src.infra.memory.mem_achievement_repo import InMemoryAchievementRepository
from src.services.live_hub import LiveHub
from src.services.live_service import LiveService
from src.services.notification_service import NotificationService
from src.services.achievement_service import AchievementService
from src.services.discussion_photo_service import DiscussionPhotoService
from src.services.exceptions import StoreUnavailable
from src.services.refresh_token_service import RefreshTokenService
from src.services.mail_service import MailService
from src.services.email_verification_service import EmailVerificationService
from src.services.password_reset_service import PasswordResetService
from src.services.tag_service import TagService
from tests.dishka_fixtures import make_test_container
from tests.fake_query_executor import FakeQueryExecutor

# Starlette's TestClient speaks plain http; a Secure cookie wouldn't round-trip.
# Read on every request (src/api/routers/auth.py), so this only has to precede
# the first one, not the imports.
os.environ.setdefault("FONTEM_COOKIE_INSECURE", "1")

# Disable per-endpoint rate limiting in tests so bursts don't trip auth limits.
limiter.enabled = False


@pytest.fixture(autouse=True)
def _ensure_current_event_loop():
    """Guarantee a current asyncio event loop for every test.

    pytest-asyncio 1.x runs each async test on a function-scoped loop and
    leaves *no current loop* set afterwards. The many sync tests here that use
    ``asyncio.get_event_loop().run_until_complete(...)`` then fail with
    "There is no current event loop" — order-dependently, which CI's randomised
    ordering reliably surfaces. Restore a usable current loop before each test;
    only creates one when none is set, so it never fights pytest-asyncio's own
    loop for async tests.
    """
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("closed")
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    yield


def _stable_uuid(raw_id: str) -> str:
    """Convert a human-friendly test ID to the UUID5 that auth.py will derive.

    The auth middleware converts any non-UUID sub to UUID5. Tests must seed
    users with the same derived ID so lookups match.
    """
    try:
        uuid.UUID(raw_id)
        return raw_id  # already a valid UUID
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, raw_id))


def make_token(user_id: str = "user-1", email: str = "test@test.com",
               name: str = "Test User") -> str:
    return jwt.encode(
        {"sub": user_id, "email": email, "name": name},
        JWT_SECRET, algorithm=JWT_ALGORITHM,
    )


def make_headers(user_id: str = "user-1", **kwargs) -> dict:
    return {"Authorization": f"Bearer {make_token(user_id, **kwargs)}"}


class FakeEntityDirectory:
    """fontem-api's entity lookup, answered from a dict. ``down`` is an id
    the graph cannot be asked about."""

    def __init__(self) -> None:
        self.known: dict[tuple[str, str], str] = {
            ("company", "gmr-acme"): "ACME Construções, S.A.",
            ("authority", "auth-lisboa"): "Câmara Municipal de Lisboa",
            ("contract", "013031-2020"): "Aménagement du port",
        }

    async def label(self, entity_type: str, entity_id: str) -> str | None:
        if entity_id == "down":
            raise StoreUnavailable("the data service could not be reached; try again")
        return self.known.get((entity_type, entity_id))


class FakePhotoStorage:
    """Object storage for discussion photos, in a dict."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}

    def upload(self, prefix: str, data: bytes, content_type: str) -> str:
        key = f"{prefix}/{len(self.objects)}.img"
        self.objects[key] = (data, content_type)
        return key

    @staticmethod
    def presigned_get_url(key: str) -> str:
        return f"https://test-presigned/{key}?sig=stub"

    def delete_prefix(self, prefix: str) -> int:
        gone = [k for k in self.objects if k.startswith(prefix)]
        for key in gone:
            del self.objects[key]
        return len(gone)


@pytest.fixture()
# Wires the whole in-memory object graph in one place, so every test sees
# the same wiring as the app: one local per repo or service.
# pylint: disable-next=too-many-locals,too-many-statements
def services():
    """Create a fresh set of InMemory services for each test."""
    user_repo = InMemoryUserRepository()
    group_repo = InMemoryGroupRepository()
    report_repo = InMemoryReportRepository()
    permission_repo = InMemoryPermissionRepository(group_repo, report_repo)
    issue_repo = InMemoryIssueRepository()
    mod_repo = InMemoryModerationRepository()
    authz_audit_repo = InMemoryAuthzAuditRepository()

    tag_follow_repo = InMemoryTagFollowRepository()
    flower_repo = InMemoryFlowerRepository()
    refresh_token_repo = InMemoryRefreshTokenRepository()
    auth_token_repo = InMemoryAuthTokenRepository()

    authz_svc = AuthorizationService(users=user_repo, audit=AuditLogger(authz_audit_repo))
    perm_svc = PermissionService(permission_repo, user_repo, group_repo)
    group_svc = GroupService(group_repo, user_repo, authz_svc)
    investigation_repo = InMemoryInvestigationRepository()
    dossier_repo = InMemoryDossierRepository()
    visualization_repo = InMemoryVisualizationRepository()
    data_project_repo = InMemoryDataProjectRepository()
    resource_grant_repo = InMemoryResourceGrantRepository()
    activity_repo = InMemoryActivityRepository()
    activity_svc = ActivityService(activity_repo)
    live_repo = InMemoryLiveRepository()
    live_svc = LiveService(live_repo)
    live_hub = LiveHub(MemoryLiveSource(live_repo))
    notification_repo = InMemoryNotificationRepository()
    achievement_repo = InMemoryAchievementRepository()
    achievement_svc = AchievementService(achievement_repo, notification_repo, live_svc)
    user_profile_repo = InMemoryUserProfileRepository()
    profile_svc = ProfileService(
        users=user_repo, profiles=user_profile_repo, reports=report_repo, activity=activity_repo,
        achievements=achievement_svc)
    investigation_svc = InvestigationService(
        investigation_repo, user_repo, authz_svc, report_repo, dossier_repo, visualization_repo,
        activity_svc)
    dossier_svc = DossierService(
        dossier_repo, report_repo, authz_svc, investigation_repo, resource_grant_repo, user_repo,
        activity_svc)
    visualization_svc = VisualizationService(
        visualization_repo, investigation_repo, authz_svc, resource_grant_repo, user_repo)
    data_project_svc = DataProjectService(
        data_project_repo, investigation_repo, authz_svc,
        resource_grant_repo, user_repo, activity_svc, live=live_svc,
        achievements=achievement_svc)
    named_query_repo = InMemoryNamedQueryRepository()
    query_executor = FakeQueryExecutor()
    named_query_svc = NamedQueryService(
        repo=named_query_repo, authz=authz_svc, executor=query_executor)
    feed_repo = InMemoryFeedRepository()
    briefing_svc = BriefingService(catalogue=named_query_repo, feed=feed_repo,
                                   achievements=achievement_svc)
    feed_runner = FeedRunner(
        queries=named_query_repo, feed=feed_repo, executor=query_executor)
    inheritance = AccessInheritance(investigation_repo, dossier_repo)
    report_svc = ReportService(report_repo, perm_svc, authz_svc, inheritance, user_repo, group_repo,
                               activity_svc, live=live_svc, achievements=achievement_svc)
    issue_svc = IssueService(issue_repo, user_repo, authz_svc, activity_svc)
    mod_svc = ModerationService(mod_repo, user_repo, authz_svc)
    user_directory_repo = InMemoryUserDirectoryRepository(user_repo, activity_repo, refresh_token_repo)
    user_directory_svc = UserDirectoryService(user_directory_repo, authz_svc)
    ai_audit = InMemoryAiAudit(user_repo)
    ai_audit_svc = AiAuditService(ai_audit, authz_svc)
    tag_svc = TagService(report_repo, tag_follow_repo, perm_svc, authz_svc,
                         achievements=achievement_svc)
    flower_svc = FlowerService(flower_repo, report_repo, authz_svc, achievements=achievement_svc)
    entity_directory = FakeEntityDirectory()
    discussion_repo = InMemoryDiscussionRepository(user_repo)
    notification_svc = NotificationService(
        notification_repo, discussion_repo, user_repo, story_editors=report_svc.editors,
        live=live_svc)
    discussion_svc = DiscussionService(discussion_repo, report_repo, authz_svc, entity_directory,
                                       notifications=notification_svc,
                                       achievements=achievement_svc)
    photo_storage = FakePhotoStorage()
    photo_svc = DiscussionPhotoService(discussion_repo, authz_svc, photo_storage)
    refresh_token_svc = RefreshTokenService(refresh_token_repo)
    mail_svc = MailService()  # MAIL_SUPPRESS defaults true → no real sends
    email_verify_svc = EmailVerificationService(auth_token_repo, user_repo, mail_svc)
    password_reset_svc = PasswordResetService(
        auth_token_repo, user_repo, mail_svc, refresh_token_svc)

    return {
        "user_repo": user_repo,
        "group_repo": group_repo,
        "investigation_repo": investigation_repo,
        "investigation_svc": investigation_svc,
        "dossier_repo": dossier_repo,
        "dossier_svc": dossier_svc,
        "visualization_repo": visualization_repo,
        "resource_grant_repo": resource_grant_repo,
        "visualization_svc": visualization_svc,
        "data_project_repo": data_project_repo,
        "data_project_svc": data_project_svc,
        "named_query_repo": named_query_repo,
        "named_query_svc": named_query_svc,
        "feed_repo": feed_repo,
        "briefing_svc": briefing_svc,
        "feed_runner": feed_runner,
        "query_executor": query_executor,
        "report_repo": report_repo,
        "permission_repo": permission_repo,
        "issue_repo": issue_repo,
        "activity_repo": activity_repo,
        "activity_svc": activity_svc,
        "user_profile_repo": user_profile_repo,
        "profile_svc": profile_svc,
        "mod_repo": mod_repo,
        "tag_follow_repo": tag_follow_repo,
        "flower_repo": flower_repo,
        "refresh_token_repo": refresh_token_repo,
        "auth_token_repo": auth_token_repo,
        "authz_audit_repo": authz_audit_repo,
        "authz_svc": authz_svc,
        "perm_svc": perm_svc,
        "group_svc": group_svc,
        "report_svc": report_svc,
        "issue_svc": issue_svc,
        "mod_svc": mod_svc,
        "user_directory_repo": user_directory_repo,
        "user_directory_svc": user_directory_svc,
        "ai_audit": ai_audit,
        "parliament_checks": InMemoryParliamentChecks(),
        "ai_audit_svc": ai_audit_svc,
        "tag_svc": tag_svc,
        "flower_svc": flower_svc,
        "entity_directory": entity_directory,
        "discussion_repo": discussion_repo,
        "discussion_svc": discussion_svc,
        "live_repo": live_repo,
        "live_svc": live_svc,
        "live_hub": live_hub,
        "notification_repo": notification_repo,
        "notification_svc": notification_svc,
        "achievement_repo": achievement_repo,
        "achievement_svc": achievement_svc,
        "photo_storage": photo_storage,
        "photo_svc": photo_svc,
        "refresh_token_svc": refresh_token_svc,
        "mail_svc": mail_svc,
        "email_verify_svc": email_verify_svc,
        "password_reset_svc": password_reset_svc,
    }


@pytest.fixture()
def client(services):
    """TestClient with both dishka container and legacy dependency_overrides.

    Dishka handles FromDishka[T] injection (auth, migrated endpoints).
    Old Depends(get_*) overrides handle endpoints not yet migrated.
    """
    # Reset middleware stack so setup_dishka can add its middleware
    app.middleware_stack = None

    container = make_test_container(services)
    setup_dishka(container, app)

    with TestClient(app) as c:
        yield c

    app.middleware_stack = None


async def seed_user(user_repo: InMemoryUserRepository, user_id: str,
                    trust_level: str = "contributor",
                    roles: list[str] | None = None,
                    email_verified: bool = True) -> User:
    """Create a user with given trust level and roles.

    Derives a UUID5 from human-friendly IDs (e.g. "user-1" → UUID5) to match
    what the auth middleware produces. The returned User has the derived ID.
    All tests should use the returned user.id (or _stable_uuid(label)) when
    calling services directly.
    """
    derived = _stable_uuid(user_id)
    # Default to verified — most tests model established accounts. The
    # "Required" email-verification gate is exercised explicitly in
    # test_email_verification.py with email_verified=False.
    user = User(id=derived, email=f"{user_id}@test.com", name=user_id,
                trust_level=trust_level,
                email_verified_at=(datetime.now(timezone.utc) if email_verified else None))
    user = await user_repo.upsert(user)
    if roles:
        await user_repo.set_roles(derived, roles)
    return user


# ── Assistant models ─────────────────────────────────────────────────────────
#
# Since 2026-11-17 the assistant offers one model, DeepSeek V4.1 Flash, hosted,
# and no local one. Code that still serves a model by its context size (the
# compact tool surface, the schema tier, the history window) or by its provider
# (llama-server with no key) is exercised through a test-only local entry, not
# through a model the product no longer has.

#: A small model on the cluster-local server, as the 1.7B was.
SMALL_LOCAL_MODEL_ID = "test-local-small"


@pytest.fixture(name="small_local_model")
def _small_local_model(monkeypatch):
    from src.assistant import local_models  # pylint: disable=import-outside-toplevel
    model = local_models.LocalModel(
        id=SMALL_LOCAL_MODEL_ID, label="Test Local Small",
        served_name="test-local-small-q4_k_m", tokens_per_second=28,
        context_tokens=32768)
    monkeypatch.setitem(local_models._BY_ID, model.id, model)  # pylint: disable=protected-access
    return model


#: A hosted provider as a deployment configures one (HOSTED_LLM_*): every
#: catalogue model it serves, its names and prices. Test data, not anyone's.
TEST_HOSTED_BASE_URL = "https://inference.test-provider.example/v1"
TEST_HOSTED_MODELS = {
    "deepseek-v4.1-flash": {"served_name": "deepseek-test-flash", "price_usd": [0.3, 0.006, 1.2]},
    "minimax-m3": {"served_name": "minimax-test-m3", "price_usd": [0.3, 0.06, 1.2]},
    "kimi-k3": {"served_name": "kimi-test-k3", "price_usd": [3.0, 0.3, 15.0]},
    "qwen3-30b": {"served_name": "qwen-test-30b", "price_usd": [0.1, 0.1, 0.3]},
    "gpt-oss-120b": {"served_name": "gpt-oss-test-120b", "price_usd": [0.15, 0.1, 0.6]},
    "qwen3.5-397b": {"served_name": "qwen-test-397b", "price_usd": [0.6, 0.12, 3.6]},
    "glm-5.1": {"served_name": "glm-test-5.1", "price_usd": [1.4, 0.26, 4.4]},
    "mistral-5-flash": {"served_name": "mistral-test-flash", "price_usd": [0.21, 0.025, 0.6]},
}


def configure_hosted_provider(monkeypatch, key: str = "platform-key",
                              models: dict | None = None, name: str = "Test Provider") -> str:
    """Configure the hosted provider the way a deployment's values do."""
    import json  # pylint: disable=import-outside-toplevel
    monkeypatch.setenv("HOSTED_LLM_BASE_URL", TEST_HOSTED_BASE_URL)
    monkeypatch.setenv("HOSTED_LLM_PROVIDER", name)
    monkeypatch.setenv("HOSTED_LLM_MODELS", json.dumps(TEST_HOSTED_MODELS if models is None
                                                       else models))
    if key:
        monkeypatch.setenv("HOSTED_LLM_API_KEY", key)
    else:
        monkeypatch.delenv("HOSTED_LLM_API_KEY", raising=False)
    return key


@pytest.fixture(autouse=True)
def _hosted_provider_configured(monkeypatch):
    """Every test runs as a deployment does: the hosted provider configured
    (base URL, name, models), without a key unless the test gives one."""
    configure_hosted_provider(monkeypatch, key="")


@pytest.fixture(name="platform_key")
def _platform_key(monkeypatch):
    """The hosted provider and the platform's key, so the built-in model has
    somewhere to go."""
    return configure_hosted_provider(monkeypatch)

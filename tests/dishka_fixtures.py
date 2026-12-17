"""Dishka test infrastructure — InMemory providers for unit tests.

Provides the same in-memory repos and services as the old
``dependency_overrides`` approach, but through dishka's container so
endpoints using ``FromDishka[T]`` get proper injection.

The ``dishka_client`` fixture coexists with the old ``client`` fixture
during the migration: old endpoints still use ``dependency_overrides``,
newly migrated ones use dishka. Once all endpoints are migrated,
``dependency_overrides`` can be removed entirely.
"""
from __future__ import annotations

from dishka import AsyncContainer, Provider, Scope, provide, make_async_container

from tests.ask_fakes import (
    FakeCheck, InMemoryAllowanceRepository, InMemoryAnswerRepository, InMemoryAskRepository,
    InMemorySpendRepository,
)
from src.ask.claims import ClaimExtractor
from src.ask.allowance import Allowance
from src.assistant.audit_log import AuditLog
from src.assistant.spending import DailySpend, VisitorSpend
from src.ask.answers import AnswerRepository
from src.ask.routing import AskRouter
from src.ask.service import AskService, AskStores
from src.parliament_checks.store import ParliamentChecks

from src.assistant.proxy_client import ClaudeProxyClient
from src.assistant.local_models import DEFAULT_MODEL_ID
from src.assistant.model_prefs import ModelPreferenceRepository
from src.assistant.credential_repository import CredentialRepository, McpTokenRepository
from src.assistant.repository import AssistRepository, InMemoryAssistRepository
from src.assistant.service import AssistantService
from src.assistant.turns import InMemoryTurnStore, Timing, TurnRunner, scoped_service
from src.assistant.context import TurnLimits
from src.repositories.group_repository import GroupRepository
from src.repositories.investigation_repository import InvestigationRepository
from src.repositories.dossier_repository import DossierRepository
from src.repositories.visualization_repository import VisualizationRepository
from src.repositories.data_project_repository import DataProjectRepository
from src.repositories.named_query_repository import NamedQueryRepository
from src.repositories.feed_repository import FeedRepository
from src.repositories.issue_repository import IssueRepository
from src.repositories.activity_repository import ActivityRepository
from src.repositories.ai_audit_repository import AiAuditRepository
from src.repositories.user_directory_repository import UserDirectoryRepository
from src.repositories.user_profile_repository import UserProfileRepository
from src.repositories.moderation_repository import ModerationRepository
from src.repositories.permission_repository import PermissionRepository
from src.repositories.report_repository import ReportRepository
from src.repositories.flower_repository import FlowerRepository
from src.repositories.refresh_token_repository import RefreshTokenRepository
from src.repositories.auth_token_repository import AuthTokenRepository
from src.repositories.tag_follow_repository import TagFollowRepository
from src.infra.minio_client import MinioStorage
from src.repositories.user_repository import UserRepository
from src.services.issue_service import IssueService
from src.services.activity_service import ActivityService
from src.services.profile_service import ProfileService
from src.services.moderation_service import ModerationService
from src.services.ai_audit_service import AiAuditService
from src.services.user_directory_service import UserDirectoryService
from src.services.permission_service import PermissionService
from src.services.authz import AuthorizationService
from src.services.group_service import GroupService
from src.services.investigation_service import InvestigationService
from src.services.dossier_service import DossierService
from src.services.visualization_service import VisualizationService
from src.services.data_project_service import DataProjectService
from src.services.named_query_service import NamedQueryService
from src.services.briefing_service import BriefingService
from src.services.report_service import ReportService
from src.services.flower_service import FlowerService
from src.services.discussion_service import DiscussionService
from src.services.live_hub import LiveHub
from src.services.live_service import LiveService
from src.services.notification_service import NotificationService
from src.repositories.live_repository import LiveRepository
from src.repositories.notification_repository import NotificationRepository
from src.services.discussion_photo_service import DiscussionPhotoService
from src.repositories.discussion_repository import DiscussionRepository
from src.services.refresh_token_service import RefreshTokenService
from src.services.mail_service import MailService
from src.services.email_verification_service import EmailVerificationService
from src.services.password_reset_service import PasswordResetService
from src.services.tag_service import TagService
from src.services.achievement_service import AchievementService
from src.repositories.achievement_repository import AchievementRepository


class _PresignFake:
    """Minimal stand-in for ``MinioStorage`` in unit tests.

    Only exposes the surface routers touch: ``presigned_get_url``. The
    returned URL is deterministic so contract tests can assert against
    it (e.g., "the GET /reports response replaced /uploads/<key> with
    https://test-presigned/<key>?sig=stub").
    """

    @staticmethod
    def presigned_get_url(key: str) -> str:
        return f"https://test-presigned/{key}?sig=stub"

    @staticmethod
    # Same signature as MinioStorage.upload; the fake ignores the payload.
    def upload(prefix: str, data: bytes, content_type: str) -> str:  # noqa: ARG004  # pylint: disable=unused-argument
        return f"{prefix}/00000000000000000000000000000000.png"

    @staticmethod
    def get_url(key: str) -> str:
        return f"/uploads/{key}"


# A dishka provider: one @provide method per dependency it serves.
class InMemoryProvider(Provider):  # pylint: disable=too-many-public-methods
    """Wraps the ``services`` dict from conftest.py into dishka providers.

    Usage::

        provider = InMemoryProvider(services_dict)
        container = make_async_container(provider)
    """

    def __init__(self, services: dict) -> None:
        super().__init__()
        self._svc = services

    @provide(scope=Scope.REQUEST)
    def user_repo(self) -> UserRepository:
        return self._svc["user_repo"]

    @provide(scope=Scope.REQUEST)
    def group_repo(self) -> GroupRepository:
        return self._svc["group_repo"]

    @provide(scope=Scope.REQUEST)
    def report_repo(self) -> ReportRepository:
        return self._svc["report_repo"]

    @provide(scope=Scope.REQUEST)
    def permission_repo(self) -> PermissionRepository:
        return self._svc["permission_repo"]

    @provide(scope=Scope.REQUEST)
    def issue_repo(self) -> IssueRepository:
        return self._svc["issue_repo"]

    @provide(scope=Scope.REQUEST)
    def activity_repo(self) -> ActivityRepository:
        return self._svc["activity_repo"]

    @provide(scope=Scope.REQUEST)
    def user_profile_repo(self) -> UserProfileRepository:
        return self._svc["user_profile_repo"]

    @provide(scope=Scope.REQUEST)
    def profile_service(self) -> ProfileService:
        return self._svc["profile_svc"]

    @provide(scope=Scope.REQUEST)
    def moderation_repo(self) -> ModerationRepository:
        return self._svc["mod_repo"]

    @provide(scope=Scope.REQUEST)
    def credential_repo(self) -> CredentialRepository:
        """Stub: these tests exercise the chat route, not credential storage.

        The route resolves the caller's provider key before each turn, so
        the container must supply one. Returning None from
        get_secret_for_turn is the "user has not configured a provider"
        path, which is what these fixtures should exercise.
        """
        return self._svc.get("credential_repository") or _NullCredentialRepo()

    @provide(scope=Scope.REQUEST)
    def model_pref_repo(self) -> ModelPreferenceRepository:
        """Stub: the chat route reads the caller's model choice per turn,
        so the container must supply one. Returns the default."""
        return self._svc.get("model_pref_repository") or _NullModelPrefRepo()

    @provide(scope=Scope.REQUEST)
    def mcp_token_repo(self) -> McpTokenRepository:
        return self._svc.get("mcp_token_repository") or _NullMcpTokenRepo()

    @provide(scope=Scope.REQUEST)
    def assist_repo(self) -> AssistRepository:
        return self._svc.get("assist_repo", InMemoryAssistRepository())

    @provide(scope=Scope.REQUEST)
    def minio_storage(self) -> MinioStorage:
        # Test stub if conftest didn't provide one. Tests that exercise
        # upload URL rewriting put a real ``MinioStorage`` (or a custom
        # fake with `presigned_get_url`) into the services dict; the
        # rest get this deterministic stub so endpoints inject cleanly.
        return self._svc.get("minio_storage", _PresignFake())

    @provide(scope=Scope.REQUEST)
    def permission_service(self) -> PermissionService:
        return self._svc["perm_svc"]

    @provide(scope=Scope.REQUEST)
    def authz_service(self) -> AuthorizationService:
        return self._svc["authz_svc"]

    @provide(scope=Scope.REQUEST)
    def group_service(self) -> GroupService:
        return self._svc["group_svc"]

    @provide(scope=Scope.REQUEST)
    def investigation_repo(self) -> InvestigationRepository:
        return self._svc["investigation_repo"]

    @provide(scope=Scope.REQUEST)
    def investigation_service(self) -> InvestigationService:
        return self._svc["investigation_svc"]

    @provide(scope=Scope.REQUEST)
    def dossier_repo(self) -> DossierRepository:
        return self._svc["dossier_repo"]

    @provide(scope=Scope.REQUEST)
    def dossier_service(self) -> DossierService:
        return self._svc["dossier_svc"]

    @provide(scope=Scope.REQUEST)
    def visualization_repo(self) -> VisualizationRepository:
        return self._svc["visualization_repo"]

    @provide(scope=Scope.REQUEST)
    def visualization_service(self) -> VisualizationService:
        return self._svc["visualization_svc"]

    @provide(scope=Scope.REQUEST)
    def data_project_repo(self) -> DataProjectRepository:
        return self._svc["data_project_repo"]

    @provide(scope=Scope.REQUEST)
    def data_project_service(self) -> DataProjectService:
        return self._svc["data_project_svc"]

    @provide(scope=Scope.REQUEST)
    def named_query_repo(self) -> NamedQueryRepository:
        return self._svc["named_query_repo"]

    @provide(scope=Scope.REQUEST)
    def named_query_service(self) -> NamedQueryService:
        return self._svc["named_query_svc"]

    @provide(scope=Scope.REQUEST)
    def feed_repo(self) -> FeedRepository:
        return self._svc["feed_repo"]

    @provide(scope=Scope.REQUEST)
    def briefing_service(self) -> BriefingService:
        return self._svc["briefing_svc"]

    @provide(scope=Scope.REQUEST)
    def report_service(self) -> ReportService:
        return self._svc["report_svc"]

    @provide(scope=Scope.REQUEST)
    def issue_service(self) -> IssueService:
        return self._svc["issue_svc"]

    @provide(scope=Scope.REQUEST)
    def activity_service(self) -> ActivityService:
        return self._svc["activity_svc"]

    @provide(scope=Scope.REQUEST)
    def moderation_service(self) -> ModerationService:
        return self._svc["mod_svc"]

    @provide(scope=Scope.REQUEST)
    def user_directory_repo(self) -> UserDirectoryRepository:
        return self._svc["user_directory_repo"]

    @provide(scope=Scope.REQUEST)
    def user_directory_service(self) -> UserDirectoryService:
        return self._svc["user_directory_svc"]

    @provide(scope=Scope.REQUEST)
    def parliament_checks(self) -> ParliamentChecks:
        return self._svc["parliament_checks"]

    @provide(scope=Scope.REQUEST)
    def ai_audit_repo(self) -> AiAuditRepository:
        return self._svc["ai_audit"]

    @provide(scope=Scope.REQUEST)
    def ai_audit_service(self) -> AiAuditService:
        return self._svc["ai_audit_svc"]

    @provide(scope=Scope.APP)
    def audit_log(self) -> AuditLog:
        # Over the same in-memory record the admin endpoints read; a test may
        # swap in its own AuditLog under "audit_log".
        if "audit_log" in self._svc:
            return self._svc["audit_log"]
        return AuditLog(self._svc["ai_audit"])

    @provide(scope=Scope.REQUEST)
    def tag_follow_repo(self) -> TagFollowRepository:
        return self._svc["tag_follow_repo"]

    @provide(scope=Scope.REQUEST)
    def flower_repo(self) -> FlowerRepository:
        return self._svc["flower_repo"]

    @provide(scope=Scope.REQUEST)
    def refresh_token_repo(self) -> RefreshTokenRepository:
        return self._svc["refresh_token_repo"]

    @provide(scope=Scope.REQUEST)
    def refresh_token_service(self) -> RefreshTokenService:
        return self._svc["refresh_token_svc"]

    @provide(scope=Scope.REQUEST)
    def auth_token_repo(self) -> AuthTokenRepository:
        return self._svc["auth_token_repo"]

    @provide(scope=Scope.REQUEST)
    def mail_service(self) -> MailService:
        return self._svc["mail_svc"]

    @provide(scope=Scope.REQUEST)
    def email_verification_service(self) -> EmailVerificationService:
        return self._svc["email_verify_svc"]

    @provide(scope=Scope.REQUEST)
    def password_reset_service(self) -> PasswordResetService:
        return self._svc["password_reset_svc"]

    @provide(scope=Scope.REQUEST)
    def tag_service(self) -> TagService:
        return self._svc["tag_svc"]

    @provide(scope=Scope.REQUEST)
    def flower_service(self) -> FlowerService:
        return self._svc["flower_svc"]

    @provide(scope=Scope.REQUEST)
    def discussion_repo(self) -> DiscussionRepository:
        return self._svc["discussion_repo"]

    @provide(scope=Scope.REQUEST)
    def discussion_service(self) -> DiscussionService:
        return self._svc["discussion_svc"]

    @provide(scope=Scope.REQUEST)
    def discussion_photo_service(self) -> DiscussionPhotoService:
        return self._svc["photo_svc"]

    @provide(scope=Scope.REQUEST)
    def live_repo(self) -> LiveRepository:
        return self._svc["live_repo"]

    @provide(scope=Scope.REQUEST)
    def live_service(self) -> LiveService:
        return self._svc["live_svc"]

    @provide(scope=Scope.APP)
    def live_hub(self) -> LiveHub:
        return self._svc["live_hub"]

    @provide(scope=Scope.REQUEST)
    def notification_repo(self) -> NotificationRepository:
        return self._svc["notification_repo"]

    @provide(scope=Scope.REQUEST)
    def notification_service(self) -> NotificationService:
        return self._svc["notification_svc"]

    @provide(scope=Scope.REQUEST)
    def achievement_repo(self) -> AchievementRepository:
        return self._svc["achievement_repo"]

    @provide(scope=Scope.REQUEST)
    def achievement_service(self) -> AchievementService:
        return self._svc["achievement_svc"]

    @provide(scope=Scope.APP)
    def proxy_client(self) -> ClaudeProxyClient:
        return ClaudeProxyClient(url="http://localhost:9999")

    @provide(scope=Scope.REQUEST)
    def answer_repository(self) -> AnswerRepository:
        return self._svc.setdefault("answer_repo", InMemoryAnswerRepository())

    @provide(scope=Scope.REQUEST)
    def daily_spend(self) -> DailySpend:
        return DailySpend(self._svc.setdefault("spend_repo", InMemorySpendRepository()))

    @provide(scope=Scope.REQUEST)
    def visitor_spend(self) -> VisitorSpend:
        return VisitorSpend(self._svc.setdefault("visitor_spend_repo", InMemorySpendRepository()))

    @provide(scope=Scope.APP)
    def claim_extractor(self) -> ClaimExtractor:
        return self._svc.setdefault("claim_extractor", ClaimExtractor("https://llm.invalid", "m"))

    @provide(scope=Scope.REQUEST)
    def ask_allowance(self) -> Allowance:
        return Allowance(self._svc.setdefault("allowance_repo", InMemoryAllowanceRepository()))

    @provide(scope=Scope.REQUEST)
    def ask_service(self, assistant: AssistantService, audit: AuditLog) -> AskService:
        # A pre-built one (a test's own router, repositories or check) wins.
        if "ask_service" in self._svc:
            return self._svc["ask_service"]
        repo = self._svc.setdefault("ask_repo", InMemoryAskRepository())
        answers = self._svc.setdefault("answer_repo", InMemoryAnswerRepository())
        return AskService(assistant, AskStores(repo, answers),
                          self._svc.get("ask_router") or AskRouter(None, None),
                          self._svc.setdefault("question_check", FakeCheck()), audit)

    @provide(scope=Scope.APP)
    def turn_runner(self, container: AsyncContainer) -> TurnRunner:
        # The real runner on an in-memory store, at test speed. A test reads the
        # store under "turn_store"; one about timing passes its own "turn_timing".
        store = self._svc.setdefault("turn_store", InMemoryTurnStore())
        timing = self._svc.get("turn_timing") or FAST_TURNS
        return TurnRunner(store, scoped_service(container), timing)

    @provide(scope=Scope.REQUEST)
    def assistant_service(
        self, repo: AssistRepository, proxy: ClaudeProxyClient, audit: AuditLog,
    ) -> AssistantService:
        # If a pre-built service was provided (e.g. with a fake proxy),
        # use it instead of creating one.
        if "assistant_service" in self._svc:
            return self._svc["assistant_service"]
        return AssistantService(
            repo=repo,
            proxy_client=proxy,
            base_system_prompt="Test assistant.",
            turn_limits=TurnLimits(max_turns=10, max_chars=5000),
            context_char_budget=3000,
            audit=audit,
        )


#: Turn timing for tests: the same behaviour, in hundredths of the time.
FAST_TURNS = Timing(flush_seconds=0.01, heartbeat_seconds=0.05, stale_seconds=5.0,
                    poll_seconds=0.01, keepalive_seconds=1.0, max_seconds=30.0)


def make_test_container(services: dict):
    """Build a dishka container backed by in-memory repos."""
    return make_async_container(InMemoryProvider(services))


class _NullCredentialRepo:
    """No provider configured — the turn falls back to the platform key."""
    # A null object: the real repository's signatures, every argument ignored.
    # pylint: disable=unused-argument

    async def get_secret_for_turn(self, user_id, provider=None):  # noqa: ARG002
        return None

    async def list_for_user(self, user_id):  # noqa: ARG002
        return []



class _NullModelPrefRepo:
    """Always the default model — these fixtures do not exercise the
    preference store."""

    async def get(self, _user_id):
        return DEFAULT_MODEL_ID

    async def set(self, _user_id, model_id):
        return model_id


class _NullMcpTokenRepo:
    """No external clients connected."""
    # A null object: the real repository's signatures, every argument ignored.
    # pylint: disable=unused-argument

    async def list_for_user(self, user_id):  # noqa: ARG002
        return []

    async def verify(self, plaintext):  # noqa: ARG002
        return None

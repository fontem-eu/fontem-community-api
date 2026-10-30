"""Data Studio service — data projects with queries and plots.

A project is owned by its creator. Attaching it to an investigation lets that
investigation's members inherit access by role (viewer→read, contributor→edit,
owner→own), and per-user grants (viewer/commenter/editor/owner) add on top —
the exact model used by visualizations and dossiers, routed through
``AuthorizationService``. Query execution is NOT here: the browser runs the
read-only proxy queries + the DuckDB combine; the server only persists the
re-runnable recipes.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime

import json

from src.domain.data_project import DataPlot, DataProject, DataQuery
from src.repositories.data_project_repository import DataProjectRepository
from src.repositories.investigation_repository import InvestigationRepository
from src.repositories.resource_grant_repository import ResourceGrantRepository
from src.repositories.user_repository import UserRepository
from src.services import audit_context
from src.services.authz import Action, AuthorizationService, ResourceRef
from src.services.effective_access import _effective_access
from src.services.share_targets import resolve_share_target
from src.services.exceptions import Conflict, InvalidInput, NotFound
from src.services.permission_service import LEVEL_HIERARCHY

_RESOURCE = "data_project"

# Access flags for a project the caller owns outright (list-mine / create).
OWNER_FLAGS = {"level": "owner", "can_edit": True, "can_delete": True, "can_share": True}


#: The limits this service enforces, wherever the call came from.
#:
#: They used to live only in the router's Pydantic models, which made them
#: rules about HTTP requests rather than rules about data. The assistant
#: calls this service directly — correctly, it is the domain boundary — and
#: so did not get them: an agent could store a query of any length while the
#: same operation over HTTP was capped at 8000 characters.
#:
#: The router keeps its Field(max_length=...) declarations. That is not
#: duplication with a different job: rejecting early gives an HTTP caller a
#: 422 naming the field, while these make the rule true for every caller.
MAX_NAME_CHARS = 300
MAX_QUERY_CHARS = 8_000
MAX_SPEC_BYTES = 64_000
#: The languages a query may be written in. The tool schema already offers
#: only these, so the agent was in fact MORE constrained than the HTTP API,
#: which accepted any string up to 20 characters.
QUERY_LANGS = ("cypher", "sql", "sparql")


def _clean(name: str, fallback: str) -> str:
    return (name or "").strip()[:MAX_NAME_CHARS] or fallback


def _check_query(query: str | None) -> None:
    """Reject rather than truncate.

    A name cut short is still that thing with a shorter label; a query cut
    short is a different query, and one that silently returns different rows
    is worse than one that was refused.
    """
    if query is not None and len(query) > MAX_QUERY_CHARS:
        raise InvalidInput(
            f"query is {len(query)} characters; the limit is {MAX_QUERY_CHARS}"
        )


def _check_lang(lang: str | None) -> None:
    if lang and lang not in QUERY_LANGS:
        raise InvalidInput(
            f"unsupported query language {lang!r}; expected one of "
            + ", ".join(QUERY_LANGS)
        )


def _wire(obj) -> dict:
    """A query or plot as the API returns it, for a conflict's payload."""
    return json.loads(json.dumps(
        asdict(obj), default=lambda v: v.isoformat() if isinstance(v, datetime) else str(v)))


def _check_base(current, base_updated_at: datetime | None, what: str) -> None:
    """Refuse to overwrite a query or plot that changed since the caller read it.

    Optional: the assistant edits by id with no base, and an older browser
    sends none. A browser that sends one is told about the newer version —
    the assistant's, or a co-editor's — instead of silently replacing it.
    """
    if base_updated_at is None or current.updated_at is None:
        return
    if current.updated_at != base_updated_at:
        raise Conflict(f"this {what} changed since you opened it",
                       payload={"current": _wire(current)})


def _check_spec(spec: dict | None) -> None:
    if spec is None:
        return
    size = len(json.dumps(spec, default=str))
    if size > MAX_SPEC_BYTES:
        raise InvalidInput(
            f"plot spec is {size} bytes; the limit is {MAX_SPEC_BYTES}"
        )


# One collaborator per attribute, one public method per Studio verb.
class DataProjectService:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        repo: DataProjectRepository,
        investigations: InvestigationRepository,
        authz: AuthorizationService,
        grants: ResourceGrantRepository,
        users: UserRepository,
        activity=None,
        live=None,
        achievements=None,
    ) -> None:
        # Optional so the many places that build this service in tests do not
        # all have to grow an argument to record something they never read.
        # In the app it is always wired: this is the agent's entire write
        # surface, and until now none of it was logged at all — a Studio
        # project created by a model looked exactly like nothing happening.
        self._activity = activity
        # Optional like activity: the live stream's LiveService. Every write
        # below announces itself to the project's audience.
        self._live = live
        # AchievementService: a first query and a first chart are badges.
        self._achievements = achievements
        self._repo = repo
        self._inv = investigations
        self._authz = authz
        self._grants = grants
        self._users = users

    async def _load(self, project_id: str) -> DataProject:
        project = await self._repo.get_project(project_id)
        if project is None:
            raise NotFound(f"Data project {project_id} not found")
        return project

    async def _ref(self, user_id: str, project: DataProject) -> ResourceRef:
        """Build the policy's view of a project for this caller: the resource
        plus the caller's inherited investigation role and any direct grant."""
        member_role = None
        if project.investigation_id:
            m = await self._inv.get_member(project.investigation_id, user_id)
            member_role = m.role if m is not None else None
        grant = await self._grants.get_level(_RESOURCE, project.id, user_id)  # type: ignore[arg-type]
        return ResourceRef.for_data_project(
            project, member_role=member_role, effective_grant=grant)

    async def _require_project(
        self, user_id: str, project: DataProject, action: Action
    ) -> None:
        """Gate an action on a loaded project through the authz policy: owner →
        inherited investigation role → direct grant (additive, max wins)."""
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, action, await self._ref(user_id, project))

    async def access_flags(self, user_id: str, project: DataProject) -> dict:
        """The caller's capabilities on a project, for UI gating (read-only mode
        + which buttons to show). Non-auditing — the real gate is each mutation.
        Mirrors the policy exactly by probing the same actions."""
        principal = await self._authz.principal(user_id)
        ref = await self._ref(user_id, project)
        can_edit = self._authz.can_do(principal, Action.DATA_PROJECTS_EDIT, ref)
        can_delete = self._authz.can_do(principal, Action.DATA_PROJECTS_DELETE, ref)
        can_share = self._authz.can_do(principal, Action.DATA_PROJECTS_SHARE, ref)
        if can_delete:
            level = "owner"
        elif can_edit:
            level = "editor"
        else:
            level = "viewer"
        return {
            "level": level, "can_edit": can_edit,
            "can_delete": can_delete, "can_share": can_share,
        }

    async def _require_inv(self, user_id: str, investigation_id: str, action: Action) -> None:
        inv = await self._inv.get_by_id(investigation_id)
        if inv is None:
            raise NotFound(f"Investigation {investigation_id} not found")
        membership = await self._inv.get_member(investigation_id, user_id)
        principal = await self._authz.principal(user_id)
        await self._authz.require(
            principal, action, ResourceRef.for_investigation(inv, membership),
        )

    @staticmethod
    def _find_query(project: DataProject, query_id: str) -> DataQuery:
        for q in project.queries:
            if q.id == query_id:
                return q
        raise NotFound(f"Query {query_id} not found")

    @staticmethod
    def _find_plot(project: DataProject, plot_id: str) -> DataPlot:
        for p in project.plots:
            if p.id == plot_id:
                return p
        raise NotFound(f"Plot {plot_id} not found")

    # ── projects ────────────────────────────────────────────────
    async def list_projects(
        self, user_id: str, *, limit: int | None = None,
        before: tuple[datetime, str] | None = None,
    ) -> list[DataProject]:
        """Unbounded unless ``limit`` is given: the HTTP list pages, the
        assistant's studio tools read the lot."""
        return await self._repo.list_for_user(user_id, limit=limit, before=before)

    async def list_for_investigation(
        self, user_id: str, investigation_id: str, *, limit: int | None = None,
        before: tuple[datetime, str] | None = None,
    ) -> list[DataProject]:
        await self._require_inv(user_id, investigation_id, Action.INVESTIGATIONS_READ)
        return await self._repo.list_by_investigation(
            investigation_id, limit=limit, before=before)

    async def get_project(self, user_id: str, project_id: str) -> DataProject:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_READ)
        return project

    async def create_project(
        self, user_id: str, name: str, investigation_id: str | None = None
    ) -> DataProject:
        principal = await self._authz.principal(user_id)
        await self._authz.require(principal, Action.DATA_PROJECTS_CREATE)
        if investigation_id is not None:
            await self._require_inv(
                user_id, investigation_id, Action.INVESTIGATIONS_ADD_DATA_PROJECT
            )
        project = await self._repo.create_project(DataProject(
            name=_clean(name, "Untitled project"), created_by=user_id,
            investigation_id=investigation_id,
        ))
        await self._record(user_id, "created", project.id, project.name)
        await self._announce(user_id, project, "data_project", project.id, "created")
        return project

    async def rename_project(self, user_id: str, project_id: str, name: str) -> DataProject:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        project.name = _clean(name, project.name)
        updated = await self._repo.update_project(project)
        await self._record(user_id, "updated", project.id, updated.name)
        await self._announce(user_id, project, "data_project", project.id, "updated")
        return updated

    async def delete_project(self, user_id: str, project_id: str) -> None:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_DELETE)
        # Refuses before the delete when an agent is driving: AGENT_FORBIDDEN
        # is checked in record(), and a delete that happened but could not be
        # recorded is the one outcome worth preventing outright.
        await self._record(user_id, "deleted", project_id, project.name)
        await self._repo.delete_project(project_id)
        await self._announce(user_id, project, "data_project", project_id, "deleted")

    async def audience(self, project: DataProject) -> list[str]:
        """Who may see a project, from the sources the read policy uses: its
        creator, its investigation's members, and direct grants."""
        people = {project.created_by}
        if project.investigation_id:
            people |= {m.user_id for m in await self._inv.list_members(project.investigation_id)}
        people |= {g.user_id for g in await self._grants.list_grants(_RESOURCE, project.id)}
        return sorted(p for p in people if p)

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def _announce(self, user_id: str, project: DataProject, entity_type: str,
                        entity_id: str, action: str) -> None:
        """Tell the open Studio tabs of everyone who can see the project."""
        if self._live is None:
            return
        await self._live.publish(
            "data_project", project.id or "", entity_type, entity_id, action,
            audience=await self.audience(project), actor_id=user_id)

    async def _record(self, user_id: str, action: str,
                      entity_id: str, summary: str = "") -> None:
        """One place, so every write here is logged the same way."""
        if self._activity is None:
            return
        await self._activity.record(
            actor_id=user_id, entity_type="data_project",
            entity_id=entity_id, action=action, summary=summary or "",
        )

    # ── investigation attach / sharing ──────────────────────────
    async def attach(self, user_id: str, project_id: str, investigation_id: str) -> None:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        await self._require_inv(user_id, investigation_id, Action.INVESTIGATIONS_ADD_DATA_PROJECT)
        await self._repo.set_investigation(project_id, investigation_id)
        project.investigation_id = investigation_id
        await self._announce(user_id, project, "data_project", project_id, "updated")

    async def detach(self, user_id: str, project_id: str) -> None:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        await self._repo.set_investigation(project_id, None)
        project.investigation_id = None
        await self._announce(user_id, project, "data_project", project_id, "updated")

    async def share(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, user_id: str, project_id: str,
        target_user_id: str | None = None, *, target_email: str | None = None,
        level: str = "viewer",
    ) -> None:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_SHARE)
        if level not in LEVEL_HIERARCHY:
            raise InvalidInput(
                f"'{level}' is not a valid access level (viewer, commenter, editor, owner)."
            )
        target = await resolve_share_target(self._users, target_user_id, target_email)
        if target is not None:  # unknown email -> uniform no-op (no enumeration oracle)
            await self._grants.set_grant(_RESOURCE, project_id, target, level)

    async def revoke(self, user_id: str, project_id: str, target_user_id: str) -> None:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_SHARE)
        await self._grants.remove_grant(_RESOURCE, project_id, target_user_id)

    async def list_grants(self, user_id: str, project_id: str) -> list[dict]:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_READ)
        out = []
        for g in await self._grants.list_grants(_RESOURCE, project_id):
            u = await self._users.get_by_id(g.user_id)
            out.append({
                "user_id": g.user_id, "level": g.level,
                "email": u.email if u else None, "name": u.name if u else None,
            })
        return out

    async def effective_access(self, user_id: str, project_id: str) -> list[dict]:
        """Who has access and why (owner / inherited:<role> / direct). READ-gated."""
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_READ)
        return await _effective_access(
            self._inv, self._grants, self._users, _RESOURCE, project_id,
            project.created_by, project.investigation_id,
        )


    # ── queries ─────────────────────────────────────────────────
    async def add_query(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, user_id: str, project_id: str, name: str, lang: str, query: str,
    ) -> DataQuery:
        _check_query(query)
        _check_lang(lang)
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        created = await self._repo.add_query(DataQuery(
            project_id=project_id, name=_clean(name, f"Query {len(project.queries) + 1}"),
            lang=lang or "cypher", query=query or "", sort_order=len(project.queries),
        ))
        await self._record_child(user_id, "query", "added", project_id, created.name)
        await self._announce(user_id, project, "data_query", created.id or "", "created")
        await self._award(user_id, "studio_query", project_id)
        return created

    async def update_query(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, user_id: str, project_id: str, query_id: str,
        name: str | None, lang: str | None, query: str | None,
        *, base_updated_at: datetime | None = None,
    ) -> DataQuery:
        _check_query(query)
        _check_lang(lang)
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        existing = self._find_query(project, query_id)
        _check_base(existing, base_updated_at, "query")
        if name is not None:
            existing.name = _clean(name, existing.name)
        if lang is not None:
            existing.lang = lang
        if query is not None:
            existing.query = query
        updated = await self._repo.update_query(existing)
        await self._record_child(user_id, "query", "updated", project_id,
                                 updated.name)
        await self._announce(user_id, project, "data_query", query_id, "updated")
        return updated

    async def _award(self, user_id: str, code: str, project_id: str) -> None:
        """The person whose hands did it: work the assistant does for someone
        is not a badge they earned."""
        if self._achievements is None or audit_context.current().is_agent:
            return
        await self._achievements.award(user_id, code, project_id)

    # Private helper: the five fields of the activity line it writes.
    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    async def _record_child(self, user_id: str, kind: str, action: str,
                            project_id: str, name: str) -> None:
        """Queries and plots are logged against their project.

        The project is the thing a person recognises in a feed, and it is
        what the Studio UI can actually open — "added query 'Russian
        suppliers' to Public Spending" beats an id nobody has seen before.
        """
        await self._record(
            user_id, f"{kind}_{action}", project_id,
            name or "", )

    async def delete_query(self, user_id: str, project_id: str, query_id: str) -> None:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        existing = self._find_query(project, query_id)
        await self._record_child(user_id, "query", "deleted", project_id,
                                 existing.name)
        await self._repo.delete_query(query_id)
        await self._announce(user_id, project, "data_query", query_id, "deleted")

    async def duplicate_query(self, user_id: str, project_id: str, query_id: str) -> DataQuery:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        src = self._find_query(project, query_id)
        created = await self._repo.add_query(DataQuery(
            project_id=project_id, name=f"{src.name} copy", lang=src.lang, query=src.query,
            sort_order=len(project.queries),
        ))
        await self._record_child(user_id, "query", "added", project_id, created.name)
        await self._announce(user_id, project, "data_query", created.id or "", "created")
        await self._award(user_id, "studio_query", project_id)
        return created

    # ── plots ───────────────────────────────────────────────────
    async def add_plot(self, user_id: str, project_id: str, name: str, spec: dict) -> DataPlot:
        _check_spec(spec)
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        created = await self._repo.add_plot(DataPlot(
            project_id=project_id, name=_clean(name, f"Plot {len(project.plots) + 1}"),
            spec=spec or {}, sort_order=len(project.plots),
        ))
        await self._record_child(user_id, "plot", "added", project_id, created.name)
        await self._announce(user_id, project, "data_plot", created.id or "", "created")
        await self._award(user_id, "studio_chart", project_id)
        return created

    async def update_plot(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, user_id: str, project_id: str, plot_id: str, name: str | None, spec: dict | None,
        *, base_updated_at: datetime | None = None,
    ) -> DataPlot:
        _check_spec(spec)
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        existing = self._find_plot(project, plot_id)
        _check_base(existing, base_updated_at, "plot")
        if name is not None:
            existing.name = _clean(name, existing.name)
        if spec is not None:
            existing.spec = spec
        updated = await self._repo.update_plot(existing)
        await self._record_child(user_id, "plot", "updated", project_id,
                                 updated.name)
        await self._announce(user_id, project, "data_plot", plot_id, "updated")
        return updated

    async def delete_plot(self, user_id: str, project_id: str, plot_id: str) -> None:
        project = await self._load(project_id)
        await self._require_project(user_id, project, Action.DATA_PROJECTS_EDIT)
        existing = self._find_plot(project, plot_id)
        await self._record_child(user_id, "plot", "deleted", project_id,
                                 existing.name)
        await self._repo.delete_plot(plot_id)
        await self._announce(user_id, project, "data_plot", plot_id, "deleted")

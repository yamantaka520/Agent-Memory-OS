"""Node identity, agents, owners, teams, projects, and org audit routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from .models import (
    AgentRenameRequest,
    AgentRequest,
    MemberRequest,
    NodeUpdateRequest,
    OwnerReassignRequest,
    ProjectRequest,
    TeamRenameRequest,
    TeamRequest,
    WebContext,
)


def build_org_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()
    client = ctx.client
    lock = ctx.lock
    home = ctx.home

    @router.post("/api/node")
    def node_update(request: NodeUpdateRequest) -> dict[str, Any]:
        """Rename this node (persists to instance.toml, applies immediately).

        Peers pick the new name up automatically on their next sync — display
        names refresh from /api/node each cycle. Agent IDs are identities and
        are NOT touched; use /api/agents/rename to migrate one.
        """
        from ..settings import update_instance_settings

        name = request.node_name.strip()
        with lock:
            update_instance_settings(home, node_name=name)
            client.node_name = name
            client.settings.node_name = name
        return {"node_name": name}

    @router.get("/api/node")
    def node_identity() -> dict[str, Any]:
        """This instance's sync identity — the name peers show for it."""
        from importlib.metadata import PackageNotFoundError, version

        try:
            ver = version("agent-memory-os")
        except PackageNotFoundError:
            ver = "unknown"
        return {"node_name": client.node_name, "version": ver}

    @router.post("/api/agents/rename")
    def agent_rename(request: AgentRenameRequest) -> dict[str, Any]:
        """Migrate an agent identity everywhere: memory ownership, agent:<id>
        ACL grants (ACL clock bumped so it propagates), team/project
        membership, registry, and recall profiles — atomically."""
        with lock:
            try:
                counts = client.store.rename_agent(request.old_id, request.new_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"old_id": request.old_id, "new_id": request.new_id, "changed": counts}

    @router.get("/api/owners")
    def owners_list() -> dict[str, Any]:
        """Memory count per owner. Surfaces identities that hold memories no
        current browsing identity can see (the 'hidden memories' case)."""
        with lock:
            return {"owners": client.owner_counts()}

    @router.post("/api/owners/reassign")
    def owners_reassign(request: OwnerReassignRequest) -> dict[str, Any]:
        """Re-attribute one owner's memories to another (merge-capable). Unlike
        agent rename, the target may already exist — used to fold memories
        written under a fallback owner into a real identity."""
        with lock:
            try:
                counts = client.reassign_owner(
                    request.old_owner, request.new_owner,
                    register_target=request.register_target)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"old_owner": request.old_owner, "new_owner": request.new_owner,
                "changed": counts}

    @router.get("/api/agents")
    def agents_list() -> dict[str, Any]:
        with lock:
            return {"agents": client.list_agents()}

    @router.post("/api/agents")
    def agents_register(request: AgentRequest) -> dict[str, Any]:
        with lock:
            try:
                return client.register_agent(
                    request.id, display_name=request.display_name, kind=request.kind,
                    teams=request.teams, notes=request.notes,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/agents/{agent_id}")
    def agents_remove(agent_id: str) -> dict[str, Any]:
        with lock:
            removed = client.remove_agent(agent_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"agent not registered: {agent_id}")
        return {"removed": agent_id}

    @router.get("/api/teams")
    def teams_list() -> dict[str, Any]:
        with lock:
            return {"teams": client.store.list_teams()}

    @router.post("/api/teams")
    def teams_create(request: TeamRequest) -> dict[str, Any]:
        with lock:
            try:
                return client.store.create_team(request.id, name=request.name)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/teams/{team_id}")
    def teams_delete(team_id: str) -> dict[str, Any]:
        with lock:
            removed = client.store.delete_team(team_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"team not found: {team_id}")
        return {"removed": team_id}

    @router.get("/api/teams/{team_id}/rename-preview")
    def teams_rename_preview(team_id: str, new_id: str = Query(min_length=1)) -> dict[str, Any]:
        """What a rename would move. The console shows this before asking to
        confirm, so an operator never renames a team blind to the memory
        grants, projects, and memberships that travel with the id."""
        with lock:
            return client.store.team_rename_preview(team_id, new_id)

    @router.post("/api/teams/{team_id}/rename")
    def teams_rename(team_id: str, request: TeamRenameRequest) -> dict[str, Any]:
        with lock:
            try:
                return client.rename_team(team_id, request.new_id, name=request.name)
            except KeyError as exc:
                raise HTTPException(status_code=404,
                                    detail=f"team not found: {team_id}") from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/teams/{team_id}/members")
    def team_add_member(team_id: str, request: MemberRequest) -> dict[str, Any]:
        with lock:
            try:
                client.add_team_member(team_id, request.agent_id, actor="web")
                return client.store.get_team(team_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/api/teams/{team_id}/members")
    def team_remove_member(team_id: str, agent_id: str = Query(min_length=1)) -> dict[str, Any]:
        with lock:
            client.remove_team_member(team_id, agent_id, actor="web")
            return client.store.get_team(team_id) or {"removed": agent_id}

    @router.get("/api/projects")
    def projects_list(team: str | None = None) -> dict[str, Any]:
        with lock:
            return {"projects": client.store.list_projects(team or None)}

    @router.post("/api/projects")
    def projects_create(request: ProjectRequest) -> dict[str, Any]:
        with lock:
            try:
                return client.store.create_project(request.id, request.team_id, name=request.name)
            except (ValueError, KeyError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/projects/{project_id}")
    def projects_delete(project_id: str) -> dict[str, Any]:
        with lock:
            removed = client.store.delete_project(project_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"project not found: {project_id}")
        return {"removed": project_id}

    @router.post("/api/projects/{project_id}/members")
    def project_add_member(project_id: str, request: MemberRequest) -> dict[str, Any]:
        with lock:
            try:
                client.add_project_member(project_id, request.agent_id, actor="web")
                return client.store.get_project(project_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/projects/{project_id}/members")
    def project_remove_member(project_id: str, agent_id: str = Query(min_length=1)) -> dict[str, Any]:
        with lock:
            client.remove_project_member(project_id, agent_id, actor="web")
            return client.store.get_project(project_id) or {"removed": agent_id}

    @router.get("/api/org/audit")
    def org_audit(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        with lock:
            return {"audit": client.store.org_audit_log(limit=limit)}

    return router

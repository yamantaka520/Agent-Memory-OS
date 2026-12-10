"""Memory CRUD, search, timeline, graph, links, sharing, and retention routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..schema import resolve_time_bound
from .models import (
    AddMemoryRequest,
    LinkRequest,
    RecallFeedbackRequest,
    ShareRequest,
    UpdateMemoryRequest,
    WebContext,
    _record_payload,
    _search_result_payload,
)


def build_memories_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()
    client = ctx.client
    lock = ctx.lock

    @router.get("/api/stats")
    def stats() -> dict[str, Any]:
        with lock:
            return client.stats()

    @router.post("/api/memories")
    def add_memory(request: AddMemoryRequest) -> dict[str, Any]:
        payload = request.model_dump()
        auto_link = payload.pop("auto_link")
        content = payload.pop("content")
        with lock:
            try:
                record = client.add(content, auto_link=auto_link, **payload)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _record_payload(record)

    @router.get("/api/memories")
    def list_memories(
        owner: str | None = None,
        scope: str | None = None,
        type: str | None = None,  # noqa: A002 - query param name mirrors the schema field
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        with lock:
            records = client.list_recent(
                owner=owner or None,
                scope=scope or None,
                memory_type=type or None,
                requester_agent_id=requester_agent_id or None,
                requester_team_id=requester_team_id or None,
                limit=limit,
                offset=offset,
            )
        return {"memories": [_record_payload(record) for record in records]}

    @router.get("/api/graph")
    def graph(
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = Query(default=300, ge=1, le=1000),
    ) -> dict[str, Any]:
        with lock:
            return client.graph_snapshot(
                requester_agent_id=requester_agent_id or None,
                requester_team_id=requester_team_id or None,
                limit=limit,
            )

    @router.get("/api/memories/{memory_id}")
    def get_memory(
        memory_id: str,
        requester_agent_id: str = Query(default=""),
        requester_team_id: str = Query(default=""),
    ) -> dict[str, Any]:
        with lock:
            record = client.get_visible(
                memory_id,
                requester_agent_id=requester_agent_id or None,
                requester_team_id=requester_team_id or None,
            )
        if record is None:
            raise HTTPException(status_code=404, detail=f"memory not found: {memory_id}")
        return _record_payload(record)

    @router.patch("/api/memories/{memory_id}")
    def update_memory(memory_id: str, request: UpdateMemoryRequest) -> dict[str, Any]:
        fields = {name: value for name, value in request.model_dump().items() if value is not None}
        if not fields:
            raise HTTPException(status_code=400, detail="no fields to update")
        with lock:
            try:
                record = client.update(memory_id, **fields)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"memory not found: {exc.args[0]}") from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _record_payload(record)

    @router.get("/api/dashboard")
    def dashboard() -> dict[str, Any]:
        with lock:
            return client.dashboard_stats()

    @router.post("/api/retention")
    def retention(decayed_half_lives: float | None = Query(default=None, ge=0)) -> dict[str, Any]:
        with lock:
            return client.run_retention(
                decayed_half_lives=decayed_half_lives if decayed_half_lives else None
            )

    @router.get("/api/archive")
    def archive_list(
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        with lock:
            return {"archived": client.list_archived(limit=limit, offset=offset)}

    @router.post("/api/archive/{memory_id}/restore")
    def archive_restore(memory_id: str) -> dict[str, Any]:
        with lock:
            try:
                record = client.restore_archived(memory_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"not in archive: {exc.args[0]}") from exc
        return _record_payload(record)

    @router.get("/api/orchestrate")
    def orchestrate(
        task: str = Query(min_length=1),
        session_id: str | None = None,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        max_tokens: int = Query(default=2000, ge=128, le=32000),
    ) -> dict[str, Any]:
        with lock:
            result = client.orchestrate_context(
                task,
                session_id=session_id or None,
                requester_agent_id=requester_agent_id or None,
                requester_team_id=requester_team_id or None,
                max_tokens=max_tokens,
            )
        return {
            "task": task,
            "text": result.text,
            "sections": result.sections,
            "used_tokens": result.used_tokens,
            "max_tokens": result.max_tokens,
            "session_id": result.session_id,
            "delivered_ids": result.delivered_ids,
            "emphasis": result.emphasis,
        }

    @router.delete("/api/owners/{owner}/memories")
    def purge_owner(owner: str, confirm: str = Query(default="")) -> dict[str, Any]:
        # Destructive and unscoped by id: the caller must retype the exact
        # owner as confirmation so a stray click can never wipe an agent.
        if confirm != owner:
            raise HTTPException(
                status_code=400,
                detail="confirmation mismatch: pass ?confirm=<owner> with the exact owner id",
            )
        with lock:
            try:
                result = client.purge_owner(owner)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"owner": owner} | result

    @router.delete("/api/memories/{memory_id}")
    def delete_memory(memory_id: str) -> dict[str, Any]:
        with lock:
            removed = client.delete(memory_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"memory not found: {memory_id}")
        return {"deleted": memory_id}

    @router.post("/api/memories/{memory_id}/share")
    def share_memory(memory_id: str, request: ShareRequest) -> dict[str, Any]:
        with lock:
            try:
                return client.share_memory(
                    memory_id,
                    actor=request.actor,
                    to_agent=request.to_agent,
                    to_team=request.to_team,
                    to_project=request.to_project,
                    deidentify=request.deidentify,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"memory not found: {exc.args[0]}") from exc
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/memories/{memory_id}/revoke")
    def revoke_share(memory_id: str, request: ShareRequest) -> dict[str, Any]:
        with lock:
            try:
                return client.revoke_share(
                    memory_id,
                    actor=request.actor,
                    to_agent=request.to_agent,
                    to_team=request.to_team,
                    to_project=request.to_project,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"memory not found: {exc.args[0]}") from exc
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/memories/{memory_id}/audit")
    def memory_audit(memory_id: str) -> dict[str, Any]:
        with lock:
            return {"memory_id": memory_id, "audit": client.audit_log(memory_id)}

    @router.get("/api/memories/{memory_id}/links")
    def memory_links(
        memory_id: str,
        requester_agent_id: str = Query(default=""),
        requester_team_id: str = Query(default=""),
    ) -> dict[str, Any]:
        with lock:
            if client.get_visible(
                memory_id,
                requester_agent_id=requester_agent_id or None,
                requester_team_id=requester_team_id or None,
            ) is None:
                raise HTTPException(status_code=404, detail=f"memory not found: {memory_id}")
            links = client.links(memory_id)
        return {
            "memory_id": memory_id,
            "links": [
                {
                    "src_id": link.src_id,
                    "dst_id": link.dst_id,
                    "relation": link.relation,
                    "weight": link.weight,
                    "activation_count": link.activation_count,
                    "last_activated_at": link.last_activated_at,
                }
                for link in links
            ],
        }

    @router.post("/api/links")
    def add_link(request: LinkRequest) -> dict[str, Any]:
        with lock:
            try:
                link = client.link(
                    request.src_id, request.dst_id,
                    relation=request.relation, weight=request.weight,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=f"memory not found: {exc.args[0]}") from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "src_id": link.src_id,
            "dst_id": link.dst_id,
            "relation": link.relation,
            "weight": link.weight,
        }

    @router.post("/api/recall")
    def recall_feedback(request: RecallFeedbackRequest) -> dict[str, int]:
        with lock:
            return client.record_recall(
                request.memory_ids,
                helpful=request.helpful,
                create_colinks=request.create_colinks,
                requester_agent_id=request.requester_agent_id or None,
                requester_team_id=request.requester_team_id or None,
            )

    @router.post("/api/consolidate")
    def consolidate(owner: str | None = None, scope: str | None = None) -> dict[str, int]:
        with lock:
            return client.consolidate(owner=owner or None, scope=scope or None)

    @router.get("/api/search")
    def search(
        q: str = Query(min_length=1),
        owner: str | None = None,
        scope: str | None = None,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = Query(default=10, ge=1, le=100),
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> dict[str, Any]:
        try:
            window = (resolve_time_bound(since), resolve_time_bound(until))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with lock:
            try:
                results = client.search(
                    q,
                    owner=owner or None,
                    scope=scope or None,
                    requester_agent_id=requester_agent_id or None,
                    requester_team_id=requester_team_id or None,
                    limit=limit,
                    since=window[0],
                    until=window[1],
                    time_field=time_field,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"query": q, "results": [_search_result_payload(result) for result in results]}

    @router.get("/api/timeline")
    def timeline(
        anchor_id: str | None = None,
        around: str | None = None,
        window_minutes: int = Query(default=60, ge=1, le=20160),
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        time_field: str = "created_at",
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        """Memories recorded around a moment — the temporal counterpart
        to the links graph. Access-controlled exactly like search, and an
        anchor the requester cannot see returns empty rather than 404, so
        it cannot be used to probe for ids."""
        try:
            centre = resolve_time_bound(around)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with lock:
            try:
                entries = client.timeline(
                    anchor_id=anchor_id or None,
                    around=centre,
                    window_seconds=window_minutes * 60,
                    requester_agent_id=requester_agent_id or None,
                    requester_team_id=requester_team_id or None,
                    time_field=time_field,
                    limit=limit,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"entries": [
            {"at": entry["at"], "offset_seconds": entry["offset_seconds"],
             "memory": _record_payload(entry["record"])}
            for entry in entries
        ]}

    @router.get("/api/context-pack")
    def context_pack(
        q: str = Query(min_length=1),
        owner: str | None = None,
        scope: str | None = None,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        max_tokens: int = Query(default=1200, ge=32, le=32000),
        auto_reinforce: bool = False,
    ) -> dict[str, Any]:
        with lock:
            report = client.context_pack_report(
                q,
                owner=owner or None,
                scope=scope or None,
                requester_agent_id=requester_agent_id or None,
                requester_team_id=requester_team_id or None,
                max_tokens=max_tokens,
                auto_reinforce=auto_reinforce,
            )
        return {
            "query": q,
            "text": report.text,
            "used_tokens": report.used_tokens,
            "max_tokens": report.max_tokens,
            "decisions": [
                {
                    "memory_id": decision.memory_id,
                    "selected": decision.selected,
                    "effective_score": decision.effective_score,
                    "reason": decision.reason,
                }
                for decision in report.decisions
            ],
        }

    return router

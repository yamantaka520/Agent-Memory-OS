"""Health, Prometheus metrics, maintenance, usage, and logs routes."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, Response

from ..constants import WEB_LOG_TAIL_READ_BYTES
from .models import WebContext


def build_ops_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()
    client = ctx.client
    lock = ctx.lock
    home = ctx.home

    @router.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/healthz")
    def healthz() -> JSONResponse:
        """Liveness + readiness for Docker/k8s healthchecks (unauthenticated,
        no sensitive data): confirms the DB opens and integrity holds."""
        try:
            with lock:
                ok = bool(client.integrity_check().get("ok", False))
            try:
                from importlib.metadata import version as _v
                ver = _v("agent-memory-os")
            except Exception:  # noqa: BLE001
                ver = ""
            return JSONResponse({"status": "ok" if ok else "degraded",
                                 "node": client.node_name, "integrity": ok,
                                 "version": ver},
                                status_code=200 if ok else 503)
        except Exception as exc:  # noqa: BLE001 - health must never raise
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=503)

    @router.get("/metrics")
    def metrics() -> Response:
        """Prometheus text-format operational metrics (aggregate counts only —
        no memory content, ids, or secrets). Unauthenticated by convention so a
        scraper needs no token; the values are non-sensitive totals."""
        try:
            with lock:
                scan = client.maintenance_scan()
                peers = client.store.list_peers()
        except Exception as exc:  # noqa: BLE001 - a scrape endpoint must degrade, not 500
            return Response(f"# metrics unavailable: {exc}\n",
                            media_type="text/plain; version=0.0.4", status_code=503)
        teams = scan.get("teams", 0)
        projects = scan.get("projects", 0)
        # A peer whose last sync recorded an error is "unhealthy"; count them so
        # a mesh operator can alert on sync lag/failure.
        peer_errors = sum(1 for p in peers if str(p.get("last_result", "")).startswith("error"))
        lines = [
            "# HELP agentmemory_memories_total Number of memories in the store.",
            "# TYPE agentmemory_memories_total gauge",
            f"agentmemory_memories_total {scan.get('memories', 0)}",
            "# HELP agentmemory_orphan_memories Memories reachable by no one.",
            "# TYPE agentmemory_orphan_memories gauge",
            f"agentmemory_orphan_memories {scan.get('orphan_memories', 0)}",
            "# HELP agentmemory_index_drift memories minus FTS-indexed rows (0 = healthy).",
            "# TYPE agentmemory_index_drift gauge",
            f"agentmemory_index_drift {abs(scan.get('memories', 0) - scan.get('indexed', 0))}",
            "# HELP agentmemory_archived_total Cold-archived memories.",
            "# TYPE agentmemory_archived_total gauge",
            f"agentmemory_archived_total {scan.get('archived', 0)}",
            "# HELP agentmemory_teams_total Teams.",
            "# TYPE agentmemory_teams_total gauge",
            f"agentmemory_teams_total {teams}",
            "# HELP agentmemory_projects_total Projects.",
            "# TYPE agentmemory_projects_total gauge",
            f"agentmemory_projects_total {projects}",
            "# HELP agentmemory_peers_total Registered sync peers.",
            "# TYPE agentmemory_peers_total gauge",
            f"agentmemory_peers_total {len(peers)}",
            "# HELP agentmemory_peer_errors Peers whose last sync failed.",
            "# TYPE agentmemory_peer_errors gauge",
            f"agentmemory_peer_errors {peer_errors}",
            "# HELP agentmemory_integrity_ok 1 if the DB passes integrity_check.",
            "# TYPE agentmemory_integrity_ok gauge",
            f"agentmemory_integrity_ok {1 if scan.get('schema_ok', True) else 0}",
        ]
        return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    @router.get("/api/integrity")
    def integrity() -> dict[str, Any]:
        with lock:
            return client.integrity_check()

    @router.get("/api/maintenance/scan")
    def maintenance_scan() -> dict[str, Any]:
        with lock:
            return client.maintenance_scan()

    @router.get("/api/maintenance/orphans")
    def maintenance_orphans() -> dict[str, Any]:
        with lock:
            return {"orphans": client.find_orphan_memories()}

    @router.post("/api/maintenance/orphans/delete")
    def maintenance_orphans_delete(confirm: str = Query(default="")) -> dict[str, Any]:
        # Permanent, sync-propagating deletion — gate it like purge_owner so a
        # stray click (or a cross-site form POST in token-less mode) can't wipe
        # data. Caller must pass ?confirm=orphans.
        if confirm != "orphans":
            raise HTTPException(
                status_code=400,
                detail="confirmation required: pass ?confirm=orphans to delete orphan memories",
            )
        with lock:
            return client.delete_orphan_memories()

    @router.post("/api/maintenance/reindex")
    def maintenance_reindex() -> dict[str, Any]:
        with lock:
            return client.rebuild_indexes()

    @router.post("/api/maintenance/vacuum")
    def maintenance_vacuum() -> dict[str, Any]:
        with lock:
            return client.vacuum()

    @router.get("/api/usage")
    def usage() -> dict[str, Any]:
        """Token footprint for the dashboard cards (agent / team / project / total)."""
        with lock:
            return client.usage_summary()

    @router.get("/api/maintenance/update-check")
    def update_check() -> dict[str, Any]:
        """Current vs PyPI-latest version + deployment, for the update button."""
        from importlib.metadata import PackageNotFoundError, version

        from ..cli import _in_docker, _pypi_latest

        try:
            current = version("agent-memory-os")
        except PackageNotFoundError:
            current = "unknown"
        latest = _pypi_latest("agent-memory-os")
        return {
            "current": current,
            "latest": latest,
            "update_available": bool(latest and latest != current),
            "deployment": "docker" if _in_docker() else "host",
        }

    @router.post("/api/maintenance/update-run")
    def update_run(confirm: str = Query(default="")) -> dict[str, Any]:
        """Trigger a self-update: upgrade the package, then restart the console.

        Delegated to the `agent-memory update --yes` CLI as a detached process —
        it pip-upgrades and restarts THIS console via its pidfile, so the button
        can't take the web process down mid-request. Docker deployments can't
        pip-upgrade in place, so it returns guidance instead.
        """
        import subprocess
        import sys

        from ..cli import _in_docker

        if confirm != "update":
            raise HTTPException(status_code=400,
                                detail="confirmation required: pass ?confirm=update")
        if _in_docker():
            return {"started": False,
                    "detail": "Docker deployment: pull the new image tag and recreate the "
                              "container (a container cannot pip-upgrade itself)."}
        from ..service import running_under_systemd, systemd_self_update

        if running_under_systemd():
            # The detached updater would be reaped with the unit's cgroup the
            # moment it kills this process (pip never finishes). Upgrade in
            # an in-process thread instead, then self-exit — Restart=always
            # brings the console back on the new code.
            threading.Thread(target=systemd_self_update, daemon=True).start()
            return {"started": True,
                    "detail": "systemd-managed console: upgrading in place — the service "
                              "manager will restart it on the new version shortly. "
                              "Reload the page in ~30s."}
        try:
            subprocess.Popen(
                [sys.executable, "-m", "agent_memory_os.cli", "update", "--yes"],
                start_new_session=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"could not start updater: {exc}") from exc
        return {"started": True,
                "detail": "Updating in the background — the console will restart on the new "
                          "version shortly. Reload the page in ~30s."}

    @router.get("/api/logs")
    def logs_view(
        file: str | None = None,
        lines: int = Query(default=100, ge=1, le=2000),
        q: str | None = None,
    ) -> dict[str, Any]:
        """Tail this node's service logs (default: last 100 lines).

        Strictly whitelisted to the home's known log locations — never an
        arbitrary file reader. `q` filters case-insensitively BEFORE tailing,
        so a search returns the last N *matching* lines. In the console's
        remote-management mode this proxies like everything else, showing the
        managed node's own logs.
        """
        from ..crypto import resolve_home

        base = resolve_home(home)
        candidates: list[tuple[str, Path]] = []
        # Root-level names: webui.log (documented) and web.log — the file the
        # pidfile relaunch in `agent-memory update` wrote before it moved to
        # logs/web.log, kept viewable for stores that already have one.
        for root_name in ("webui.log", "web.log"):
            direct = base / root_name
            if direct.is_file():
                candidates.append((root_name, direct))
        logs_dir = base / "logs"
        if logs_dir.is_dir():
            for p in sorted(logs_dir.glob("*.log")):
                if p.is_file():
                    candidates.append((f"logs/{p.name}", p))
        names = [name for name, _ in candidates]
        if not candidates:
            return {"files": [], "file": None, "lines": [], "truncated": False}
        chosen_name, chosen = candidates[0]
        if file:
            match = next(((n, p) for n, p in candidates if n == file), None)
            if match is None:
                raise HTTPException(status_code=404, detail=f"unknown log file: {file}")
            chosen_name, chosen = match
        size = chosen.stat().st_size
        with open(chosen, "rb") as handle:
            if size > WEB_LOG_TAIL_READ_BYTES:
                handle.seek(size - WEB_LOG_TAIL_READ_BYTES)
            text = handle.read().decode("utf-8", errors="replace")
        rows = text.splitlines()
        truncated = size > WEB_LOG_TAIL_READ_BYTES
        if truncated and rows:
            rows = rows[1:]  # drop the partial first line of the window
        if q:
            needle = q.lower()
            rows = [row for row in rows if needle in row.lower()]
        return {"files": names, "file": chosen_name, "lines": rows[-lines:],
                "truncated": truncated, "size": size, "matched": len(rows)}

    return router

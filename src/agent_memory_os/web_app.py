"""Local-first Web UI and HTTP API for AgentMemoryOS.

This is an inspection and smoke-test console for a locally running memory
store. It exposes the same requester-aware retrieval the SDK offers: searches
without a `requester_agent_id` run in unrestricted owner/admin view, so bind
the server to localhost only unless you front it with real authentication.
"""

from __future__ import annotations

import argparse
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from . import crypto
from .client import MemoryClient
from .constants import (
    WEB_SECURITY_HEADERS,
    WEB_SYNC_EXPORT_CHUNK_BYTES,
    WEB_SYNC_IMPORT_MAX_BYTES,
)
from .schema import PUBLIC_MEMORY_SCOPES, PUBLIC_MEMORY_TYPES
from .tokens import load_token
from .web import (
    AddMemoryRequest,
    AgentRenameRequest,
    AgentRequest,
    FleetTriggerRequest,
    LinkRequest,
    MemberRequest,
    NodeUpdateRequest,
    OwnerReassignRequest,
    PairingRedeemRequest,
    PeerRequest,
    ProjectRequest,
    RecallFeedbackRequest,
    ShareRequest,
    TeamRenameRequest,
    TeamRequest,
    UpdateMemoryRequest,
    WebContext,
    _record_payload,
    _search_result_payload,
    build_federation_router,
    build_memories_router,
    build_ops_router,
    build_org_router,
    install_middlewares,
)
from .web_ui import PAGE

# Backward-compatible aliases for callers that imported the Web API's public
# classification sets before they moved to the shared schema module.
VALID_SCOPES = PUBLIC_MEMORY_SCOPES
VALID_TYPES = PUBLIC_MEMORY_TYPES

__all__ = [
    "AddMemoryRequest",
    "AgentRenameRequest",
    "AgentRequest",
    "FleetTriggerRequest",
    "LinkRequest",
    "MemberRequest",
    "NodeUpdateRequest",
    "OwnerReassignRequest",
    "PAGE",
    "PairingRedeemRequest",
    "PeerRequest",
    "ProjectRequest",
    "RecallFeedbackRequest",
    "ShareRequest",
    "TeamRenameRequest",
    "TeamRequest",
    "UpdateMemoryRequest",
    "VALID_SCOPES",
    "VALID_TYPES",
    "WEB_SECURITY_HEADERS",
    "WEB_SYNC_EXPORT_CHUNK_BYTES",
    "WEB_SYNC_IMPORT_MAX_BYTES",
    "WebContext",
    "_record_payload",
    "_search_result_payload",
    "create_app",
    "main",
]


def create_app(home: str | Path | None = None, *, token: str | None = None,
               readonly_token: str | None = None) -> FastAPI:
    client = MemoryClient(home=home, check_same_thread=False)
    lock = threading.Lock()
    try:
        if not client.store.list_agents():
            seed_id = os.getenv("AGENT_MEMORY_AGENT_ID") or client.node_name
            client.store.register_agent(seed_id, display_name=client.node_name,
                                        kind="custom")
    except Exception:  # noqa: BLE001 - seeding must never block startup
        pass
    api_token = token or os.getenv("AGENT_MEMORY_WEB_TOKEN") or load_token(home)
    ro_token = (readonly_token or os.getenv("AGENT_MEMORY_WEB_READONLY_TOKEN")
                or load_token(home, readonly=True))
    sync_token = os.getenv("AGENT_MEMORY_WEB_SYNC_TOKEN") or load_token(home, tier="sync")
    sync_secret = crypto.load_sync_secret(home)

    ctx = WebContext(
        client=client,
        lock=lock,
        home=home,
        sync_secret=sync_secret,
        api_token=api_token,
        ro_token=ro_token,
        sync_token=sync_token,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        client.close()

    app = FastAPI(title="AgentMemoryOS Web UI", lifespan=lifespan)
    install_middlewares(app, ctx)
    app.include_router(build_ops_router(ctx))
    app.include_router(build_org_router(ctx))
    app.include_router(build_memories_router(ctx))
    app.include_router(build_federation_router(ctx))

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(PAGE)

    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agent-memory-web", description="Run the AgentMemoryOS Web UI")
    parser.add_argument("--host", default=None, help="Bind host (default: instance.toml or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: instance.toml or 8000)")
    parser.add_argument("--home", default=None, help="Memory home directory; defaults to AGENT_MEMORY_HOME or ~/.agent-memory")
    parser.add_argument(
        "--token",
        default=None,
        help="Require this bearer token on all /api/ routes (also via AGENT_MEMORY_WEB_TOKEN)",
    )
    parser.add_argument(
        "--strict-port", action="store_true",
        help="Fail if the chosen port is in use instead of advancing to a free one",
    )
    args = parser.parse_args(argv)

    import uvicorn

    from .settings import find_available_port, load_instance_settings, port_is_free

    # Resolution order: CLI flag > <home>/instance.toml > built-in default.
    settings = load_instance_settings(args.home)
    host = args.host or settings.host
    preferred = args.port if args.port is not None else settings.port
    if args.strict_port:
        if not port_is_free(host, preferred):
            parser.error(f"port {preferred} on {host} is in use")
        port = preferred
    else:
        # Multiple instances on one machine: skip past taken ports automatically.
        port = find_available_port(host, preferred)
        if port != preferred:
            print(f"NOTE: port {preferred} was in use — bound to {port} instead.")

    if not (args.token or os.getenv("AGENT_MEMORY_WEB_TOKEN") or load_token(args.home)):
        print("NOTE: no API token configured — the console runs in open admin mode.")
        print("      Protect it with:  agent-memory token create")

    print(f"Agent Memory OS '{settings.node_name}' → http://{host}:{port}")
    # Record our pid + relaunch command so `agent-memory update` can restart the
    # console it owns without trusting ps output. Cleared on clean exit.
    import atexit

    from .pidfile import clear_web_pidfile, write_web_pidfile

    write_web_pidfile(args.home)
    atexit.register(clear_web_pidfile, args.home)
    uvicorn.run(create_app(home=args.home, token=args.token), host=host, port=port)


if __name__ == "__main__":
    main()

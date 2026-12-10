"""Security headers, bearer-token, and fleet Ed25519 auth middlewares."""

from __future__ import annotations

import hmac
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path

from ..constants import (
    WEB_FLEET_CONTENT_PREFIXES,
    WEB_FLEET_SIGNATURE_FRESHNESS_SECONDS,
    WEB_SECURITY_HEADERS,
)
from .models import WebContext


def install_middlewares(app: FastAPI, ctx: WebContext) -> None:
    """Attach security-header and opt-in auth middlewares to ``app``."""
    client = ctx.client
    lock = ctx.lock

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        for header_name, header_value in WEB_SECURITY_HEADERS:
            response.headers.setdefault(header_name, header_value)
        return response

    if ctx.api_token or ctx.ro_token or ctx.sync_token:
        safe_methods = {"GET", "HEAD", "OPTIONS"}

        def _authorizes(supplied: str, secret: str | None) -> bool:
            return bool(secret) and hmac.compare_digest(
                supplied.encode(), f"Bearer {secret}".encode()
            )

        def _sync_scoped(path: str, method: str) -> bool:
            if path == "/api/node" or path == "/api/sync/export":
                return method in safe_methods
            if path == "/api/sync/import":
                return method == "POST"
            if path == "/api/maintenance/update-run" and method == "POST":
                return os.getenv("AGENT_MEMORY_ALLOW_TEAM_UPDATE", "").lower() in ("1", "true", "yes")
            return False

        def _fleet_required_cap(path: str) -> str:
            if any(path.startswith(p) for p in WEB_FLEET_CONTENT_PREFIXES):
                return "read-private"
            return "manage"

        async def _fleet_authorizes(request: Request) -> tuple[bool, str, str]:
            from .. import crypto as _crypto

            key_id = request.headers.get("x-amos-fleet-key-id", "")
            timestamp = request.headers.get("x-amos-fleet-timestamp", "")
            nonce = request.headers.get("x-amos-fleet-nonce", "")
            signature = request.headers.get("x-amos-fleet-signature", "")
            if not (key_id and timestamp and nonce and signature):
                return False, key_id, "incomplete fleet signature headers"
            with lock:
                admin = client.store.get_fleet_admin(key_id)
            if admin is None:
                return False, key_id, "unknown or revoked fleet key"
            try:
                skew = abs(time.time() - int(timestamp))
            except ValueError:
                return False, key_id, "malformed timestamp"
            if skew > WEB_FLEET_SIGNATURE_FRESHNESS_SECONDS:
                return False, key_id, "signature expired"
            target = request.url.path + (
                f"?{request.url.query}" if request.url.query else ""
            )
            body = await request.body()
            message = _crypto.fleet_canonical_message(
                request.method, target, body, timestamp, nonce
            )
            if not _crypto.fleet_verify(admin["public_key"], message, signature):
                return False, key_id, "invalid signature"
            required = _fleet_required_cap(get_route_path(request.scope))
            if required not in admin["caps"]:
                return False, key_id, f"capability '{required}' not granted"
            with lock:
                if not client.store.consume_fleet_nonce(nonce):
                    return False, key_id, "replayed nonce"
                if request.method not in safe_methods or required == "read-private":
                    client.store.audit_fleet_op(f"{request.method} {target}", key_id)
            return True, key_id, ""

        @app.middleware("http")
        async def require_token(request: Request, call_next):
            route_path = get_route_path(request.scope)
            if route_path == "/api/pairing/redeem" and request.method == "POST":
                return await call_next(request)
            if route_path.startswith("/api/"):
                supplied = request.headers.get("authorization", "")
                full = _authorizes(supplied, ctx.api_token) if ctx.api_token else False
                ro = _authorizes(supplied, ctx.ro_token) if ctx.ro_token else False
                sync = _authorizes(supplied, ctx.sync_token) if ctx.sync_token else False
                allowed = (
                    full
                    or (ro and request.method in safe_methods)
                    or (sync and _sync_scoped(route_path, request.method))
                )
                fleet_reason = ""
                if not allowed and request.headers.get("x-amos-fleet-key-id"):
                    allowed, _fleet_key, fleet_reason = await _fleet_authorizes(request)
                if not allowed:
                    if fleet_reason:
                        detail, status = f"fleet signature refused: {fleet_reason}", 403
                    elif ro or sync:
                        detail, status = (
                            "this token is not authorized for this action",
                            403,
                        )
                    else:
                        detail, status = "unauthorized", 401
                    return JSONResponse({"detail": detail}, status_code=status)
            return await call_next(request)

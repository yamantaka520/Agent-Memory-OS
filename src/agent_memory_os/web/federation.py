"""Peer registry, pairing, fleet console proxy, and sync bundle routes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .. import crypto
from ..constants import WEB_SYNC_EXPORT_CHUNK_BYTES
from .models import (
    FleetTriggerRequest,
    PairingRedeemRequest,
    PeerRequest,
    WebContext,
)


def build_federation_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()
    client = ctx.client
    lock = ctx.lock
    home = ctx.home
    sync_secret = ctx.sync_secret

    @router.get("/api/peers")
    def peers_list() -> dict[str, Any]:
        with lock:
            return {"peers": client.store.list_peers()}

    @router.get("/api/fleet/status")
    def fleet_status_view() -> dict[str, Any]:
        """Aggregate fleet view — only meaningful on a console node (one that
        holds a fleet admin private key). Elsewhere returns configured=false
        with setup guidance instead of erroring, so the UI can explain."""
        from ..fleet import (FleetKeyMissing, assemble_status, console_snapshot,
                            load_console_key, probe_peers)

        try:
            keypair = load_console_key(home)
        except FleetKeyMissing as exc:
            return {"configured": False, "hint": str(exc)}
        # Local snapshot under the store lock; the (slow) network fan-out
        # runs outside it so the console stays responsive meanwhile.
        with lock:
            console, peers = console_snapshot(client, keypair)
        nodes = probe_peers(keypair, peers)
        return {"configured": True} | assemble_status(console, nodes)

    @router.post("/api/fleet/trigger")
    def fleet_trigger_view(request: FleetTriggerRequest) -> dict[str, Any]:
        """Run 'sync' or 'update' on every managed node (or one URL)."""
        from ..fleet import FleetKeyMissing, load_console_key, trigger_on

        try:
            keypair = load_console_key(home)
            with lock:
                peers = client.store.list_peers()
            results = trigger_on(keypair, peers, request.action,
                                 only_url=request.url or None)
        except (FleetKeyMissing, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"action": request.action, "results": results}

    @router.get("/api/fleet/browse")
    def fleet_browse(
        url: str = Query(min_length=1),
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        owner: str | None = None,
    ) -> dict[str, Any]:
        """Read memories LIVE from a managed node (console only).

        Private memories deliberately never sync to the console, so its local
        Browse cannot show them; this reads them off the owning node with a
        signed request instead. The target node enforces its own capability
        gate ('read-private') and records the read in ITS org audit — the
        node's owner always sees that the console looked.
        """
        from urllib.parse import quote, urlencode

        from ..fleet import FleetKeyMissing, load_console_key, signed_call

        try:
            keypair = load_console_key(home)
        except FleetKeyMissing as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        params = {"limit": str(limit), "offset": str(offset)}
        if owner:
            params["owner"] = owner
        target = "/api/memories?" + urlencode(params, quote_via=quote)
        status, body = signed_call(keypair, url, "GET", target)
        if status == 0:
            raise HTTPException(status_code=502, detail=f"node unreachable: {body}")
        if status != 200:
            detail = body.get("detail") if isinstance(body, dict) else str(body)[:200]
            raise HTTPException(status_code=status, detail=str(detail))
        return body if isinstance(body, dict) else {"memories": []}

    @router.api_route("/api/fleet/proxy",
                   methods=["GET", "POST", "PATCH", "DELETE"])
    async def fleet_proxy(request: Request) -> Response:
        """Console-side signed proxy: operate a managed node through THIS UI.

        Powers remote management mode — when the operator switches the console
        to a fleet identity, every tab's API call is forwarded to that node,
        signed with the console's fleet key. The target node stays the
        authority: it verifies the signature, enforces its manage/read-private
        grants, and audits every accepted call. Guard rails here: the target
        must be a REGISTERED peer (no open forwarder), only /api/ paths are
        forwardable, and fleet endpoints are excluded (no proxy recursion).
        """
        from ..fleet import FleetKeyMissing, load_console_key, signed_call

        url = request.query_params.get("url", "").strip().rstrip("/")
        target = request.query_params.get("path", "")
        if not url or not target:
            raise HTTPException(status_code=400, detail="url and path are required")
        if not target.startswith("/api/") or target.startswith("/api/fleet"):
            raise HTTPException(status_code=400,
                                detail="only non-fleet /api/ paths can be proxied")
        try:
            keypair = load_console_key(home)
        except FleetKeyMissing as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        with lock:
            peers = {str(p["url"]).rstrip("/") for p in client.store.list_peers()}
        if url not in peers:
            raise HTTPException(status_code=400,
                                detail="target is not a registered peer of this console")
        body = await request.body()
        try:
            request_payload = None if not body else json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise HTTPException(
                status_code=400, detail="request body must be valid UTF-8 JSON",
            ) from exc
        status, payload = signed_call(
            keypair, url, request.method, target,
            payload=request_payload,
        )
        if status == 0:
            raise HTTPException(status_code=502, detail=f"node unreachable: {payload}")
        return JSONResponse(
            content=payload if isinstance(payload, (dict, list)) else {"detail": str(payload)[:400]},
            status_code=status,
        )

    @router.get("/api/peers/status")
    def peers_status() -> dict[str, Any]:
        """Probe every registered peer's /healthz concurrently and report
        liveness. Powers the console's connection dot (green ok / orange
        degraded / red unreachable). Separate from /api/peers so the peer list
        renders instantly while these network probes fill in."""
        from concurrent.futures import ThreadPoolExecutor
        from ..discovery import probe_node

        with lock:
            peers = client.store.list_peers()
        if not peers:
            return {"statuses": []}

        def _probe(peer: dict) -> dict:
            p = probe_node(peer["url"])
            return {
                "url": peer["url"],
                "name": peer.get("name") or "",
                "node_name": p.node_name,
                "reachable": p.reachable,
                "is_amos": p.is_amos,
                "status": p.status,
                "integrity": p.integrity,
                "version": p.extras.get("version", ""),
                "detail": p.detail,
            }

        with ThreadPoolExecutor(max_workers=min(8, len(peers))) as pool:
            statuses = list(pool.map(_probe, peers))
        return {"statuses": statuses}

    @router.post("/api/peers")
    def peers_add(request: PeerRequest) -> dict[str, Any]:
        # Auto-fill the peer's friendly name from its advertised node identity
        # (outside the lock — it's a network call) unless one was given.
        name = request.name.strip()
        if not name:
            from ..sync import fetch_peer_node_name

            name = fetch_peer_node_name(request.url, token=request.token)
        with lock:
            try:
                return client.store.add_peer(
                    request.url, token=request.token, policy=request.policy, name=name
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/pairing/redeem")
    def pairing_redeem(request: PairingRedeemRequest) -> dict[str, Any]:
        """Redeem a one-time team-join invite (see pairing.py).

        Deliberately exempt from bearer-token auth: the single-use code is
        the credential, and the request/response bodies are encrypted under
        it. All failures collapse to one opaque 403 so probing cannot
        distinguish unknown, expired, and used codes.
        """
        from .. import pairing

        with lock:
            try:
                payload = pairing.redeem_invite(
                    client, request.envelope, request.code,
                    home=home, self_node_name=client.node_name,
                    self_agent_id=os.getenv("AGENT_MEMORY_AGENT_ID") or client.node_name,
                )
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="pairing refused") from exc
        # Redemption may have MINTED this node's first sync token; the auth
        # middleware captured `sync_token` at startup, so rebind it now or the
        # joiner's very first sync gets 401 until the console restarts.
        minted = str(payload.get("sync_token") or "")
        if minted and not ctx.sync_token:
            ctx.sync_token = minted
        return {"envelope": pairing.encrypt_payload(payload, request.code)}

    @router.delete("/api/peers")
    def peers_remove(url: str = Query(min_length=1)) -> dict[str, Any]:
        with lock:
            removed = client.store.remove_peer(url)
        if not removed:
            raise HTTPException(status_code=404, detail=f"peer not registered: {url}")
        return {"removed": url}

    @router.post("/api/sync/run")
    def sync_run() -> dict[str, Any]:
        from ..sync import sync_all_peers

        # Pass the lock instead of holding it: DB access is serialized, but a
        # slow/unreachable peer's HTTP round-trip never freezes other requests.
        return {"results": sync_all_peers(client, lock=lock)}

    @router.get("/api/sync/export")
    def sync_export(since: str | None = None) -> Any:
        """Stream this host's memory bundle (peer pull / browser download).

        Private (`visibility=[]`) memories are never served here: the endpoint
        cannot authenticate which peer is pulling, so it always exports at
        'shared' scope. Full replication of private memory happens only over
        the authenticated push leg (POST /api/sync/import) between own nodes.
        """
        import tempfile

        from ..sync import export_bundle

        with tempfile.NamedTemporaryFile(
            "w+", suffix=".jsonl", delete=False, encoding="utf-8"
        ) as handle:
            tmp_path = Path(handle.name)
        try:
            with lock:
                export_bundle(
                    client.store, tmp_path, since=since or None,
                    include_private=False, node_name=client.node_name,
                )
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        headers = {"Content-Disposition": 'attachment; filename="agent-memory-bundle.jsonl"'}
        # Encrypt the bundle for the wire when a mesh key is configured. The
        # AMOSENC1 envelope is self-describing, so a peer with the same key
        # auto-detects and decrypts it (see crypto.py).
        if sync_secret:
            from fastapi.responses import PlainTextResponse
            try:
                body = tmp_path.read_text(encoding="utf-8")
            finally:
                tmp_path.unlink(missing_ok=True)
            body = crypto.encrypt_bundle(body, sync_secret)
            return PlainTextResponse(
                body,
                media_type="application/x-ndjson",
                headers=headers,
            )

        def _stream_bundle():
            try:
                with tmp_path.open("rb") as reader:
                    while True:
                        chunk = reader.read(WEB_SYNC_EXPORT_CHUNK_BYTES)
                        if not chunk:
                            break
                        yield chunk
            finally:
                tmp_path.unlink(missing_ok=True)

        return StreamingResponse(
            _stream_bundle(),
            media_type="application/x-ndjson",
            headers=headers,
        )

    @router.post("/api/sync/import")
    async def sync_import(request: Request) -> dict[str, Any]:
        """Accept a bundle body (peer push / browser upload) and merge it.

        A pushed bundle is anonymous under the single shared token — we cannot
        attribute it to a policy-scoped peer — so it is merged UNTRUSTED and may
        NOT mutate org structure (`org_scope=None`): membership/ACL definitions
        converge only via authenticated pull from a peer of known policy. This
        closes the forge-membership / griefing vector on the push leg.
        """
        import tempfile

        from ..sync import import_bundle

        from .. import web_app as _web_app

        max_bytes = _web_app.WEB_SYNC_IMPORT_MAX_BYTES
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"sync bundle exceeds maximum size of {max_bytes} bytes",
                    )
            except ValueError:
                pass
        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"sync bundle exceeds maximum size of {max_bytes} bytes",
                )
            chunks.append(chunk)
        try:
            body = b"".join(chunks).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=400,
                detail="sync bundle must be valid UTF-8",
            ) from exc
        # Decrypt an encrypted push if we share the mesh key; reject one we
        # cannot open rather than merging ciphertext as if it were memory.
        if crypto.is_encrypted(body):
            if not sync_secret:
                raise HTTPException(
                    status_code=400,
                    detail="received an encrypted bundle but this node has no "
                           "AGENT_MEMORY_SYNC_KEY configured",
                )
            try:
                body = crypto.decrypt_bundle(body, sync_secret)
            except crypto.SyncCryptoError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        with lock:
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8", newline="\n") as handle:
                handle.write(body)
            try:
                stats = import_bundle(
                    client.store, handle.name, trusted=False, org_scope=None,
                )
            except ValueError as exc:
                # import_bundle rolled back before raising. Let the console
                # distinguish that confirmed outcome from a lost response.
                raise HTTPException(
                    status_code=400, detail=str(exc),
                    headers={"X-AMOS-Import-Outcome": "rolled-back"},
                ) from exc
            finally:
                Path(handle.name).unlink(missing_ok=True)
        return stats

    return router

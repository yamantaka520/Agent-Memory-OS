"""Tests for Web API security headers, sync import bounds, and streaming export."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_memory_os import MemoryClient
from agent_memory_os import crypto
from agent_memory_os import web_app
from agent_memory_os.web_app import create_app


def test_security_headers_present_with_and_without_auth(tmp_path):
    for token in (None, "SECRET"):
        home = tmp_path / ("auth" if token else "noauth")
        with TestClient(create_app(home=home, token=token)) as web:
            root = web.get("/")
            assert root.status_code == 200
            assert root.headers["X-Content-Type-Options"] == "nosniff"
            assert root.headers["X-Frame-Options"] == "DENY"
            assert root.headers["Referrer-Policy"] == "no-referrer"
            csp = root.headers["Content-Security-Policy"]
            assert "default-src 'self'" in csp
            assert "frame-ancestors 'none'" in csp

            headers = {"Authorization": f"Bearer {token}"} if token else {}
            api_resp = web.get("/api/stats", headers=headers)
            assert api_resp.status_code == 200
            assert api_resp.headers["X-Content-Type-Options"] == "nosniff"
            assert api_resp.headers["X-Frame-Options"] == "DENY"


def test_sync_import_invalid_utf8_returns_400_not_500(tmp_path):
    with TestClient(create_app(home=tmp_path, token="FULL")) as web:
        resp = web.post(
            "/api/sync/import",
            headers={"Authorization": "Bearer FULL"},
            content=b"\xff\xfe\x00invalid-utf8",
        )
        assert resp.status_code == 400
        assert "UTF-8" in resp.json()["detail"]


def test_sync_import_malformed_json_returns_400_with_rollback_header(tmp_path):
    with TestClient(create_app(home=tmp_path, token="FULL")) as web:
        resp = web.post(
            "/api/sync/import",
            headers={"Authorization": "Bearer FULL"},
            content='{"kind": "bundle", "version": 3}\n{not-json\n',
        )
        assert resp.status_code == 400
        assert resp.headers.get("X-AMOS-Import-Outcome") == "rolled-back"


def test_sync_import_rejects_oversized_payload_with_413(tmp_path, monkeypatch):
    monkeypatch.setattr(web_app, "WEB_SYNC_IMPORT_MAX_BYTES", 128)
    with TestClient(create_app(home=tmp_path, token="FULL")) as web:
        headers = {"Authorization": "Bearer FULL"}
        oversized = b"x" * 200
        resp = web.post("/api/sync/import", headers=headers, content=oversized)
        assert resp.status_code == 413
        assert "128" in resp.json()["detail"]

        # Also enforce the bound when Content-Length is omitted (chunked stream).
        def _chunks():
            yield b"a" * 70
            yield b"b" * 70

        streamed = web.post("/api/sync/import", headers=headers, content=_chunks())
        assert streamed.status_code == 413


def test_sync_export_streams_unencrypted_and_encrypts_when_key_set(tmp_path, monkeypatch):
    src_home = tmp_path / "plain"
    c = MemoryClient(home=src_home)
    c.add("Shared streaming note", owner="alice", visibility=["global"])
    c.add("Secret private note", owner="alice", visibility=[])
    c.close()

    with TestClient(create_app(home=src_home, token="FULL")) as web:
        resp = web.get("/api/sync/export", headers={"Authorization": "Bearer FULL"})
        assert resp.status_code == 200
        assert "Shared streaming note" in resp.text
        assert "Secret private note" not in resp.text
        assert "agent-memory-bundle.jsonl" in resp.headers["Content-Disposition"]

    secret = crypto.generate_secret()
    monkeypatch.setenv("AGENT_MEMORY_SYNC_KEY", secret)
    with TestClient(create_app(home=src_home, token="FULL")) as web:
        enc = web.get("/api/sync/export", headers={"Authorization": "Bearer FULL"})
        assert enc.status_code == 200
        assert crypto.is_encrypted(enc.text)
        plain = crypto.decrypt_bundle(enc.text, secret)
        assert "Shared streaming note" in plain


def test_web_ui_static_assets_assemble_cleanly_and_pass_js_syntax_check():
    import shutil
    import subprocess
    import tempfile
    from importlib import resources
    from pathlib import Path

    from agent_memory_os.constants import (
        WEB_UI_GRAPH_SETTLE_FRAME_THRESHOLD,
        WEB_UI_TOAST_DURATION_MILLISECONDS,
    )
    from agent_memory_os.web_ui import PAGE

    static = resources.files("agent_memory_os.static")
    js_raw = (static / "console.js").read_text(encoding="utf-8")
    assert "__AMOS_" not in PAGE
    assert "<!doctype html>" in PAGE

    node = shutil.which("node")
    if node is not None:
        rendered_js = (
            js_raw.replace("__AMOS_TOAST_DURATION_MILLISECONDS__", str(WEB_UI_TOAST_DURATION_MILLISECONDS))
            .replace("__AMOS_GRAPH_SETTLE_FRAME_THRESHOLD__", str(WEB_UI_GRAPH_SETTLE_FRAME_THRESHOLD))
        )
        with tempfile.TemporaryDirectory() as tmp:
            js_file = Path(tmp) / "console.js"
            js_file.write_text(rendered_js, encoding="utf-8")
            proc = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True)
            assert proc.returncode == 0, proc.stderr


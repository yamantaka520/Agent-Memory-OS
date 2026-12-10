# Current Project Status — AgentMemoryOS

> **Historical snapshot (2026-06-17, v0.1.0 era).** Retained for governance audit history only — not current runtime or repository state. See `pyproject.toml`, `CHANGELOG.md`, and `docs/ROADMAP.md`.

Last updated: 2026-06-17 21:17:01 CST (+0800)

## Repository facts

- Project root: `/mnt/nas/Hermes-Gitlab/agent-memory-os`
- GitLab remote: `git@gitlab.com:hermes-agent-bastet/agent-memory-os.git`
- Active branch: `feat/pr3-turbovec-provider`
- Upstream: `origin/feat/pr3-turbovec-provider`
- Current HEAD: `b9c26be`
- `main` / `origin/main`: `4c2eb2b`
- Observed Git tags: `v0.1.0-stable`
- Python package version: `0.1.0` in `pyproject.toml`

## Operational status

- Status: running
- Runtime posture: development / validation only
- Hermes production/default backend: blocked; not approved
- Turbovec semantic sidecar: optional, disabled by default, shadow/benchmark evidence only
- Source of truth: SQLite / durable records remain authoritative; semantic/vector IDs are candidate IDs only and must rejoin through SQLite with ACL and expiry checks

## Documentation entry points

Read these before any task:

1. `PROJECT_STATUS.md`
2. `PROGRESS.md`
3. `README.md`
4. `SPEC.md`
5. `docs/HISTORY.md`
6. `docs/hermes-activation-gates.md`
7. `docs/adr/ADR-0001-turbovec-semantic-sidecar-positioning.md`
8. Relevant plan/review/evidence file under `docs/`

## Current known drift corrected by this governance pass

- README previously described `v0.3-awakened` as a release tag; current git evidence only shows `v0.1.0-stable`.
- `PROJECT_STATUS.md` previously described v0.3 as physically deployed on `main`; the status now distinguishes actual package/tag/branch evidence from validation/roadmap language.

## Latest verified work

- completed — Web UI openability path exists through FastAPI root page and JSON smoke endpoints.
  - Evidence: `src/agent_memory_os/web_app.py`, `tests/test_web_app.py`, `pyproject.toml` script `agent-memory-web`, README Web UI instructions.
  - Verification: `PYTHONPATH=src python3 -m pytest -q` → `73 passed`; manual HTTP smoke on `127.0.0.1:8765` with local-disk home `/home/hermes/.agent-memory-os-web` returned `200` for `/`, `/health`, `/api/stats`, `POST /api/memories`, `/api/search`.
  - Runtime note: NAS-backed `/mnt/nas/.../data` reproduced SQLite FTS5 `database is locked`; use local disk for live DB files.

## Acceptance boundary for future completion claims

A future task may be marked `completed` only when it includes at least one concrete evidence item:

- Git diff / commit / tag / branch evidence
- Test command and result
- Artifact path
- Review note under `docs/reviews/`
- Updated source-of-truth doc with matching timestamp

A task must be marked `blocked` when it depends on missing credentials, missing release decision, missing human approval, incomplete activation evidence, or production-scope authorization.

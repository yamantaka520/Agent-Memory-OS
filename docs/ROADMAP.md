# AgentMemoryOS Roadmap

Last updated: 2026-12-10

Governance rules:

1. A milestone is "done" only when its features are merged, tested, and
   evidenced in this repository. Current package version and release history
   live in `pyproject.toml`, `CHANGELOG.md`, and Git tags (legacy
   `PROJECT_STATUS.md` / `PROGRESS.md` files are retained as historical
   snapshots only).
2. **Web console parity is part of Done**: every engine feature that changes
   what users can inspect or control (new memory fields, new operations, new
   retrieval behavior) ships with matching Web UI support in the same
   milestone — the console must never lag the engine.

## Unreleased (post-1.10.1)

- **Inspectable federation outcomes (PR #27)**: persistent latest bundle-import
  and mesh-sync results in the Federation panel with per-peer details, named
  counts, and `X-AMOS-Import-Outcome: rolled-back` confirmation on failed
  imports.
- **Web API & CI hardening**: HTTP security headers (`X-Content-Type-Options`,
  `X-Frame-Options`, `Referrer-Policy`, `Content-Security-Policy`), bounded
  streaming body checks (HTTP 413 / 400 UTF-8 handling) on `/api/sync/import`,
  off-lock streaming on `/api/sync/export`, Ruff static checks in CI, and MCP
  extra coverage in the release workflow.

## Shipped — v1.10.x (temporal recall & hardening)

- **v1.10.1 (2026-09-22)**: console membership routes invalidate recall cache
  immediately; mounted peer path prefixes included in signed fleet targets;
  fleet-proxy body decoding errors return HTTP 400; operational constants
  centralized in `constants.py` and Web UI logo isolated in `assets.py`.
- **v1.10.0 (2026-09-17)**: time-windowed `search` (`--since`/`--until`,
  `--time-field`) applied across every retrieval track; anchored `timeline`
  recall across SDK/CLI/API/MCP; requester-aware ACL hard gate added to
  `resonance_search` (#20).

## Shipped — v1.9.x (team rename & mounted-prefix security)

- **v1.9.1 (2026-09-17, security release)**: auth middleware classifies router
  effective paths (`get_route_path`) so mounted path prefixes cannot bypass
  bearer/fleet gates (#17); direct/list/graph reads refresh cached team
  membership on cross-connection revocations (#16).
- **v1.9.0 (2026-08-19)**: transactional `team rename` in CLI and console;
  `agy` first-class agent kind; authoritative `agents.teams` mirror rebuild.

## Shipped — v1.8.x (remote fleet console, systemd self-update & MCP v2)

- **v1.8.2 (2026-08-07)**: Hermes & MCP worker-thread SQLite handoff safety;
  MCP Python SDK v2 (`MCPServer`) support with v1 source-checkout fallback;
  self-update relaunch log visibility in console.
- **v1.8.1 (2026-07-28)**: in-process systemd-safe self-update path.
- **v1.8.0 (2026-07-25)**: remote management mode via signed `/api/fleet/proxy`
  when switching "Acting as" to a managed node's identity; whitelisted console
  log viewer (`Tools -> Logs`).

## Shipped — v1.0.0

- SQLite + FTS5 source of truth; requester-aware ACL and expiry hard gates
- Truth arbitration, context budget packs with auditable decisions
- Memory association layer: authoritative `memory_links`, resonance recall
  (ACL-safe traversal), link decay, hub damping, supersedes demotion
- Recall loop: Hebbian reinforcement, negative feedback, auto-reinforce packs
- Per-agent `RecallProfile` personas (persisted, auto-applied)
- Write-side consolidation (duplicate merge + concept synthesis)
- turbovec semantic candidate sidecar (validation-gated, disposable)
- Web console: dashboard, search/browse/edit, association graph, tools,
  bearer-token auth; MCP server (9 tools); token/doctor/backup CLI
- CI (3 Python versions) and Trusted-Publishing release workflow
- First-class teams & projects with membership; federated org structure that
  converges across nodes with an enforced per-peer trust scope
- Revocation that propagates over sync (independent ACL clock); untrusted peers
  cannot escalate visibility
- Observability: `/healthz`, `/metrics` (Prometheus), doctor stale-process check
- Operability: `agent-memory update` self-updater, `service restart`,
  `backup --keep`, read-only web token, one-click ops maintenance
- Web console parity: teams tab, token-usage cards, version badge, self-update
  button, membership-audit viewer, graph filter; 5 UI locales
- Multi-instance (instance.toml, auto-port, node names); Docker + Docker Hub image
- MCP server (11 tools) with per-agent identity

## Shipped — v1.1 (secure federation transport)

- **Sync token tier** (`token create --sync`, prefix `amos_sync_`): a
  federation-only bearer token that authorizes just `/api/node` +
  `/api/sync/*` — hand this to a peer instead of the admin token.
- **Encrypted sync transport**: shared mesh key (`AGENT_MEMORY_SYNC_KEY` /
  `agent-memory sync genkey`) encrypts bundle content app-layer (Fernet), so
  content stays confidential even over plain HTTP or a TLS-terminating proxy;
  the key never crosses the wire. `secure-sync` extra (folded into `full`).
- **Explicit TLS verification** for `https://` peer URLs.
- `agent-memory-mcp` console entry point (zero-install `uvx` runs; MCP-directory
  listings such as Smithery).

## Shipped — v1.7 (requester-scoped memory state — community #4 #5)

- MCP identity now governs mutation and per-session state: ownership-gated
  update/link/feedback/consolidate, per-identity snapshots + delivery log
  (migrations 18–20), legacy-context sentinel with console Classify flow,
  write-strict/read-lenient validation, instant-based expiry. Four security
  holes closed. Honest service-install failures.

## Shipped — v1.6 (fleet console)

- **Central management without central authority**: any node with a fleet key
  (`fleet keygen`) consoles every node that granted it (`fleet grant`), over
  per-request Ed25519 signatures (method+path+query+body+timestamp+nonce;
  durable nonce replay guard; ±120 s freshness). Grants are local-CLI-only
  (no sync channel — tested), capability-split (`manage` vs `read-private`),
  audited on the target node, revocable per node instantly.
- **Fleet tab (WebUI) + `fleet status|sync|update` (CLI)**: version matrix
  with drift warning, per-node health/memories/owners, per-node and
  fleet-wide sync/update. `GET /api/fleet/status`, `POST /api/fleet/trigger`.

## Shipped — v1.5 (ownership tooling)

- **Owner tools** across CLI, Web console, and API: `owner list` surfaces every
  owner on the host (live/archived counts; hidden-from-current-"Acting as"
  hint), `owner reassign` merges one owner's memories into another (merge-capable
  — the target may already exist, the gap `agent rename` refuses to fill), and
  `owner delete` routes through the existing right-to-forget purge. New API
  `GET /api/owners` + `POST /api/owners/reassign`; console **Ownership** panel
  with per-owner Reassign/Delete, translated across all five locales.

## Shipped — v1.4 (identity & fleet operability)

- `agent rename` full-migration; node display names refresh over sync; default
  node names include the account; WebUI/API node rename; member picker
  free-text + seeding; `path install`; `update --team` (opt-in) + version in
  `/healthz`; docs/DEPLOYMENT.md topologies.

## Shipped — v1.3 (multi-account hosts)

- **`status`** — host service state + live per-peer detail; **`neighbors`** —
  same-host node discovery over unauthenticated `/healthz` (find ≠ join).
- **Pairing**: `team invite <team>` one-time codes → `join <code> --url …`
  swaps sync-scoped tokens both ways, team-scoped peers, mesh-key install,
  first sync. Redeem endpoint is code-authenticated and payload-encrypted.
- **Windows per-account task names** (machine-global namespace) and
  **`service install` port persistence** into instance.toml.

## Shipped — v1.2 (Hermes Agent native memory provider)

- **hermes-agent MemoryProvider plugin**: per-turn ACL-filtered recall
  injection, `amos_search|add|share` tools with team/project sharing,
  idempotent MEMORY.md mirroring, subagent-delegation capture, read-only
  cron/subagent contexts, `hermes backup` coverage. Profiles map to ACL
  identities (`hermes-<profile>`); verified on the official Docker image
  back to hermes-agent v0.12.
- **`agent-memory hermes install|uninstall`**: materializes the provider
  shim under `$HERMES_HOME/plugins/` so `hermes memory setup|status` can
  discover it (Hermes only scans plugin directories, not pip entry points).

## v0.3 — Robust persistent memory (shipped)

Goal: a memory you can trust with years of an agent's life.

1. **Durability operations** — `agent-memory backup/restore` (shipped),
   scheduled snapshot rotation, integrity check command
   (`PRAGMA integrity_check` + row-count/id invariants).
2. **Schema migrations** — versioned migration table and forward-only
   migration runner, replacing ad-hoc `ALTER TABLE` checks; downgrade
   verification stays a release gate.
3. **Embedding pipeline** — optional background indexer that keeps a turbovec
   index in sync with the memories table (pluggable embedder), so semantic
   recall works out of the box instead of requiring hand-wired vectors.
4. **Retention policies** — per-scope/type archival rules: expired and
   decayed-out memories move to a cold archive table (excluded from recall,
   restorable) instead of deletion-only lifecycle.
5. **Hermes activation evidence** — shadow comparison logs, golden recall at
   target, importer idempotency; gates in `PROJECT_STATUS.md`.

## v0.4 — Dynamic context orchestration (shipped)

Goal: the memory system decides *what enters the context window, when* —
not just what exists.

1. **Session working memory** — SHIPPED: `ContextSnapshot` offload/reload
   with MCP tools, snapshot rotation in retention (keep newest 5 per
   session), and `snapshot_diff()` / `memory_snapshot_diff` reporting what
   changed between the two most recent snapshots.
2. **Budget-aware orchestration** — SHIPPED: `orchestrate_context()` splits
   the token budget across session / bedrock / warnings / procedures / task
   buckets with surplus flowing to task recall; exposed via SDK, MCP
   (`memory_orchestrate_context`), `GET /api/orchestrate`, and the console.
3. **Proactive recall** — SHIPPED: warnings and procedures surface via
   dedicated buckets with importance-ranked top-up even when the task
   wording never matches them; task-type detection (risk / how-to terms)
   shifts bucket budgets and is reported as `emphasis`.
4. **Mid-task recall loop** — SHIPPED (first form): with a `session_id`,
   repeated orchestrate calls exclude memories already delivered this
   session (bedrock constants exempt), logged in `session_recall_log`.
5. **Resonance maturation** — SHIPPED (pluggable): graph-quality metrics
   live on the dashboard; `consolidate(derive_links=True)` runs the ERA
   heuristic automatically, and `consolidate(link_extractor=fn)` is the
   documented plug point for LLM-backed triplet extraction.

## v0.5 — Memory federation & adaptive forgetting (shipped)

1. **Cross-agent memory negotiation** — SHIPPED (first form): owner-only
   `share_memory` / `revoke_share` grants (agent or team), de-identified
   copies with the owner's name scrubbed, and a per-memory audit trail
   (`memory_audit`, migration 5). Console cards gain a Share action.
2. **Federated sync** — SHIPPED: file bundles (`sync export/import`) AND
   online peer transport (`sync pull/push <peer-url> [--peer-token]`) over
   `GET/POST /api/sync/export|import`, all sharing the same deterministic
   merge rules; console gains a Federation card (bundle download / upload).
3. **Telemetry-tuned forgetting** — SHIPPED (first form): helpful/unhelpful
   recall feedback is counted per memory (migration 6) and retention
   recomputes decay half-lives idempotently — proven-helpful memories forget
   slower (up to 4x base), misleading ones faster (down to 0.5x).

## v0.6 — Mesh federation & extraction plumbing (shipped)

1. **Peer registry & mesh sync** — SHIPPED: per-home `sync_peers` registry
   (migration 7), `agent-memory peers add|remove|list`, `sync auto`
   converging bidirectionally with every peer (per-peer failure isolation,
   outcome recorded per peer), `/api/peers` + `/api/sync/run`, and console
   peer management with "Sync mesh now".
2. **LLM link extraction helper** — SHIPPED: `make_llm_link_extractor(fn)`
   wraps any completion callable into a consolidation link extractor with
   defensive JSON parsing (bad output degrades to zero links).

## v0.7 — Multi-agent collaboration (shipped)

1. **Agent registry** — SHIPPED (migration 8): agents are first-class
   entities (id, kind: claude-code/codex/openclaw/hermes/agy/custom, teams,
   last-seen), managed in the console's Agents tab and `/api/agents`.
2. **Team auto-resolution ACL** — SHIPPED: the ACL hard gate resolves a
   requester's registered teams automatically; project memory
   (`team:<project>` grants) is visible to every fleet member with no
   per-call team wiring, and membership changes apply immediately.
3. **Per-agent MCP identity** — SHIPPED: `AGENT_MEMORY_AGENT_ID` in each
   MCP server env; adds default owner, requester identity, and last-seen.
4. **Project-scoped sync** — SHIPPED: `sync export --team <project>`
   bundles one team's memories, boundary-safe links, and member profiles.

## Later / next

- **Authenticated enrolled-owner federation**: support cryptographically
  authenticated, explicitly granted owner snapshot sync (with local origin
  pinning and legacy downgrade guards) so enrolled multi-node owners can
  exchange team-scoped memories without weakening anonymous anti-impersonation.
- **Core modularization**: decompose monolithic `db.py`, `web_app.py`,
  `cli.py`, and `web_ui.py` into focused domain modules and static console
  assets while preserving the zero-build packaging and public Python API.
- **Revocation & expiry end-to-end regression suite** (community #28):
  deterministic multi-resident fixtures proving context-pack revocation,
  expiry exclusion, and explicit provenance over recency alone.
- **Cross-store interchange & optional audit guidance** (community #29):
  documented schema-mapping adapter for importing/exporting external memory
  records (e.g. lessons -> `procedure`/`note` with origin tracking) and clear
  boundaries for caller-side delivery receipts vs. optional audit logging.

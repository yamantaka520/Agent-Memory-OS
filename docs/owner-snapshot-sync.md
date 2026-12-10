# Registered-owner federation: authenticated exact-ID snapshot lane

This document describes the opt-in signed exact-ID snapshot lane (`python -m agent_memory_os.owner_sync`) for exchanging team-scoped memories authored by owners who are already registered on both nodes.

This is an explicit opt-in CLI/file lane, **not** a silent change to `sync auto`. Existing anonymous HTTP and JSONL bundle imports retain their fail-closed registered-owner anti-impersonation check, and there is no blanket `trusted=True` fallback.

## Problem addressed

When two nodes pair or synchronize team memberships, both nodes register the peer's agents in their local `agents` table. During `sync.import_bundle(trusted=False)`, `local_agents` is derived from every registered agent — so `_merge_memory` rejects any new memory whose `owner` is already registered locally. Without cryptographic owner authentication, a genuine remote owner and a forged owner claim are indistinguishable.

A shared bearer token, mesh Fernet key, bundle `node_name`, URL/display label, or `source.synced_from` field cannot authorize an owner claim. Removing the registered-owner guard, enabling `trusted=True` broadly, or widening private visibility are all unsafe workarounds.

## Narrow authenticated protocol

`python -m agent_memory_os.owner_sync` provides `keygen`, `grant`, `export`, and `import`. It reuses the existing Ed25519 primitive with a dedicated domain separator, completely separate from fleet-admin keys and permissions — always generate a dedicated keypair for owner snapshots.

- **Local pinned grants (mode `0600`)**: A grant file pins a full SHA-256 public-key fingerprint to exactly one `owner`, one `team`, and the recipient's own key fingerprint. Provisioned out-of-band by the operator; no TOFU, incoming key adoption, shared-secret authority, or anonymous fallback. Deleting the grant immediately blocks future imports. Key and grant files must be owned by the invoking UID and private (`0600`).
- **Canonical signed payload**: The domain-separated Ed25519 signature covers protocol version, sender fingerprint, recipient fingerprint, owner, team, `issued_at`, and every record field. `issued_at` must be within 300 seconds of current time. Envelopes accept 1–100 distinct explicit memory IDs (max 1 MiB); no wildcard or whole-store export.
- **Strict visibility & schema gate**: Every exported/imported record must carry exact memory columns and visibility strictly equal to `["team:<granted-team>"]`. Private, global, other-team, or additional agent grants and malformed/future clocks are rejected before merge.
- **Verify-first, atomic merge**: Verification runs before opening the target SQLite home. `import` defaults to dry-run (verify + rollback); `--apply` is required to persist. Under `BEGIN IMMEDIATE`, existing IDs must match both owner and exact team ACL (no re-owning, re-sharing of a local revoke, or silent key rotation via a replacement grant). Any conflict rolls back the entire batch. Existing LWW/tombstone/ACL checks still run with `trusted=False`; only the authenticated owner is exempted from the registered-agent collision.
- **Local origin pinning & downgrade guard**: An additive local `owner_snapshot_origins` table (never exported in bundles) pins delivered memory IDs to `(sender, owner, team)`. Legacy untrusted `import_bundle` refuses unsigned overwrites/re-ownership, tombstones, and links touching protected IDs, as well as recall-profile overwrites for protected owners (`origin_records_rejected`). Explicit `trusted=True` local/admin imports remain privileged.

## Deliberate boundaries

- No scheduler, automatic mesh replication, HTTP signed endpoint, peer-policy rewrite, team-membership mutation, or credential copying.
- No link, profile, org, or tombstone transport inside signed snapshots; no private-memory transfer, ACL widening, rename/reassign, or automatic key rotation.
- Duplicate snapshot delivery is idempotent under LWW — older snapshots cannot defeat a newer local edit or local revocation.
- Signing provides integrity and origin authentication, **not** encryption. Transfer snapshot files over a confidential channel (e.g. SSH) and keep mode `0600`.
- Ordinary `sync auto` remains unchanged and still cannot originate enrolled-owner records.

## Mixed-version deployment gate

Do **not** apply signed snapshots to a database while an older Web/MCP/worker process without the `owner_snapshot_origins` guard in `sync.py` can still write to that same database: older importers do not honor `owner_snapshot_origins` and could overwrite or tombstone signed rows. Upgrade or quiesce every importer touching that recipient DB before applying the first signed snapshot, and keep the guard in place if rolling back higher-level features.

## Usage example

```bash
# 1. Generate separate per-node Ed25519 keys (mode 0600)
python -m agent_memory_os.owner_sync keygen --key ~/.agent-memory/owner-sync.key

# 2. On the recipient node, pin the sender's public key to one owner + team
python -m agent_memory_os.owner_sync grant \
  --out ~/.agent-memory/grants/alice-alpha.json \
  --public-key <sender-public-key-b64> \
  --owner alice \
  --team alpha \
  --recipient <recipient-full-sha256-fingerprint>

# 3. On the source node, export explicit memory ID(s)
python -m agent_memory_os.owner_sync export \
  --home ~/.agent-memory \
  --key ~/.agent-memory/owner-sync.key \
  --recipient <recipient-full-sha256-fingerprint> \
  --owner alice \
  --team alpha \
  --id mem_example_1 \
  --out /tmp/alice-snapshot.json

# 4. On the recipient node, verify (dry-run default), then apply
python -m agent_memory_os.owner_sync import \
  --home ~/.agent-memory \
  --key ~/.agent-memory/owner-sync.key \
  --grant ~/.agent-memory/grants/alice-alpha.json \
  --snapshot /tmp/alice-snapshot.json

python -m agent_memory_os.owner_sync import \
  --home ~/.agent-memory \
  --key ~/.agent-memory/owner-sync.key \
  --grant ~/.agent-memory/grants/alice-alpha.json \
  --snapshot /tmp/alice-snapshot.json \
  --apply
```

## Isolated verification

```bash
pytest tests/test_owner_sync.py -ra
```

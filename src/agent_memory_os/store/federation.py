"""Peer registry, pairing invites, and fleet admin storage methods."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Sequence

from ..constants import (
    FLEET_NONCE_RETENTION_SECONDS,
    PAIRING_INVITE_TTL_SECONDS,
)

from ..schema import utc_now
from ._helpers import _is_local_url


class FederationMixin:
    PEER_POLICIES = {"full", "shared"}  # plus dynamic "team:<id>" / "project:<id>"

    @classmethod
    def _validate_peer_policy(cls, policy: str) -> str:
        policy = (policy or "").strip()
        scoped = (
            (policy.startswith("team:") or policy.startswith("project:"))
            and len(policy.split(":", 1)[1]) > 0
        )
        if policy in cls.PEER_POLICIES or scoped:
            return policy
        raise ValueError(
            "peer policy must be 'full', 'shared', 'team:<id>', or 'project:<id>' "
            f"(got {policy!r})"
        )

    def add_peer(
        self, url: str, *, token: str | None = None, policy: str = "shared",
        name: str = "",
    ) -> dict[str, object]:
        """Register a sync peer.

        `policy` decides what leaves for this peer:
        - 'shared' (default): every visibility EXCEPT private (visibility=[]).
          Private memories never leave the machine.
        - 'full': the entire store — use only for your own trusted replica nodes.
        - 'team:<id>': just that one team/project's shared memory.

        `name` is a friendly label shown instead of the URL during sync.
        """
        url = url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError("peer URL must start with http:// or https://")
        if url.startswith("http://") and not _is_local_url(url):
            import warnings

            warnings.warn(
                f"peer {url} uses plain HTTP over the network — the bearer token "
                "crosses the wire unencrypted. Set AGENT_MEMORY_SYNC_KEY on every "
                "node to encrypt the memory content (app-layer), and prefer "
                "https:// (a TLS reverse proxy or tunnel) so the token is "
                "protected too. Also hand peers a sync-scoped token "
                "(`agent-memory token create --sync`), not the admin token.",
                stacklevel=2,
            )
        policy = self._validate_peer_policy(policy)
        name = (name or "").strip()
        self.conn.execute(
            """
            INSERT INTO sync_peers(url, token, added_at, policy, name) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
              token = excluded.token, policy = excluded.policy,
              name = CASE WHEN excluded.name != '' THEN excluded.name ELSE sync_peers.name END
            """,
            (url, token, utc_now(), policy, name),
        )
        self.conn.commit()
        return {"url": url, "has_token": token is not None, "policy": policy, "name": name}

    def set_peer_name(self, url: str, name: str) -> bool:
        cur = self.conn.execute(
            "UPDATE sync_peers SET name = ? WHERE url = ?",
            ((name or "").strip(), url.strip().rstrip("/")),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def set_peer_policy(self, url: str, policy: str) -> bool:
        policy = self._validate_peer_policy(policy)
        cur = self.conn.execute(
            "UPDATE sync_peers SET policy = ? WHERE url = ?",
            (policy, url.strip().rstrip("/")),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def peer_policy(self, url: str) -> str:
        row = self.conn.execute(
            "SELECT policy FROM sync_peers WHERE url = ?", (url.strip().rstrip("/"),)
        ).fetchone()
        return row["policy"] if row else "shared"

    def remove_peer(self, url: str) -> bool:
        cur = self.conn.execute("DELETE FROM sync_peers WHERE url = ?", (url.strip().rstrip("/"),))
        self.conn.commit()
        return cur.rowcount > 0

    def list_peers(self) -> list[dict[str, object]]:
        rows = self.conn.execute(
            "SELECT url, token IS NOT NULL AS has_token, added_at, last_synced_at, "
            "last_result, policy, name FROM sync_peers ORDER BY added_at"
        ).fetchall()
        return [
            {
                "url": row["url"], "has_token": bool(row["has_token"]),
                "added_at": row["added_at"], "last_synced_at": row["last_synced_at"],
                "last_result": row["last_result"], "policy": row["policy"],
                "name": row["name"],
            }
            for row in rows
        ]

    def peer_token(self, url: str) -> str | None:
        row = self.conn.execute(
            "SELECT token FROM sync_peers WHERE url = ?", (url.strip().rstrip("/"),)
        ).fetchone()
        return row["token"] if row else None

    # ------------------------------------------------------------------ #
    # Pairing invites (one-time team-join codes; only the hash is stored)
    # ------------------------------------------------------------------ #

    def create_pairing_invite(
        self, team_id: str, code_hash: str, *, ttl_seconds: int = PAIRING_INVITE_TTL_SECONDS
    ) -> dict[str, object]:
        if not self.get_team(team_id):
            raise ValueError(f"unknown team: {team_id}")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=ttl_seconds)
        invite_id = "inv_" + uuid.uuid4().hex[:16]
        self.conn.execute(
            "INSERT INTO pairing_invites (id, code_hash, team_id, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (invite_id, code_hash, team_id,
             now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")),
        )
        self.conn.commit()
        return {"id": invite_id, "team_id": team_id,
                "expires_at": expires.isoformat(timespec="seconds")}

    def consume_pairing_invite(self, code_hash: str, *, redeemed_by: str) -> dict[str, object] | None:
        """Atomically redeem an invite: valid, unexpired, unused → mark used.

        The conditional UPDATE is the concurrency gate — two racing redeems
        of the same code cannot both see rowcount 1. Returns the invite's
        team_id on success, None for unknown/expired/already-used codes
        (indistinguishable to the caller, on purpose).
        """
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "UPDATE pairing_invites SET used_at = ?, redeemed_by = ?"
            " WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
            (now, redeemed_by, code_hash, now),
        )
        self.conn.commit()
        if cursor.rowcount != 1:
            return None
        row = self.conn.execute(
            "SELECT id, team_id FROM pairing_invites WHERE code_hash = ?", (code_hash,)
        ).fetchone()
        return {"id": row["id"], "team_id": row["team_id"]} if row else None

    # ---------- fleet admin trust anchors (v1.6) ----------

    FLEET_CAPS = {"manage", "read-private"}

    def grant_fleet_admin(
        self, public_key: str, caps: Sequence[str], *, actor: str = "local"
    ) -> dict[str, object]:
        """Accept signed fleet operations from this Ed25519 public key.

        Local-trust-channel only by design: this method is reached from the
        CLI (or a deliberate operator surface), NEVER from sync import — a
        peer must not be able to grant itself admin access. Granting an
        existing key updates its caps and clears any revocation.
        """
        public_key = public_key.strip()
        if not public_key:
            raise ValueError("public key must be non-empty")
        cap_list = sorted({c.strip() for c in caps if c.strip()})
        if not cap_list:
            raise ValueError("at least one capability is required")
        unknown = set(cap_list) - self.FLEET_CAPS
        if unknown:
            raise ValueError(
                f"unknown capabilities: {sorted(unknown)} (valid: {sorted(self.FLEET_CAPS)})")
        from .. import crypto

        key_id = crypto.fleet_key_id(public_key)
        now = utc_now()
        self.conn.execute(
            "INSERT INTO fleet_admins(key_id, public_key, caps, granted_at, granted_by)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(key_id) DO UPDATE SET caps = excluded.caps,"
            " granted_at = excluded.granted_at, granted_by = excluded.granted_by,"
            " revoked_at = NULL",
            (key_id, public_key, json.dumps(cap_list), now, actor),
        )
        self._org_audit("grant_fleet_admin", f"{key_id} caps={','.join(cap_list)}", actor)
        self.conn.commit()
        return {"key_id": key_id, "caps": cap_list, "granted_at": now}

    def revoke_fleet_admin(self, key_id: str, *, actor: str = "local") -> bool:
        """Stop accepting this key immediately (row kept for the audit trail)."""
        cursor = self.conn.execute(
            "UPDATE fleet_admins SET revoked_at = ? WHERE key_id = ? AND revoked_at IS NULL",
            (utc_now(), key_id.strip()),
        )
        if cursor.rowcount:
            self._org_audit("revoke_fleet_admin", key_id.strip(), actor)
        self.conn.commit()
        return cursor.rowcount > 0

    def list_fleet_admins(self) -> list[dict[str, object]]:
        rows = self.conn.execute(
            "SELECT key_id, public_key, caps, granted_at, granted_by, revoked_at"
            " FROM fleet_admins ORDER BY granted_at DESC"
        ).fetchall()
        return [dict(r) | {"caps": json.loads(r["caps"])} for r in rows]

    def get_fleet_admin(self, key_id: str) -> dict[str, object] | None:
        """The ACTIVE (non-revoked) grant for a key id, or None."""
        row = self.conn.execute(
            "SELECT key_id, public_key, caps FROM fleet_admins"
            " WHERE key_id = ? AND revoked_at IS NULL",
            (key_id,),
        ).fetchone()
        if row is None:
            return None
        return {"key_id": row["key_id"], "public_key": row["public_key"],
                "caps": json.loads(row["caps"])}

    def audit_fleet_op(self, detail: str, key_id: str) -> None:
        """Record an accepted fleet-admin operation in the org audit trail —
        on the node it happened on, attributed to the signing key."""
        self._org_audit("fleet_op", detail, f"fleet:{key_id}")
        self.conn.commit()

    def consume_fleet_nonce(self, nonce: str, *, prune_older_than_s: int = FLEET_NONCE_RETENTION_SECONDS) -> bool:
        """Atomically claim a signature nonce; False if already seen (replay).

        Nonces only need to outlive the signature-freshness window; anything
        older is pruned opportunistically on each call.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=prune_older_than_s)).isoformat()
        self.conn.execute("DELETE FROM fleet_nonces WHERE seen_at < ?", (cutoff,))
        try:
            self.conn.execute(
                "INSERT INTO fleet_nonces(nonce, seen_at) VALUES (?, ?)",
                (nonce, utc_now()),
            )
        except sqlite3.IntegrityError:
            self.conn.commit()
            return False
        self.conn.commit()
        return True

    def record_peer_sync(self, url: str, result: str) -> None:
        self.conn.execute(
            "UPDATE sync_peers SET last_synced_at = ?, last_result = ? WHERE url = ?",
            (utc_now(), result[:400], url),
        )
        self.conn.commit()

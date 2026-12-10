"""Sharing, audit, retention, archival, purge, and maintenance methods."""

from __future__ import annotations

import json
import math

from ..constants import (
    DECAY_FEEDBACK_MAX_HALF_LIFE_DAYS,
    DECAY_FEEDBACK_MAX_MULTIPLIER,
    DECAY_FEEDBACK_MIN_HALF_LIFE_DAYS,
    DECAY_FEEDBACK_MIN_MULTIPLIER,
    DECAY_FEEDBACK_ROUND_DIGITS,
    DECAY_FEEDBACK_UPDATE_THRESHOLD_DAYS,
    DEFAULT_DECAY_HALF_LIFE_DAYS,
    DEFAULT_DECAY_HALF_LIFE_FALLBACK_DAYS,
    RETENTION_MIN_HALF_LIVES,
)

from ..schema import MemoryRecord
from ..schema import utc_now
from ..schema import utc_now_micro
from ..database_schema import SCHEMA


class LifecycleMixin:
    _MEMORY_COLUMNS = (
        "id, owner, scope, type, content, summary, tags, visibility, source, "
        "confidence, importance, created_at, updated_at, expires_at, "
        "decay_policy, decay_half_life_days, last_accessed_at, access_count, pinned, "
        "helpful_count, unhelpful_count"
    )

    def tune_decay_from_feedback(self) -> int:
        """Recompute decay half-lives from recall-feedback telemetry.

        Idempotent: half_life = type_base * sqrt((1+helpful)/(1+unhelpful)),
        clamped to [0.5x, 4x] of the base and [7, 730] days absolute. Memories
        proven helpful forget slower; memories that misled forget faster.
        """
        rows = self.conn.execute(
            "SELECT id, type, decay_half_life_days, decay_base_half_life_days, "
            "helpful_count, unhelpful_count "
            "FROM memories WHERE decay_policy != 'none' AND (helpful_count > 0 OR unhelpful_count > 0)"
        ).fetchall()
        tuned = 0
        for row in rows:
            # Scale the memory's CONFIGURED base (default-for-type unless the
            # user set an explicit half-life), never the bare type default —
            # otherwise a custom half-life is clobbered on every retention pass.
            base = row["decay_base_half_life_days"]
            if base is None:
                base = DEFAULT_DECAY_HALF_LIFE_DAYS.get(row["type"], DEFAULT_DECAY_HALF_LIFE_FALLBACK_DAYS)
            multiplier = math.sqrt((1 + row["helpful_count"]) / (1 + row["unhelpful_count"]))
            multiplier = min(
                DECAY_FEEDBACK_MAX_MULTIPLIER,
                max(DECAY_FEEDBACK_MIN_MULTIPLIER, multiplier),
            )
            new_half_life = round(
                min(
                    DECAY_FEEDBACK_MAX_HALF_LIFE_DAYS,
                    max(DECAY_FEEDBACK_MIN_HALF_LIFE_DAYS, base * multiplier),
                ),
                DECAY_FEEDBACK_ROUND_DIGITS,
            )
            if (
                abs(new_half_life - float(row["decay_half_life_days"]))
                >= DECAY_FEEDBACK_UPDATE_THRESHOLD_DAYS
            ):
                self.conn.execute(
                    "UPDATE memories SET decay_half_life_days = ? WHERE id = ?",
                    (new_half_life, row["id"]),
                )
                tuned += 1
        self.conn.commit()
        return tuned

    def share_memory(
        self,
        memory_id: str,
        *,
        actor: str,
        to_agent: str | None = None,
        to_team: str | None = None,
        to_project: str | None = None,
        deidentify: bool = False,
    ) -> dict[str, object]:
        """Owner-controlled memory sharing with an audit trail.

        Only the memory's owner may grant access — that IS the negotiation
        boundary. A plain share appends a visibility grant; a de-identified
        share creates a copy with the owner's name scrubbed and provenance
        kept only in the audit log (visible via the original memory).
        """
        record = self.get(memory_id)
        if record is None:
            raise KeyError(memory_id)
        if record.owner != actor:
            raise PermissionError(f"only owner {record.owner!r} may share this memory")
        grant = self._share_grant(to_agent, to_team, to_project)

        if deidentify:
            scrubbed = record.content.replace(record.owner, "a teammate")
            copy = MemoryRecord(
                content=scrubbed,
                owner=to_team or to_project or "shared",
                scope="project" if to_project else "team" if to_team else record.scope,
                # Tags are dropped: they can carry owner-identifying labels that
                # would defeat de-identification for the recipient.
                tags=[],
                visibility=[grant],
                type=record.type,
                source={"shared": "deidentified"},
                confidence=record.confidence,
                importance=record.importance,
            )
            self.add(copy)
            # Provenance stays on the ORIGINAL memory's audit (owner-visible).
            # The copy's audit — which the recipient CAN read — must not name
            # the owner, or de-identification is defeated.
            self._audit(memory_id, actor, "share_deidentified", f"{grant} as {copy.id}")
            self._audit(copy.id, copy.owner, "created_from_share", "deidentified copy")
            return {"shared_as": copy.id, "grant": grant, "deidentified": True}

        if grant not in record.visibility:
            visibility = list(record.visibility) + [grant]
            self._set_visibility(memory_id, visibility)
        self._audit(memory_id, actor, "share", grant)
        return {"shared_as": memory_id, "grant": grant, "deidentified": False}

    def revoke_share(
        self,
        memory_id: str,
        *,
        actor: str,
        to_agent: str | None = None,
        to_team: str | None = None,
        to_project: str | None = None,
    ) -> dict[str, object]:
        record = self.get(memory_id)
        if record is None:
            raise KeyError(memory_id)
        if record.owner != actor:
            raise PermissionError(f"only owner {record.owner!r} may revoke access")
        grant = self._share_grant(to_agent, to_team, to_project)
        visibility = [entry for entry in record.visibility if entry != grant]
        if len(visibility) != len(record.visibility):
            self._set_visibility(memory_id, visibility)
        self._audit(memory_id, actor, "revoke", grant)
        return {"memory_id": memory_id, "revoked": grant}

    @staticmethod
    def _share_grant(to_agent: str | None, to_team: str | None, to_project: str | None) -> str:
        chosen = [("agent", to_agent), ("team", to_team), ("project", to_project)]
        chosen = [(kind, val) for kind, val in chosen if val]
        if len(chosen) != 1:
            raise ValueError("specify exactly one of to_agent / to_team / to_project")
        kind, val = chosen[0]
        return f"{kind}:{val}"

    def _set_visibility(self, memory_id: str, visibility: list[str]) -> None:
        """Change only the ACL of a memory, leaving updated_at untouched.

        Sharing/revoking is not a content edit, so it must not restart the
        freshness or decay-archival clock (same discipline as record_recall).
        It DOES bump acl_updated_at — the independent ACL clock sync uses to
        propagate the grant change to peers (so a revoke actually retracts
        already-synced access instead of staying local).
        """
        self.conn.execute(
            "UPDATE memories SET visibility = ?, acl_updated_at = ? WHERE id = ?",
            (json.dumps(visibility, ensure_ascii=False), utc_now_micro(), memory_id),
        )
        self.conn.commit()

    def audit_log(self, memory_id: str) -> list[dict[str, str]]:
        rows = self.conn.execute(
            "SELECT actor, action, detail, at FROM memory_audit WHERE memory_id = ? ORDER BY id",
            (memory_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _audit(self, memory_id: str, actor: str, action: str, detail: str) -> None:
        self.conn.execute(
            "INSERT INTO memory_audit(memory_id, actor, action, detail, at) VALUES (?, ?, ?, ?, ?)",
            (memory_id, actor, action, detail, utc_now()),
        )
        self.conn.commit()

    def run_retention(
        self, *, decayed_half_lives: float | None = RETENTION_MIN_HALF_LIVES
    ) -> dict[str, int]:
        """Move expired (and optionally deeply-decayed) memories to cold archive.

        Archived memories leave active recall entirely but stay restorable.
        Pinned and authority-track records are never archived by decay; only a
        hard expiry can retire them.
        """
        now = utc_now()
        tuned = self.tune_decay_from_feedback()
        expired = self._archive_where(
            "expires_at IS NOT NULL AND julianday(expires_at) <= julianday(?)",
            [now],
            reason="expired",
        )
        rotated = self.rotate_snapshots()
        decayed = 0
        if decayed_half_lives and decayed_half_lives > 0:
            decayed = self._archive_where(
                """
                pinned = 0 AND decay_policy != 'none'
                AND NOT (COALESCE(json_extract(source, '$.permanence'), 0) = 1
                         AND COALESCE(json_extract(source, '$.weight'), 0) >= 10)
                AND (julianday(?) - julianday(COALESCE(last_accessed_at, updated_at)))
                    > (? * decay_half_life_days)
                """,
                [now, float(decayed_half_lives)],
                reason="decayed",
            )
        return {
            "archived_expired": expired,
            "archived_decayed": decayed,
            "archived_snapshots": rotated,
            "tuned_half_lives": tuned,
        }

    def _archive_where(self, where_sql: str, params: list[object], *, reason: str) -> int:
        rows = self.conn.execute(
            f"SELECT id FROM memories WHERE {where_sql}", params
        ).fetchall()
        ids = [row["id"] for row in rows]
        if not ids:
            return 0
        now = utc_now()
        placeholders = ",".join("?" for _ in ids)
        self.conn.execute(
            f"""
            INSERT OR REPLACE INTO memories_archive
              ({self._MEMORY_COLUMNS}, archived_at, archive_reason)
            SELECT {self._MEMORY_COLUMNS}, ?, ? FROM memories WHERE id IN ({placeholders})
            """,
            [now, reason, *ids],
        )
        # Preserve the edges so restore is lossless: copy every link touching
        # an archived memory into the link archive, then delete from live.
        self.conn.execute(
            f"""
            INSERT OR REPLACE INTO memory_links_archive
              (src_id, dst_id, relation, weight, created_at, updated_at,
               last_activated_at, activation_count, source, archived_at)
            SELECT src_id, dst_id, relation, weight, created_at, updated_at,
                   last_activated_at, activation_count, source, ?
            FROM memory_links
            WHERE src_id IN ({placeholders}) OR dst_id IN ({placeholders})
            """,
            [now, *ids, *ids],
        )
        self.conn.execute(
            f"DELETE FROM memory_links WHERE src_id IN ({placeholders}) OR dst_id IN ({placeholders})",
            [*ids, *ids],
        )
        self.conn.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", ids)
        self.conn.commit()
        return len(ids)

    def list_archived(self, *, limit: int = 20, offset: int = 0) -> list[dict[str, object]]:
        rows = self.conn.execute(
            "SELECT * FROM memories_archive ORDER BY archived_at DESC, rowid DESC LIMIT ? OFFSET ?",
            (max(1, limit), max(0, offset)),
        ).fetchall()
        return [
            {
                "id": row["id"], "owner": row["owner"], "scope": row["scope"],
                "type": row["type"], "content": row["content"], "summary": row["summary"],
                "archived_at": row["archived_at"], "archive_reason": row["archive_reason"],
            }
            for row in rows
        ]

    def restore_archived(self, memory_id: str) -> MemoryRecord:
        """Bring an archived memory back into active recall.

        The original expiry is cleared — restoring an expired memory that
        stays expired would be a no-op — and updated_at restarts the decay
        clock, because a human decision to restore IS a relevance signal.
        """
        row = self.conn.execute(
            "SELECT * FROM memories_archive WHERE id = ?", (memory_id,)
        ).fetchone()
        if row is None:
            raise KeyError(memory_id)
        now = utc_now()
        self.conn.execute(
            f"""
            INSERT INTO memories({self._MEMORY_COLUMNS})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"], row["owner"], row["scope"], row["type"], row["content"],
                row["summary"], row["tags"], row["visibility"], row["source"],
                row["confidence"], row["importance"], row["created_at"], now,
                None, row["decay_policy"], row["decay_half_life_days"],
                row["last_accessed_at"], row["access_count"], row["pinned"],
                row["helpful_count"], row["unhelpful_count"],
            ),
        )
        # The archive table predates the ACL clock and doesn't carry
        # acl_updated_at, so seed it to created_at (a stable floor) rather than
        # leaving it NULL: NULL would COALESCE to updated_at=now and could clobber
        # a peer's more-recent revoke on the next sync. created_at defers to any
        # peer ACL decision made after creation, which is the safe direction.
        self.conn.execute(
            "UPDATE memories SET acl_updated_at = ? WHERE id = ?",
            (row["created_at"], memory_id),
        )
        self.conn.execute("DELETE FROM memories_archive WHERE id = ?", (memory_id,))
        # Re-attach archived edges whose OTHER endpoint is live again. Edges to
        # a still-archived memory stay parked until that one is restored too.
        self.conn.execute(
            """
            INSERT OR IGNORE INTO memory_links
              (src_id, dst_id, relation, weight, created_at, updated_at,
               last_activated_at, activation_count, source)
            SELECT la.src_id, la.dst_id, la.relation, la.weight, la.created_at,
                   la.updated_at, la.last_activated_at, la.activation_count, la.source
            FROM memory_links_archive la
            WHERE (la.src_id = ? OR la.dst_id = ?)
              AND EXISTS (SELECT 1 FROM memories WHERE id = la.src_id)
              AND EXISTS (SELECT 1 FROM memories WHERE id = la.dst_id)
            """,
            (memory_id, memory_id),
        )
        self.conn.execute(
            """
            DELETE FROM memory_links_archive
            WHERE (src_id = ? OR dst_id = ?)
              AND EXISTS (SELECT 1 FROM memories WHERE id = memory_links_archive.src_id)
              AND EXISTS (SELECT 1 FROM memories WHERE id = memory_links_archive.dst_id)
            """,
            (memory_id, memory_id),
        )
        self.conn.commit()
        return self.get(memory_id)

    def purge_owner(self, owner: str) -> dict[str, int]:
        """Delete every memory owned by `owner`, plus all links touching them.

        This is the right-to-forget / agent-retirement operation. It is
        deliberately owner-exact (no wildcard) and returns counts so callers
        can surface what was destroyed.
        """
        if not owner or not owner.strip():
            raise ValueError("owner must be non-empty")
        owner = owner.strip()
        # Right-to-forget must also reach the cold archive and the id-keyed
        # side tables, otherwise purged content survives in memories_archive
        # (restorable via restore_archived) and in the recall/audit logs.
        owned_ids = [
            row[0]
            for row in self.conn.execute(
                "SELECT id FROM memories WHERE owner = ? "
                "UNION SELECT id FROM memories_archive WHERE owner = ?",
                (owner, owner),
            ).fetchall()
        ]
        links_removed = self.conn.execute(
            """
            DELETE FROM memory_links
            WHERE src_id IN (SELECT id FROM memories WHERE owner = ?)
               OR dst_id IN (SELECT id FROM memories WHERE owner = ?)
            """,
            (owner, owner),
        ).rowcount
        memories_removed = self.conn.execute(
            "DELETE FROM memories WHERE owner = ?", (owner,)
        ).rowcount
        archived_removed = self.conn.execute(
            "DELETE FROM memories_archive WHERE owner = ?", (owner,)
        ).rowcount
        delivery_rows_removed = self.conn.execute(
            "DELETE FROM session_recall_log WHERE owner = ?", (owner,)
        ).rowcount
        if owned_ids:
            placeholders = ", ".join("?" for _ in owned_ids)
            self.conn.execute(
                f"DELETE FROM session_recall_log WHERE memory_id IN ({placeholders})",
                owned_ids,
            )
            self.conn.execute(
                f"DELETE FROM memory_audit WHERE memory_id IN ({placeholders})",
                owned_ids,
            )
            self.conn.execute(
                f"DELETE FROM memory_links_archive WHERE src_id IN ({placeholders}) "
                f"OR dst_id IN ({placeholders})",
                owned_ids + owned_ids,
            )
        self.conn.execute("DELETE FROM recall_profiles WHERE agent_id = ?", (owner,))
        for mem_id in owned_ids:
            self._record_tombstone(mem_id, commit=False)
        self.conn.commit()
        return {
            "memories_deleted": int(memories_removed),
            "links_deleted": int(links_removed),
            "archived_deleted": int(archived_removed),
            "delivery_rows_deleted": int(delivery_rows_removed),
        }

    def rebuild_indexes(self) -> dict[str, int]:
        """Rebuild disposable retrieval indexes from authoritative memories."""
        self.conn.executescript(
            """
            DROP TRIGGER IF EXISTS memories_ai;
            DROP TRIGGER IF EXISTS memories_ad;
            DROP TRIGGER IF EXISTS memories_au;
            DROP TABLE IF EXISTS memories_fts;
            """
        )
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            """
            INSERT INTO memories_fts(id, owner, scope, type, content, summary, tags)
            SELECT id, owner, scope, type, content, summary, tags FROM memories
            """
        )
        self.conn.commit()
        indexed = self.conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
        total = self.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        return {"memories_indexed": int(indexed), "memories_total": int(total)}

    # ---------- ops / maintenance ----------

    def find_orphan_memories(self, *, limit: int = 1000) -> list[dict[str, object]]:
        """Memories that are shared but reachable by no one — dead data.

        A memory is an orphan only when EVERY path to it is gone:
        - its owner is not a currently-registered agent (the ACL always grants
          the owner access, so a live owner alone keeps a memory reachable), AND
        - it has no `global` grant and no `agent:<id>` grant to a live agent, AND
        - every `team:<id>`/`project:<id>` grant points at a scope that no longer
          EXISTS (was deleted).

        Existence — not membership count — is the gate: an empty-but-existing
        team can gain a member again, so its memories are recoverable and must
        NOT be classed as orphans (else `delete_orphan_memories` would destroy
        live, re-shareable data).
        """
        live_agents = {r[0] for r in self.conn.execute("SELECT id FROM agents")}
        existing_teams = {r[0] for r in self.conn.execute("SELECT id FROM teams")}
        existing_projects = {r[0] for r in self.conn.execute("SELECT id FROM projects")}
        orphans: list[dict[str, object]] = []
        rows = self.conn.execute(
            "SELECT id, content, visibility, owner FROM memories WHERE json_array_length(visibility) > 0"
        ).fetchall()
        for row in rows:
            if row["owner"] in live_agents:
                continue  # owner can always read it — never an orphan
            grants = json.loads(row["visibility"] or "[]")
            has_scoped = False
            reachable = False
            for g in grants:
                if g == "global":
                    reachable = True
                    break
                if g.startswith("agent:"):
                    if g[len("agent:"):] in live_agents:
                        reachable = True
                        break
                elif g.startswith("team:"):
                    has_scoped = True
                    if g[len("team:"):] in existing_teams:
                        reachable = True
                        break
                elif g.startswith("project:"):
                    has_scoped = True
                    if g[len("project:"):] in existing_projects:
                        reachable = True
                        break
            if has_scoped and not reachable:
                orphans.append({"id": row["id"], "owner": row["owner"],
                                "content": (row["content"] or "")[:100], "visibility": grants})
                if len(orphans) >= limit:
                    break
        return orphans

    def orphan_count(self) -> int:
        return len(self.find_orphan_memories(limit=10 ** 9))

    def delete_orphan_memories(self) -> dict[str, int]:
        """Delete every orphan memory (tombstoned, so the deletion syncs)."""
        ids = [o["id"] for o in self.find_orphan_memories(limit=10 ** 9)]
        for mem_id in ids:
            self.delete(mem_id)
        return {"orphans_deleted": len(ids)}

    def vacuum(self) -> dict[str, object]:
        """Reclaim space and refresh planner stats (ops maintenance)."""
        before = self.path.stat().st_size if self.path.exists() else 0
        self.conn.execute("PRAGMA optimize")
        self.conn.execute("ANALYZE")
        # VACUUM cannot run inside a transaction.
        self.conn.isolation_level = None
        try:
            self.conn.execute("VACUUM")
        finally:
            self.conn.isolation_level = ""
        after = self.path.stat().st_size if self.path.exists() else 0
        return {"bytes_before": int(before), "bytes_after": int(after),
                "bytes_reclaimed": int(max(0, before - after))}

    def usage_summary(self, *, top: int = 20) -> dict[str, object]:
        """Approximate token footprint of stored memory, grouped for the
        dashboard's four cards: total, per agent (owner), per team, per project.

        Tokens are the dependency-free approx_tokens() estimate of each memory's
        content. A memory counts toward a team/project if its visibility grants
        that scope (either `team:<id>`/`project:<id>` or the bare `team` scheme
        keyed by source.team_id). One memory can count toward several scopes.
        """
        from collections import defaultdict

        from ..context_pack import approx_tokens

        rows = self.conn.execute(
            "SELECT owner, content, visibility, source FROM memories"
        ).fetchall()
        total_tokens = 0
        total_mem = 0
        by_agent: dict[str, list[int]] = defaultdict(lambda: [0, 0])   # tokens, memories
        by_team: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        by_project: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for row in rows:
            tok = approx_tokens(row["content"] or "")
            total_tokens += tok
            total_mem += 1
            if row["owner"]:
                by_agent[row["owner"]][0] += tok
                by_agent[row["owner"]][1] += 1
            try:
                grants = json.loads(row["visibility"] or "[]")
            except (ValueError, TypeError):
                grants = []
            teams, projects = set(), set()
            for g in grants:
                if isinstance(g, str) and g.startswith("team:"):
                    teams.add(g[len("team:"):])
                elif isinstance(g, str) and g.startswith("project:"):
                    projects.add(g[len("project:"):])
            if "team" in grants:  # bare scheme keyed by source.team_id
                try:
                    tid = (json.loads(row["source"]) or {}).get("team_id")
                    if tid:
                        teams.add(str(tid))
                except (ValueError, TypeError):
                    pass
            for t in teams:
                by_team[t][0] += tok; by_team[t][1] += 1
            for p in projects:
                by_project[p][0] += tok; by_project[p][1] += 1

        def _rank(d):
            items = [{"id": k, "tokens": v[0], "memories": v[1]} for k, v in d.items()]
            items.sort(key=lambda x: x["tokens"], reverse=True)
            return items[:top]

        return {
            "total": {"tokens": total_tokens, "memories": total_mem,
                      "agents": len(by_agent), "teams": len(by_team),
                      "projects": len(by_project)},
            "by_agent": _rank(by_agent),
            "by_team": _rank(by_team),
            "by_project": _rank(by_project),
        }

    def maintenance_scan(self) -> dict[str, object]:
        """A read-only health snapshot for the ops maintenance view."""
        integrity = self.integrity_check() if hasattr(self, "integrity_check") else {"ok": True}
        return {
            "orphan_memories": self.orphan_count(),
            "memories": self.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
            "indexed": self.conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0],
            "archived": self.conn.execute("SELECT COUNT(*) FROM memories_archive").fetchone()[0],
            "teams": self.conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0],
            "projects": self.conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0],
            "schema_ok": bool(integrity.get("ok", True)),
        }

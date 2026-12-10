from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import DefaultDict
from typing import Sequence

from .constants import (
    AUTO_LINK_LIMIT,
    AUTO_LINK_WEIGHT,
    CO_RECALL_INITIAL_WEIGHT,
    CO_RECALL_WEAKEN_STEP,
    CO_RECALL_WEIGHT_STEP,
    CONSOLIDATION_MIN_ACTIVATIONS,
    CONSOLIDATION_MIN_CLUSTER_SIZE,
    CONSOLIDATION_MIN_CLUSTER_WEIGHT,
    DASHBOARD_ACTIVITY_WINDOW_DAYS,
    DECAY_FEEDBACK_MAX_HALF_LIFE_DAYS,
    DECAY_FEEDBACK_MAX_MULTIPLIER,
    DECAY_FEEDBACK_MIN_HALF_LIFE_DAYS,
    DECAY_FEEDBACK_MIN_MULTIPLIER,
    DECAY_FEEDBACK_ROUND_DIGITS,
    DECAY_FEEDBACK_UPDATE_THRESHOLD_DAYS,
    DEFAULT_DECAY_HALF_LIFE_DAYS,
    DEFAULT_DECAY_HALF_LIFE_FALLBACK_DAYS,
    FLEET_NONCE_RETENTION_SECONDS,
    LEGACY_CONTEXT_OWNER,
    LINK_DECAY_HALF_LIFE_DAYS,
    MAX_RESONANCE_CANDIDATES,
    MAX_SEMANTIC_CANDIDATES,
    MEMBERSHIP_CACHE_TTL_SECONDS,
    NEGATIVE_FEEDBACK_CONFIDENCE_STEP,
    PAIRING_INVITE_TTL_SECONDS,
    RESONANCE_CONVERGENCE_CAP,
    RESONANCE_HOP_DECAY,
    RESONANCE_MAX_EDGES_PER_NODE,
    RETENTION_MIN_HALF_LIVES,
    SNAPSHOT_RETENTION_COUNT_PER_SESSION,
    SQLITE_BUSY_TIMEOUT_MILLISECONDS,
    SUPERSEDED_SCORE_PENALTY,
)

from .database_schema import SCHEMA

from .migrations import MIGRATIONS, Migration

from .candidates import CandidateProvider
from .schema import MemoryLink
from .schema import MemoryRecord
from .schema import RecallProfile
from .schema import utc_now
from .schema import utc_now_micro

from .store import (
    FederationMixin,
    LifecycleMixin,
    OrgMixin,
    RetrievalMixin,
    _content_fingerprint,
    _is_local_url,
    _merge_priority,
    _row_get,
    _validate_migration_plan,
)

__all__ = [
    "AUTO_LINK_LIMIT",
    "AUTO_LINK_WEIGHT",
    "CO_RECALL_INITIAL_WEIGHT",
    "CO_RECALL_WEAKEN_STEP",
    "CO_RECALL_WEIGHT_STEP",
    "CONSOLIDATION_MIN_ACTIVATIONS",
    "CONSOLIDATION_MIN_CLUSTER_SIZE",
    "CONSOLIDATION_MIN_CLUSTER_WEIGHT",
    "DASHBOARD_ACTIVITY_WINDOW_DAYS",
    "DECAY_FEEDBACK_MAX_HALF_LIFE_DAYS",
    "DECAY_FEEDBACK_MAX_MULTIPLIER",
    "DECAY_FEEDBACK_MIN_HALF_LIFE_DAYS",
    "DECAY_FEEDBACK_MIN_MULTIPLIER",
    "DECAY_FEEDBACK_ROUND_DIGITS",
    "DECAY_FEEDBACK_UPDATE_THRESHOLD_DAYS",
    "DEFAULT_DECAY_HALF_LIFE_DAYS",
    "DEFAULT_DECAY_HALF_LIFE_FALLBACK_DAYS",
    "FLEET_NONCE_RETENTION_SECONDS",
    "LEGACY_CONTEXT_OWNER",
    "LINK_DECAY_HALF_LIFE_DAYS",
    "MAX_RESONANCE_CANDIDATES",
    "MAX_SEMANTIC_CANDIDATES",
    "MEMBERSHIP_CACHE_TTL_SECONDS",
    "MemoryStore",
    "Migration",
    "NEGATIVE_FEEDBACK_CONFIDENCE_STEP",
    "PAIRING_INVITE_TTL_SECONDS",
    "RESONANCE_CONVERGENCE_CAP",
    "RESONANCE_HOP_DECAY",
    "RESONANCE_MAX_EDGES_PER_NODE",
    "RETENTION_MIN_HALF_LIVES",
    "SCHEMA",
    "SNAPSHOT_RETENTION_COUNT_PER_SESSION",
    "SQLITE_BUSY_TIMEOUT_MILLISECONDS",
    "SUPERSEDED_SCORE_PENALTY",
    "_content_fingerprint",
    "_is_local_url",
    "_merge_priority",
    "_row_get",
    "_validate_migration_plan",
]


class MemoryStore(OrgMixin, FederationMixin, LifecycleMixin, RetrievalMixin):
    def __init__(
        self,
        path: str | Path,
        *,
        candidate_providers: Sequence[CandidateProvider] | None = None,
        resonance_hops: int = 1,
        check_same_thread: bool = True,
    ):
        if resonance_hops < 0:
            raise ValueError("resonance_hops must be >= 0")
        _validate_migration_plan(MIGRATIONS)
        self.path = Path(path)
        self.candidate_providers = list(candidate_providers or [])
        self.resonance_hops = resonance_hops
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False lets a server share one connection across a
        # threadpool; callers doing so must serialize access themselves.
        self.conn = sqlite3.connect(self.path, check_same_thread=check_same_thread)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        # Multi-agent deployments share one database file; WAL lets concurrent
        # readers coexist with a writer and busy_timeout absorbs write races.
        # Both PRAGMAs degrade gracefully where unsupported (e.g. some network
        # filesystems keep journal_mode unchanged).
        self.conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MILLISECONDS}")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._run_migrations()
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ #
    # Schema migrations: forward-only, versioned, recorded per database.
    # Each migration must be idempotent (it may run once against databases
    # created before the migrations table existed).
    # ------------------------------------------------------------------ #

    def _run_migrations(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
              version INTEGER PRIMARY KEY,
              description TEXT NOT NULL,
              applied_at TEXT NOT NULL
            )
            """
        )
        applied = {
            row["version"]: row["description"]
            for row in self.conn.execute(
                "SELECT version, description FROM schema_migrations"
            )
        }
        for version, description, migrate in MIGRATIONS:
            if version in applied:
                if applied[version] != description:
                    raise RuntimeError(
                        f"migration {version} history mismatch: database recorded "
                        f"{applied[version]!r}, code expects {description!r}"
                    )
                continue
            migrate(self.conn)
            self.conn.execute(
                "INSERT INTO schema_migrations(version, description, applied_at) VALUES (?, ?, ?)",
                (version, description, utc_now()),
            )

    def schema_version(self) -> int:
        row = self.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(row[0] or 0)

    def integrity_check(self) -> dict[str, object]:
        """Verify the database and the store's own invariants.

        Returns per-check results; `ok` is the conjunction. Read-only.
        """
        checks: dict[str, object] = {}
        pragma = self.conn.execute("PRAGMA integrity_check").fetchone()[0]
        checks["sqlite_integrity"] = pragma == "ok"
        total = self.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        indexed = self.conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
        checks["fts_in_sync"] = indexed == total
        checks["fts_rows"] = {"memories": int(total), "indexed": int(indexed)}
        orphan_edges = self.conn.execute(
            """
            SELECT COUNT(*) FROM memory_links l
            WHERE NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = l.src_id)
               OR NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = l.dst_id)
            """
        ).fetchone()[0]
        checks["orphan_links"] = int(orphan_edges)
        checks["links_valid"] = orphan_edges == 0
        checks["schema_version"] = self.schema_version()
        checks["ok"] = bool(
            checks["sqlite_integrity"] and checks["fts_in_sync"] and checks["links_valid"]
        )
        return checks

    def add(self, record: MemoryRecord) -> MemoryRecord:
        record.summary = record.normalized_summary()
        self.conn.execute(
            """
            INSERT INTO memories(id, owner, scope, type, content, summary, tags, visibility, source,
                                 confidence, importance, created_at, updated_at, acl_updated_at, expires_at,
                                 decay_policy, decay_half_life_days, decay_base_half_life_days,
                                 last_accessed_at, access_count, pinned)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id, record.owner, record.scope, record.type, record.content, record.summary,
                record.tags_json(), record.visibility_json(), record.source_json(),
                record.confidence, record.importance, record.created_at, record.updated_at,
                record.updated_at, record.expires_at,
                record.decay_policy, record.decay_half_life_days, record.decay_half_life_days,
                record.last_accessed_at, record.access_count, int(record.pinned),
            ),
        )
        self.conn.commit()
        return record

    def get(self, memory_id: str) -> MemoryRecord | None:
        row = self.conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return self._row_to_record(row) if row else None

    def get_visible(
        self,
        memory_id: str,
        *,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
    ) -> MemoryRecord | None:
        """get() through the same ACL/expiry gate as search.

        A requester never resolves a memory it could not have found by
        searching — invisible ids return None, indistinguishable from absent.
        """
        rows = self._visible_rows_for_ids(
            [memory_id],
            owner=None,
            scope=None,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            now=utc_now(),
        )
        return self._row_to_record(rows[0]) if rows else None

    UPDATABLE_FIELDS = {
        "content", "summary", "tags", "visibility", "source", "confidence",
        "importance", "type", "scope", "pinned", "expires_at",
        "decay_policy", "decay_half_life_days",
    }

    def update_memory(
        self,
        memory_id: str,
        *,
        requester_agent_id: str | None = None,
        **fields,
    ) -> MemoryRecord:
        """Update selected fields of a memory; validation runs through MemoryRecord.

        The updated_at bump is intentional here (unlike recall feedback):
        editing content IS new information, so the freshness clock restarts.
        """
        unknown = set(fields) - self.UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"cannot update fields: {sorted(unknown)}")
        existing = self.get(memory_id)
        if existing is None:
            raise KeyError(memory_id)
        if requester_agent_id is not None and existing.owner != requester_agent_id:
            raise KeyError(memory_id)
        for name, value in fields.items():
            setattr(existing, name, value)
        if "content" in fields and "summary" not in fields:
            existing.summary = None
        existing.summary = existing.normalized_summary()
        # Re-run the complete canonical validation and retain normalized values
        # such as UTC expiry timestamps.
        existing = replace(existing)
        existing.updated_at = utc_now_micro()
        self.conn.execute(
            """
            UPDATE memories SET content=?, summary=?, tags=?, visibility=?, source=?,
                                confidence=?, importance=?, type=?, scope=?, pinned=?,
                                expires_at=?, decay_policy=?, decay_half_life_days=?, updated_at=?
            WHERE id=?
            """,
            (
                existing.content, existing.summary, existing.tags_json(),
                existing.visibility_json(), existing.source_json(),
                existing.confidence, existing.importance, existing.type, existing.scope,
                int(existing.pinned), existing.expires_at, existing.decay_policy,
                existing.decay_half_life_days, existing.updated_at, memory_id,
            ),
        )
        if "decay_half_life_days" in fields:
            # An explicit half-life edit sets a new configured base for tuning.
            self.conn.execute(
                "UPDATE memories SET decay_base_half_life_days = ? WHERE id = ?",
                (existing.decay_half_life_days, memory_id),
            )
        if "visibility" in fields:
            # A visibility change is an ACL change — bump the independent ACL
            # clock so the share/revoke propagates over sync (same discipline as
            # _set_visibility; without this a revoke made via update() would stay
            # local). Microsecond resolution so an edit + ACL change in the same
            # second still orders after creation.
            self.conn.execute(
                "UPDATE memories SET acl_updated_at = ? WHERE id = ?",
                (utc_now_micro(), memory_id),
            )
        self.conn.commit()
        return existing

    def update_content(self, memory_id: str, content: str, *, summary: str | None = None) -> MemoryRecord:
        existing = self.get(memory_id)
        if not existing:
            raise KeyError(memory_id)
        existing.content = content
        existing.summary = summary or MemoryRecord(content=content).normalized_summary()
        existing = replace(existing)
        existing.updated_at = utc_now_micro()
        self.conn.execute(
            "UPDATE memories SET content=?, summary=?, updated_at=? WHERE id=?",
            (existing.content, existing.summary, existing.updated_at, memory_id),
        )
        self.conn.commit()
        return existing

    def delete(self, memory_id: str) -> bool:
        self.conn.execute(
            "DELETE FROM memory_links WHERE src_id = ? OR dst_id = ?", (memory_id, memory_id)
        )
        cur = self.conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        self._record_tombstone(memory_id, commit=False)
        self.conn.commit()
        return cur.rowcount > 0

    def _record_tombstone(self, memory_id: str, *, commit: bool = True) -> None:
        """Mark an id as deleted so the deletion propagates over sync instead
        of the row resurrecting from a peer that still holds it."""
        self.conn.execute(
            "INSERT INTO tombstones(id, deleted_at) VALUES (?, ?) "
            "ON CONFLICT(id) DO UPDATE SET deleted_at = excluded.deleted_at",
            (memory_id, utc_now()),
        )
        if commit:
            self.conn.commit()

    def list_tombstones(self, *, since: str | None = None) -> list[tuple[str, str]]:
        if since:
            rows = self.conn.execute(
                "SELECT id, deleted_at FROM tombstones WHERE deleted_at > ?", (since,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT id, deleted_at FROM tombstones").fetchall()
        return [(row["id"], row["deleted_at"]) for row in rows]

    def tombstone_for(self, memory_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT deleted_at FROM tombstones WHERE id = ?", (memory_id,)
        ).fetchone()
        return row["deleted_at"] if row else None

    def add_link(self, link: MemoryLink) -> MemoryLink:
        """Upsert an authoritative association edge between two existing memories."""
        for endpoint in (link.src_id, link.dst_id):
            if self.get(endpoint) is None:
                raise KeyError(endpoint)
        self.conn.execute(
            """
            INSERT INTO memory_links(src_id, dst_id, relation, weight, created_at, updated_at,
                                     last_activated_at, activation_count, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(src_id, dst_id, relation) DO UPDATE SET
              weight = excluded.weight,
              updated_at = excluded.updated_at,
              source = excluded.source
            """,
            (
                link.src_id, link.dst_id, link.relation, link.weight,
                link.created_at, link.updated_at, link.last_activated_at,
                link.activation_count, link.source_json(),
            ),
        )
        self.conn.commit()
        return link

    def remove_link(self, src_id: str, dst_id: str, relation: str | None = None) -> bool:
        where = "((src_id = ? AND dst_id = ?) OR (src_id = ? AND dst_id = ?))"
        params: list[object] = [src_id, dst_id, dst_id, src_id]
        if relation:
            where += " AND relation = ?"
            params.append(relation)
        cur = self.conn.execute(f"DELETE FROM memory_links WHERE {where}", params)
        self.conn.commit()
        return cur.rowcount > 0

    def auto_link_similar(
        self,
        record: MemoryRecord,
        *,
        limit: int = AUTO_LINK_LIMIT,
        weight: float = AUTO_LINK_WEIGHT,
    ) -> list[MemoryLink]:
        """Create weak `related_to` edges from a new memory to its FTS neighbors.

        This is the write-time association pass: a new memory immediately joins
        the graph near lexically similar memories. Edges are weak and derived —
        co-recall reinforcement decides which of them mature. Reading through
        these edges is still ACL/expiry hard-gated, so linking across owners or
        visibility levels leaks nothing.
        """
        query = " ".join(record.content.split()[:16])
        if not query.strip():
            return []
        rows = self._fts_rows(
            query,
            owner=None,
            scope=None,
            requester_agent_id=None,
            requester_team_id=None,
            limit=limit + 1,
            now=utc_now(),
        )
        created: list[MemoryLink] = []
        for row in rows:
            if row["id"] == record.id or len(created) >= limit:
                continue
            existing = self.conn.execute(
                "SELECT 1 FROM memory_links WHERE (src_id = ? AND dst_id = ?) OR (src_id = ? AND dst_id = ?)",
                (record.id, row["id"], row["id"], record.id),
            ).fetchone()
            if existing:
                continue
            created.append(
                self.add_link(
                    MemoryLink(
                        src_id=record.id,
                        dst_id=row["id"],
                        relation="related_to",
                        weight=weight,
                        source={"auto": "fts_similarity"},
                    )
                )
            )
        return created

    def save_profile(self, profile: RecallProfile) -> RecallProfile:
        if not profile.agent_id:
            raise ValueError("profile.agent_id must be non-empty to persist")
        self.conn.execute(
            """
            INSERT INTO recall_profiles(agent_id, type_weights, scope_weights, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET
              type_weights = excluded.type_weights,
              scope_weights = excluded.scope_weights,
              updated_at = excluded.updated_at
            """,
            (
                profile.agent_id,
                json.dumps(profile.type_weights, ensure_ascii=False, sort_keys=True),
                json.dumps(profile.scope_weights, ensure_ascii=False, sort_keys=True),
                utc_now(),
            ),
        )
        self.conn.commit()
        return profile

    def load_profile(self, agent_id: str) -> RecallProfile | None:
        row = self.conn.execute(
            "SELECT * FROM recall_profiles WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        if row is None:
            return None
        return RecallProfile(
            agent_id=row["agent_id"],
            type_weights=json.loads(row["type_weights"] or "{}"),
            scope_weights=json.loads(row["scope_weights"] or "{}"),
        )

    def list_recent(
        self,
        *,
        owner: str | None = None,
        scope: str | None = None,
        memory_type: str | None = None,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[MemoryRecord]:
        """List memories by recency for browsing (inventory view, no scoring)."""
        where = ["1=1"]
        params: list[object] = []
        if owner:
            where.append("owner = ?")
            params.append(owner)
        if scope:
            where.append("scope = ?")
            params.append(scope)
        if memory_type:
            where.append("type = ?")
            params.append(memory_type)
        self._append_acl_filter(
            where,
            params,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            alias="",
        )
        self._append_time_filter(
            where,
            params,
            since=since,
            until=until,
            field=time_field,
            alias="",
        )
        params.extend([max(1, limit), max(0, offset)])
        rows = self.conn.execute(
            f"""
            SELECT * FROM memories WHERE {' AND '.join(where)}
            ORDER BY updated_at DESC, rowid DESC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def bedrock_records(
        self,
        *,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = 6,
    ) -> list[MemoryRecord]:
        """Authority-track constants (pinned / permanence+weight) for every pack."""
        rows = self._authority_rows(
            owner=None,
            scope=None,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            limit=limit,
            now=utc_now(),
        )
        return [self._row_to_record(row) for row in rows]

    def top_records_by_type(
        self,
        memory_type: str,
        *,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = 4,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[MemoryRecord]:
        """Proactive recall source: the most important live records of a type."""
        where = [
            "type = ?",
            "(expires_at IS NULL OR julianday(expires_at) > julianday(?))",
        ]
        params: list[object] = [memory_type, utc_now()]
        self._append_acl_filter(
            where,
            params,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            alias="",
        )
        self._append_time_filter(
            where,
            params,
            since=since,
            until=until,
            field=time_field,
            alias="",
        )
        params.append(max(1, limit))
        rows = self.conn.execute(
            f"""
            SELECT * FROM memories WHERE {' AND '.join(where)}
            ORDER BY pinned DESC, importance DESC, updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def delivered_ids(self, session_id: str, *, owner: str | None = None) -> set[str]:
        rows = self.conn.execute(
            "SELECT memory_id FROM session_recall_log "
            "WHERE owner IN (?, ?) AND session_id = ?",
            (owner or "", LEGACY_CONTEXT_OWNER, session_id),
        ).fetchall()
        return {row["memory_id"] for row in rows}

    def record_delivery(
        self,
        session_id: str,
        memory_ids: Sequence[str],
        *,
        owner: str | None = None,
    ) -> None:
        now = utc_now()
        self.conn.executemany(
            "INSERT OR IGNORE INTO session_recall_log"
            "(owner, session_id, memory_id, delivered_at) VALUES (?, ?, ?, ?)",
            [(owner or "", session_id, memory_id, now) for memory_id in memory_ids],
        )
        self.conn.commit()

    def rotate_snapshots(self, *, keep_per_session: int = SNAPSHOT_RETENTION_COUNT_PER_SESSION) -> int:
        """Archive all but the newest N context snapshots per session.

        Pinned snapshots are never rotated out — they follow the same rule as
        the rest of retention, where only a hard expiry retires a pinned row.
        """
        rows = self.conn.execute(
            """
            SELECT id FROM (
              SELECT id, ROW_NUMBER() OVER (
                PARTITION BY owner, json_extract(source, '$.session_id')
                ORDER BY created_at DESC, rowid DESC
              ) AS rank
              FROM memories
              WHERE type = 'snapshot' AND json_extract(source, '$.session_id') IS NOT NULL
                AND pinned = 0
            ) WHERE rank > ?
            """,
            (max(1, keep_per_session),),
        ).fetchall()
        ids = [row["id"] for row in rows]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        return self._archive_where(f"id IN ({placeholders})", ids, reason="snapshot_rotation")


    def semantic_corpus(self) -> list[tuple[int, str, str]]:
        """(rowid, memory_id, embeddable text) for every memory — the auto
        semantic indexer's rebuild source. rowid doubles as the uint64
        external id; full rebuilds make rowid reuse after deletes harmless."""
        rows = self.conn.execute(
            "SELECT rowid AS rid, id, content, summary, tags FROM memories"
        ).fetchall()
        return [
            (int(row["rid"]), row["id"], f"{row['content']}\n{row['summary']}\n{row['tags']}")
            for row in rows
        ]

    def semantic_signature(self) -> tuple:
        """Cheap change signature used to decide when the auto index rebuilds.

        Content updates use a microsecond clock. Aggregate content/summary
        lengths remain a backstop for older/imported rows; reinforcement
        writes never touch either signal and do not trigger a rebuild.
        """
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(MAX(updated_at), ''), "
            "COALESCE(SUM(LENGTH(content)), 0), COALESCE(SUM(LENGTH(COALESCE(summary, ''))), 0) "
            "FROM memories"
        ).fetchone()
        return (int(row[0]), int(row[1]), row[2], int(row[3]), int(row[4]))

    def graph_snapshot(
        self,
        *,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = 300,
    ) -> dict[str, list[dict]]:
        """Return the association graph for visualization, ACL-gated.

        Only nodes visible to the requester are returned, and an edge survives
        only when BOTH endpoints are visible — the same invariant as resonance
        traversal, so the picture never leaks a private neighbor.
        """
        edges = self.conn.execute(
            "SELECT src_id, dst_id, relation, weight FROM memory_links ORDER BY weight DESC LIMIT ?",
            (max(1, limit),),
        ).fetchall()
        ids = list({edge["src_id"] for edge in edges} | {edge["dst_id"] for edge in edges})
        rows = self._visible_rows_for_ids(
            ids,
            owner=None,
            scope=None,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            now=utc_now(),
        )
        visible = {row["id"]: row for row in rows}
        kept_edges = [
            edge for edge in edges
            if edge["src_id"] in visible and edge["dst_id"] in visible
        ]
        degree: DefaultDict[str, int] = defaultdict(int)
        for edge in kept_edges:
            degree[edge["src_id"]] += 1
            degree[edge["dst_id"]] += 1
        return {
            "nodes": [
                {
                    "id": row["id"],
                    "label": row["summary"],
                    "scope": row["scope"],
                    "type": row["type"],
                    "pinned": bool(row["pinned"]),
                    "degree": degree[row["id"]],
                }
                for row in visible.values()
            ],
            "edges": [
                {
                    "src": edge["src_id"],
                    "dst": edge["dst_id"],
                    "relation": edge["relation"],
                    "weight": float(edge["weight"]),
                }
                for edge in kept_edges
            ],
        }

    def recent_snapshot_records(
        self,
        session_id: str,
        *,
        owner: str | None = None,
        limit: int = 2,
    ) -> list[MemoryRecord]:
        """Newest-first context snapshots for a session."""
        where = ["type = 'snapshot'", "json_extract(source, '$.session_id') = ?"]
        params: list[object] = [session_id]
        if owner is not None:
            where.append("owner IN (?, ?)")
            params.extend((owner, LEGACY_CONTEXT_OWNER))
        params.append(max(1, limit))
        rows = self.conn.execute(
            f"""
            SELECT * FROM memories
            WHERE {' AND '.join(where)}
            ORDER BY json_extract(source, '$.snapshot_index') DESC, created_at DESC, rowid DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def next_snapshot_index(self, session_id: str, *, owner: str) -> int:
        """Return the next active snapshot sequence for one owner/session.

        Call while holding a write transaction so concurrent offloads cannot
        claim the same index.
        """
        row = self.conn.execute(
            """
            SELECT COALESCE(MAX(CAST(json_extract(source, '$.snapshot_index') AS INTEGER)), -1)
            FROM memories
            WHERE type = 'snapshot' AND owner IN (?, ?)
              AND json_extract(source, '$.session_id') = ?
            """,
            (owner, LEGACY_CONTEXT_OWNER, session_id),
        ).fetchone()
        return int(row[0]) + 1

    def latest_snapshot_record(
        self,
        session_id: str,
        *,
        owner: str | None = None,
    ) -> MemoryRecord | None:
        """Return the most recent context snapshot for a session.

        Recency is determined by snapshot metadata and insertion order, never
        by FTS relevance — same-second snapshots must still resolve to the
        latest one deterministically.
        """
        where = ["type = 'snapshot'", "json_extract(source, '$.session_id') = ?"]
        params: list[object] = [session_id]
        if owner is not None:
            where.append("owner IN (?, ?)")
            params.extend((owner, LEGACY_CONTEXT_OWNER))
        row = self.conn.execute(
            f"""
            SELECT * FROM memories
            WHERE {' AND '.join(where)}
            ORDER BY json_extract(source, '$.snapshot_index') DESC, created_at DESC, rowid DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        return self._row_to_record(row) if row else None

    def link_exists(self, memory_id: str, other_id: str) -> bool:
        """Return whether any edge connects the two memories in either direction."""
        row = self.conn.execute(
            "SELECT 1 FROM memory_links WHERE (src_id = ? AND dst_id = ?) OR (src_id = ? AND dst_id = ?) LIMIT 1",
            (memory_id, other_id, other_id, memory_id),
        ).fetchone()
        return row is not None

    def links_for(self, memory_id: str) -> list[MemoryLink]:
        rows = self.conn.execute(
            "SELECT * FROM memory_links WHERE src_id = ? OR dst_id = ? ORDER BY weight DESC, src_id, dst_id",
            (memory_id, memory_id),
        ).fetchall()
        return [self._row_to_link(row) for row in rows]

    def record_recall(
        self,
        memory_ids: Sequence[str],
        *,
        create_colinks: bool = False,
        helpful: bool = True,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        owner: str | None = None,
    ) -> dict[str, int]:
        """Reinforce or weaken memories recalled together.

        Co-recall is the Hebbian signal of associative memory: memories that are
        useful together should surface together next time. With `helpful=True`
        each call bumps per-memory reinforcement metadata and strengthens
        existing links between every co-recalled pair; `create_colinks=True`
        additionally creates weak `co_recalled` edges for pairs with no existing
        link. With `helpful=False` the recall misled the agent: link weights are
        reduced and memory confidence drops slightly — the self-correction path.
        Negative feedback deliberately leaves `updated_at` alone: touching it
        would reset the freshness-decay clock and boost the memory instead.

        `supersedes` edges carry truth-arbitration direction, not association
        strength, so recall feedback never adjusts them.

        When a requester is given, only memories that requester can see are
        affected — feedback from untrusted surfaces (HTTP/MCP) cannot touch
        another agent's private memories.
        """
        ids = self._recall_eligible_ids(
            memory_ids,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            owner=owner,
        )
        now = utc_now()
        reinforced_links = 0
        created_links = 0
        weakened_links = 0
        for memory_id in ids:
            if helpful:
                self.conn.execute(
                    "UPDATE memories SET access_count = access_count + 1, "
                    "helpful_count = helpful_count + 1, last_accessed_at = ? WHERE id = ?",
                    (now, memory_id),
                )
            else:
                self.conn.execute(
                    "UPDATE memories SET confidence = max(0.0, confidence - ?), "
                    "unhelpful_count = unhelpful_count + 1 WHERE id = ?",
                    (NEGATIVE_FEEDBACK_CONFIDENCE_STEP, memory_id),
                )
        pair_clause = (
            "((src_id = ? AND dst_id = ?) OR (src_id = ? AND dst_id = ?)) AND relation != 'supersedes'"
        )
        for i, src_id in enumerate(ids):
            for dst_id in ids[i + 1:]:
                pair_params = (src_id, dst_id, dst_id, src_id)
                if helpful:
                    cur = self.conn.execute(
                        f"""
                        UPDATE memory_links
                        SET weight = min(1.0, weight + ?),
                            activation_count = activation_count + 1,
                            last_activated_at = ?,
                            updated_at = ?
                        WHERE {pair_clause}
                        """,
                        (CO_RECALL_WEIGHT_STEP, now, now, *pair_params),
                    )
                    if cur.rowcount > 0:
                        reinforced_links += cur.rowcount
                    elif create_colinks and not self._pair_has_supersedes(src_id, dst_id):
                        # A rowcount of 0 can also mean the only edge is a
                        # supersedes (excluded above): never lay a co_recalled
                        # edge over a contradiction, which would re-associate a
                        # superseded memory and double-count it in resonance.
                        self.add_link(
                            MemoryLink(
                                src_id=src_id,
                                dst_id=dst_id,
                                relation="co_recalled",
                                weight=CO_RECALL_INITIAL_WEIGHT,
                                last_activated_at=now,
                                activation_count=1,
                            )
                        )
                        created_links += 1
                else:
                    cur = self.conn.execute(
                        f"""
                        UPDATE memory_links
                        SET weight = max(0.0, weight - ?), updated_at = ?
                        WHERE {pair_clause}
                        """,
                        (CO_RECALL_WEAKEN_STEP, now, *pair_params),
                    )
                    weakened_links += cur.rowcount
        self.conn.commit()
        return {
            "reinforced_memories": len(ids) if helpful else 0,
            "weakened_memories": 0 if helpful else len(ids),
            "reinforced_links": reinforced_links,
            "created_links": created_links,
            "weakened_links": weakened_links,
        }

    def _pair_has_supersedes(self, a: str, b: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM memory_links WHERE relation = 'supersedes' AND "
            "((src_id = ? AND dst_id = ?) OR (src_id = ? AND dst_id = ?)) LIMIT 1",
            (a, b, b, a),
        ).fetchone()
        return row is not None

    def _recall_eligible_ids(
        self,
        memory_ids: Sequence[str],
        *,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        owner: str | None,
    ) -> list[str]:
        ordered = [memory_id for memory_id in dict.fromkeys(memory_ids) if memory_id]
        if not ordered:
            return []
        placeholders = ",".join("?" for _ in ordered)
        where = [f"id IN ({placeholders})"]
        params: list[object] = [*ordered]
        if owner is not None:
            where.append("owner = ?")
            params.append(owner)
        self._append_acl_filter(
            where,
            params,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            alias="",
        )
        visible = {
            row["id"]
            for row in self.conn.execute(
                f"SELECT id FROM memories WHERE {' AND '.join(where)}", params
            ).fetchall()
        }
        return [memory_id for memory_id in ordered if memory_id in visible]


    def _row_to_link(self, row: sqlite3.Row) -> MemoryLink:
        return MemoryLink(
            src_id=row["src_id"], dst_id=row["dst_id"], relation=row["relation"],
            weight=float(row["weight"]), created_at=row["created_at"], updated_at=row["updated_at"],
            last_activated_at=row["last_activated_at"],
            activation_count=int(row["activation_count"] or 0),
            source=json.loads(row["source"] or "{}"),
        )

    def _row_to_record(self, row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"], owner=row["owner"], scope=row["scope"], type=row["type"],
            content=row["content"], summary=row["summary"], tags=json.loads(row["tags"] or "[]"),
            visibility=json.loads(row["visibility"] or "[]"), source=json.loads(row["source"] or "{}"),
            confidence=float(row["confidence"]), importance=float(row["importance"]),
            created_at=row["created_at"], updated_at=row["updated_at"], expires_at=row["expires_at"],
            decay_policy=row["decay_policy"], decay_half_life_days=float(row["decay_half_life_days"]),
            last_accessed_at=row["last_accessed_at"], access_count=int(row["access_count"] or 0),
            pinned=bool(row["pinned"]),
            helpful_count=int(_row_get(row, "helpful_count", 0) or 0),
            unhelpful_count=int(_row_get(row, "unhelpful_count", 0) or 0),
            _validate=False,
        )

    @staticmethod
    def _age_days(value: str, now_dt: datetime) -> float:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (now_dt - parsed).total_seconds() / 86_400)

    @staticmethod
    def _fts_query(query: str) -> str:
        terms = [t.replace('"', ' ').strip() for t in query.split() if t.strip()]
        return " OR ".join(f'"{t}"' for t in terms) if terms else '""'


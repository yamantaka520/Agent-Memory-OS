"""Search, resonance, timeline, consolidation, scoring, and stats methods."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import DefaultDict

from ..constants import (
    CONSOLIDATION_MIN_ACTIVATIONS,
    CONSOLIDATION_MIN_CLUSTER_SIZE,
    CONSOLIDATION_MIN_CLUSTER_WEIGHT,
    DASHBOARD_ACTIVITY_WINDOW_DAYS,
    LINK_DECAY_HALF_LIFE_DAYS,
    MAX_RESONANCE_CANDIDATES,
    MAX_SEMANTIC_CANDIDATES,
    MEMBERSHIP_CACHE_TTL_SECONDS,
    RESONANCE_CONVERGENCE_CAP,
    RESONANCE_HOP_DECAY,
    RESONANCE_MAX_EDGES_PER_NODE,
    SUPERSEDED_SCORE_PENALTY,
)

from ..candidates import Candidate
from ..candidates import CandidateProvider
from ..schema import MemoryLink
from ..schema import MemoryRecord
from ..schema import RecallProfile
from ..schema import SearchResult
from ..schema import utc_now
from ..scoring import effective_score
from ..scoring import freshness_factor
from ..scoring import reinforcement_factor
from ._helpers import _content_fingerprint
from ._helpers import _merge_priority


class RetrievalMixin:
    def search(
        self,
        query: str,
        *,
        owner: str | None = None,
        scope: str | None = None,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        limit: int = 10,
        profile: RecallProfile | None = None,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[SearchResult]:
        """Search memories via dual-track retrieval plus resonance expansion.

        Track A is query-bound FTS5 relevance. Track B is query-independent
        authority recall for bedrock memories. Track C expands direct hits
        through authoritative `memory_links` edges (associative recall). All
        tracks pass the same expiry and requester ACL hard gates before
        scoring/fusion; an optional RecallProfile then applies per-agent soft
        re-weighting to ranking only.
        """
        now = utc_now()
        now_dt = datetime.now(timezone.utc)
        rows = self._fts_rows(
            query,
            owner=owner,
            scope=scope,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            limit=limit,
            now=now,
            since=since,
            until=until,
            time_field=time_field,
        )
        results: dict[str, SearchResult] = {}
        raw_text_scores: dict[str, float] = {}
        for row in rows:
            # bm25() returns more-negative values for stronger matches; map to
            # (0.5, 1.0) so relevance rises with match strength instead of
            # inverting it.
            rank = min(float(row["rank"]), 0.0)
            text_score = (1.0 - rank) / (2.0 - rank)
            raw_text_scores[row["id"]] = text_score
            result = self._score_row(row, text_score=text_score, now_dt=now_dt, reason_prefix="fts")
            results[result.record.id] = result

        # Bedrock recall is query-independent: cap its share of the result
        # window so always-on constants cannot crowd out genuinely relevant
        # lexical/semantic/resonance hits (validation finding, v0.9.x).
        authority_rows = self._authority_rows(
            owner=owner,
            scope=scope,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            limit=max(1, limit // 4),
            now=now,
            since=since,
            until=until,
            time_field=time_field,
        )
        for row in authority_rows:
            source = json.loads(row["source"] or "{}")
            authority_weight = min(max(float(source.get("weight", 10.0)), 0.0), 10.0) / 10.0
            # Fuse the RAW lexical relevance (not the already-metadata-weighted
            # FTS score) with authority weight, so _score_row applies
            # importance/confidence/freshness exactly once.
            text_component = raw_text_scores.get(row["id"], 0.0)
            fused_score = (text_component * 0.3) + (authority_weight * 0.7)
            result = self._score_row(
                row,
                text_score=fused_score,
                now_dt=now_dt,
                reason_prefix="authority_track",
            )
            previous = results.get(result.record.id)
            if previous is None or result.score > previous.score:
                results[result.record.id] = result

        semantic_rows = self._semantic_candidate_rows(
            query,
            owner=owner,
            scope=scope,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            limit=limit,
            now=now,
            since=since,
            until=until,
            time_field=time_field,
        )
        for row, candidate in semantic_rows:
            result = self._score_row(
                row,
                text_score=max(0.0, float(candidate.score)),
                now_dt=now_dt,
                reason_prefix=self._semantic_reason_prefix(candidate),
            )
            previous = results.get(result.record.id)
            if previous is None or result.score > previous.score:
                results[result.record.id] = result

        if self.resonance_hops > 0 and results:
            resonance_results = self._resonance_results(
                seed_scores={memory_id: result.score for memory_id, result in results.items()},
                owner=owner,
                scope=scope,
                requester_agent_id=requester_agent_id,
                requester_team_id=requester_team_id,
                now=now,
                now_dt=now_dt,
                since=since,
                until=until,
                time_field=time_field,
            )
            for result in resonance_results:
                previous = results.get(result.record.id)
                if previous is None or result.score > previous.score:
                    results[result.record.id] = result

        self._apply_supersedes_demotion(results)

        final_results = sorted(results.values(), key=lambda result: result.score, reverse=True)
        if not final_results:
            final_results = self._fallback_candidates(
                owner=owner,
                scope=scope,
                requester_agent_id=requester_agent_id,
                requester_team_id=requester_team_id,
                limit=limit,
                since=since,
                until=until,
                time_field=time_field,
            )
        if profile is not None:
            for result in final_results:
                weight = profile.weight_for(result.record)
                result.score *= weight
                result.reason = f"{result.reason}+profile:{weight:.2f}"
            final_results.sort(key=lambda result: result.score, reverse=True)
        return final_results[:limit]

    def consolidate(self, *, owner: str | None = None, scope: str | None = None) -> dict[str, int]:
        """Write-side hygiene pass: merge exact duplicates, synthesize concepts.

        Both steps only operate within groups sharing identical owner, scope,
        and visibility, so consolidation can never move content across ACL
        boundaries or blend private and public memories into one record.
        """
        duplicates_merged = self._merge_exact_duplicates(owner=owner, scope=scope)
        concepts_created = self._synthesize_corecall_clusters(owner=owner, scope=scope)
        return {"duplicates_merged": duplicates_merged, "concepts_created": concepts_created}

    def _merge_exact_duplicates(self, *, owner: str | None, scope: str | None) -> int:
        where = ["1=1"]
        params: list[object] = []
        if owner:
            where.append("owner = ?")
            params.append(owner)
        if scope:
            where.append("scope = ?")
            params.append(scope)
        rows = self.conn.execute(
            f"SELECT * FROM memories WHERE {' AND '.join(where)}", params
        ).fetchall()
        groups: DefaultDict[tuple, list[sqlite3.Row]] = defaultdict(list)
        for row in rows:
            key = (row["owner"], row["scope"], row["visibility"], _content_fingerprint(row["content"]))
            groups[key].append(row)

        merged = 0
        for group in groups.values():
            if len(group) < 2:
                continue
            # Pinned and authority-track records must never lose to a casual
            # duplicate, regardless of confidence.
            group.sort(key=_merge_priority, reverse=True)
            canonical = group[0]
            for duplicate in group[1:]:
                for link in self.links_for(duplicate["id"]):
                    other_end = link.dst_id if link.src_id == duplicate["id"] else link.src_id
                    if other_end == canonical["id"]:
                        continue
                    if self.link_exists(canonical["id"], other_end):
                        continue
                    src, dst = (
                        (canonical["id"], other_end)
                        if link.src_id == duplicate["id"]
                        else (other_end, canonical["id"])
                    )
                    self.add_link(
                        MemoryLink(
                            src_id=src, dst_id=dst, relation=link.relation,
                            weight=link.weight, last_activated_at=link.last_activated_at,
                            activation_count=link.activation_count, source=link.source,
                        )
                    )
                self.conn.execute(
                    "UPDATE memories SET access_count = access_count + ? WHERE id = ?",
                    (int(duplicate["access_count"] or 0), canonical["id"]),
                )
                self.delete(duplicate["id"])
                merged += 1
        self.conn.commit()
        return merged

    def _synthesize_corecall_clusters(self, *, owner: str | None, scope: str | None) -> int:
        """Turn strongly co-recalled clusters into concept nodes.

        Concept nodes are the cheap recall handle: everyday retrieval hits the
        synthesized summary, and `derived_from` edges lead back to the original
        episodes when detail is needed.
        """
        edges = self.conn.execute(
            """
            SELECT l.src_id, l.dst_id FROM memory_links l
            JOIN memories s ON s.id = l.src_id
            JOIN memories d ON d.id = l.dst_id
            WHERE l.relation = 'co_recalled' AND l.weight >= ? AND l.activation_count >= ?
              AND s.owner = d.owner AND s.scope = d.scope AND s.visibility = d.visibility
            """,
            (CONSOLIDATION_MIN_CLUSTER_WEIGHT, CONSOLIDATION_MIN_ACTIVATIONS),
        ).fetchall()

        parent: dict[str, str] = {}

        def find(node: str) -> str:
            parent.setdefault(node, node)
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        for edge in edges:
            root_a, root_b = find(edge["src_id"]), find(edge["dst_id"])
            if root_a != root_b:
                parent[root_b] = root_a

        clusters: DefaultDict[str, list[str]] = defaultdict(list)
        for node in parent:
            clusters[find(node)].append(node)

        created = 0
        for members in clusters.values():
            if len(members) < CONSOLIDATION_MIN_CLUSTER_SIZE:
                continue
            placeholders = ",".join("?" for _ in members)
            rows = self.conn.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders}) ORDER BY updated_at",
                members,
            ).fetchall()
            if len(rows) < CONSOLIDATION_MIN_CLUSTER_SIZE:
                continue
            first = rows[0]
            if owner and first["owner"] != owner:
                continue
            if scope and first["scope"] != scope:
                continue
            already = self.conn.execute(
                f"SELECT 1 FROM memory_links WHERE relation = 'derived_from' AND dst_id IN ({placeholders}) LIMIT 1",
                members,
            ).fetchone()
            if already:
                continue
            summaries = "; ".join(row["summary"] for row in rows)
            concept = MemoryRecord(
                content=f"Consolidated insight from {len(rows)} related memories: {summaries}",
                owner=first["owner"],
                scope=first["scope"],
                type="note",
                visibility=json.loads(first["visibility"] or "[]"),
                importance=max(float(row["importance"]) for row in rows),
                confidence=sum(float(row["confidence"]) for row in rows) / len(rows),
                source={"auto": "consolidation", "consolidated_from": [row["id"] for row in rows]},
            )
            self.add(concept)
            for row in rows:
                self.add_link(
                    MemoryLink(
                        src_id=concept.id, dst_id=row["id"], relation="derived_from",
                        weight=0.9, source={"auto": "consolidation"},
                    )
                )
            created += 1
        self.conn.commit()
        return created

    def _apply_supersedes_demotion(self, results: dict[str, SearchResult]) -> None:
        """Demote memories whose superseding record is also in the result set.

        `supersedes` is the one directional relation: when both ends survive the
        hard gates, the superseded end is stale by definition and must not
        outrank its replacement. Demotion only fires when the requester can see
        the superseding memory, so edge direction never leaks hidden records.
        """
        if len(results) < 2:
            return
        ids = list(results)
        placeholders = ",".join("?" for _ in ids)
        edges = self.conn.execute(
            f"""
            SELECT src_id, dst_id FROM memory_links
            WHERE relation = 'supersedes'
              AND src_id IN ({placeholders}) AND dst_id IN ({placeholders})
            """,
            [*ids, *ids],
        ).fetchall()
        for edge in edges:
            superseded = results.get(edge["dst_id"])
            if superseded is None or edge["src_id"] not in results:
                continue
            superseded.score *= SUPERSEDED_SCORE_PENALTY
            superseded.reason = f"{superseded.reason}+superseded_by:{edge['src_id']}"

    def _resonance_results(
        self,
        *,
        seed_scores: dict[str, float],
        owner: str | None,
        scope: str | None,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        now: str,
        now_dt: datetime,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[SearchResult]:
        """Expand seed hits through memory_links with ACL-safe traversal.

        Requester-invisible or expired nodes are dropped before they enter the
        frontier, so they are both unreturnable and untraversable: a private
        memory can never bridge two public memories for an unauthorized
        requester, and edge existence never leaks through scores.

        Edges themselves decay: an association that has not been co-activated
        recently contributes less activation than a well-worn one, and each
        frontier node only expands its strongest RESONANCE_MAX_EDGES_PER_NODE
        edges so hub memories cannot flood the cluster.
        """
        visited: set[str] = set(seed_scores)
        frontier: dict[str, float] = dict(seed_scores)
        collected: list[tuple[sqlite3.Row, float, int, str]] = []

        for hop in range(1, self.resonance_hops + 1):
            if not frontier or len(collected) >= MAX_RESONANCE_CANDIDATES:
                break
            frontier_ids = list(frontier)
            placeholders = ",".join("?" for _ in frontier_ids)
            edges = self.conn.execute(
                f"""
                SELECT src_id AS from_id, dst_id AS neighbor_id, weight, relation,
                       last_activated_at, updated_at
                FROM memory_links WHERE src_id IN ({placeholders})
                UNION ALL
                SELECT dst_id AS from_id, src_id AS neighbor_id, weight, relation,
                       last_activated_at, updated_at
                FROM memory_links WHERE dst_id IN ({placeholders})
                """,
                [*frontier_ids, *frontier_ids],
            ).fetchall()

            edges_by_node: DefaultDict[str, list[tuple[float, sqlite3.Row]]] = defaultdict(list)
            for edge in edges:
                if edge["neighbor_id"] in visited:
                    continue
                edge_weight = min(max(float(edge["weight"]), 0.0), 1.0)
                link_age_days = self._age_days(
                    edge["last_activated_at"] or edge["updated_at"], now_dt
                )
                link_freshness = 0.5 ** (link_age_days / LINK_DECAY_HALF_LIFE_DAYS)
                edges_by_node[edge["from_id"]].append((edge_weight * link_freshness, edge))

            contributions: DefaultDict[str, list[tuple[float, str, str]]] = defaultdict(list)
            for from_id, node_edges in edges_by_node.items():
                node_edges.sort(key=lambda item: item[0], reverse=True)
                for effective_weight, edge in node_edges[:RESONANCE_MAX_EDGES_PER_NODE]:
                    activation = frontier[from_id] * effective_weight * RESONANCE_HOP_DECAY
                    contributions[edge["neighbor_id"]].append((activation, from_id, edge["relation"]))

            # Converging evidence: a memory activated from several independent
            # sources resonates more strongly than any single path — sum the
            # contributions, capped so one hub can't be amplified without bound.
            activations: dict[str, tuple[float, str, str, int]] = {}
            for neighbor_id, sources in contributions.items():
                best_activation, best_from, best_relation = max(sources, key=lambda item: item[0])
                total = min(
                    sum(activation for activation, _, _ in sources),
                    best_activation * RESONANCE_CONVERGENCE_CAP,
                )
                activations[neighbor_id] = (total, best_from, best_relation, len(sources))
            if not activations:
                break

            ids = list(activations)
            rows = self._visible_rows_for_ids(
                ids,
                owner=owner,
                scope=scope,
                requester_agent_id=requester_agent_id,
                requester_team_id=requester_team_id,
                now=now,
                since=since,
                until=until,
                time_field=time_field,
            )

            visited.update(ids)
            frontier = {}
            for row in rows:
                activation, from_id, relation, source_count = activations[row["id"]]
                frontier[row["id"]] = activation
                path = f"via:{from_id}:{relation}"
                if source_count > 1:
                    path = f"{path}:converge{source_count}"
                collected.append((row, activation, hop, path))
                if len(collected) >= MAX_RESONANCE_CANDIDATES:
                    break

        return [
            self._score_row(
                row,
                text_score=activation,
                now_dt=now_dt,
                reason_prefix=f"resonance:hop{hop}:{path}",
            )
            for row, activation, hop, path in collected
        ]

    def _fts_rows(
        self,
        query: str,
        *,
        owner: str | None,
        scope: str | None,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        limit: int,
        now: str,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[sqlite3.Row]:
        fts_query = self._fts_query(query)
        where = [
            "memories_fts MATCH ?",
            "(m.expires_at IS NULL OR julianday(m.expires_at) > julianday(?))",
        ]
        params: list[object] = [fts_query, now]
        if owner:
            where.append("m.owner = ?")
            params.append(owner)
        if scope:
            where.append("m.scope = ?")
            params.append(scope)
        self._append_acl_filter(
            where,
            params,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            alias="m.",
        )
        self._append_time_filter(
            where,
            params,
            since=since,
            until=until,
            field=time_field,
            alias="m.",
        )
        params.append(max(limit * 5, limit))
        return self.conn.execute(
            f"""
            SELECT m.*, bm25(memories_fts) AS rank
            FROM memories_fts
            JOIN memories m ON m.id = memories_fts.id
            WHERE {' AND '.join(where)}
            ORDER BY rank, m.importance DESC, m.confidence DESC, m.updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    def _authority_rows(
        self,
        *,
        owner: str | None,
        scope: str | None,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        limit: int,
        now: str,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[sqlite3.Row]:
        where = [
            "(expires_at IS NULL OR julianday(expires_at) > julianday(?))",
            "(json_extract(source, '$.permanence') = 1 AND json_extract(source, '$.weight') >= 10)",
        ]
        params: list[object] = [now]
        if owner:
            where.append("owner = ?")
            params.append(owner)
        if scope:
            where.append("scope = ?")
            params.append(scope)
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
        params.append(max(limit, 1))
        return self.conn.execute(
            f"""
            SELECT * FROM memories
            WHERE {' AND '.join(where)}
            ORDER BY pinned DESC, json_extract(source, '$.weight') DESC,
                     importance DESC, confidence DESC, updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    def _semantic_candidate_rows(
        self,
        query: str,
        *,
        owner: str | None,
        scope: str | None,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        limit: int,
        now: str,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[tuple[sqlite3.Row, Candidate]]:
        """Rejoin untrusted semantic candidates through SQLite and hard gates."""
        if not self.candidate_providers:
            return []

        candidates_by_id: dict[str, Candidate] = {}
        candidate_cap = max(1, min(MAX_SEMANTIC_CANDIDATES, max(limit * 10, limit)))
        # Over-fetch from providers: the ACL/expiry hard gates run AFTER the
        # provider returns, so asking for exactly `limit` can leave the whole
        # semantic track empty for requesters who can't see the global top hits.
        provider_fetch_limit = max(limit, min(candidate_cap, limit * 5))
        for provider in self.candidate_providers:
            provider_name = self._safe_provider_name(provider)
            provider_candidates: dict[str, Candidate] = {}
            raw_seen = 0
            try:
                candidates = provider.candidates(
                    query,
                    owner=owner,
                    scope=scope,
                    requester_agent_id=requester_agent_id,
                    requester_team_id=requester_team_id,
                    limit=provider_fetch_limit,
                )
                for raw_candidate in candidates:
                    raw_seen += 1
                    if raw_seen > candidate_cap:
                        break
                    candidate = self._coerce_semantic_candidate(raw_candidate, provider_name=provider_name)
                    if candidate is None:
                        continue
                    previous = provider_candidates.get(candidate.memory_id)
                    if previous is None or candidate.score > previous.score:
                        provider_candidates[candidate.memory_id] = candidate
                    if len(provider_candidates) >= candidate_cap:
                        break
            except Exception:
                # Candidate providers are optional sidecars. Backend failure must
                # discard provider-local partial output and degrade to
                # authoritative SQLite/FTS/fallback retrieval.
                continue
            for memory_id, candidate in provider_candidates.items():
                previous = candidates_by_id.get(memory_id)
                if previous is None or candidate.score > previous.score:
                    candidates_by_id[memory_id] = candidate
                if len(candidates_by_id) >= candidate_cap:
                    break
            if len(candidates_by_id) >= candidate_cap:
                break

        if not candidates_by_id:
            return []

        rows = self._visible_rows_for_ids(
            list(candidates_by_id),
            owner=owner,
            scope=scope,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            now=now,
            since=since,
            until=until,
            time_field=time_field,
        )
        return [(row, candidates_by_id[row["id"]]) for row in rows]

    def _visible_rows_for_ids(
        self,
        ids: list[str],
        *,
        owner: str | None,
        scope: str | None,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        now: str,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[sqlite3.Row]:
        """Rejoin untrusted candidate ids through the ACL/expiry hard gates.

        This is the single security gate for every id-producing retrieval
        track (semantic sidecars, resonance expansion): keep it in one place so
        a future ACL change cannot diverge between tracks.
        """
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        where = [
            f"id IN ({placeholders})",
            "(expires_at IS NULL OR julianday(expires_at) > julianday(?))",
        ]
        params: list[object] = [*ids, now]
        if owner:
            where.append("owner = ?")
            params.append(owner)
        if scope:
            where.append("scope = ?")
            params.append(scope)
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
        return self.conn.execute(
            f"SELECT * FROM memories WHERE {' AND '.join(where)}",
            params,
        ).fetchall()

    @classmethod
    def _coerce_semantic_candidate(cls, raw_candidate: object, *, provider_name: str) -> Candidate | None:
        memory_id = getattr(raw_candidate, "memory_id", None)
        if not isinstance(memory_id, str):
            return None
        memory_id = memory_id.strip()
        if not memory_id:
            return None

        raw_score = getattr(raw_candidate, "score", None)
        if raw_score is None:
            return None
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(score):
            return None
        score = min(max(score, 0.0), 1.0)

        raw_rank = getattr(raw_candidate, "rank", None)
        rank = raw_rank if isinstance(raw_rank, int) else None
        reason = cls._safe_semantic_label(getattr(raw_candidate, "reason", ""))
        return Candidate(
            memory_id=memory_id,
            provider=provider_name,
            score=score,
            rank=rank,
            reason=reason,
        )

    @staticmethod
    def _safe_provider_name(provider: CandidateProvider) -> str:
        try:
            raw_name = provider.name
        except Exception:
            raw_name = provider.__class__.__name__
        return RetrievalMixin._safe_semantic_label(raw_name)

    @staticmethod
    def _safe_semantic_label(value: object, *, max_length: int = 80) -> str:
        try:
            text = "" if value is None else str(value)
        except Exception:
            text = "unknown"
        cleaned = "".join(char if char.isalnum() or char in {"_", "-", ":", "."} else "_" for char in text)
        return cleaned[:max_length] or "unknown"

    @staticmethod
    def _semantic_reason_prefix(candidate: Candidate) -> str:
        reason = f"semantic:{candidate.provider}"
        if candidate.reason:
            reason = f"{reason}:{candidate.reason}"
        return reason

    def _append_acl_filter(
        self,
        where: list[str],
        params: list[object],
        *,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        alias: str,
    ) -> None:
        if not requester_agent_id:
            return
        acl_clauses = [
            f"{alias}owner = ?",
            f"EXISTS (SELECT 1 FROM json_each({alias}visibility) WHERE value = 'global')",
            f"EXISTS (SELECT 1 FROM json_each({alias}visibility) WHERE value = ?)",
        ]
        params.extend([requester_agent_id, f"agent:{requester_agent_id}"])
        # Registered team memberships resolve automatically: an agent in the
        # registry sees its teams' memories without callers wiring
        # requester_team_id through every call site.
        team_ids = list(dict.fromkeys(
            ([requester_team_id] if requester_team_id else [])
            + self._cached_teams_for(requester_agent_id)
        ))
        for team_id in team_ids:
            acl_clauses.extend(
                [
                    f"EXISTS (SELECT 1 FROM json_each({alias}visibility) WHERE value = 'team' AND json_extract({alias}source, '$.team_id') = ?)",
                    f"EXISTS (SELECT 1 FROM json_each({alias}visibility) WHERE value = ?)",
                ]
            )
            params.extend([team_id, f"team:{team_id}"])
        # Project memberships resolve the same way: project:<id> memory is
        # visible only to that project's members (a subset of the team).
        for project_id in self._cached_projects_for(requester_agent_id):
            acl_clauses.append(
                f"EXISTS (SELECT 1 FROM json_each({alias}visibility) WHERE value = ?)"
            )
            params.append(f"project:{project_id}")
        where.append("(" + " OR ".join(acl_clauses) + ")")

    def timeline(
        self,
        *,
        around: str | None = None,
        anchor_id: str | None = None,
        window_seconds: float = 3600.0,
        requester_agent_id: str | None = None,
        requester_team_id: str | None = None,
        time_field: str = "created_at",
        limit: int = 20,
    ) -> list[dict[str, object]]:
        """Memories recorded near a moment in time, nearest first.

        This is the temporal counterpart to `memory_links`: links capture
        associations someone asserted, while a timeline surfaces the ones that
        simply happened together. Debugging sessions, incidents and decisions
        arrive in bursts, so "what else was I recording when I learned this"
        recovers context that no explicit link records.

        Anchor on a memory (`anchor_id`, which also reads its own stamp through
        the ACL gate, so you cannot use an invisible memory as a probe) or on a
        bare timestamp (`around`). Results carry `offset_seconds`, signed, so a
        caller can tell what came before the anchor from what came after.
        """
        if not around and not anchor_id:
            raise ValueError("timeline requires around=<stamp> or anchor_id=<id>")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if time_field not in self.TIME_FIELDS:
            raise ValueError(f"time field must be one of {list(self.TIME_FIELDS)}")

        if anchor_id:
            anchor = self.get_visible(
                anchor_id,
                requester_agent_id=requester_agent_id,
                requester_team_id=requester_team_id,
            )
            if anchor is None:
                # Indistinguishable from "does not exist" on purpose: an
                # anchor the requester cannot see must not be probeable.
                return []
            around = getattr(anchor, time_field, None) or anchor.created_at

        centre = datetime.fromisoformat(str(around).replace("Z", "+00:00"))
        if centre.tzinfo is None:
            centre = centre.replace(tzinfo=timezone.utc)
        delta = timedelta(seconds=window_seconds)
        since = (centre - delta).astimezone(timezone.utc).isoformat(timespec="seconds")
        until = (centre + delta).astimezone(timezone.utc).isoformat(timespec="seconds")

        where: list[str] = ["(expires_at IS NULL OR julianday(expires_at) > julianday(?))"]
        params: list[object] = [utc_now()]
        self._append_acl_filter(
            where,
            params,
            requester_agent_id=requester_agent_id,
            requester_team_id=requester_team_id,
            alias="",
        )
        self._append_time_filter(
            where, params, since=since, until=until, field=time_field, alias=""
        )
        if anchor_id:
            where.append("id != ?")
            params.append(anchor_id)
        rows = self.conn.execute(
            f"SELECT * FROM memories WHERE {' AND '.join(where)} "
            f"ORDER BY abs(julianday({time_field}) - julianday(?)) LIMIT ?",
            params + [centre.isoformat(timespec="seconds"), max(1, limit)],
        ).fetchall()

        out: list[dict[str, object]] = []
        for row in rows:
            stamp = row[time_field]
            moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            out.append({
                "record": self._row_to_record(row),
                "offset_seconds": (moment - centre).total_seconds(),
                "at": stamp,
            })
        return out

    TIME_FIELDS = ("created_at", "updated_at", "last_accessed_at")

    def _append_time_filter(
        self,
        where: list[str],
        params: list[object],
        *,
        since: str | None,
        until: str | None,
        field: str = "created_at",
        alias: str = "",
    ) -> None:
        """Restrict a recall query to a time window.

        Recency already tilts *ranking* through the freshness factor, but that
        can only reorder what a query already matched — it cannot answer "what
        did I learn that week". This narrows the candidate set instead, and it
        is deliberately a sibling of `_append_acl_filter`, called at the same
        sites: a time window must compose with the ACL gate, never replace it.

        `field` picks which clock the window applies to, because they mean
        different things: `created_at` is when the memory was formed (the
        default — "when did I learn this"), `updated_at` when it last changed,
        `last_accessed_at` when it was last recalled.

        Bounds are half-open [since, until) so adjacent windows tile without
        double-counting a record on the boundary. Comparison is lexical, which
        is correct because every stamp is written by `utc_now()` in a single
        zero-padded UTC format; a caller-supplied local-offset stamp would
        compare wrongly, so callers normalize before reaching here.
        """
        if field not in self.TIME_FIELDS:
            raise ValueError(f"time field must be one of {list(self.TIME_FIELDS)}")
        column = f"{alias}{field}"
        if since:
            # last_accessed_at is NULL until first recall; a NULL can never be
            # "after" a bound, so those rows correctly drop out of the window.
            where.append(f"{column} IS NOT NULL AND {column} >= ?")
            params.append(since)
        if until:
            where.append(f"{column} IS NOT NULL AND {column} < ?")
            params.append(until)

    # Team memberships are cached for one search's worth of ACL clauses. A
    # membership change made through THIS store invalidates immediately; a
    # change from another process/connection (WAL multi-writer) is picked up
    # within this TTL instead of persisting until restart.
    _TEAMS_CACHE_TTL_SECONDS = MEMBERSHIP_CACHE_TTL_SECONDS

    def _cached_teams_for(self, agent_id: str) -> list[str]:
        cache = getattr(self, "_teams_cache", None)
        now = time.monotonic()
        if cache is None or now - getattr(self, "_teams_cache_at", 0.0) > self._TEAMS_CACHE_TTL_SECONDS:
            cache = self._teams_cache = {}
            self._teams_cache_at = now
        if agent_id not in cache:
            cache[agent_id] = self.teams_for(agent_id)
        return cache[agent_id]

    def _cached_projects_for(self, agent_id: str) -> list[str]:
        cache = getattr(self, "_projects_cache", None)
        now = time.monotonic()
        if cache is None or now - getattr(self, "_projects_cache_at", 0.0) > self._TEAMS_CACHE_TTL_SECONDS:
            cache = self._projects_cache = {}
            self._projects_cache_at = now
        if agent_id not in cache:
            cache[agent_id] = self.projects_for(agent_id)
        return cache[agent_id]

    def _score_row(
        self,
        row: sqlite3.Row,
        *,
        text_score: float,
        now_dt: datetime,
        reason_prefix: str,
    ) -> SearchResult:
        age_days = self._age_days(row["updated_at"], now_dt)
        freshness = freshness_factor(
            row["decay_policy"],
            age_days=age_days,
            half_life_days=float(row["decay_half_life_days"]),
            pinned=bool(row["pinned"]),
        )
        reinforcement = reinforcement_factor(int(row["access_count"] or 0))
        score = effective_score(
            text_score=text_score,
            importance=float(row["importance"]),
            confidence=float(row["confidence"]),
            freshness=freshness,
            reinforcement=reinforcement,
        )
        reason = f"{reason_prefix}+metadata+freshness:{freshness:.3f}+reinforcement:{reinforcement:.3f}"
        return SearchResult(record=self._row_to_record(row), score=score, reason=reason)

    def _fallback_candidates(
        self,
        *,
        owner: str | None,
        scope: str | None,
        requester_agent_id: str | None,
        requester_team_id: str | None,
        limit: int,
        since: str | None = None,
        until: str | None = None,
        time_field: str = "created_at",
    ) -> list[SearchResult]:
        where = ["(expires_at IS NULL OR julianday(expires_at) > julianday(?))"]
        params: list[object] = [utc_now()]
        if owner:
            where.append("owner = ?")
            params.append(owner)
        if scope:
            where.append("scope = ?")
            params.append(scope)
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
        params.append(max(limit, 1))
        rows = self.conn.execute(
            f"""
            SELECT * FROM memories
            WHERE {' AND '.join(where)}
            ORDER BY pinned DESC, importance DESC, confidence DESC, updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        results: list[SearchResult] = []
        now_dt = datetime.now(timezone.utc)
        for row in rows:
            age_days = self._age_days(row["updated_at"], now_dt)
            freshness = freshness_factor(
                row["decay_policy"],
                age_days=age_days,
                half_life_days=float(row["decay_half_life_days"]),
                pinned=bool(row["pinned"]),
            )
            reinforcement = reinforcement_factor(int(row["access_count"] or 0))
            score = effective_score(
                text_score=0.05,
                importance=float(row["importance"]),
                confidence=float(row["confidence"]),
                freshness=freshness,
                reinforcement=reinforcement,
            )
            reason = f"fallback:pinned_recent+freshness:{freshness:.3f}+reinforcement:{reinforcement:.3f}"
            results.append(SearchResult(record=self._row_to_record(row), score=score, reason=reason))
        results.sort(key=lambda result: result.score, reverse=True)
        return results

    def stats(self) -> dict[str, int]:
        total = self.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        by_scope = dict(self.conn.execute("SELECT scope, COUNT(*) FROM memories GROUP BY scope").fetchall())
        by_type = dict(self.conn.execute("SELECT type, COUNT(*) FROM memories GROUP BY type").fetchall())
        links = self.conn.execute("SELECT COUNT(*) FROM memory_links").fetchone()[0]
        return {"total": total, "by_scope": by_scope, "by_type": by_type, "links": links}

    def dashboard_stats(self, *, activity_days: int = DASHBOARD_ACTIVITY_WINDOW_DAYS) -> dict[str, object]:
        """Aggregate figures for the console dashboard."""
        now = utc_now()
        base = self.stats()
        pinned = self.conn.execute("SELECT COUNT(*) FROM memories WHERE pinned = 1").fetchone()[0]
        expired = self.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE expires_at IS NOT NULL "
            "AND julianday(expires_at) <= julianday(?)",
            (now,),
        ).fetchone()[0]
        by_owner = dict(
            self.conn.execute(
                "SELECT owner, COUNT(*) FROM memories GROUP BY owner ORDER BY COUNT(*) DESC LIMIT 6"
            ).fetchall()
        )
        by_relation = dict(
            self.conn.execute("SELECT relation, COUNT(*) FROM memory_links GROUP BY relation").fetchall()
        )
        top_recalled = [
            {"id": row["id"], "summary": row["summary"], "access_count": int(row["access_count"])}
            for row in self.conn.execute(
                "SELECT id, summary, access_count FROM memories WHERE access_count > 0 "
                "ORDER BY access_count DESC, updated_at DESC LIMIT 5"
            ).fetchall()
        ]
        today = datetime.now(timezone.utc).date()
        days = [(today - timedelta(days=offset)).isoformat() for offset in range(activity_days - 1, -1, -1)]
        counted = dict(
            self.conn.execute(
                "SELECT substr(created_at, 1, 10) AS day, COUNT(*) FROM memories "
                "WHERE substr(created_at, 1, 10) >= ? GROUP BY day",
                (days[0],),
            ).fetchall()
        )
        linked = self.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE id IN "
            "(SELECT src_id FROM memory_links UNION SELECT dst_id FROM memory_links)"
        ).fetchone()[0]
        stale_cutoff = (datetime.now(timezone.utc) - timedelta(days=int(LINK_DECAY_HALF_LIFE_DAYS))).isoformat(timespec="seconds")
        stale_links = self.conn.execute(
            "SELECT COUNT(*) FROM memory_links WHERE COALESCE(last_activated_at, updated_at) < ?",
            (stale_cutoff,),
        ).fetchone()[0]
        top_hubs = [
            {"id": row["id"], "summary": row["summary"], "degree": int(row["degree"])}
            for row in self.conn.execute(
                """
                SELECT m.id, m.summary, COUNT(*) AS degree FROM (
                    SELECT src_id AS memory_id FROM memory_links
                    UNION ALL SELECT dst_id FROM memory_links
                ) endpoints JOIN memories m ON m.id = endpoints.memory_id
                GROUP BY m.id ORDER BY degree DESC LIMIT 3
                """
            ).fetchall()
        ]
        graph_health = {
            "linked_memories": int(linked),
            "orphan_memories": int(base["total"]) - int(linked),
            "avg_degree": round(2 * int(base["links"]) / max(1, int(base["total"])), 2),
            "stale_links": int(stale_links),
            "top_hubs": top_hubs,
        }
        archived = self.conn.execute("SELECT COUNT(*) FROM memories_archive").fetchone()[0]
        return base | {
            "archived": int(archived),
            "graph_health": graph_health,
            "pinned": int(pinned),
            "expired": int(expired),
            "by_owner": by_owner,
            "by_relation": by_relation,
            "top_recalled": top_recalled,
            "activity": [{"day": day, "count": int(counted.get(day, 0))} for day in days],
        }

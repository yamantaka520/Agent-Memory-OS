"""Agent, owner, team, and project storage methods."""

from __future__ import annotations

import json
from typing import Sequence

from ..constants import (
    LEGACY_CONTEXT_OWNER,
)

from ..schema import utc_now


class OrgMixin:
    AGENT_KINDS = {"claude-code", "codex", "openclaw", "hermes", "agy", "custom"}

    def register_agent(
        self,
        agent_id: str,
        *,
        display_name: str = "",
        kind: str = "custom",
        teams: Sequence[str] | None = None,
        notes: str = "",
    ) -> dict[str, object]:
        agent_id = agent_id.strip()
        if not agent_id:
            raise ValueError("agent id must be non-empty")
        if kind not in self.AGENT_KINDS:
            raise ValueError(f"kind must be one of {sorted(self.AGENT_KINDS)}")
        # teams=None means "leave team membership alone" (e.g. editing an
        # agent's display name); only an explicit list reconciles membership,
        # so a metadata-only update never wipes Teams-tab-managed memberships.
        team_list = (
            sorted({team.strip() for team in teams if team.strip()})
            if teams is not None else None
        )
        self.conn.execute(
            """
            INSERT INTO agents(id, display_name, kind, teams, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              display_name = excluded.display_name,
              kind = excluded.kind,
              notes = excluded.notes
            """ + ("" if team_list is None else ", teams = excluded.teams"),
            (agent_id, display_name, kind, json.dumps(team_list or []), notes, utc_now()),
        )
        # team_members is authoritative for ACL: reconcile this agent's rows to
        # the declared list (create missing teams), so declaring an agent's
        # teams == setting its team membership. The agents.teams column is kept
        # as a denormalized convenience only.
        if team_list is not None:
            self._reconcile_agent_teams(agent_id, team_list)
        self.conn.commit()
        self._invalidate_membership_caches()
        return self.get_agent(agent_id)

    def _reconcile_agent_teams(self, agent_id: str, team_list: Sequence[str]) -> None:
        now = utc_now()
        wanted = {t for t in team_list if t}
        current = {r[0] for r in self.conn.execute(
            "SELECT team_id FROM team_members WHERE agent_id = ?", (agent_id,)
        ).fetchall()}
        for team_id in wanted - current:
            self.conn.execute(
                "INSERT OR IGNORE INTO teams(id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (team_id, team_id, now, now),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO team_members(team_id, agent_id) VALUES (?, ?)",
                (team_id, agent_id),
            )
            self._touch_team(team_id)  # membership change -> version bump for sync
        for team_id in current - wanted:
            self._remove_team_member_row(team_id, agent_id)

    def get_agent(self, agent_id: str) -> dict[str, object] | None:
        row = self.conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"], "display_name": row["display_name"], "kind": row["kind"],
            "teams": self.teams_for(row["id"]), "notes": row["notes"],
            "created_at": row["created_at"], "last_seen_at": row["last_seen_at"],
        }

    def list_agents(self) -> list[dict[str, object]]:
        rows = self.conn.execute("SELECT id FROM agents ORDER BY id").fetchall()
        agents = []
        for row in rows:
            agent = self.get_agent(row["id"])
            agent["memory_count"] = self.conn.execute(
                "SELECT COUNT(*) FROM memories WHERE owner = ?", (row["id"],)
            ).fetchone()[0]
            agents.append(agent)
        return agents

    def remove_agent(self, agent_id: str) -> bool:
        cur = self.conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
        self.conn.execute("DELETE FROM team_members WHERE agent_id = ?", (agent_id,))
        self.conn.execute("DELETE FROM project_members WHERE agent_id = ?", (agent_id,))
        self.conn.commit()
        self._invalidate_membership_caches()
        return cur.rowcount > 0

    def owner_counts(self) -> list[dict[str, object]]:
        """Memory count per owner (live + archived), newest-active first.

        Powers the console's owner/identity panel and the "some memories are
        owned by an identity you are not browsing as" hint: an owner with
        memories that no current identity can see is otherwise invisible.
        """
        live = {r["owner"]: r["n"] for r in self.conn.execute(
            "SELECT owner, COUNT(*) AS n FROM memories GROUP BY owner")}
        arch = {r["owner"]: r["n"] for r in self.conn.execute(
            "SELECT owner, COUNT(*) AS n FROM memories_archive GROUP BY owner")}
        legacy_deliveries = int(self.conn.execute(
            "SELECT COUNT(*) FROM session_recall_log WHERE owner = ?",
            (LEGACY_CONTEXT_OWNER,),
        ).fetchone()[0])
        registered = {a["id"] for a in self.list_agents()}
        owners = sorted(set(live) | set(arch))
        if legacy_deliveries and LEGACY_CONTEXT_OWNER not in owners:
            owners.append(LEGACY_CONTEXT_OWNER)
        return [
            {"owner": o, "memories": live.get(o, 0), "archived": arch.get(o, 0),
             "registered_agent": o in registered,
             "context_deliveries": legacy_deliveries if o == LEGACY_CONTEXT_OWNER else 0,
             "classification_required": o == LEGACY_CONTEXT_OWNER}
            for o in owners
        ]

    def reassign_owner(self, old_owner: str, new_owner: str) -> dict[str, int]:
        """Move every reference from `old_owner` to `new_owner`, atomically.

        Unlike `rename_agent`, this MERGES: `new_owner` may already exist (its
        memories/memberships are kept and the old owner's folded in). Use it to
        re-attribute memories written under a fallback owner (e.g. 'default')
        to a real agent identity. Moves memory ownership, archived rows,
        `agent:<old>` ACL grants (bumping the ACL clock so peers converge),
        team/project memberships (dedup on conflict), recall profiles, and the
        agents-registry row if present. Requester-scoped delivery history moves
        with the owner as well. Returns per-table change counts.
        """
        old_owner = old_owner.strip()
        new_owner = new_owner.strip()
        if not old_owner or not new_owner:
            raise ValueError("reassign_owner requires non-empty ids")
        if old_owner == new_owner:
            raise ValueError("old and new owner are identical")

        counts: dict[str, int] = {}
        now = utc_now()
        with self.conn:  # one transaction — all or nothing
            counts["memories_owner"] = self.conn.execute(
                "UPDATE memories SET owner = ? WHERE owner = ?", (new_owner, old_owner)
            ).rowcount
            counts["archive_owner"] = self.conn.execute(
                "UPDATE memories_archive SET owner = ? WHERE owner = ?", (new_owner, old_owner)
            ).rowcount
            old_token = json.dumps(f"agent:{old_owner}", ensure_ascii=False)
            new_token = json.dumps(f"agent:{new_owner}", ensure_ascii=False)
            counts["visibility_grants"] = self.conn.execute(
                "UPDATE memories SET visibility = replace(visibility, ?, ?),"
                " acl_updated_at = ? WHERE visibility LIKE ?",
                (old_token, new_token, now, f'%"agent:{old_owner}"%'),
            ).rowcount
            # Agents registry: rename the row if the target is free, else drop
            # the old row (memberships below are merged onto new_owner anyway).
            if self.conn.execute("SELECT 1 FROM agents WHERE id = ?", (old_owner,)).fetchone():
                if self.conn.execute("SELECT 1 FROM agents WHERE id = ?", (new_owner,)).fetchone():
                    self.conn.execute("DELETE FROM agents WHERE id = ?", (old_owner,))
                    counts["agents_registry"] = 1
                else:
                    counts["agents_registry"] = self.conn.execute(
                        "UPDATE agents SET id = ? WHERE id = ?", (new_owner, old_owner)
                    ).rowcount
            else:
                counts["agents_registry"] = 0
            counts["team_memberships"] = self.conn.execute(
                "UPDATE OR IGNORE team_members SET agent_id = ? WHERE agent_id = ?",
                (new_owner, old_owner),
            ).rowcount
            counts["project_memberships"] = self.conn.execute(
                "UPDATE OR IGNORE project_members SET agent_id = ? WHERE agent_id = ?",
                (new_owner, old_owner),
            ).rowcount
            self.conn.execute("DELETE FROM team_members WHERE agent_id = ?", (old_owner,))
            self.conn.execute("DELETE FROM project_members WHERE agent_id = ?", (old_owner,))
            counts["recall_profiles"] = self.conn.execute(
                "UPDATE OR REPLACE recall_profiles SET agent_id = ? WHERE agent_id = ?",
                (new_owner, old_owner),
            ).rowcount
            delivery_rows = int(self.conn.execute(
                "SELECT COUNT(*) FROM session_recall_log WHERE owner = ?",
                (old_owner,),
            ).fetchone()[0])
            if delivery_rows:
                self.conn.execute(
                    "INSERT OR IGNORE INTO session_recall_log"
                    "(owner, session_id, memory_id, delivered_at) "
                    "SELECT ?, session_id, memory_id, delivered_at "
                    "FROM session_recall_log WHERE owner = ?",
                    (new_owner, old_owner),
                )
                self.conn.execute(
                    "DELETE FROM session_recall_log WHERE owner = ?",
                    (old_owner,),
                )
            counts["context_deliveries"] = delivery_rows
        self._invalidate_membership_caches()
        return counts

    def rename_agent(self, old_id: str, new_id: str) -> dict[str, int]:
        """Rename an agent identity to a NEW (non-existent) id, atomically.

        Like `reassign_owner` but with a guard: the target id must not already
        exist, so a rename can never silently merge two identities. To merge
        into an existing identity, use `reassign_owner`.
        """
        old_id = old_id.strip()
        new_id = new_id.strip()
        if not old_id or not new_id:
            raise ValueError("rename_agent requires non-empty ids")
        if old_id == new_id:
            raise ValueError("old and new agent ids are identical")
        if self.conn.execute("SELECT 1 FROM agents WHERE id = ?", (new_id,)).fetchone():
            raise ValueError(f"agent id already exists: {new_id}")
        return self.reassign_owner(old_id, new_id)

    def join_team_and_register_peer(
        self, team_id: str, agent_id: str, *,
        peer_url: str = "", peer_token: str | None = None, peer_name: str = "",
    ) -> None:
        """Add an agent to a team AND register the joining node as a peer in
        ONE transaction (used by pairing redemption).

        The individual add_* helpers each commit, so calling them in sequence
        is not atomic — a failure between them leaves a ghost team member.
        This does all writes under a single commit: either the joiner is fully
        wired up or nothing changed.
        """
        if self.get_team(team_id) is None:
            raise KeyError(f"team not found: {team_id}")
        url = ""
        if peer_url:
            url = peer_url.strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                raise ValueError("peer URL must start with http:// or https://")
        with self.conn:  # single atomic transaction (no inner commits below)
            now = utc_now()
            # Register the joining agent in the registry, not just touch it: a
            # remote node joining by pairing has no prior row here, and an
            # UPDATE would no-op and leave it invisible in the Agents tab
            # (member of the team, but not a known identity). INSERT it as a
            # 'custom' agent named after its node; on re-join only bump the
            # clock so an operator-set display_name/kind is never clobbered.
            self.conn.execute(
                "INSERT INTO agents(id, display_name, kind, teams, notes, created_at, last_seen_at)"
                " VALUES (?, ?, 'custom', '[]', '', ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET last_seen_at = excluded.last_seen_at",
                (agent_id, peer_name or agent_id, now, now))
            self.conn.execute(
                "INSERT OR IGNORE INTO team_members(team_id, agent_id) VALUES (?, ?)",
                (team_id, agent_id))
            self._touch_team(team_id)
            self._org_audit("add_team_member",
                            f"{agent_id} -> team:{team_id}", "pairing-invite")
            if url:
                self.conn.execute(
                    "INSERT INTO sync_peers(url, token, added_at, policy, name)"
                    " VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT(url) DO UPDATE SET token=excluded.token,"
                    " policy=excluded.policy, name=excluded.name",
                    (url, peer_token, now, f"team:{team_id}", peer_name or agent_id))
        self._invalidate_membership_caches()

    def update_peer_name(self, url: str, name: str) -> bool:
        """Refresh a peer's display name (from its advertised node identity)."""
        name = (name or "").strip()
        if not name:
            return False
        cursor = self.conn.execute(
            "UPDATE sync_peers SET name = ? WHERE url = ? AND name != ?",
            (name, url.strip().rstrip("/"), name),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def touch_agent(self, agent_id: str) -> None:
        """Record activity for a registered agent (no-op for unknown ids)."""
        self.conn.execute(
            "UPDATE agents SET last_seen_at = ? WHERE id = ?", (utc_now(), agent_id)
        )
        self.conn.commit()

    def teams_for(self, agent_id: str | None) -> list[str]:
        if not agent_id:
            return []
        rows = self.conn.execute(
            "SELECT team_id FROM team_members WHERE agent_id = ? ORDER BY team_id", (agent_id,)
        ).fetchall()
        return [r[0] for r in rows]

    def projects_for(self, agent_id: str | None) -> list[str]:
        if not agent_id:
            return []
        rows = self.conn.execute(
            "SELECT project_id FROM project_members WHERE agent_id = ? ORDER BY project_id",
            (agent_id,),
        ).fetchall()
        return [r[0] for r in rows]

    def suggested_peer_policy(self, agent_id: str) -> dict[str, object]:
        """Advisory: the tightest sync policy that still covers what an agent is
        entitled to, derived from local membership. The MANUAL policy set on a
        peer remains the enforced upper bound (see sync org_scope) — this only
        ever *narrows* a suggestion, never widens access:

        - member of exactly one team and no narrower project -> 'team:<id>'
        - member of exactly one project                      -> 'project:<id>'
        - member of nothing                                  -> 'shared'
        - multiple teams/projects (not expressible as one scope) -> 'shared',
          with the full entitlement list returned so an operator can choose.

        Returns {policy, teams, projects}. Never returns 'full' (that is a
        deliberate own-replica choice, not something to infer).
        """
        teams = self.teams_for(agent_id)
        projects = self.projects_for(agent_id)
        if len(projects) == 1 and not (len(teams) > 1):
            policy = f"project:{projects[0]}"
        elif len(teams) == 1 and not projects:
            policy = f"team:{teams[0]}"
        else:
            policy = "shared"
        return {"policy": policy, "teams": teams, "projects": projects}

    # ---------- team management ----------

    def create_team(self, team_id: str, *, name: str = "") -> dict[str, object]:
        team_id = team_id.strip()
        if not team_id:
            raise ValueError("team id must be non-empty")
        now = utc_now()
        self.conn.execute(
            "INSERT INTO teams(id, name, created_at, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at",
            (team_id, name or team_id, now, now),
        )
        self._org_audit("create_team", team_id)
        self.conn.commit()
        return self.get_team(team_id)

    def get_team(self, team_id: str) -> dict[str, object] | None:
        row = self.conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if row is None:
            return None
        members = [r[0] for r in self.conn.execute(
            "SELECT agent_id FROM team_members WHERE team_id = ? ORDER BY agent_id", (team_id,)
        ).fetchall()]
        projects = [r[0] for r in self.conn.execute(
            "SELECT id FROM projects WHERE team_id = ? ORDER BY id", (team_id,)
        ).fetchall()]
        return {"id": row["id"], "name": row["name"], "created_at": row["created_at"],
                "updated_at": row["updated_at"], "members": members, "projects": projects}

    def list_teams(self) -> list[dict[str, object]]:
        rows = self.conn.execute("SELECT id FROM teams ORDER BY id").fetchall()
        return [self.get_team(r[0]) for r in rows]

    def delete_team(self, team_id: str) -> bool:
        # Cascade: the team's projects, and all memberships, go with it.
        project_ids = [r[0] for r in self.conn.execute(
            "SELECT id FROM projects WHERE team_id = ?", (team_id,)
        ).fetchall()]
        for pid in project_ids:
            self.conn.execute("DELETE FROM project_members WHERE project_id = ?", (pid,))
            self._strip_visibility_grant(f"project:{pid}")
        self.conn.execute("DELETE FROM projects WHERE team_id = ?", (team_id,))
        self.conn.execute("DELETE FROM team_members WHERE team_id = ?", (team_id,))
        cur = self.conn.execute("DELETE FROM teams WHERE id = ?", (team_id,))
        # Revoke the now-orphaned grant so a reused team id can't resurrect
        # read access to the old team's scoped memory. Two grant schemes carry
        # team visibility (see _append_acl_filter): the explicit `team:<id>`
        # value AND the legacy bare `team` value keyed by source.team_id. Strip
        # both, else a reused id resurrects access through the bare scheme.
        self._strip_visibility_grant(f"team:{team_id}")
        self._strip_bare_team_grant(team_id)
        # Tombstones so the deletion (and its projects') propagates over sync.
        for pid in project_ids:
            self._org_tombstone("project", pid)
        self._org_tombstone("team", team_id)
        self._org_audit("delete_team", team_id)
        self.conn.commit()
        self._invalidate_membership_caches()
        return cur.rowcount > 0

    def _strip_visibility_grant(self, grant: str) -> None:
        """Remove one `team:<id>`/`project:<id>`/`agent:<id>` grant from every
        memory's visibility. Used when a scope is deleted so a reused id cannot
        resurrect access. ACL-only change — does not touch updated_at."""
        self.conn.execute(
            """
            UPDATE memories
            SET visibility = COALESCE(
                (SELECT json_group_array(value) FROM json_each(memories.visibility)
                 WHERE value != ?), '[]')
            WHERE EXISTS (SELECT 1 FROM json_each(memories.visibility) WHERE value = ?)
            """,
            (grant, grant),
        )

    def _strip_bare_team_grant(self, team_id: str) -> None:
        """Remove the legacy bare `team` grant from memories keyed to this team
        via source.team_id. The bare scheme is invisible to
        `_strip_visibility_grant`'s single-string match, so a deleted team's id,
        if reused, would otherwise resurrect read access through it."""
        self.conn.execute(
            """
            UPDATE memories
            SET visibility = COALESCE(
                (SELECT json_group_array(value) FROM json_each(memories.visibility)
                 WHERE value != 'team'), '[]')
            WHERE json_extract(source, '$.team_id') = ?
              AND EXISTS (SELECT 1 FROM json_each(memories.visibility) WHERE value = 'team')
            """,
            (team_id,),
        )

    def team_rename_preview(self, old_id: str, new_id: str) -> dict[str, object]:
        """Report what a `rename_team` would move, without changing anything.

        A team id is not just a row key: it is the token inside every
        `team:<id>` visibility grant, the parent key of every project, and the
        `source.team_id` that the legacy bare `team` grant resolves through. An
        operator renaming a team deserves to see all of that first, so this is
        the pre-flight the CLI and console call before asking to proceed.

        `content_mentions` is informational only — prose that happens to name
        the team is history and is never rewritten.
        """
        old_id = (old_id or "").strip()
        new_id = (new_id or "").strip()
        grant_old = json.dumps(f"team:{old_id}", ensure_ascii=False)
        q = self.conn.execute
        return {
            "old_id": old_id,
            "new_id": new_id,
            "exists": q("SELECT 1 FROM teams WHERE id = ?", (old_id,)).fetchone() is not None,
            "target_exists": q("SELECT 1 FROM teams WHERE id = ?", (new_id,)).fetchone() is not None,
            "members": int(q("SELECT COUNT(*) FROM team_members WHERE team_id = ?",
                             (old_id,)).fetchone()[0]),
            "projects": [r[0] for r in q("SELECT id FROM projects WHERE team_id = ? ORDER BY id",
                                         (old_id,)).fetchall()],
            "project_members": int(q(
                "SELECT COUNT(*) FROM project_members WHERE project_id IN "
                "(SELECT id FROM projects WHERE team_id = ?)", (old_id,)).fetchone()[0]),
            "explicit_grants": int(q(
                "SELECT COUNT(*) FROM memories WHERE instr(visibility, ?) > 0",
                (grant_old,)).fetchone()[0]),
            "archived_grants": int(q(
                "SELECT COUNT(*) FROM memories_archive WHERE instr(visibility, ?) > 0",
                (grant_old,)).fetchone()[0]),
            "bare_grants": int(q(
                "SELECT COUNT(*) FROM memories WHERE json_extract(source, '$.team_id') = ? "
                "AND EXISTS (SELECT 1 FROM json_each(memories.visibility) WHERE value = 'team')",
                (old_id,)).fetchone()[0]),
            "content_mentions": int(q(
                "SELECT COUNT(*) FROM memories WHERE content LIKE ?",
                (f"%{old_id}%",)).fetchone()[0]),
            "sync_peers": [p["url"] for p in self.list_peers()],
        }

    def rename_team(self, old_id: str, new_id: str, *, name: str | None = None,
                    actor: str = "local") -> dict[str, object]:
        """Rename a team id to a NEW (non-existent) id, moving every reference.

        Atomic. Moves, in one transaction: the team row (keeping its
        `created_at`), team memberships, the `team_id` of every project under
        it, the `team:<old>` grant in live and archived memory visibility, and
        the `source.team_id` key that the legacy bare `team` grant resolves
        through. Bumps `acl_updated_at` on live memories whose grant changed —
        the ACL clock is what sync converges visibility on, so a rename that
        left it alone would lose to a peer's older copy.

        Display name: an explicit `name` wins; otherwise a name that merely
        mirrored the old id follows the rename, and a name the operator
        actually chose is preserved.

        Deliberately does NOT emit an org tombstone for the old id. A team
        tombstone means "this team is gone" to a peer, and applying one
        cascade-deletes that team's projects and strips their `project:<id>`
        grants from memories (see `_apply_org_tombstone`) — grants the incoming
        renamed records cannot restore, because project records carry no memory
        ACLs. A rename is therefore local state: peers keep the old team as an
        inert orphan (nothing references it once the grants move) and the
        result reports them so the operator can reconcile deliberately.
        """
        old_id = (old_id or "").strip()
        new_id = (new_id or "").strip()
        if not old_id or not new_id:
            raise ValueError("rename_team requires non-empty ids")
        if old_id == new_id:
            raise ValueError("old and new team ids are identical")
        row = self.conn.execute("SELECT name, created_at FROM teams WHERE id = ?",
                                (old_id,)).fetchone()
        if row is None:
            raise KeyError(f"team not found: {old_id}")
        if self.conn.execute("SELECT 1 FROM teams WHERE id = ?", (new_id,)).fetchone():
            raise ValueError(f"team id already exists: {new_id}")

        if name is not None:
            new_name = name
        elif (row["name"] or "") == old_id:
            new_name = new_id
        else:
            new_name = row["name"]

        grant_old = json.dumps(f"team:{old_id}", ensure_ascii=False)
        grant_new = json.dumps(f"team:{new_id}", ensure_ascii=False)
        counts: dict[str, object] = {"old_id": old_id, "new_id": new_id, "name": new_name}
        now = utc_now()
        with self.conn:  # one transaction — all or nothing
            self.conn.execute(
                "UPDATE teams SET id = ?, name = ?, updated_at = ? WHERE id = ?",
                (new_id, new_name, now, old_id),
            )
            counts["members"] = self.conn.execute(
                "UPDATE team_members SET team_id = ? WHERE team_id = ?", (new_id, old_id)
            ).rowcount
            counts["projects"] = self.conn.execute(
                "UPDATE projects SET team_id = ?, updated_at = ? WHERE team_id = ?",
                (new_id, now, old_id),
            ).rowcount
            counts["explicit_grants"] = self.conn.execute(
                "UPDATE memories SET visibility = replace(visibility, ?, ?), acl_updated_at = ? "
                "WHERE instr(visibility, ?) > 0",
                (grant_old, grant_new, now, grant_old),
            ).rowcount
            # Archived rows carry visibility but have no ACL clock to bump.
            counts["archived_grants"] = self.conn.execute(
                "UPDATE memories_archive SET visibility = replace(visibility, ?, ?) "
                "WHERE instr(visibility, ?) > 0",
                (grant_old, grant_new, grant_old),
            ).rowcount
            # Repoint the key the legacy bare `team` grant resolves through, so
            # those memories stay readable by the same team after the rename.
            counts["bare_grants"] = self.conn.execute(
                "UPDATE memories SET source = json_set(source, '$.team_id', ?), "
                "acl_updated_at = ? "
                "WHERE json_extract(source, '$.team_id') = ? "
                "AND EXISTS (SELECT 1 FROM json_each(memories.visibility) WHERE value = 'team')",
                (new_id, now, old_id),
            ).rowcount
            counts["agent_team_mirrors"] = int(self.conn.execute(
                "SELECT COUNT(*) FROM agents "
                "WHERE EXISTS (SELECT 1 FROM json_each(agents.teams) WHERE value = ?)",
                (old_id,),
            ).fetchone()[0])
            self._org_audit("rename_team", f"{old_id} -> {new_id}", actor)
        # The `agents.teams` mirror is rebuilt from team_members by
        # _invalidate_membership_caches below, so the rename does not patch it
        # here — one rebuild path, not two that could disagree.
        self._invalidate_membership_caches()
        peers = [p["url"] for p in self.list_peers()]
        if peers:
            counts["sync_warning"] = (
                "a rename does not propagate as a deletion; these peers may keep "
                f"team:{old_id} as an inert orphan: {', '.join(peers)}"
            )
        return counts

    def add_team_member(self, team_id: str, agent_id: str, *, actor: str = "local") -> None:
        if self.get_team(team_id) is None:
            raise KeyError(f"team not found: {team_id}")
        self.conn.execute(
            "INSERT OR IGNORE INTO team_members(team_id, agent_id) VALUES (?, ?)",
            (team_id, agent_id),
        )
        self._touch_team(team_id)
        self._org_audit("add_team_member", f"{agent_id} -> team:{team_id}", actor)
        self.conn.commit()
        self._invalidate_membership_caches()

    def remove_team_member(self, team_id: str, agent_id: str, *, actor: str = "local") -> None:
        self._remove_team_member_row(team_id, agent_id)
        self._org_audit("remove_team_member", f"{agent_id} -> team:{team_id}", actor)
        self.conn.commit()
        self._invalidate_membership_caches()

    def _remove_team_member_row(self, team_id: str, agent_id: str) -> None:
        self.conn.execute(
            "DELETE FROM team_members WHERE team_id = ? AND agent_id = ?", (team_id, agent_id)
        )
        # Leaving a team removes the agent from that team's projects too — a
        # project member must always be a team member. Only the projects the
        # agent was ACTUALLY in change; touching the rest would bump their
        # updated_at with an unchanged member set and could clobber a concurrent
        # peer's real membership edit on those projects during LWW sync.
        affected = [r[0] for r in self.conn.execute(
            "SELECT project_id FROM project_members WHERE agent_id = ? AND project_id IN "
            "(SELECT id FROM projects WHERE team_id = ?)",
            (agent_id, team_id),
        ).fetchall()]
        self.conn.execute(
            "DELETE FROM project_members WHERE agent_id = ? AND project_id IN "
            "(SELECT id FROM projects WHERE team_id = ?)",
            (agent_id, team_id),
        )
        # Version bump so the membership change converges over sync.
        self._touch_team(team_id)
        for pid in affected:
            self._touch_project(pid)

    # ---------- project management ----------

    def create_project(self, project_id: str, team_id: str, *, name: str = "") -> dict[str, object]:
        project_id = project_id.strip()
        if not project_id:
            raise ValueError("project id must be non-empty")
        if self.get_team(team_id) is None:
            raise KeyError(f"team not found: {team_id}")
        existing = self.get_project(project_id)
        if existing and existing["team_id"] != team_id:
            # Re-pointing a project at a different team would leave members who
            # aren't in the new team, breaking the subset invariant. Disallow it.
            raise ValueError(
                f"project {project_id!r} already exists under team "
                f"{existing['team_id']!r}; delete it to recreate under another team"
            )
        now = utc_now()
        self.conn.execute(
            "INSERT INTO projects(id, team_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at",
            (project_id, team_id, name or project_id, now, now),
        )
        self._org_audit("create_project", f"{project_id} (team:{team_id})")
        self.conn.commit()
        return self.get_project(project_id)

    def get_project(self, project_id: str) -> dict[str, object] | None:
        row = self.conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            return None
        members = [r[0] for r in self.conn.execute(
            "SELECT agent_id FROM project_members WHERE project_id = ? ORDER BY agent_id",
            (project_id,),
        ).fetchall()]
        return {"id": row["id"], "team_id": row["team_id"], "name": row["name"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "members": members}

    def list_projects(self, team_id: str | None = None) -> list[dict[str, object]]:
        if team_id:
            rows = self.conn.execute(
                "SELECT id FROM projects WHERE team_id = ? ORDER BY id", (team_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT id FROM projects ORDER BY id").fetchall()
        return [self.get_project(r[0]) for r in rows]

    def delete_project(self, project_id: str) -> bool:
        self.conn.execute("DELETE FROM project_members WHERE project_id = ?", (project_id,))
        cur = self.conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        # Revoke the orphaned grant so a reused project id can't resurrect access.
        self._strip_visibility_grant(f"project:{project_id}")
        self._org_tombstone("project", project_id)
        self._org_audit("delete_project", project_id)
        self.conn.commit()
        self._invalidate_membership_caches()
        return cur.rowcount > 0

    def add_project_member(self, project_id: str, agent_id: str, *, actor: str = "local") -> None:
        project = self.get_project(project_id)
        if project is None:
            raise KeyError(f"project not found: {project_id}")
        # Enforce the subset invariant: a project member must be a team member.
        is_team_member = self.conn.execute(
            "SELECT 1 FROM team_members WHERE team_id = ? AND agent_id = ?",
            (project["team_id"], agent_id),
        ).fetchone()
        if not is_team_member:
            raise ValueError(
                f"{agent_id!r} must be a member of team {project['team_id']!r} "
                f"before joining project {project_id!r}"
            )
        self.conn.execute(
            "INSERT OR IGNORE INTO project_members(project_id, agent_id) VALUES (?, ?)",
            (project_id, agent_id),
        )
        self._touch_project(project_id)
        self._org_audit("add_project_member", f"{agent_id} -> project:{project_id}", actor)
        self.conn.commit()
        self._invalidate_membership_caches()

    def remove_project_member(self, project_id: str, agent_id: str, *, actor: str = "local") -> None:
        self.conn.execute(
            "DELETE FROM project_members WHERE project_id = ? AND agent_id = ?",
            (project_id, agent_id),
        )
        self._touch_project(project_id)
        self._org_audit("remove_project_member", f"{agent_id} -> project:{project_id}", actor)
        self.conn.commit()
        self._invalidate_membership_caches()

    def _invalidate_membership_caches(self) -> None:
        self._teams_cache = {}
        self._projects_cache = {}
        self._sync_agent_team_mirrors()

    def _sync_agent_team_mirrors(self) -> None:
        """Recompute `agents.teams` from the authoritative `team_members`.

        The column is a denormalized convenience, but a stale one is a trap:
        `register_agent` RECONCILES membership to the list it is handed and
        drops any team absent from it, so a caller that round-trips this column
        (the console's agent editor does) would move an agent back to whatever
        the mirror still said — including a team id that no longer exists,
        taking its project memberships along.

        Rebuilding every row in one statement rather than patching each
        mutation site is deliberate: membership changes are rare and the table
        is one row per agent, so correctness-by-construction is worth more here
        than a targeted update that a future code path could forget to call.
        """
        self.conn.execute(
            """
            UPDATE agents SET teams = COALESCE(
                (SELECT json_group_array(team_id) FROM
                    (SELECT team_id FROM team_members
                     WHERE agent_id = agents.id ORDER BY team_id)),
                '[]')
            """
        )
        # Every caller invalidates AFTER committing its own work, so this owns
        # the commit for the mirror it just rewrote.
        self.conn.commit()

    # ---------- org versioning, audit & tombstones (federation) ----------

    def _touch_team(self, team_id: str) -> None:
        self.conn.execute("UPDATE teams SET updated_at = ? WHERE id = ?", (utc_now(), team_id))

    def _touch_project(self, project_id: str) -> None:
        self.conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (utc_now(), project_id))

    def _org_audit(self, action: str, detail: str, actor: str = "local") -> None:
        self.conn.execute(
            "INSERT INTO org_audit(at, actor, action, detail) VALUES (?, ?, ?, ?)",
            (utc_now(), actor or "local", action, detail),
        )

    def org_audit_log(self, *, limit: int = 100) -> list[dict[str, str]]:
        rows = self.conn.execute(
            "SELECT at, actor, action, detail FROM org_audit ORDER BY id DESC LIMIT ?",
            (max(1, limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def _org_tombstone(self, kind: str, id_: str) -> None:
        self.conn.execute(
            "INSERT INTO org_tombstones(kind, id, deleted_at) VALUES (?, ?, ?) "
            "ON CONFLICT(kind, id) DO UPDATE SET deleted_at = excluded.deleted_at",
            (kind, id_, utc_now()),
        )

    def list_org_tombstones(self, *, since: str | None = None) -> list[tuple[str, str, str]]:
        if since:
            rows = self.conn.execute(
                "SELECT kind, id, deleted_at FROM org_tombstones WHERE deleted_at > ?", (since,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT kind, id, deleted_at FROM org_tombstones").fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

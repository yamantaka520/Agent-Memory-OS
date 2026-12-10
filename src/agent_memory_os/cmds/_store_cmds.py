"""Store-backed CLI command bodies extracted from ``cli.main`` dispatch.

Each ``_cmd_*`` receives the already-connected ``MemoryClient`` plus the parsed
args namespace, mirroring the original inline branch in ``main()``.
"""

from __future__ import annotations

import json

from ..client import MemoryClient


def _cmd_agent(client: MemoryClient, args) -> int:
    if args.action == "rename":
        if not (args.old_id and args.new_id):
            print("agent rename requires <old_id> <new_id>"); return 2
        # Preview what moves so a rename can never silently strand
        # memories under the old id. owner_counts is unfiltered.
        src = {r["owner"]: r for r in client.owner_counts()}.get(args.old_id)
        live = src["memories"] if src else 0
        arch = src["archived"] if src else 0
        print(f"rename {args.old_id} -> {args.new_id} will move "
              f"{live} live + {arch} archived memories, plus any "
              f"agent:{args.old_id} grants, memberships, and recall profile.")
        if not args.yes:
            reply = input("proceed? [y/N]: ")
            if reply.strip().lower() not in ("y", "yes"):
                print("aborted"); return 1
        try:
            counts = client.store.rename_agent(args.old_id, args.new_id)
        except ValueError as exc:
            print(f"error: {exc}"); return 2
        client.cache.clear()  # ownership/ACL moved — drop stale visibility
        print(f"renamed {args.old_id} -> {args.new_id}:")
        for key, value in counts.items():
            print(f"  {key}: {value}")
        print("note: peers converge on the next sync (ACL clock bumped)")
        if live or arch:
            print(f"note: if a running service or MCP client still uses "
                  f"'{args.old_id}', point it at '{args.new_id}' — it won't "
                  f"see these memories until you do.")
        return 0
    return 2

def _cmd_owner(client: MemoryClient, args) -> int:
    if args.action == "list":
        rows = client.owner_counts()
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if args.action == "reassign":
        if not (args.old_owner and args.new_owner):
            print("owner reassign requires <old_owner> <new_owner>"); return 2
        owners = {r["owner"]: r for r in client.owner_counts()}
        src = owners.get(args.old_owner)
        live = src["memories"] if src else 0
        arch = src["archived"] if src else 0
        if not (live or arch):
            print(f"note: {args.old_owner} owns no memories to move "
                  f"(grants/memberships, if any, still migrate).")
        dst = owners.get(args.new_owner)
        dst_registered = bool(dst and dst["registered_agent"])
        print(f"reassign will move {live} live + {arch} archived memories "
              f"(plus agent:{args.old_owner} grants, memberships, profile) "
              f"from {args.old_owner} -> {args.new_owner}.")
        if not dst_registered and not args.no_register:
            print(f"  {args.new_owner} is not a registered agent yet — it "
                  f"will be registered so the moved memories are recognized.")
        elif not dst_registered and args.no_register:
            print(f"  WARNING: {args.new_owner} is not a registered agent and "
                  f"--no-register was given; the moved memories will be owned "
                  f"by an identity no console surface recognizes.")
        if not args.yes:
            reply = input("proceed? [y/N]: ")
            if reply.strip().lower() not in ("y", "yes"):
                print("aborted"); return 1
        try:
            counts = client.reassign_owner(
                args.old_owner, args.new_owner,
                register_target=not args.no_register)
        except ValueError as exc:
            print(f"error: {exc}"); return 2
        registered = counts.pop("target_registered", 0)
        print(f"reassigned {args.old_owner} -> {args.new_owner}:")
        for key, value in counts.items():
            print(f"  {key}: {value}")
        if registered:
            print(f"  registered '{args.new_owner}' as an agent "
                  f"(now recognized by the console and pickers)")
        print("note: peers converge on the next sync (ACL clock bumped)")
        return 0
    if args.action == "delete":
        if not args.old_owner:
            print("owner delete requires <owner>"); return 2
        target = args.old_owner
        if not args.yes:
            existing = {r["owner"]: r for r in client.owner_counts()}
            row = existing.get(target)
            n = (row["memories"] + row["archived"]) if row else 0
            reply = input(
                f"permanently delete ALL {n} memories owned by "
                f"'{target}'? this cannot be undone [y/N]: ")
            if reply.strip().lower() not in ("y", "yes"):
                print("aborted"); return 1
        counts = client.purge_owner(target)
        print(f"deleted owner {target}:")
        for key, value in counts.items():
            print(f"  {key}: {value}")
        return 0
    return 2

def _cmd_fleet(client: MemoryClient, args) -> int:
    from . import crypto

    if args.action == "keygen":
        existing = crypto.load_fleet_key(args.home)
        if existing and not args.force:
            print(f"fleet key already exists (key id {existing.get('key_id')}); "
                  "pass --force to replace it — nodes that granted the old "
                  "key will need a re-grant")
            return 2
        keypair = crypto.generate_fleet_keypair()
        path = crypto.save_fleet_key(args.home, keypair)
        print(f"fleet admin keypair written to {path} (mode 600)")
        print(f"  key id:     {keypair['key_id']}")
        print(f"  public key: {keypair['public_key']}")
        print("on every node this console should manage, run:")
        print(f"  agent-memory fleet grant {keypair['public_key']} --caps manage")
        print("(add --caps manage,read-private to also allow reading memory content)")
        return 0
    if args.action == "grant":
        if not args.value:
            print("fleet grant requires the console's public key"); return 2
        caps = [c.strip() for c in args.caps.split(",") if c.strip()]
        try:
            grant = client.store.grant_fleet_admin(args.value, caps)
        except ValueError as exc:
            print(f"error: {exc}"); return 2
        print(f"granted fleet admin {grant['key_id']} caps={','.join(grant['caps'])}")
        if "read-private" in grant["caps"]:
            print("note: read-private lets this key read ALL memory content on "
                  "this node, including private memories — every such read is "
                  "recorded in the org audit log")
        return 0
    if args.action == "revoke":
        if not args.value:
            print("fleet revoke requires a key id"); return 2
        if client.store.revoke_fleet_admin(args.value):
            print(f"revoked fleet admin {args.value} — signed requests from "
                  "this key are refused immediately")
            return 0
        print(f"no active grant for key id {args.value}")
        return 1
    if args.action == "list":
        admins = client.store.list_fleet_admins()
        own = crypto.load_fleet_key(args.home)
        if own:
            print(f"this node's own fleet key: {own.get('key_id')} "
                  f"(private key held here — this node can act as console)")
        print(json.dumps(admins, ensure_ascii=False, indent=2))
        return 0
    from .fleet import FleetKeyMissing, fleet_status, fleet_trigger

    if args.action == "status":
        try:
            report = fleet_status(client, args.home)
        except FleetKeyMissing as exc:
            print(f"error: {exc}"); return 2
        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        console = report["console"]
        print(f"console: {console['node_name']} (key {console['key_id']}, "
              f"v{console['version']}) — {console['memories']} memories, "
              f"{console['links']} links, {len(console['owners'])} owners")
        if not report["nodes"]:
            print("no managed nodes — register peers (join/peers add), then "
                  "run `fleet grant` on each")
            return 0
        for n in report["nodes"]:
            if not n["reachable"]:
                mark, extra = "✗ offline", n["detail"]
            elif not n["authorized"]:
                mark, extra = "! unauthorized", n["detail"]
            else:
                owners = len(n["owners"] or [])
                mark = "✓ ok"
                extra = (f"v{n['version']} — {n['memories']} memories, "
                         f"{n['links']} links, {owners} owners")
            name = n["name"] or n["node_name"] or n["url"]
            print(f"  {mark:15s} {name:20s} {n['url']}  {extra}")
        if report["version_drift"]:
            print(f"⚠ version drift across the fleet: {report['versions']} — "
                  "run `agent-memory fleet update` to converge")
        return 0
    if args.action in ("sync", "update"):
        try:
            results = fleet_trigger(client, args.home, args.action,
                                    only_url=args.node)
        except (FleetKeyMissing, ValueError) as exc:
            print(f"error: {exc}"); return 2
        if not results:
            print("no managed nodes"); return 0
        failed = 0
        for r in results:
            state = "ok" if r["ok"] else f"FAILED (HTTP {r['status']})"
            print(f"  {r['name'] or r['url']}: {state}")
            if not r["ok"]:
                failed += 1
                detail = r["response"]
                if isinstance(detail, dict):
                    detail = detail.get("detail", detail)
                print(f"    {detail}")
        return 1 if failed else 0
    return 2

def _cmd_team(client: MemoryClient, args) -> int:
    s = client.store
    if args.action == "invite":
        from .pairing import issue_invite
        if not args.team_id:
            print("team invite requires a team id"); return 2
        try:
            invite = issue_invite(client, args.team_id, ttl_seconds=args.ttl)
        except ValueError as exc:
            print(f"error: {exc}"); return 2
        print(f"pairing code (single-use, expires {invite['expires_at']}):")
        print(f"\n  {invite['code']}\n")
        print("On the joining node run:")
        print(f"  agent-memory join {invite['code']} --url http://<this-host>:<this-port>")
        return 0
    if args.action == "list":
        print(json.dumps(s.list_teams(), ensure_ascii=False, indent=2))
    elif args.action == "create":
        if not args.team_id:
            print("team create requires a team id"); return 2
        print(json.dumps(s.create_team(args.team_id, name=args.name), ensure_ascii=False))
    elif args.action == "rename":
        if not (args.team_id and args.agent_id):
            print("team rename requires <old_team_id> <new_team_id>"); return 2
        old_id, new_id = args.team_id, args.agent_id
        pre = client.team_rename_preview(old_id, new_id)
        if not pre["exists"]:
            print(f"error: team not found: {old_id}"); return 2
        if pre["target_exists"]:
            print(f"error: team id already exists: {new_id} "
                  f"(rename never merges two teams)"); return 2
        print(f"rename {old_id} -> {new_id} will move:")
        print(f"  {pre['members']} member(s)")
        print(f"  {len(pre['projects'])} project(s)"
              + (f": {', '.join(pre['projects'])}" if pre["projects"] else "")
              + f" ({pre['project_members']} project membership rows)")
        print(f"  {pre['explicit_grants']} memory visibility grant(s) "
              f"team:{old_id} -> team:{new_id}"
              + (f", plus {pre['archived_grants']} archived"
                 if pre["archived_grants"] else ""))
        if pre["bare_grants"]:
            print(f"  {pre['bare_grants']} memory/ies using the legacy bare "
                  f"'team' grant (their source.team_id is repointed)")
        if pre["content_mentions"]:
            print(f"  note: {pre['content_mentions']} memory/ies mention "
                  f"'{old_id}' in their text — prose is history and is left as-is")
        if pre["sync_peers"]:
            print(f"  WARNING: a rename is local state and does not propagate as a "
                  f"deletion. These peers may keep team:{old_id} as an inert orphan: "
                  f"{', '.join(pre['sync_peers'])}")
        if args.dry_run:
            print("dry run — nothing changed")
            return 0
        if not args.yes:
            reply = input("proceed? [y/N]: ")
            if reply.strip().lower() not in ("y", "yes"):
                print("aborted"); return 1
        try:
            result = client.rename_team(old_id, new_id,
                                       name=args.name or None)
        except (ValueError, KeyError) as exc:
            print(f"error: {exc}"); return 2
        print(json.dumps(result, ensure_ascii=False))
        print(json.dumps(s.get_team(new_id), ensure_ascii=False))
    elif args.action == "delete":
        print("deleted" if s.delete_team(args.team_id) else "not found")
    elif args.action in ("add-member", "remove-member"):
        if not (args.team_id and args.agent_id):
            print(f"team {args.action} requires <team_id> <agent_id>"); return 2
        if args.action == "add-member":
            s.add_team_member(args.team_id, args.agent_id)
        else:
            s.remove_team_member(args.team_id, args.agent_id)
            _report_orphans(client)
        print(json.dumps(s.get_team(args.team_id), ensure_ascii=False))
    return 0
    return 0

def _cmd_project(client: MemoryClient, args) -> int:
    s = client.store
    if args.action == "list":
        print(json.dumps(s.list_projects(args.team_id), ensure_ascii=False, indent=2))
    elif args.action == "create":
        if not (args.project_id and args.team_id):
            print("project create requires <project_id> --team <team_id>"); return 2
        print(json.dumps(s.create_project(args.project_id, args.team_id, name=args.name), ensure_ascii=False))
    elif args.action == "delete":
        print("deleted" if s.delete_project(args.project_id) else "not found")
    elif args.action in ("add-member", "remove-member"):
        if not (args.project_id and args.agent_id):
            print(f"project {args.action} requires <project_id> <agent_id>"); return 2
        if args.action == "add-member":
            s.add_project_member(args.project_id, args.agent_id)
        else:
            s.remove_project_member(args.project_id, args.agent_id)
            _report_orphans(client)
        print(json.dumps(s.get_project(args.project_id), ensure_ascii=False))
    return 0
    return 0

def _cmd_peers(client: MemoryClient, args) -> int:
    if args.action == "list":
        print(json.dumps(client.store.list_peers(), ensure_ascii=False, indent=2))
        return 0
    if not args.url:
        print("peers add/remove require a URL")
        return 2
    if args.action == "add":
        name = args.peer_name.strip()
        if not name:
            from .sync import fetch_peer_node_name
            name = fetch_peer_node_name(args.url, token=args.peer_token)
        print(json.dumps(client.store.add_peer(
            args.url, token=args.peer_token, policy=args.peer_policy, name=name
        )))
    else:
        removed = client.store.remove_peer(args.url)
        print("removed" if removed else "not registered")
    return 0
    return 2

def _cmd_sync(client: MemoryClient, args) -> int:
    if args.action == "genkey":
        from . import crypto

        existing = crypto.load_sync_secret(args.home)
        if existing:
            print("a sync key is already configured (env AGENT_MEMORY_SYNC_KEY "
                  f"or {crypto.sync_key_path(args.home)}).")
            print("delete/replace it deliberately — changing it breaks sync with "
                  "peers still on the old key.")
            return 1
        secret = crypto.generate_secret()
        path = crypto.save_sync_secret(args.home, secret)
        print(f"sync key saved to {path} (mode 600):")
        print()
        print(f"  {secret}")
        print()
        print("Set this SAME key on every node in the mesh — as env "
              "AGENT_MEMORY_SYNC_KEY or in each node's sync_key file — to "
              "encrypt bundle content on the wire (app-layer, independent of TLS).")
        return 0
    if args.action == "auto":
        from .sync import sync_all_peers

        print(json.dumps(sync_all_peers(client), ensure_ascii=False, indent=2))
        return 0
    if not args.target:
        print("sync export/import/pull/push require a target")
        return 2
    if args.action == "export":
        report = client.export_bundle(args.target, since=args.since, team=args.team)
    elif args.action == "import":
        report = client.import_bundle(args.target)
    else:
        from .sync import pull_from_peer, push_to_peer

        if args.action == "pull":
            report = pull_from_peer(
                client, args.target, since=args.since, peer_token=args.peer_token
            )
        else:
            report = push_to_peer(
                client, args.target, since=args.since, peer_token=args.peer_token
            )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0
    return 2


def _report_orphans(client) -> None:
    """After a member removal, warn if any memory is now reachable by nobody."""
    n = client.orphan_count()
    if n:
        print(f"note: {n} memory(ies) are now orphaned (scoped to a group with no "
              f"members — visible only to admin). Review: agent-memory maintenance "
              f"orphans   |   clean: agent-memory maintenance orphans --delete")

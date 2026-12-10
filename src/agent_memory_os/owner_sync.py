"""Explicit, bounded owner-authenticated memory snapshots (not mesh replication).

The existing JSONL importer cannot authenticate an enrolled remote owner.
This separate opt-in lane signs exact memory snapshots, pins a public key to
an owner/team on the receiver, and never accepts org/link/profile/tombstone
records. It deliberately does not change anonymous HTTP sync or fleet grants.
Use over SSH or another confidential transport; signatures do not encrypt.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from . import crypto
from .schema import normalize_iso_timestamp
from .sync import _MEMORY_KEYS, _merge_memory, _ts_too_future

PROTOCOL = "amos-owner-snapshot-v1"
MAX_BYTES = 1024 * 1024
MAX_RECORDS = 100
MAX_AGE = 300
DOMAIN = b"AMOS owner snapshot v1\x00"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def fingerprint(public_key):
    try:
        raw = base64.b64decode(public_key, altchars=b"-_", validate=True)
        if len(raw) != 32:
            raise ValueError("wrong key length")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid Ed25519 public key") from exc
    return hashlib.sha256(raw).hexdigest()


def _read_json(path, *, private=False):
    path = Path(path)
    # Operator-controlled trust/key files are not input from the sender.
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError("not a bounded regular file")
        if private and os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid()):
            raise ValueError("key/grant file must be owned by this uid and mode 0600")
        body = handle.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("snapshot too large")
    return json.loads(body)


def _write_new(path, data):
    path = Path(path)
    # Never truncate a pre-existing key, grant or snapshot (including symlinks).
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(_canonical(data) + b"\n")
        handle.flush()
        os.fsync(handle.fileno())


def keygen(path):
    key = crypto.generate_fleet_keypair()  # primitive only; NOT a fleet admin grant
    key.pop("key_id")
    key["fingerprint"] = fingerprint(key["public_key"])
    _write_new(path, key)
    return {k: key[k] for k in ("public_key", "fingerprint")}


def _identity(key):
    fp = fingerprint(key["public_key"])
    if key.get("fingerprint") != fp:
        raise ValueError("key fingerprint mismatch")
    # Detect accidentally mismatched private/public halves before export/import.
    proof = crypto.fleet_sign(key["private_key"], DOMAIN)
    if not crypto.fleet_verify(key["public_key"], DOMAIN, proof):
        raise ValueError("keypair mismatch")
    return fp


def _scope(owner, team):
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("exact nonempty owner required")
    if not isinstance(team, str) or not team.strip() or team.startswith("team:"):
        raise ValueError("exact bare team id required")


def make_grant(path, *, public_key, owner, team, recipient):
    _scope(owner, team)
    if not re.fullmatch(r"[0-9a-f]{64}", recipient):
        raise ValueError("recipient must be the full key fingerprint")
    data = {"protocol": PROTOCOL, "public_key": public_key,
            "sender": fingerprint(public_key), "owner": owner, "team": team,
            "recipient": recipient}
    _write_new(path, data)
    return data


def _validate_record(record, owner, team):
    if not isinstance(record, dict) or set(record) != set(_MEMORY_KEYS):
        raise ValueError("only exact memory records are accepted")
    if not re.fullmatch(r"mem_[0-9a-f]{32}", record.get("id", "")):
        raise ValueError("invalid memory id")
    if record.get("owner") != owner:
        raise ValueError("owner outside pinned grant")
    # Stronger than legacy untrusted sync: precisely one grant, not private,
    # global, a different team or a grant to additional unrelated readers.
    if json.loads(record["visibility"]) != [f"team:{team}"]:
        raise ValueError("visibility outside exact team grant")
    if not isinstance(record["content"], str):
        raise ValueError("invalid memory content")
    for field in ("created_at", "updated_at", "acl_updated_at"):
        value = record[field]
        if not value or _ts_too_future(value):
            raise ValueError("invalid or future memory clock")
        normalize_iso_timestamp(value, field_name=field)
    for field in ("tags", "source"):
        value = json.loads(record[field])
        if not isinstance(value, list if field == "tags" else dict):
            raise ValueError("invalid memory JSON field")


def export_snapshot(client, *, key, recipient, owner, team, ids, now=None):
    """Sign only explicitly named local records. No unbounded export option."""
    _scope(owner, team)
    sender = _identity(key)
    if not re.fullmatch(r"[0-9a-f]{64}", recipient):
        raise ValueError("recipient must be the full key fingerprint")
    if not 1 <= len(ids) <= MAX_RECORDS or len(set(ids)) != len(ids):
        raise ValueError("supply 1..100 distinct exact ids")
    records = []
    for mem_id in ids:
        row = client.store.conn.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
        if row is None:
            raise ValueError(f"memory missing: {mem_id}")
        record = {field: row[field] for field in _MEMORY_KEYS}
        _validate_record(record, owner, team)
        records.append(record)
    payload = {"protocol": PROTOCOL, "sender": sender, "recipient": recipient,
               "owner": owner, "team": team,
               "issued_at": int(time.time() if now is None else now), "records": records}
    envelope = {"payload": payload,
                "signature": crypto.fleet_sign(key["private_key"], DOMAIN + _canonical(payload))}
    if len(_canonical(envelope)) > MAX_BYTES:
        raise ValueError("snapshot too large")
    return envelope


def verify_snapshot(envelope, *, key, grant, now=None):
    recipient = _identity(key)
    if not isinstance(grant, dict) or set(grant) != {
        "protocol", "public_key", "sender", "owner", "team", "recipient"
    }:
        raise ValueError("invalid local grant")
    _scope(grant["owner"], grant["team"])
    if grant["protocol"] != PROTOCOL or grant["sender"] != fingerprint(grant["public_key"]):
        raise ValueError("invalid local grant identity")
    if grant["recipient"] != recipient:
        raise ValueError("grant is for another receiver")
    if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
        raise ValueError("signed snapshot required; no legacy fallback")
    if len(_canonical(envelope)) > MAX_BYTES:
        raise ValueError("snapshot too large")
    payload = envelope["payload"]
    if not isinstance(payload, dict) or set(payload) != {
        "protocol", "sender", "recipient", "owner", "team", "issued_at", "records"
    }:
        raise ValueError("invalid snapshot payload")
    for field in ("protocol", "sender", "recipient", "owner", "team"):
        if payload[field] != grant[field]:
            raise ValueError(f"snapshot {field} outside pinned grant")
    if not crypto.fleet_verify(grant["public_key"], DOMAIN + _canonical(payload), envelope["signature"]):
        raise ValueError("invalid origin signature")
    issued = payload["issued_at"]
    clock = time.time() if now is None else now
    if type(issued) is not int or abs(clock - issued) > MAX_AGE:
        raise ValueError("snapshot expired or from future")
    records = payload["records"]
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_RECORDS:
        raise ValueError("invalid snapshot record count")
    seen = set()
    for record in records:
        _validate_record(record, grant["owner"], grant["team"])
        if record["id"] in seen:
            raise ValueError("duplicate memory id")
        seen.add(record["id"])
    return payload


def import_snapshot(client, envelope, *, key, grant, now=None, dry_run=False):
    """Verify before write; reject any forbidden record, then atomically merge.

    Pure memory snapshots deliberately permit duplicate delivery: LWW + ACL
    subset checks are idempotent. This is NOT an exactly-once command channel.
    Private grants, membership, ownership changes and deletion are unsupported.
    """
    payload = verify_snapshot(envelope, key=key, grant=grant, now=now)
    conn = client.store.conn
    if conn.in_transaction:
        raise ValueError("requires an idle dedicated client")
    stats = {"memories_added": 0, "memories_updated": 0, "memories_skipped": 0}
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS owner_snapshot_origins (
            memory_id TEXT PRIMARY KEY, owner TEXT NOT NULL,
            sender TEXT NOT NULL, team TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_snapshot_owner ON owner_snapshot_origins(owner)")
        # Check under the write transaction so a concurrent writer cannot
        # replace ownership/ACL between validation and merge.
        for record in payload["records"]:
            origin = conn.execute(
                "SELECT owner, sender, team FROM owner_snapshot_origins WHERE memory_id=?",
                (record["id"],)
            ).fetchone()
            if origin is not None and tuple(origin) != (
                payload["owner"], payload["sender"], payload["team"]
            ):
                raise ValueError("existing origin pin conflict; explicit rotation required")
            existing = conn.execute("SELECT owner, visibility FROM memories WHERE id=?",
                                    (record["id"],)).fetchone()
            if existing is not None and (
                existing["owner"] != payload["owner"]
                or json.loads(existing["visibility"]) != [f"team:{payload['team']}"]
            ):
                raise ValueError("existing ownership/ACL conflict; no re-own or re-share")
            conn.execute(
                "INSERT OR IGNORE INTO owner_snapshot_origins(memory_id,owner,sender,team) VALUES (?,?,?,?)",
                (record["id"], payload["owner"], payload["sender"], payload["team"]))
            # Exempt ONLY the cryptographically authorized owner from the
            # old registered-agent collision check, keeping trusted=False.
            _merge_memory(client.store, record, stats, trusted=False,
                          source_peer=f"owner-key:{payload['sender']}",
                          authenticated_origin=payload["sender"],
                          local_agents={a["id"] for a in client.store.list_agents()}
                          - {payload["owner"]})
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        client.cache.clear()
    return {**stats, "dry_run": dry_run, "sender": payload["sender"],
            "owner": payload["owner"], "team": payload["team"],
            "ids": [r["id"] for r in payload["records"]]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("keygen")
    p.add_argument("--key", required=True)
    p = sub.add_parser("grant")
    p.add_argument("--out", required=True)
    p.add_argument("--public-key", required=True)
    p.add_argument("--owner", required=True)
    p.add_argument("--team", required=True)
    p.add_argument("--recipient", required=True)
    for name in ("export", "import"):
        p = sub.add_parser(name)
        p.add_argument("--home", required=True)  # never defaults to a live home
        p.add_argument("--key", required=True)
        if name == "export":
            p.add_argument("--recipient", required=True)
            p.add_argument("--owner", required=True)
            p.add_argument("--team", required=True)
            p.add_argument("--id", action="append", required=True, dest="ids")
            p.add_argument("--out", required=True)
        else:
            p.add_argument("--grant", required=True)
            p.add_argument("--snapshot", required=True)
            p.add_argument("--apply", action="store_true")  # default verify/rollback
    args = vars(parser.parse_args(argv))
    cmd = args.pop("command")
    try:
        if cmd == "keygen":
            result = keygen(args["key"])
        elif cmd == "grant":
            result = make_grant(args.pop("out"), **args)
        else:
            from . import MemoryClient
            key = _read_json(args.pop("key"), private=True)
            home = Path(args.pop("home")).expanduser()
            if not (home / "memories.db").is_file():
                raise ValueError("explicit existing AMOS home required")
            if cmd == "import":
                grant = _read_json(args.pop("grant"), private=True)
                envelope = _read_json(args.pop("snapshot"))
                # Invalid/untrusted input must not even open/migrate a DB.
                verify_snapshot(envelope, key=key, grant=grant)
            client = MemoryClient(home=home)
            try:
                if cmd == "export":
                    out = args.pop("out")
                    envelope = export_snapshot(client, key=key, **args)
                    _write_new(out, envelope)
                    result = {"out": out, "ids": [r["id"] for r in envelope["payload"]["records"]]}
                else:
                    result = import_snapshot(client, envelope, key=key, grant=grant,
                                             dry_run=not args.pop("apply"))
            finally:
                client.close()
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except (ValueError, KeyError, TypeError, OSError, crypto.SyncCryptoError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

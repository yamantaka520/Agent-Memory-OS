"""Registered remote-owner exchange and adversarial signed snapshot boundary."""
import copy
import json
import os
import subprocess
import sys


import pytest

from agent_memory_os import MemoryClient, crypto, owner_sync as s


@pytest.fixture
def fleet(tmp_path):
    clients = [MemoryClient(home=tmp_path / n) for n in ("alice", "bob")]
    keys = []
    for client in clients:
        keys.append(crypto.generate_fleet_keypair())
        keys[-1]["fingerprint"] = s.fingerprint(keys[-1]["public_key"])
        for owner in ("alice", "bob"):
            client.register_agent(owner, kind="hermes", teams=["alpha"])
    grant_path = tmp_path / "grant.json"
    grant = s.make_grant(grant_path, public_key=keys[0]["public_key"],
                         owner="alice", team="alpha",
                         recipient=keys[1]["fingerprint"])
    mem = clients[0].add("synthetic signed owner exchange", owner="alice",
                         visibility=["team:alpha"])
    envelope = s.export_snapshot(clients[0], key=keys[0], recipient=keys[1]["fingerprint"],
                                 owner="alice", team="alpha", ids=[mem.id])
    yield clients, keys, grant, mem, envelope
    for client in clients:
        client.close()


def signed(fleet, change):
    _, keys, _, _, envelope = fleet
    changed = copy.deepcopy(envelope)
    change(changed["payload"])
    changed["signature"] = crypto.fleet_sign(keys[0]["private_key"], s.DOMAIN + s._canonical(changed["payload"]))
    return changed


def apply(fleet, envelope=None, **kwargs):
    clients, keys, grant, _, original = fleet
    return s.import_snapshot(clients[1], original if envelope is None else envelope,
                             key=keys[1], grant=grant, **kwargs)


def test_registered_owner_baseline_is_blocked_but_signed_works(fleet, tmp_path):
    clients, keys, grant, mem, envelope = fleet
    old = tmp_path / "old.jsonl"
    clients[0].export_bundle(old, team="alpha", include_private=False)
    stats = clients[1].import_bundle(old, trusted=False, org_scope="team:alpha")
    assert stats["memories_skipped"] == 1
    assert clients[1].get(mem.id) is None
    assert apply(fleet)["memories_added"] == 1
    got = clients[1].get(mem.id)
    assert got.owner == "alice"
    assert got.visibility == ["team:alpha"]
    assert got.source["synced_from"] == "owner-key:" + keys[0]["fingerprint"]
    assert apply(fleet)["memories_skipped"] == 1  # duplicate idempotent
    assert clients[1].stats()["total"] == 1


def test_reverse_genuine_bob_owner(fleet, tmp_path):
    clients, keys, _, _, _ = fleet
    grant = s.make_grant(tmp_path / "reverse.json", public_key=keys[1]["public_key"],
                         owner="bob", team="alpha", recipient=keys[0]["fingerprint"])
    mem = clients[1].add("synthetic reverse signed exchange", owner="bob",
                         visibility=["team:alpha"])
    envelope = s.export_snapshot(clients[1], key=keys[1], recipient=keys[0]["fingerprint"],
                                 owner="bob", team="alpha", ids=[mem.id])
    result = s.import_snapshot(clients[0], envelope, key=keys[0], grant=grant)
    assert result["memories_added"] == 1
    assert clients[0].get(mem.id).owner == "bob"


def test_dry_run_no_rows_or_tombstones(fleet):
    clients, _, _, mem, _ = fleet
    assert apply(fleet, dry_run=True)["memories_added"] == 1
    assert clients[1].get(mem.id) is None
    assert clients[1].store.tombstone_for(mem.id) is None


@pytest.mark.parametrize("field,value", [
    ("owner", "bob"), ("visibility", '["global"]'), ("visibility", "[]"),
    ("visibility", '["team:other"]'),
    ("visibility", '["team:alpha","agent:eve"]'),
    ("id", "mem_invalid"), ("updated_at", "2099-01-01T00:00:00+00:00"),
    ("acl_updated_at", "garbage"), ("created_at", None),
    ("tags", "{}"), ("source", "[]"),
])
def test_valid_signer_cannot_cross_record_grant(fleet, field, value):
    forged = signed(fleet, lambda p: p["records"][0].__setitem__(field, value))
    with pytest.raises(ValueError):
        apply(fleet, forged)
    assert fleet[0][1].stats()["total"] == 0


@pytest.mark.parametrize("field,value", [("recipient", "0" * 64), ("sender", "0" * 64),
    ("owner", "bob"), ("team", "other"), ("protocol", "bundle-v3"),
    ("issued_at", 0), ("issued_at", True), ("issued_at", 9999999999)])
def test_signed_header_cannot_cross_grant_or_time(fleet, field, value):
    with pytest.raises(ValueError):
        apply(fleet, signed(fleet, lambda p: p.__setitem__(field, value)))


def test_tampering_signature_and_wrong_key(fleet):
    envelope = copy.deepcopy(fleet[-1])
    envelope["payload"]["records"][0]["content"] = "forged body"
    with pytest.raises(ValueError, match="signature"):
        apply(fleet, envelope)
    stranger = crypto.generate_fleet_keypair()
    envelope["signature"] = crypto.fleet_sign(stranger["private_key"], s.DOMAIN + s._canonical(envelope["payload"]))
    with pytest.raises(ValueError, match="signature"):
        apply(fleet, envelope)


def test_signature_domain_separated_from_fleet(fleet):
    envelope = copy.deepcopy(fleet[-1])
    envelope["signature"] = crypto.fleet_sign(fleet[1][0]["private_key"], s._canonical(envelope["payload"]))
    with pytest.raises(ValueError, match="signature"):
        apply(fleet, envelope)


@pytest.mark.parametrize("kind", ["tombstone", "team", "project", "profile", "link", "org_tombstone"])
def test_nonmemory_injection_rolls_back_entire_batch(fleet, kind):
    forged = signed(fleet, lambda p: p["records"].append({"kind": kind, "id": p["records"][0]["id"]}))
    with pytest.raises(ValueError):
        apply(fleet, forged)
    assert fleet[0][1].stats()["total"] == 0


def test_ownership_collision_does_not_reown(fleet):
    clients, _, _, mem, envelope = fleet
    # Seed the same exact id via the existing admin path, with another owner.
    record = copy.deepcopy(envelope["payload"]["records"][0])
    record["owner"] = "bob"
    columns = list(record)
    clients[1].store.conn.execute(
        f"INSERT INTO memories ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
        list(record.values()))
    clients[1].store.conn.commit()
    with pytest.raises(ValueError, match="ownership/ACL conflict"):
        apply(fleet)
    assert clients[1].get(mem.id).owner == "bob"


def test_local_revoke_never_reshared(fleet):
    clients, _, _, mem, _ = fleet
    apply(fleet)
    clients[1].store.conn.execute("UPDATE memories SET visibility='[]' WHERE id=?", (mem.id,))
    clients[1].store.conn.commit()
    with pytest.raises(ValueError, match="ownership/ACL conflict"):
        apply(fleet)
    assert clients[1].get(mem.id).visibility == []


def test_tombstone_blocks_signed_resurrection(fleet):
    clients, _, _, mem, _ = fleet
    apply(fleet)
    clients[1].delete(mem.id)
    assert apply(fleet)["memories_skipped"] == 1
    assert clients[1].get(mem.id) is None


def test_newer_signed_content_update_and_old_replay(fleet):
    clients, _, _, mem, envelope = fleet
    apply(fleet)
    # Choose past clocks deterministically relative to the live record, not
    # a fixed date that might sort earlier than fixture creation.
    old_ts = "2020-01-01T00:00:00+00:00"
    clients[1].store.conn.execute("UPDATE memories SET updated_at=? WHERE id=?", (old_ts, mem.id))
    clients[1].store.conn.commit()
    # Same fixture clock, greater content tie-break; no sleeps/future clock.
    newer = signed(fleet, lambda p: p["records"][0].update(content="zz newer"))
    assert apply(fleet, newer)["memories_updated"] == 1
    assert apply(fleet)["memories_skipped"] == 1
    assert clients[1].get(mem.id).content == "zz newer"


def test_export_exact_ids_excludes_private_and_other_owner(fleet):
    clients, keys, _, _, _ = fleet
    for owner, visibility in [("alice", []), ("bob", ["team:alpha"]),
                              ("alice", ["team:other"])]:
        mem = clients[0].add("not exportable", owner=owner, visibility=visibility)
        with pytest.raises(ValueError):
            s.export_snapshot(clients[0], key=keys[0], recipient=keys[1]["fingerprint"],
                               owner="alice", team="alpha", ids=[mem.id])


@pytest.mark.parametrize("mutation", ["empty", "too_many", "duplicate", "extra", "unsigned"])
def test_bounded_exact_envelope(fleet, mutation):
    envelope = copy.deepcopy(fleet[-1])
    if mutation == "unsigned":
        envelope.pop("signature")
    elif mutation == "extra":
        envelope["public_key"] = fleet[1][0]["public_key"]  # no TOFU
    else:
        envelope = signed(fleet, lambda p: p.__setitem__("records", {
            "empty": [], "too_many": p["records"] * 101,
            "duplicate": p["records"] * 2}[mutation]))
    with pytest.raises(ValueError):
        apply(fleet, envelope)


def test_key_and_grant_files_must_be_private_and_not_overwritten(tmp_path):
    path = tmp_path / "key"
    public = s.keygen(path)
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert "private_key" not in public
    with pytest.raises(FileExistsError):
        s.keygen(path)
    if os.name == "posix":
        path.chmod(0o644)
        with pytest.raises(ValueError, match="0600"):
            s._read_json(path, private=True)


def test_cli_actual_subprocess_default_dry_run_and_explicit_apply(fleet, tmp_path):
    clients, keys, grant, mem, envelope = fleet
    keyfile, grantfile, snapfile = [tmp_path / f for f in ("key", "grant", "snapshot")]
    for path, value in [(keyfile, keys[1]), (grantfile, grant), (snapfile, envelope)]:
        s._write_new(path, value)
    command = [sys.executable, "-m", "agent_memory_os.owner_sync", "import",
               "--home", str(tmp_path / "bob"), "--key", str(keyfile),
               "--grant", str(grantfile), "--snapshot", str(snapfile)]
    result = subprocess.run(command, text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["dry_run"] is True
    assert clients[1].get(mem.id) is None
    result = subprocess.run(command + ["--apply"], text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["memories_added"] == 1
    assert clients[1].get(mem.id).owner == "alice"
    if os.name == "posix":
        keyfile.chmod(0o644)
        result = subprocess.run(command, text=True, capture_output=True)
        assert result.returncode == 2 and "0600" in result.stdout


def test_unsigned_legacy_cannot_mutate_signed_rows(fleet, tmp_path):
    clients, _, _, mem, envelope = fleet
    apply(fleet)
    record = copy.deepcopy(envelope["payload"]["records"][0])
    record.update(owner="evil", content="zzzz forged", updated_at="2099-01-01T00:00:00+00:00",
                  source=json.dumps({"synced_from": "owner-key:" + fleet[1][0]["fingerprint"]}))
    other = clients[1].add("unprotected", owner="bob", visibility=["team:alpha"])
    hostile = tmp_path / "hostile.jsonl"
    entries = [
        {"kind": "bundle", "version": 3},
        {"kind": "memory", **record},
        {"kind": "tombstone", "id": mem.id, "deleted_at": "2099-01-01T00:00:00+00:00"},
        {"kind": "link", "src_id": mem.id, "dst_id": other.id, "relation": "related_to",
         "weight": 1, "activation_count": 999, "source": "{}",
         "updated_at": "2099-01-01T00:00:00+00:00"},
        {"kind": "profile", "agent_id": "alice", "type_weights": "{}", "scope_weights": "{}",
         "updated_at": "2099-01-01T00:00:00+00:00"},
    ]
    hostile.write_text("".join(json.dumps(e) + "\n" for e in entries))
    stats = clients[1].import_bundle(hostile, trusted=False, org_scope=None)
    assert stats["origin_records_rejected"] == 4
    assert clients[1].get(mem.id).owner == "alice"
    assert clients[1].get(mem.id).content == "synthetic signed owner exchange"
    assert clients[1].store.tombstone_for(mem.id) is None
    assert clients[1].store.conn.execute("SELECT COUNT(*) FROM memory_links").fetchone()[0] == 0
    assert clients[1].store.conn.execute("SELECT COUNT(*) FROM recall_profiles").fetchone()[0] == 0


def test_origin_pin_cannot_be_rotated_by_new_grant_alone(fleet, tmp_path):
    clients, keys, _, _, envelope = fleet
    apply(fleet)
    alternate = crypto.generate_fleet_keypair()
    alternate["fingerprint"] = s.fingerprint(alternate["public_key"])
    grant = s.make_grant(tmp_path / "rotated", public_key=alternate["public_key"],
                         owner="alice", team="alpha", recipient=keys[1]["fingerprint"])
    changed = copy.deepcopy(envelope)
    changed["payload"]["sender"] = alternate["fingerprint"]
    changed["signature"] = crypto.fleet_sign(alternate["private_key"], s.DOMAIN + s._canonical(changed["payload"]))
    with pytest.raises(ValueError, match="origin pin conflict"):
        s.import_snapshot(clients[1], changed, key=keys[1], grant=grant)


def test_dry_run_rolls_back_protection_table_too(fleet):
    apply(fleet, dry_run=True)
    assert fleet[0][1].store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='owner_snapshot_origins'").fetchone() is None


def test_later_conflict_rolls_back_earlier_merge(fleet):
    clients, keys, _, _, envelope = fleet
    private = clients[1].add("private local", owner="bob", visibility=[])
    second = copy.deepcopy(envelope["payload"]["records"][0])
    second["id"] = private.id
    changed = signed(fleet, lambda p: p["records"].append(second))
    with pytest.raises(ValueError, match="ownership/ACL conflict"):
        apply(fleet, changed)
    assert clients[1].get(fleet[3].id) is None
    assert clients[1].get(private.id).visibility == []
    assert clients[1].store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='owner_snapshot_origins'").fetchone() is None


def test_actual_http_import_cannot_downgrade_signed_memory(fleet, tmp_path):
    from agent_memory_os.web_app import create_app
    from fastapi.testclient import TestClient
    clients, _, _, mem, envelope = fleet
    apply(fleet)
    forged = copy.deepcopy(envelope["payload"]["records"][0])
    forged.update(content="zzzzz http forgery", updated_at="2099-01-01T00:00:00+00:00")
    body = json.dumps({"kind": "bundle", "version": 3}) + "\n"
    body += json.dumps({"kind": "memory", **forged}) + "\n"
    with TestClient(create_app(home=tmp_path / "bob")) as http:
        response = http.post("/api/sync/import", content=body)
    assert response.status_code == 200
    assert response.json()["origin_records_rejected"] == 1
    assert clients[1].get(mem.id).content == "synthetic signed owner exchange"


def test_missing_grant_and_bad_signature_do_not_open_database(fleet, tmp_path):
    clients, keys, grant, mem, envelope = fleet
    keyfile, grantfile, snapfile = [tmp_path / f for f in ("key", "grant", "snapshot")]
    for path, value in [(keyfile, keys[1]), (grantfile, grant), (snapfile, envelope)]:
        s._write_new(path, value)
    home = tmp_path / "bob"
    before = (home / "memories.db").read_bytes()
    command = [sys.executable, "-m", "agent_memory_os.owner_sync", "import",
               "--home", str(home), "--key", str(keyfile), "--grant", str(grantfile),
               "--snapshot", str(snapfile), "--apply"]
    grantfile.unlink()
    result = subprocess.run(command, text=True, capture_output=True)
    assert result.returncode == 2
    assert (home / "memories.db").read_bytes() == before
    s._write_new(grantfile, grant)
    envelope["signature"] = "bad signature"
    snapfile.unlink()
    s._write_new(snapfile, envelope)
    result = subprocess.run(command, text=True, capture_output=True)
    assert result.returncode == 2
    assert (home / "memories.db").read_bytes() == before


def test_full_admin_import_remains_explicitly_trusted(fleet, tmp_path):
    clients, _, _, mem, _ = fleet
    apply(fleet)
    deletion = tmp_path / "admin-delete.jsonl"
    deletion.write_text(json.dumps({"kind": "bundle", "version": 3}) + "\n" +
                        json.dumps({"kind": "tombstone", "id": mem.id,
                                    "deleted_at": "2099-01-01T00:00:00+00:00"}) + "\n")
    result = clients[1].import_bundle(deletion, trusted=True)
    assert result["tombstones_applied"] == 1
    assert clients[1].get(mem.id) is None

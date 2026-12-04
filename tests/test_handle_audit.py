"""Read-only coordinator-DB handle audit (B-122 remaining slice).

Counts reserved-handle users and user/node-owner overlaps without disclosing
identities. Pre-existing collision *order* is unknown: `nodes` has `last_seen`,
not a registration timestamp.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from passiveworkers.net.handle_audit import (
    HandleAuditError,
    audit_coordinator_db,
    format_audit,
)
import passiveworkers.doctor as doctor


def _db(path, *, users=(), nodes=(), extra_node_cols=""):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE users(handle TEXT PRIMARY KEY, secret_hash TEXT, created REAL)"
    )
    conn.execute(
        "CREATE TABLE nodes(node_id TEXT PRIMARY KEY, owner TEXT, last_seen REAL"
        + extra_node_cols
        + ")"
    )
    conn.executemany(
        "INSERT INTO users(handle, secret_hash, created) VALUES(?,?,?)",
        [(h, "x", created) for h, created in users],
    )
    conn.executemany(
        "INSERT INTO nodes(node_id, owner, last_seen) VALUES(?,?,?)",
        [(nid, owner, seen) for nid, owner, seen in nodes],
    )
    conn.commit()
    conn.close()


def test_empty_db_is_clean(tmp_path):
    path = tmp_path / "c.db"
    _db(path)
    report = audit_coordinator_db(path)
    assert report["reserved_handle_users"] == 0
    assert report["overlapping_user_node_owner"] == 0
    assert report["pre_existing_node_owner_collisions"] == "unknown"
    assert report["node_registration_time"] == "unknown"


def test_counts_reserved_handles_without_leaking_them(tmp_path):
    path = tmp_path / "c.db"
    _db(
        path,
        users=[("__escrow__", 1.0), ("  __SYSTEM__  ", 2.0), ("alice", 3.0)],
        nodes=[("n1", "bob", 10.0)],
    )
    report = audit_coordinator_db(path)
    assert report["reserved_handle_users"] == 2
    text = format_audit(report)
    dumped = json.dumps(report)
    for secret in ("__escrow__", "__SYSTEM__", "alice", "bob"):
        assert secret not in text
        assert secret not in dumped


def test_overlapping_user_and_node_owner_is_casefold(tmp_path):
    path = tmp_path / "c.db"
    _db(
        path,
        users=[("Alice", 100.0), ("carol", 200.0)],
        nodes=[("n1", " alice ", 1.0), ("n2", "dave", 2.0), ("n3", "ALICE", 3.0)],
    )
    report = audit_coordinator_db(path)
    assert report["overlapping_user_node_owner"] == 1
    assert report["reserved_handle_users"] == 0
    text = format_audit(report)
    assert "Alice" not in text and "alice" not in text


def test_pre_existing_order_stays_unknown_even_with_last_seen(tmp_path):
    path = tmp_path / "c.db"
    # Node last_seen is *after* the user created time, which would look "safe"
    # if last_seen were a registration time. It is not, so order is unknown.
    _db(
        path,
        users=[("op", 10.0)],
        nodes=[("n1", "op", 99.0)],
    )
    report = audit_coordinator_db(path)
    assert report["overlapping_user_node_owner"] == 1
    assert report["pre_existing_node_owner_collisions"] == "unknown"
    assert report["node_registration_time"] == "unknown"


def test_missing_file_raises(tmp_path):
    with pytest.raises(HandleAuditError, match="not found"):
        audit_coordinator_db(tmp_path / "nope.db")


def test_missing_tables_raise(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    with pytest.raises(HandleAuditError, match="users"):
        audit_coordinator_db(path)


def test_read_only_open_does_not_write(tmp_path):
    path = tmp_path / "c.db"
    _db(path, users=[("alice", 1.0)])
    before = path.read_bytes()
    audit_coordinator_db(path)
    assert path.read_bytes() == before


def test_doctor_coordinator_db_flag_prints_counts_not_handles(tmp_path, capsys):
    path = tmp_path / "c.db"
    _db(
        path,
        users=[("__escrow__", 1.0), ("op", 2.0)],
        nodes=[("n1", "op", 3.0)],
    )
    rc = doctor.main(["--coordinator-db", str(path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "reserved_handle_users: 1" in out
    assert "overlapping_user_node_owner: 1" in out
    assert "pre_existing_node_owner_collisions: unknown" in out
    assert "__escrow__" not in out
    assert "op" not in out
    # audit-only: skip the Ollama preflight
    assert "Ollama" not in out


def test_doctor_coordinator_db_missing_path_is_nonzero(tmp_path, capsys):
    rc = doctor.main(["--coordinator-db", str(tmp_path / "missing.db")])
    err = capsys.readouterr().out + capsys.readouterr().err
    assert rc == 2
    assert "not found" in err.lower() or "not found" in err

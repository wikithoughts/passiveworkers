"""Read-only audit of reserved handles and user/node-owner overlaps in a coordinator SQLite DB.

B-122 remaining criterion (c): report counts, never identities. `nodes` stores
`last_seen`, not a registration time, so whether an overlapping owner pre-dates
the user row is unknown from retained records.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from passiveworkers.net._store_ledger import _is_reserved_handle


class HandleAuditError(ValueError):
    """The DB path is missing, unreadable, or not a coordinator store."""


def _norm(value: object) -> str:
    return str(value or "").strip().casefold()


def _connect_ro(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    if table not in {"users", "nodes"}:
        raise HandleAuditError(f"unexpected table {table!r}")
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def audit_coordinator_db(path: str | Path) -> dict[str, Any]:
    """Return identity-free counts for `path`. Opens the file read-only; never writes."""
    db = Path(path)
    if not db.is_file():
        raise HandleAuditError(f"coordinator DB not found: {db}")
    try:
        conn = _connect_ro(db)
    except sqlite3.Error as e:
        raise HandleAuditError(f"coordinator DB unreadable: {type(e).__name__}") from e
    try:
        tables = _table_names(conn)
        if "users" not in tables:
            raise HandleAuditError("coordinator DB has no users table")
        if "nodes" not in tables:
            raise HandleAuditError("coordinator DB has no nodes table")
        user_cols = _column_names(conn, "users")
        node_cols = _column_names(conn, "nodes")
        if "handle" not in user_cols:
            raise HandleAuditError("users table has no handle column")
        if "owner" not in node_cols:
            raise HandleAuditError("nodes table has no owner column")

        handles = [r["handle"] for r in conn.execute("SELECT handle FROM users")]
        owners = [r["owner"] for r in conn.execute("SELECT owner FROM nodes")]
    finally:
        conn.close()

    reserved = sum(1 for h in handles if _is_reserved_handle(str(h or "")))
    owner_keys = {_norm(o) for o in owners if _norm(o)}
    overlapping = sum(1 for h in handles if _norm(h) in owner_keys)

    return {
        "reserved_handle_users": reserved,
        "overlapping_user_node_owner": overlapping,
        "pre_existing_node_owner_collisions": "unknown",
        "node_registration_time": "unknown",
    }


def format_audit(report: dict[str, Any]) -> str:
    """Human-readable counts. Callers must not interpolate identities into `report`."""
    lines = [
        "Coordinator DB handle audit (read-only)",
        f"  reserved_handle_users: {report['reserved_handle_users']}",
        f"  overlapping_user_node_owner: {report['overlapping_user_node_owner']}",
        f"  pre_existing_node_owner_collisions: {report['pre_existing_node_owner_collisions']}",
        "  node_registration_time: unknown (`nodes` stores last_seen, not registration time)",
    ]
    return "\n".join(lines)

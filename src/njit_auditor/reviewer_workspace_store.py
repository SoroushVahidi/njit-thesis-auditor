"""Private workspace data layered over the existing account and feedback database."""

from __future__ import annotations

import os
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from njit_auditor.admin_feedback import _connection, _db_path

STATUSES = {
    "submitted": "Submitted",
    "review": "Under review",
    "progress": "In progress",
    "clarification": "Awaiting reviewer clarification",
    "example": "Awaiting supporting document or example",
    "institution": "Awaiting institutional decision",
    "implemented": "Implemented, awaiting verification",
    "verified": "Resolved and verified",
    "valid": "Valid auditor finding",
    "duplicate": "Duplicate",
    "closed": "Closed with explanation",
}
ACTION_STATUSES = {"clarification", "example"}
OTHER_CLOSED = {"valid", "duplicate", "closed"}
CLOSED_STATUSES = OTHER_CLOSED | {"verified"}
SOURCE_TYPES = {
    "email": "Historical email",
    "worksheet": "Historical worksheet",
    "review": "Historical review record",
    "ledger": "Historical implementation ledger",
    "website": "Historical website record",
}

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS workspace_documents (
        id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES admins(id),
        name TEXT NOT NULL, content BLOB NOT NULL, created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS workspace_audits (
        id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES admins(id),
        document_id TEXT REFERENCES workspace_documents(id) ON DELETE SET NULL,
        document_ref TEXT NOT NULL, created_at TEXT NOT NULL, version TEXT NOT NULL,
        failed_checks INTEGER NOT NULL, findings TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS workspace_audit_reports (
        audit_id TEXT PRIMARY KEY REFERENCES workspace_audits(id) ON DELETE CASCADE,
        report TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS workspace_audits_owner
        ON workspace_audits(owner_id,created_at)""",
    """CREATE TABLE IF NOT EXISTS workspace_finding_links (
        feedback_id TEXT PRIMARY KEY REFERENCES feedback(id) ON DELETE CASCADE,
        audit_id TEXT NOT NULL REFERENCES workspace_audits(id)
    )""",
    """CREATE TABLE IF NOT EXISTS workspace_imported_feedback (
        id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES admins(id),
        source_type TEXT NOT NULL, kind TEXT NOT NULL, classification TEXT NOT NULL,
        document_ref TEXT NOT NULL, rule_id TEXT NOT NULL, pdf_page INTEGER,
        finding TEXT NOT NULL, comment TEXT NOT NULL, submitted_at TEXT,
        created_at TEXT NOT NULL, fingerprint TEXT NOT NULL,
        UNIQUE(owner_id,fingerprint)
    )""",
    """CREATE TABLE IF NOT EXISTS workspace_feedback_sources (
        owner_id TEXT NOT NULL REFERENCES admins(id), source_type TEXT NOT NULL,
        source_key TEXT NOT NULL, item_key TEXT, reconciliation_reason TEXT NOT NULL,
        PRIMARY KEY(owner_id,source_type,source_key)
    )""",
    """CREATE TABLE IF NOT EXISTS workspace_feedback_events (
        seq INTEGER PRIMARY KEY, item_key TEXT NOT NULL,
        actor_id TEXT NOT NULL REFERENCES admins(id), kind TEXT NOT NULL,
        visibility TEXT NOT NULL CHECK(visibility IN ('reviewer','private')),
        old_status TEXT, new_status TEXT, message TEXT NOT NULL, request TEXT NOT NULL,
        implementation TEXT NOT NULL, deployment TEXT NOT NULL, verification TEXT NOT NULL,
        duplicate_of TEXT, created_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS workspace_events_item
        ON workspace_feedback_events(item_key,seq)""",
    """CREATE TABLE IF NOT EXISTS workspace_reply_attachments (
        id TEXT PRIMARY KEY, event_seq INTEGER NOT NULL REFERENCES workspace_feedback_events(seq),
        name TEXT NOT NULL, content BLOB NOT NULL
    )""",
    """CREATE VIEW IF NOT EXISTS workspace_feedback_base AS
        SELECT 'finding-' || f.id AS item_key, f.id, f.submitted_by_admin_id AS owner_id,
            'finding' AS kind, 'website' AS source_type, f.classification,
            coalesce(a.document_ref,f.audit_ref) AS document_ref, a.document_id,
            f.rule_id, f.pdf_page, f.context AS finding, f.comment, f.created_at AS submitted_at,
            f.updated_at AS original_updated, f.status AS legacy_status
        FROM feedback f
        LEFT JOIN workspace_finding_links l ON l.feedback_id=f.id
        LEFT JOIN workspace_audits a ON a.id=l.audit_id
        UNION ALL
        SELECT 'general-' || g.id, g.id, g.submitted_by_admin_id, 'general', 'website', 'other',
            '', NULL, '', NULL, '', g.comment, g.created_at, g.created_at, 'Open'
        FROM general_feedback g
        UNION ALL
        SELECT 'imported-' || i.id, i.id, i.owner_id, i.kind, i.source_type, i.classification,
            i.document_ref, NULL, i.rule_id, i.pdf_page, i.finding, i.comment, i.submitted_at,
            i.created_at, 'Open' FROM workspace_imported_feedback i""",
    """CREATE VIEW IF NOT EXISTS workspace_feedback AS
        SELECT b.*, coalesce(d.name,'') AS document_name, u.username,
            coalesce(e.new_status, CASE b.legacy_status
                WHEN 'In Progress' THEN 'progress' WHEN 'Resolved' THEN 'review'
                ELSE 'submitted' END) AS status,
            coalesce(e.request,'') AS request, coalesce(e.implementation,'') AS implementation,
            coalesce(e.deployment,'') AS deployment, coalesce(e.verification,'') AS verification,
            e.duplicate_of, e.created_at AS status_at, coalesce(e.seq,0) AS status_seq,
            coalesce((SELECT max(p.created_at) FROM workspace_feedback_events p
                      WHERE p.item_key=b.item_key AND p.visibility='reviewer'),
                     b.original_updated) AS updated_at,
            (b.owner_id IS NULL OR (e.seq IS NULL AND b.legacy_status='Resolved')
             OR (e.seq IS NULL AND EXISTS (SELECT 1 FROM workspace_feedback_sources s
                         WHERE s.item_key=b.item_key AND s.reconciliation_reason <> ''))
             OR (b.source_type <> 'website' AND e.seq IS NULL)) AS reconciliation
        FROM workspace_feedback_base b
        LEFT JOIN admins u ON u.id=b.owner_id
        LEFT JOIN workspace_documents d ON d.id=b.document_id AND d.owner_id=b.owner_id
        LEFT JOIN workspace_feedback_events e ON e.seq=(
            SELECT max(s.seq) FROM workspace_feedback_events s
            WHERE s.item_key=b.item_key AND s.new_status IS NOT NULL AND s.visibility='reviewer'
        )""",
)


def backup_database(backup_path: Path) -> None:
    source_path = _db_path()
    if not backup_path.is_absolute() or backup_path.parent.stat().st_mode & 0o077:
        raise ValueError("Use an absolute backup path in an owner-only directory.")
    if backup_path.parent.resolve() != backup_path.parent:
        raise ValueError("Use a canonical directory for the backup.")
    fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup_path)) as target:
                source.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Workspace backup integrity check failed.")
    except BaseException:
        backup_path.unlink()
        raise


def provision(backup_path: Path | None = None) -> None:
    """Back up an existing account database before installing additive workspace tables."""
    if os.name != "posix":
        raise ValueError("Workspace provisioning requires the secured POSIX service host.")
    if _db_path().exists():
        if backup_path is None:
            raise ValueError("Provide a new backup path for the existing account database.")
        backup_database(backup_path)
    with _connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            db.execute(statement)


def ready(db: sqlite3.Connection) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='workspace_feedback'"
    ).fetchone() is not None


def feedback_items(
    db: sqlite3.Connection, owner_id: str | None, filters: dict[str, str],
    *, limit: int = 100, offset: int = 0, include_document_names: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[str | int] = []
    if owner_id is not None:
        clauses.append("owner_id=?")
        params.append(owner_id)
    for key, column in (
        ("item", "item_key"), ("reviewer", "username"), ("rule", "rule_id"),
        ("type", "kind"), ("status", "status"), ("document", "document_ref"),
    ):
        if filters.get(key):
            clauses.append(f"{column}=?")
            params.append(filters[key])
    for key, op in (("from", ">="), ("to", "<=")):
        if filters.get(key):
            clauses.append(f"substr(submitted_at,1,10){op}?")
            params.append(filters[key])
    if filters.get("q"):
        searchable = ("item_key || ' ' || comment || ' ' || finding || ' ' "
                      "|| rule_id || ' ' || document_ref")
        if include_document_names:
            searchable += " || ' ' || document_name"
        clauses.append(f"instr(lower({searchable}),lower(?))>0")
        params.append(filters["q"])
    if filters.get("unresolved") == "1":
        closed = sorted(CLOSED_STATUSES)
        clauses.append("status NOT IN (" + ",".join("?" for _ in closed) + ")")
        params.extend(closed)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    order = {
        "oldest": "submitted_at ASC",
        "updated": "updated_at DESC",
        "rule": "rule_id,submitted_at DESC",
        "document": "document_ref,submitted_at DESC",
        "type": "kind,submitted_at DESC",
        "status": "status,submitted_at DESC",
    }.get(filters.get("sort", ""), "submitted_at DESC")
    query = f"SELECT * FROM workspace_feedback{where} ORDER BY {order}, item_key"
    if limit:
        query += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    return [dict(row) for row in db.execute(query, params)]


def feedback_item(
    db: sqlite3.Connection, key: str, owner: str | None,
) -> dict[str, Any] | None:
    items = feedback_items(db, owner, {"item": key}, limit=1)
    return items[0] if items else None


def append_event(
    db: sqlite3.Connection, item: dict[str, Any], actor_id: str, kind: str,
    *, status: str | None = None, visibility: str = "reviewer", message: str = "",
    request: str = "", implementation: str = "", deployment: str = "", verification: str = "",
    duplicate_of: str | None = None,
) -> int:
    cursor = db.execute("""INSERT INTO workspace_feedback_events (
        item_key,actor_id,kind,visibility,old_status,new_status,message,request,
        implementation,deployment,verification,duplicate_of,created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        item["item_key"], actor_id, kind, visibility, item["status"] if status else None,
        status, message, request, implementation, deployment, verification, duplicate_of,
        datetime.now(timezone.utc).isoformat(),
    ))
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(item["status"] for item in items)
    verified = counts["verified"]
    return {
        "total": len(items),
        "verified": verified,
        "verified_deployed": sum(
            item["status"] == "verified" and bool(item["deployment"]) for item in items
        ),
        "implemented": counts["implemented"],
        "review": counts["review"] + counts["progress"],
        "reviewer_action": sum(counts[s] for s in ACTION_STATUSES),
        "institution": counts["institution"],
        "closed": sum(counts[s] for s in OTHER_CLOSED),
        "submitted": counts["submitted"],
        "unresolved": sum(n for s, n in counts.items() if s not in CLOSED_STATUSES),
        "percentage": round(100 * verified / len(items), 1) if items else 0,
        "rules": Counter(item["rule_id"] or "No rule specified" for item in items),
        "documents": Counter(item["document_ref"] or "No document specified" for item in items),
    }

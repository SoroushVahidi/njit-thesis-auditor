"""Operator-only, idempotent reconciliation of explicitly reviewed feedback records."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sqlite3
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from njit_auditor import admin_feedback as auth
from njit_auditor import reviewer_workspace_store as store

_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,100}")


def _text(row: dict[str, Any], field: str, limit: int = 4000) -> str:
    value = row.get(field, "")
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError(f"Invalid manifest field {field}.")
    return value.strip()


def _verified_status(row: dict[str, Any]) -> dict[str, str]:
    outcome = {field: _text(row, field) for field in
               ("status", "message", "request", "implementation", "deployment", "verification")}
    status = outcome["status"]
    if not status:
        if any(outcome.values()):
            raise ValueError("Specify a reviewed status for the supplied resolution information.")
        return {}
    if status not in store.STATUSES or status == "duplicate" or not outcome["message"]:
        raise ValueError("Specify a supported status and reviewer-facing explanation.")
    if (status in store.ACTION_STATUSES) != bool(outcome["request"]):
        raise ValueError("Reviewer action requires a specific request.")
    if status in {"implemented", "verified"} and not outcome["implementation"]:
        raise ValueError("Implementation requires a recorded version.")
    if status == "verified" and (not outcome["verification"] or row.get("exact_case_verified")
                                 is not True):
        raise ValueError("Verified status requires direct case evidence and its scope.")
    return outcome


def _new_item(db: sqlite3.Connection, owner: str, source: str,
              row: dict[str, Any]) -> tuple[str, bool]:
    comment = _text(row, "comment")
    kind = _text(row, "kind", 20)
    if kind not in {"finding", "general"} or not comment or row.get("reviewer_safe") is not True:
        raise ValueError("New items require reviewed content and a feedback type.")
    classification = _text(row, "classification", 20)
    if classification and classification not in auth.CLASSIFICATIONS:
        raise ValueError("Invalid historical classification.")
    document = _text(row, "document", 100)
    rule = _text(row, "rule", 50)
    for value in (document, rule):
        if value and not _TOKEN.fullmatch(value):
            raise ValueError("Use an opaque document reference and a canonical rule ID.")
    page = row.get("page")
    if page is not None and (type(page) is not int or not 1 <= page <= 100_000):
        raise ValueError("Invalid historical PDF page.")
    finding = _text(row, "finding")
    submitted_at = _text(row, "submitted_at", 10)
    if submitted_at and date.fromisoformat(submitted_at).isoformat() != submitted_at:
        raise ValueError("Use an ISO date for historical submissions.")
    fingerprint = hashlib.sha256(json.dumps(
        [kind, rule, document, page, submitted_at, classification, finding,
         " ".join(comment.casefold().split())],
        ensure_ascii=False,
    ).encode()).hexdigest()
    existing = db.execute("""SELECT id FROM workspace_imported_feedback
        WHERE owner_id=? AND fingerprint=?""", (owner, fingerprint)).fetchone()
    if existing:
        return "imported-" + existing["id"], False
    receipt = secrets.token_urlsafe(16)
    db.execute("""INSERT INTO workspace_imported_feedback VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (receipt, owner, source, kind, classification, document, rule, page, finding,
                comment, submitted_at or None, auth._now(), fingerprint))
    return "imported-" + receipt, True


def _account(db: sqlite3.Connection, username: str, role: str) -> str:
    row = db.execute("SELECT id FROM admins WHERE username=? AND role=?",
                     (auth.normalize_username(username), role)).fetchone()
    if row is None:
        raise ValueError(f"No existing {role} account matches.")
    return str(row["id"])


def reconcile(manifest: dict[str, Any], *, apply: bool = False) -> dict[str, Any]:
    """Read a curated manifest without ever creating/reassigning an account."""
    _require_migration()
    if manifest.get("version") != 1 or manifest.get("reviewed") is not True:
        raise ValueError("Use a privacy-reviewed version-1 manifest.")
    rows = manifest.get("records")
    if not isinstance(rows, list):
        raise ValueError("Manifest records must be a list.")
    counts: Counter[str] = Counter()
    with auth._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not store.ready(db):
            raise ValueError("Provision the workspace before reconciliation.")
        owner = _account(db, _text(manifest, "reviewer", 32), "reviewer")
        actor = _account(db, _text(manifest, "administrator", 32), "admin")
        for number, row in enumerate(rows, 1):
            try:
                _reconcile_row(db, owner, actor, row, counts)
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError(f"Manifest row {number}: {exc}") from exc
        items = store.feedback_items(db, owner, {}, limit=0)
        totals = store.summary(items)
        imported = sum(item["item_key"].startswith("imported-") for item in items)
        if not apply:
            db.rollback()
    return {"applied": apply, **dict(counts), "total_imported": imported,
            "total_feedback": totals["total"], "total_resolved_verified": totals["verified"],
            "total_unresolved": totals["unresolved"],
            "reviewer_action_required": totals["reviewer_action"]}


def _reconcile_row(
    db: sqlite3.Connection, owner: str, actor: str, row: dict[str, Any], counts: Counter[str],
) -> None:
    source = _text(row, "source", 20)
    source_key = _text(row, "source_key", 100)
    if source not in store.SOURCE_TYPES or not _TOKEN.fullmatch(source_key):
        raise ValueError("Invalid historical source or opaque source key.")
    reason = _text(row, "reconciliation_reason", 500)
    target = _text(row, "target", 100)
    mode = _text(row, "mode", 20)
    outcome = _verified_status(row)
    if mode == "pending" and (not reason or target or outcome):
        raise ValueError("Pending records need a reason and no reviewer-visible content.")
    if mode not in {"pending", "link", "import"}:
        raise ValueError("Specify pending, link, or import mode.")
    previous = db.execute("""SELECT item_key,reconciliation_reason FROM workspace_feedback_sources
        WHERE owner_id=? AND source_type=? AND source_key=?""",
                          (owner, source, source_key)).fetchone()
    if previous and previous["item_key"]:
        if target and previous["item_key"] != target:
            raise ValueError("Source is already associated with a different item.")
        if outcome and previous["reconciliation_reason"]:
            item = store.feedback_item(db, previous["item_key"], owner)
            if item is None:
                raise ValueError("Feedback ID is unavailable for this account.")
            if not item["status_seq"]:
                store.append_event(db, item, actor, "historical", **outcome)
                db.execute("""UPDATE workspace_feedback_sources SET reconciliation_reason=?
                    WHERE owner_id=? AND source_type=? AND source_key=?""",
                           (reason, owner, source, source_key))
                counts["status_recorded"] += 1
                return
        counts["already_recorded"] += 1
        return
    if previous and mode == "pending":
        counts["already_recorded"] += 1
        return
    if mode == "import":
        if target:
            raise ValueError("Use link mode for an existing feedback ID.")
        target, created = _new_item(db, owner, source, row)
        counts["new_imports" if created else "deduplicated"] += 1
    if mode == "link":
        if not target:
            raise ValueError("A link requires an existing feedback ID.")
        counts["linked_sources"] += 1
    if target:
        if store.feedback_item(db, target, owner) is None:
            raise ValueError("Feedback ID is unavailable for this account.")
    if previous:
        db.execute("""UPDATE workspace_feedback_sources SET item_key=?,reconciliation_reason=?
            WHERE owner_id=? AND source_type=? AND source_key=?""",
                   (target, reason, owner, source, source_key))
    else:
        db.execute("INSERT INTO workspace_feedback_sources VALUES (?,?,?,?,?)",
                   (owner, source, source_key, target or None, reason))
    if not target:
        counts["pending"] += 1
        return
    if outcome:
        item = store.feedback_item(db, target, owner)
        assert item is not None
        if item["status_seq"]:
            counts["existing_status_preserved"] += 1
        else:
            store.append_event(db, item, actor, "historical", **outcome)
            counts["status_recorded"] += 1


def _require_migration() -> None:
    if not auth.workspace_feature_configured(auth.WorkspaceFeature.HISTORICAL_MIGRATION):
        raise ValueError("Historical feedback migration is disabled.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("provision")
    setup.add_argument("--backup", type=Path)
    ingest = commands.add_parser("reconcile")
    ingest.add_argument("manifest", type=Path)
    ingest.add_argument("--apply", action="store_true")
    ingest.add_argument("--backup", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "provision":
            store.provision(args.backup)
        else:
            _require_migration()
            if args.apply and args.backup is None:
                raise ValueError("Applying reconciliation requires a fresh private backup.")
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            if args.apply:
                store.backup_database(args.backup)
            print(json.dumps(reconcile(manifest, apply=args.apply), sort_keys=True))
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        print(f"Workspace operation failed ({type(exc).__name__}).", file=sys.stderr)
        if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
            print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

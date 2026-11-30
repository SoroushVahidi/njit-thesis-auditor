"""HTTPS-only reviewer and administrator workspace routes."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from njit_auditor import __version__
from njit_auditor import admin_feedback as auth
from njit_auditor import reviewer_workspace_store as store
from njit_auditor.admin_feedback import WorkspaceFeature as Feature
from njit_auditor.audit_runner import AuditError, run_pdf_audit_full
from njit_auditor.models import Severity
from njit_auditor.upload_handling import upload_display_name

router = APIRouter(include_in_schema=False)
WORKSPACE = "/reviewer/workspace"
PROGRESS = "/admin/feedback-progress"
FEEDBACK = WORKSPACE + "/feedback"
MAX_COMMENT = 4000
PAGE_SIZE = 50
# Browsers serialize the POST Origin as null under no-referrer.
_PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin"}


def _fail(status: int, detail: str) -> HTTPException:
    return HTTPException(status, detail, headers=_PRIVATE_HEADERS)


def _feature(request: Request, feature: Feature) -> bool:
    return auth.workspace_feature_enabled(request, feature)


def _identity(request: Request, *features: Feature, reviewer: bool) -> dict[str, Any]:
    available = auth.workspace_enabled(request) if reviewer else _feature(
        request, Feature.ADMIN_MANAGEMENT,
    )
    if not available or not all(_feature(request, feature) for feature in features):
        raise _fail(404, "Workspace unavailable.")
    identity = auth.reviewer_session(request) if reviewer else auth.session(request)
    if identity is None:
        raise _fail(403, "Sign in with the appropriate account.")
    return identity


def _check_db(
    db: sqlite3.Connection, request: Request, identity: dict[str, Any],
    *, reviewer: bool, write: bool = False,
) -> None:
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    if not store.ready(db):
        raise _fail(503, "Workspace setup is pending.")
    if not auth._authorization_current(db, request, identity["admin_id"], reviewer=reviewer):
        raise _fail(403, "Sign in again.")


def _render(request: Request, context: dict[str, Any]) -> Response:
    from njit_auditor import web_app

    response = web_app._render(request, "reviewer_workspace.html", context)
    response.headers.update(_PRIVATE_HEADERS)
    return response


def _redirect(location: str) -> Response:
    return RedirectResponse(location, 303, headers=_PRIVATE_HEADERS)


def _form_text(form: Any, key: str, maximum: int = MAX_COMMENT) -> str:
    value = form.get(key, "")
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise _fail(400, "Check the form fields and their length limits.")
    return value.strip()


def _verify(request: Request, form: Any, identity: dict[str, Any], *, reviewer: bool) -> None:
    if not auth._csrf_ok(
        request, _form_text(form, "csrf_token", 128), identity, reviewer=reviewer,
    ):
        raise _fail(403, "Open the form again and retry.")


async def _plain(
    request: Request, identity: dict[str, Any], *, reviewer: bool,
) -> dict[str, str]:
    try:
        form = await auth._form(request, limit=64000)
    except (ValueError, TypeError, MultiPartException) as exc:
        raise _fail(400, "The form could not be read.") from exc
    _verify(request, form, identity, reviewer=reviewer)
    return form


@lru_cache(maxsize=1)
def _rule_names() -> dict[str, str]:
    from njit_auditor import web_app

    raw = json.loads(web_app._RULES_JSON_PATH.read_text(encoding="utf-8"))
    return {rule["id"]: rule.get("title") or rule.get("question") or rule["id"] for rule in raw}


@router.get(WORKSPACE + "/audits")
def audit_history(request: Request) -> Response:
    reviewer = _identity(request, Feature.AUDIT_HISTORY, reviewer=True)
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
        audits = db.execute(
            """SELECT id,document_ref,created_at,version FROM workspace_audits
            WHERE owner_id=? ORDER BY created_at DESC""", (reviewer["admin_id"],),
        ).fetchall()
    return _render(request, {"view": "history", "audits": audits})


@router.get(WORKSPACE)
def dashboard(request: Request) -> Response:
    reviewer = _identity(request, reviewer=True)
    owner = reviewer["admin_id"]
    history = _feature(request, Feature.FEEDBACK_HISTORY)
    audit_access = _feature(request, Feature.AUDIT_HISTORY)
    storage = _feature(request, Feature.DOCUMENT_STORAGE)
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
        items = store.feedback_items(db, owner, {}, limit=0) if history else []
        documents = db.execute(
            """SELECT id,name,created_at FROM workspace_documents WHERE owner_id=?
            ORDER BY created_at DESC""", (owner,),
        ).fetchall() if storage else []
        audits = db.execute(
            """SELECT id,document_id,document_ref,created_at,version FROM workspace_audits
            WHERE owner_id=? ORDER BY created_at DESC LIMIT 20""", (owner,),
        ).fetchall() if audit_access else []
    ordered = sorted(items, key=lambda item: item["status_at"] or "", reverse=True)
    changed_rules: dict[str, dict[str, Any]] = {}
    for item in ordered:
        if item["rule_id"] and item["status"] in {"implemented", "verified"}:
            changed_rules.setdefault(item["rule_id"], item)
    return _render(request, {
        "view": "dashboard", "stats": store.summary(items), "statuses": store.STATUSES,
        "reviewer": reviewer, "rules": _rule_names(), "documents": documents, "audits": audits,
        "actions": [item for item in ordered if item["status"] in store.ACTION_STATUSES],
        "recent": [item for item in ordered if item["status_at"]][:8],
        "resolved": [item for item in ordered if item["status"] == "verified"][:8],
        "changed_rules": changed_rules,
    })


def _audit_pdf(
    content: bytes, max_bytes: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    if len(content) > max_bytes:
        raise _fail(413, "The PDF exceeds the upload limit.")
    if len(content) < 8 or not content.startswith(b"%PDF-"):
        raise _fail(400, "Select a readable PDF.")
    failures: list[str] = []
    try:
        findings = run_pdf_audit_full(content, check_failures=failures)
    except (AuditError, RuntimeError, ValueError) as exc:
        raise _fail(400, "Select a readable, unencrypted PDF.") from exc
    safe: list[dict[str, Any]] = []
    detailed: list[dict[str, Any]] = []
    for finding in findings:
        if finding.severity == Severity.PASS:
            continue
        issue = finding.details.get("issue_type", "")
        safe.append({
            "rule_id": finding.rule_id, "severity": finding.severity.value, "page": finding.page,
            "issue": issue if re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", issue) else "unspecified",
        })
        detailed.append({
            "message": finding.message, "advice": finding.details.get("suggested_fix"),
        })
    return safe, detailed, len(failures)


async def _perform_audit(
    request: Request, reviewer: dict[str, Any], content: bytes, *,
    name: str = "", document_id: str | None = None, save: bool = False,
) -> Response:
    from njit_auditor import web_app

    owner = reviewer["admin_id"]
    findings, detailed, failed = await run_in_threadpool(
        _audit_pdf, content, web_app.MAX_UPLOAD_BYTES,
    )
    audit_id = secrets.token_urlsafe(16)
    keep_history = _feature(request, Feature.AUDIT_HISTORY)
    document_id = secrets.token_urlsafe(16) if save else document_id
    timestamp = auth._now()
    version = f"{__version__} / {web_app._GIT_COMMIT}"
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True, write=keep_history)
        if save:
            db.execute("INSERT INTO workspace_documents VALUES (?,?,?,?,?)",
                       (document_id, owner, name, content, timestamp))
        elif document_id is not None and db.execute(
            "SELECT 1 FROM workspace_documents WHERE id=? AND owner_id=?", (document_id, owner),
        ).fetchone() is None:
            raise _fail(404, "Saved document unavailable.")
        if keep_history:
            db.execute("INSERT INTO workspace_audits VALUES (?,?,?,?,?,?,?,?)", (
                audit_id, owner, document_id, document_id or audit_id,
                timestamp, version, failed, json.dumps(findings),
            ))
        if document_id is not None:
            db.execute("INSERT INTO workspace_audit_reports VALUES (?,?)",
                       (audit_id, json.dumps(detailed)))
    if document_id is not None:
        return _redirect(f"{WORKSPACE}/audits/{audit_id}")
    return _render(request, {
        "view": "audit", "reviewer": reviewer, "rules": _rule_names(),
        "recorded_audit": keep_history, "initial_audit": True,
        "audit": {"id": audit_id, "created_at": timestamp, "document_ref": audit_id,
                  "version": version, "failed_checks": failed},
        "findings": _combine(findings, detailed), "classes": auth.CLASSIFICATIONS,
    })


@router.post(WORKSPACE + "/audits")
async def upload(request: Request) -> Response:
    from njit_auditor import web_app

    reviewer = _identity(request, reviewer=True)
    if not auth._origin_ok(request, reviewer=True):
        raise _fail(403, "Open the upload form again and retry.")
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
    try:
        form = await auth._finding_form(
            request, max_bytes=web_app.MAX_UPLOAD_BYTES + 16 * 1024, max_files=1,
            memory_only=True,
        )
    except auth._FindingInputError as exc:
        raise _fail(exc.status, exc.message) from exc
    except MultiPartException as exc:
        raise _fail(400, "The upload could not be read.") from exc
    try:
        if len(form.multi_items()) != 3 or set(form) != {"file", "retention", "csrf_token"}:
            raise _fail(400, "Choose a PDF and a retention option.")
        _verify(request, form, reviewer, reviewer=True)
        retention = _form_text(form, "retention", 12)
        file = form.get("file")
        if retention not in {"discard", "save"} or not isinstance(file, UploadFile):
            raise _fail(400, "Choose a PDF and a retention option.")
        if retention == "save" and not _feature(request, Feature.DOCUMENT_STORAGE):
            raise _fail(404, "Saving documents is unavailable.")
        if not file.filename or Path(file.filename).suffix.lower() != ".pdf":
            raise _fail(400, "Select a PDF file.")
        content = await file.read(web_app.MAX_UPLOAD_BYTES + 1)
        name = upload_display_name(file.filename) if retention == "save" else ""
    finally:
        await form.close()
    return await _perform_audit(request, reviewer, content, name=name, save=retention == "save")


@router.get(WORKSPACE + "/documents/{document_id}")
def document(request: Request, document_id: str) -> Response:
    reviewer = _identity(request, Feature.DOCUMENT_STORAGE, reviewer=True)
    owner = reviewer["admin_id"]
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
        saved = db.execute(
            "SELECT id,name,created_at FROM workspace_documents WHERE id=? AND owner_id=?",
            (document_id, owner),
        ).fetchone()
        if saved is None:
            raise _fail(404, "Saved document unavailable.")
        audits = db.execute(
            """SELECT id,created_at,version FROM workspace_audits
            WHERE document_id=? AND owner_id=? ORDER BY created_at DESC,id DESC""",
            (document_id, owner),
        ).fetchall()
    return _render(request, {"view": "document", "saved": saved, "audits": audits,
                             "reviewer": reviewer})


@router.get(WORKSPACE + "/documents/{document_id}/download")
def download_document(request: Request, document_id: str) -> Response:
    reviewer = _identity(request, Feature.DOCUMENT_STORAGE, reviewer=True)
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
        row = db.execute("SELECT name,content FROM workspace_documents WHERE id=? AND owner_id=?",
                         (document_id, reviewer["admin_id"])).fetchone()
    if row is None:
        raise _fail(404, "Saved document unavailable.")
    response = auth._private_attachment(row["name"], row["content"])
    response.headers.update(_PRIVATE_HEADERS)
    return response


@router.post(WORKSPACE + "/documents/{document_id}/rerun")
async def rerun(request: Request, document_id: str) -> Response:
    reviewer = _identity(request, Feature.DOCUMENT_STORAGE, reviewer=True)
    await _plain(request, reviewer, reviewer=True)
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
        row = db.execute("SELECT content FROM workspace_documents WHERE id=? AND owner_id=?",
                         (document_id, reviewer["admin_id"])).fetchone()
    if row is None:
        raise _fail(404, "Saved document unavailable.")
    return await _perform_audit(request, reviewer, row["content"], document_id=document_id)


@router.post(WORKSPACE + "/documents/{document_id}/delete")
async def delete_document(request: Request, document_id: str) -> Response:
    reviewer = _identity(request, Feature.DOCUMENT_STORAGE, reviewer=True)
    options = await _plain(request, reviewer, reviewer=True)
    if options.get("confirm") != "yes":
        raise _fail(400, "Confirm removal of the document and detailed results.")
    owner = reviewer["admin_id"]
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True, write=True)
        db.execute("""DELETE FROM workspace_audit_reports WHERE audit_id IN
            (SELECT id FROM workspace_audits WHERE document_id=? AND owner_id=?)""",
            (document_id, owner))
        if not db.execute("DELETE FROM workspace_documents WHERE id=? AND owner_id=?",
                          (document_id, owner)).rowcount:
            raise _fail(404, "Saved document unavailable.")
    return _redirect(WORKSPACE)


def _audit_row(
    db: sqlite3.Connection, audit_id: str, owner: str, *, saved: bool = False,
) -> sqlite3.Row:
    row = db.execute("""SELECT a.*,r.report,d.name FROM workspace_audits a
        LEFT JOIN workspace_audit_reports r ON ? AND r.audit_id=a.id
        LEFT JOIN workspace_documents d ON ? AND d.id=a.document_id AND d.owner_id=a.owner_id
        WHERE a.id=? AND a.owner_id=?""", (saved, saved, audit_id, owner)).fetchone()
    if row is None:
        raise _fail(404, "Audit unavailable.")
    return row


def _combine(
    safe: list[dict[str, Any]], report: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [{**item, **(report[index] if index < len(report) else {})}
            for index, item in enumerate(safe)]


def _diff(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def counts(findings: list[dict[str, Any]]) -> Counter[tuple[str, str, int, str, str]]:
        return Counter((f["rule_id"], f["severity"], f["page"] or 0, f["issue"],
                        f.get("message", "")) for f in findings)
    previous, current = counts(left), counts(right)
    differences = (("Added", current - previous), ("Removed", previous - current))
    return [{"rule_id": rule, "severity": severity, "page": page, "issue": issue,
             "message": message, "change": change, "count": amount}
            for change, difference in differences
            for (rule, severity, page, issue, message), amount in sorted(difference.items())]


@router.get(WORKSPACE + "/audits/{audit_id}")
def audit_result(request: Request, audit_id: str, compare: str = "") -> Response:
    reviewer = _identity(request, Feature.AUDIT_HISTORY, reviewer=True)
    storage = _feature(request, Feature.DOCUMENT_STORAGE)
    if compare and not storage:
        raise _fail(404, "Comparison unavailable.")
    owner = reviewer["admin_id"]
    changes: list[dict[str, Any]] | None = None
    previous = None
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
        row = _audit_row(db, audit_id, owner, saved=storage)
        findings = _combine(json.loads(row["findings"]), json.loads(row["report"] or "[]"))
        if compare:
            previous = _audit_row(db, compare, owner, saved=storage)
            if not row["document_id"] or previous["document_id"] != row["document_id"]:
                raise _fail(404, "Comparison unavailable.")
            baseline = _combine(json.loads(previous["findings"]), json.loads(previous["report"]))
            changes = _diff(baseline, findings)
    return _render(request, {
        "view": "audit", "audit": row, "reviewer": reviewer, "findings": findings,
        "recorded_audit": True,
        "changes": changes, "previous": previous, "rules": _rule_names(),
        "classes": auth.CLASSIFICATIONS,
    })


@router.post(WORKSPACE + "/audits/{audit_id}/findings/{index}/feedback")
async def submit_finding(request: Request, audit_id: str, index: int) -> Response:
    reviewer = _identity(request, Feature.FEEDBACK_HISTORY, Feature.AUDIT_HISTORY, reviewer=True)
    form = await _plain(request, reviewer, reviewer=True)
    classification = _form_text(form, "classification", 25)
    comment = _form_text(form, "comment")
    if classification not in auth.CLASSIFICATIONS:
        raise _fail(400, "Choose a feedback classification.")
    owner = reviewer["admin_id"]
    receipt = secrets.token_urlsafe(16)
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True, write=True)
        row = _audit_row(db, audit_id, owner)
        findings = json.loads(row["findings"])
        if not 0 <= index < len(findings):
            raise _fail(404, "Finding unavailable.")
        item = findings[index]
        timestamp = auth._now()
        db.execute("""INSERT INTO feedback (id,audit_ref,finding_ref,rule_id,issue_type,
            pdf_page,original_confidence,classification,comment,context,created_at,updated_at,
            submitted_by_admin_id,last_modified_by_admin_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            receipt, audit_id, f"f{index}", item["rule_id"], item["issue"], item["page"],
            "unknown", classification, comment, item["issue"].replace("_", " "), timestamp,
            timestamp, owner, owner,
        ))
        db.execute("INSERT INTO workspace_finding_links VALUES (?,?)", (receipt, audit_id))
    return _redirect(f"{FEEDBACK}/finding-{receipt}")


def _feedback_filters(request: Request, *, reviewer: bool) -> dict[str, str]:
    filters = {
        key: request.query_params.get(key, "").strip()
        for key in ("rule", "document", "type", "status", "from", "to", "sort", "q", "unresolved")
    }
    if not reviewer:
        filters["reviewer"] = request.query_params.get("reviewer", "")
    if any(len(value) > 240 for value in filters.values()):
        raise _fail(400, "Search filters are too long.")
    return filters


@router.get(FEEDBACK)
@router.get(PROGRESS)
def feedback_list(request: Request, page: int = 1) -> Response:
    is_reviewer = request.url.path == FEEDBACK
    identity = _identity(
        request, *((Feature.FEEDBACK_HISTORY,) if is_reviewer else ()), reviewer=is_reviewer,
    )
    owner = identity["admin_id"] if is_reviewer else None
    filters = _feedback_filters(request, reviewer=is_reviewer)
    if not 1 <= page <= 100_000:
        raise _fail(400, "Invalid feedback page.")
    with auth._connection() as db:
        _check_db(db, request, identity, reviewer=is_reviewer)
        items = store.feedback_items(
            db, owner, filters, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE,
            include_document_names=is_reviewer and _feature(request, Feature.DOCUMENT_STORAGE),
        )
        accounts = [] if is_reviewer else db.execute(
            """SELECT username,display_name,active FROM admins
            WHERE role='reviewer' ORDER BY username"""
        ).fetchall()
        pending = []
        if not is_reviewer:
            pending = db.execute(
                """SELECT a.username,s.source_type,s.source_key,s.reconciliation_reason
                FROM workspace_feedback_sources s JOIN admins a ON a.id=s.owner_id
                WHERE s.item_key IS NULL AND (?='' OR a.username=?)
                ORDER BY s.source_type,s.source_key""",
                (filters["reviewer"], filters["reviewer"]),
            ).fetchall()
    query = dict(request.query_params)
    query.pop("page", None)
    path = FEEDBACK if is_reviewer else PROGRESS
    return _render(request, {
        "view": "feedback", "path": path, "filters": filters, "items": items[:PAGE_SIZE],
        "statuses": store.STATUSES, "sources": store.SOURCE_TYPES, "rules": _rule_names(),
        "accounts": accounts, "pending": pending, "managed": not is_reviewer,
        "next_url": f"{path}?{urlencode({**query, 'page': page + 1})}"
        if len(items) > PAGE_SIZE else "",
        "previous_url": f"{path}?{urlencode({**query, 'page': page - 1})}" if page > 1 else "",
        "export_url": f"{PROGRESS}/export.json?{urlencode(query)}",
    })


@router.get(PROGRESS + "/export.json")
def export_progress(request: Request) -> Response:
    admin = _identity(request, reviewer=False)
    filters = _feedback_filters(request, reviewer=False)
    with auth._connection() as db:
        _check_db(db, request, admin, reviewer=False)
        items = store.feedback_items(db, None, filters, limit=0)
    fields = ("item_key", "username", "kind", "source_type", "document_ref", "rule_id",
              "status", "submitted_at", "updated_at", "implementation", "deployment",
              "reconciliation", "duplicate_of")
    return JSONResponse({
        "generated_at": auth._now(), "summary": store.summary(items),
        "items": [{field: item[field] for field in fields} for item in items],
    }, headers={**_PRIVATE_HEADERS, "Content-Disposition": 'attachment; filename="progress.json"'})


def _item(db: sqlite3.Connection, key: str, owner: str | None) -> dict[str, Any]:
    item = store.feedback_item(db, key, owner)
    if item is None:
        raise _fail(404, "Feedback unavailable.")
    return item


@router.get(FEEDBACK + "/{key}")
@router.get(PROGRESS + "/{key}")
def feedback_detail(request: Request, key: str) -> Response:
    is_reviewer = request.url.path.startswith(FEEDBACK + "/")
    identity = _identity(
        request, *((Feature.FEEDBACK_HISTORY,) if is_reviewer else ()), reviewer=is_reviewer,
    )
    show_events = not is_reviewer or _feature(request, Feature.RESPONSES)
    show_files = _feature(request, Feature.ATTACHMENT_STORAGE)
    owner = identity["admin_id"] if is_reviewer else None
    with auth._connection() as db:
        _check_db(db, request, identity, reviewer=is_reviewer)
        item = _item(db, key, owner)
        visibility = " AND e.visibility='reviewer'" if is_reviewer else ""
        events = [dict(row) for row in db.execute(
            """SELECT e.*,u.username FROM workspace_feedback_events e
            JOIN admins u ON u.id=e.actor_id WHERE e.item_key=?""" + visibility + " ORDER BY e.seq",
            (key,),
        )] if show_events else []
        attachments = [dict(row) for row in db.execute(
            """SELECT a.id,a.name,a.event_seq FROM workspace_reply_attachments a
            JOIN workspace_feedback_events e ON e.seq=a.event_seq WHERE e.item_key=?"""
            + visibility + " ORDER BY a.event_seq,a.id", (key,),
        )] if show_events and show_files else []
        original_files = []
        if show_files and item["kind"] == "general" and key.startswith("general-"):
            original_files = db.execute("""SELECT id, attachment_name AS name FROM general_feedback
                WHERE id=? AND attachment_data IS NOT NULL""", (item["id"],)).fetchall()
        if key.startswith("finding-"):
            if show_files:
                original_files = db.execute("""SELECT id,name FROM finding_feedback_attachments
                    WHERE feedback_id=? ORDER BY position""", (item["id"],)).fetchall()
            if is_reviewer and _feature(request, Feature.DOCUMENT_STORAGE):
                report = db.execute("""SELECT f.finding_ref,r.report FROM workspace_finding_links l
                    JOIN feedback f ON f.id=l.feedback_id
                    JOIN workspace_audit_reports r ON r.audit_id=l.audit_id
                    WHERE l.feedback_id=?""", (item["id"],)).fetchone()
                if report is not None:
                    item["finding"] = json.loads(report["report"])[int(report["finding_ref"][1:])][
                        "message"
                    ]
        source_links = db.execute(
            """SELECT source_type,source_key,reconciliation_reason FROM workspace_feedback_sources
            WHERE item_key=? ORDER BY source_type,source_key""", (key,),
        ).fetchall()
        if is_reviewer and item["duplicate_of"]:
            if store.feedback_item(db, item["duplicate_of"], owner) is None:
                item["duplicate_of"] = None
    path = FEEDBACK if is_reviewer else PROGRESS
    return _render(request, {
        "view": "detail", "item": item, "path": path, "events": events, "statuses": store.STATUSES,
        "classes": auth.CLASSIFICATIONS, "rules": _rule_names(), "sources": store.SOURCE_TYPES,
        "source_links": source_links, "attachments": attachments, "original_files": original_files,
        "token": identity["csrf_token"], "managed": not is_reviewer,
    })


def _status_sequence(form: Any, item: dict[str, Any]) -> None:
    if form.get("status_seq") != str(item["status_seq"]):
        raise _fail(409, "This item has a newer status. Reopen it to make an update.")


def _carry(item: dict[str, Any]) -> dict[str, str]:
    return {field: item[field] for field in ("implementation", "deployment", "verification")}


@router.post(PROGRESS + "/{key}")
async def update_progress(request: Request, key: str) -> Response:
    admin = _identity(request, reviewer=False)
    form = await _plain(request, admin, reviewer=False)
    action = form.get("action")
    actor = admin["admin_id"]
    message = _form_text(form, "message")
    responses = _feature(request, Feature.RESPONSES)
    if action == "response" and not responses:
        raise _fail(404, "Reviewer responses are unavailable.")
    with auth._connection() as db:
        _check_db(db, request, admin, reviewer=False, write=True)
        item = _item(db, key, None)
        if action in {"private", "response"} and message:
            store.append_event(db, item, actor, action, message=message,
                               visibility="private" if action == "private" else "reviewer")
        elif action == "status":
            _status_sequence(form, item)
            status = _form_text(form, "status", 25)
            required = _form_text(form, "request", 1500)
            version = {field: _form_text(form, field, 180)
                       for field in ("implementation", "deployment")}
            verification = _form_text(form, "verification", 1500)
            duplicate = _form_text(form, "duplicate_of", 80) or None
            if not responses and (message or required or status in store.ACTION_STATUSES):
                raise _fail(404, "Reviewer responses are unavailable.")
            if status not in store.STATUSES or (responses and not message):
                raise _fail(400, "Select a status and explain the change for the reviewer.")
            if (status in store.ACTION_STATUSES) != bool(required):
                raise _fail(400, "Describe exactly what the reviewer needs to provide.")
            if status in {"implemented", "verified"} and not version["implementation"]:
                raise _fail(400, "Record the implementation version.")
            if status == "verified" and not verification:
                raise _fail(400, "Record the verification result for this specific finding.")
            if (status == "duplicate") != bool(duplicate):
                raise _fail(400, "Enter the canonical feedback ID for a duplicate.")
            if duplicate:
                target = _item(db, duplicate, None)
                if (duplicate == key or target["status"] == "duplicate"
                        or db.execute("SELECT 1 FROM workspace_feedback WHERE duplicate_of=?",
                                      (key,)).fetchone()):
                    raise _fail(400, "Select an independent canonical feedback item.")
            store.append_event(db, item, actor, "status", status=status, message=message,
                               request=required, verification=verification,
                               duplicate_of=duplicate, **version)
        else:
            raise _fail(400, "Enter a response or a private note.")
    return _redirect(f"{PROGRESS}/{key}")


@router.post(FEEDBACK + "/{key}/reply")
async def reply(request: Request, key: str) -> Response:
    reviewer = _identity(request, Feature.FEEDBACK_HISTORY, Feature.RESPONSES, reviewer=True)
    owner = reviewer["admin_id"]
    allow_files = _feature(request, Feature.ATTACHMENT_STORAGE)
    if auth._multipart(request) and not allow_files:
        raise _fail(404, "Attachments unavailable.")
    if not auth._origin_ok(request, reviewer=True):
        raise _fail(403, "Open the reply form again and retry.")
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True)
        _item(db, key, owner)
    try:
        form = await auth._finding_form(request, max_fields=4, memory_only=True)
        try:
            single = {"csrf_token", "status_seq", "message"}
            if allow_files:
                single.add("retain_attachments")
            accepted = single | {"attachment"} if allow_files else single
            if set(form) - accepted or any(
                len(form.getlist(field)) > 1 for field in single
            ):
                raise _fail(400, "Check the reply fields.")
            _verify(request, form, reviewer, reviewer=True)
            message = _form_text(form, "message")
            files = await auth._finding_files(form) if allow_files else []
            if files and form.get("retain_attachments") != "yes":
                raise _fail(400, "Authorize retention of the selected supporting materials.")
            if not message and not files:
                raise _fail(400, "Write a reply or add authorized supporting material.")
        finally:
            await form.close()
    except auth._FindingInputError as exc:
        raise _fail(exc.status, exc.message) from exc
    except MultiPartException as exc:
        raise _fail(400, "The reply could not be read.") from exc
    with auth._connection() as db:
        _check_db(db, request, reviewer, reviewer=True, write=True)
        item = _item(db, key, owner)
        _status_sequence(form, item)
        status = "review" if item["status"] in store.ACTION_STATUSES else None
        event = store.append_event(db, item, owner, "reply", status=status, message=message,
                                   **_carry(item))
        db.executemany("INSERT INTO workspace_reply_attachments VALUES (?,?,?,?)",
                       ((secrets.token_urlsafe(16), event, name, content)
                        for name, content in files))
    return _redirect(f"{FEEDBACK}/{key}")


@router.get(FEEDBACK + "/{key}/files/{file_id}")
@router.get(PROGRESS + "/{key}/files/{file_id}")
def download_feedback_file(request: Request, key: str, file_id: str) -> Response:
    is_reviewer = request.url.path.startswith(FEEDBACK + "/")
    features = ((Feature.FEEDBACK_HISTORY, Feature.ATTACHMENT_STORAGE) if is_reviewer
                else (Feature.ATTACHMENT_STORAGE,))
    identity = _identity(request, *features, reviewer=is_reviewer)
    owner = identity["admin_id"] if is_reviewer else None
    with auth._connection() as db:
        _check_db(db, request, identity, reviewer=is_reviewer)
        item = _item(db, key, owner)
        visibility = " AND e.visibility='reviewer'" if is_reviewer else ""
        row = db.execute("""SELECT a.name,a.content FROM workspace_reply_attachments a
            JOIN workspace_feedback_events e ON e.seq=a.event_seq
            WHERE e.item_key=? AND a.id=?""" + visibility, (key, file_id)).fetchone() if (
                not is_reviewer or _feature(request, Feature.RESPONSES)
            ) else None
        if row is None and key.startswith("general-") and item["id"] == file_id:
            row = db.execute("""SELECT attachment_name AS name,attachment_data AS content
                FROM general_feedback WHERE id=? AND attachment_data IS NOT NULL""",
                             (file_id,)).fetchone()
        if row is None and key.startswith("finding-"):
            row = db.execute("""SELECT name,content FROM finding_feedback_attachments
                WHERE feedback_id=? AND id=?""", (item["id"], file_id)).fetchone()
    if row is None:
        raise _fail(404, "Attachment unavailable.")
    response = auth._private_attachment(row["name"], row["content"])
    response.headers.update(_PRIVATE_HEADERS)
    return response

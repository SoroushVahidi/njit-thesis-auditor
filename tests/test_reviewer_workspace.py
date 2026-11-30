"""Exercise workspace isolation and retention with synthetic records and PDFs only."""

from __future__ import annotations

import itertools
import re
import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from njit_auditor import admin_accounts, web_app
from njit_auditor import admin_feedback as auth
from njit_auditor import reviewer_workspace as workspace
from njit_auditor import reviewer_workspace_migration as migration
from njit_auditor import reviewer_workspace_store as store
from njit_auditor.admin_feedback import WorkspaceFeature as Feature
from njit_auditor.audit_runner import run_pdf_audit_full
from njit_auditor.synthetic_sample import sample_pdf

ORIGIN = "https://testserver"
WORKSPACE = "/reviewer/workspace"
ME = WORKSPACE + "/feedback"
ADMIN = "/admin/feedback-progress"
PASSWORD = "synthetic-account-password"


@pytest.fixture
def database(tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    monkeypatch.setenv("NJIT_AUDITOR_ADMIN_DB_PATH", str(private / "feedback.sqlite3"))
    monkeypatch.setenv("NJIT_AUDITOR_ADMIN_SESSION_KEY", secrets.token_urlsafe(32))
    for suffix in ("ADMIN_ENABLED", "ADMIN_HTTPS_VERIFIED", "REVIEWER_WORKSPACE_ENABLED",
                   "REVIEWER_HTTP_BETA_ENABLED"):
        monkeypatch.setenv("NJIT_AUDITOR_" + suffix, "1")
    set_workspace_features(monkeypatch, *Feature)
    ester = admin_accounts.create_account("ester", PASSWORD, role="reviewer")
    other = admin_accounts.create_account("soroush", PASSWORD, role="reviewer")
    admin_accounts.create_account("operator", PASSWORD)
    backup = private / "before.sqlite3"
    store.provision(backup)
    return ester, other, backup


def set_workspace_features(monkeypatch, *enabled):
    for feature in Feature:
        value = "1" if feature in enabled else "0"
        monkeypatch.setenv(f"NJIT_AUDITOR_WORKSPACE_{feature.value}", value)


def csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def sequence(html):
    return re.search(r'name="status_seq" value="([^"]+)"', html).group(1)


def login(username, role="reviewer", origin=ORIGIN):
    client = TestClient(web_app.app, base_url=origin, follow_redirects=False)
    url = f"/{role}/login"
    response = client.get(url)
    assert response.status_code == 200
    result = client.post(url, data={"username": username, "password": PASSWORD,
                                  "csrf_token": csrf(response.text)},
                         headers={"Origin": origin})
    assert result.status_code == 303
    return client


def post(client, url, data=None, files=None, expected=303, origin=ORIGIN):
    response = client.post(url, data=data, files=files, headers={"Origin": origin})
    assert response.status_code == expected, response.text
    return response


def general(client, message, files=None, **extra):
    url = "/reviewer/general-feedback"
    post(client, url, {"csrf_token": csrf(client.get(url).text), "comment": message, **extra},
         files=files or {"attachment": ("", b"")})
    with auth._connection() as db:
        return "general-" + db.execute(
            "SELECT id FROM general_feedback WHERE comment=?", (message,),
        ).fetchone()[0]


def test_retention_and_account_isolation(database, tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    monkeypatch.setattr(web_app, "RUNTIME_DIR", runtime)
    reviewer = login("ester")
    second = login("soroush")
    administrator = login("operator", "admin")
    token = csrf(reviewer.get(WORKSPACE).text)
    pdf = sample_pdf()
    source = tmp_path / "synthetic.pdf"
    source.write_bytes(pdf)
    assert run_pdf_audit_full(pdf) == run_pdf_audit_full(source)
    assert 'value="discard" checked' in reviewer.get(WORKSPACE).text
    upload = WORKSPACE + "/audits"
    data = {"retention": "discard", "csrf_token": token}
    files = {"file": ("private-name.pdf", pdf)}
    assert post(reviewer, "/audits", files=files).headers["location"] == WORKSPACE + "#upload"
    post(reviewer, upload, data, files, expected=403, origin="https://other.example")
    post(reviewer, upload, {"csrf_token": token}, files, expected=400)
    post(reviewer, upload, data, {"file": ("fake.pdf", b"%PDF-1.7\nnot a PDF")}, expected=400)
    ephemeral = post(reviewer, upload, data, files, expected=200)
    assert ephemeral.headers["cache-control"] == "no-store"
    assert not runtime.exists()
    with auth._connection() as db:
        assert db.execute("SELECT count(*) FROM workspace_documents").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM workspace_audit_reports").fetchone()[0] == 0
        audit = db.execute("SELECT * FROM workspace_audits").fetchone()
        assert audit["document_id"] is None
        assert audit["document_ref"] == audit["id"]
        assert "private-name" not in str(tuple(audit))
        assert "message" not in audit["findings"] and "bbox" not in audit["findings"]
    metadata = f"{upload}/{audit['id']}"
    assert reviewer.get(metadata).status_code == 200
    assert second.get(metadata).status_code == 404
    assert administrator.get(metadata).status_code == 403
    assert reviewer.get("/audits/" + audit["id"]).status_code == 404
    ephemeral_finding = re.search(r'action="([^"]+/findings/0/feedback)"', ephemeral.text)
    assert ephemeral_finding
    response = post(reviewer, ephemeral_finding.group(1), {
        "csrf_token": token, "classification": "unclear", "comment": "Transient finding feedback",
    })
    assert reviewer.get(response.headers["location"]).status_code == 200

    saved = post(reviewer, upload, {**data, "retention": "save"}, files)
    first = saved.headers["location"]
    with auth._connection() as db:
        document_id = db.execute("SELECT id FROM workspace_documents").fetchone()[0]
    document = f"{WORKSPACE}/documents/{document_id}"
    assert reviewer.get(document + "/download").content == pdf
    for client in (second, administrator, TestClient(web_app.app, base_url=ORIGIN)):
        assert client.get(document + "/download").status_code in {403, 404}
    assert second.get(document).status_code == 404
    assert second.get(first).status_code == 404
    second_token = csrf(second.get(WORKSPACE).text)
    post(second, document + "/rerun", {"csrf_token": second_token}, expected=404)
    post(second, document + "/delete", {"csrf_token": second_token, "confirm": "yes"}, expected=404)
    post(second, first + "/findings/0/feedback",
         {"csrf_token": second_token, "classification": "other"}, expected=404)
    rerun = post(reviewer, document + "/rerun", {"csrf_token": token})
    newest = rerun.headers["location"]
    compared = reviewer.get(newest, params={"compare": first.rsplit("/", 1)[1]})
    assert "The two audits reported the same findings." in compared.text
    assert reviewer.get(newest, params={"compare": audit["id"]}).status_code == 404
    review = post(reviewer, newest + "/findings/0/feedback", {
        "csrf_token": token, "classification": "false_positive",
        "comment": "Saved finding feedback",
    }).headers["location"]
    assert "Saved finding feedback" in reviewer.get(review).text
    post(reviewer, document + "/delete", {"csrf_token": token, "confirm": "yes"})
    assert reviewer.get(document).status_code == 404
    assert reviewer.get(document + "/download").status_code == 404
    assert reviewer.get(review).status_code == 200
    assert "Saved finding feedback" in reviewer.get(ME, params={"document": document_id}).text
    assert reviewer.get(newest).status_code == 200
    assert reviewer.get(newest, params={"compare": first.rsplit("/", 1)[1]}).status_code == 404
    with auth._connection() as db:
        assert db.execute("SELECT count(*) FROM workspace_documents").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM workspace_audit_reports").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM workspace_audits").fetchone()[0] == 3
    assert "private-name" not in reviewer.get(WORKSPACE).text
    assert str(metadata) in reviewer.get(upload).text


def test_workflow_history_dashboard_and_attachments(database):
    reviewer = login("ester")
    second = login("soroush")
    administrator = login("operator", "admin")
    general_url = "/reviewer/general-feedback"
    original_file = {"attachment": ("example.pdf", sample_pdf())}
    post(reviewer, general_url, {"csrf_token": csrf(reviewer.get(general_url).text)},
         original_file, expected=400)
    key = general(reviewer, "General request", original_file, retain_attachments="yes")
    other_key = general(second, "Different reviewer")
    destination = f"{ME}/{key}"
    endpoint = f"{ADMIN}/{key}"
    assert second.get(destination).status_code == 404
    assert reviewer.get(f"{ME}/{other_key}").status_code == 404
    assert reviewer.get(ADMIN).status_code == 403
    original_attachment = f'{key.removeprefix("general-")}'
    assert reviewer.get(f"{destination}/files/{original_attachment}").content == sample_pdf()
    assert second.get(f"{destination}/files/{original_attachment}").status_code == 404

    def update(action, expected=303, **values):
        html = administrator.get(endpoint).text
        return post(administrator, endpoint, {"csrf_token": csrf(html),
                    "status_seq": sequence(html), "action": action, **values}, expected=expected)

    update("private", message="Internal note")
    assert "Internal note" in administrator.get(endpoint).text
    assert "Internal note" not in reviewer.get(destination).text
    update("status", expected=400, status="example", message="Please provide details")
    update("status", status="example", message="Please provide details",
           request="Provide a redacted PDF page showing the heading and preceding line.")
    workspace = reviewer.get(WORKSPACE).text
    assert "Action Required From You" in workspace and "preceding line" in workspace
    html = reviewer.get(destination).text
    data = {"message": "The requested heading example", "csrf_token": csrf(html),
            "status_seq": sequence(html)}
    reply_url = destination + "/reply"
    post(reviewer, reply_url, data, original_file, expected=400)
    post(reviewer, reply_url, {**data, "retain_attachments": "yes"}, original_file)
    post(reviewer, reply_url, data, expected=409)
    updated = reviewer.get(destination)
    assert "Reviewer reply" in updated.text and "Under review" in updated.text
    assert "Please provide details" in updated.text
    assert "No additional information is currently requested" in reviewer.get(WORKSPACE).text
    with auth._connection() as db:
        attachment = db.execute("SELECT id FROM workspace_reply_attachments").fetchone()[0]
    assert reviewer.get(f"{destination}/files/{attachment}").content == sample_pdf()
    assert administrator.get(f"{endpoint}/files/{attachment}").content == sample_pdf()
    assert second.get(f"{destination}/files/{attachment}").status_code == 404
    assert reviewer.get(f"{ME}/{other_key}/files/{attachment}").status_code == 404
    invalid_file = {"attachment": ("bad.pdf", b"not a PDF")}
    post(reviewer, reply_url, {**data, "retain_attachments": "yes"}, invalid_file, expected=400)

    update("response", message="Developer acknowledgement")
    update("status", status="implemented", message="Changed logic", implementation="build-a")
    assert "Implemented, awaiting verification" in reviewer.get(WORKSPACE).text
    summary = administrator.get(ADMIN + "/export.json", params={"reviewer": "ester"}).json()
    assert summary["summary"]["verified"] == 0 and summary["summary"]["implemented"] == 1
    update("status", expected=400, status="verified", message="Verified", implementation="build-a")
    update("status", status="verified", message="Verified", implementation="build-a",
           verification="Replayed the exact supported example.", deployment="stage-a")
    progress = administrator.get(ADMIN + "/export.json", params={"reviewer": "ester"}).json()
    assert progress["summary"]["percentage"] == 100 and progress["summary"]["unresolved"] == 0
    assert progress["items"][0]["deployment"] == "stage-a"
    assert "Recently resolved feedback" in reviewer.get(WORKSPACE).text
    assert "Developer acknowledgement" in reviewer.get(destination).text
    assert "General request" in reviewer.get(ME, params={"q": "General request",
                                                           "type": "general"}).text
    assert "Different reviewer" not in reviewer.get(ME).text
    assert "General request" not in administrator.get(ADMIN, params={"unresolved": 1}).text
    update("status", status="duplicate", message="Related item", duplicate_of=other_key)
    assert other_key not in reviewer.get(destination).text
    assert other_key in administrator.get(endpoint).text


def test_migration_backup_existing_ownership_dedup_and_status(database):
    ester, other, backup = database
    with sqlite3.connect(backup) as original:
        assert original.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert original.execute("SELECT count(*) FROM admins").fetchone()[0] == 3
        assert not store.ready(original)
    assert backup.stat().st_mode & 0o077 == 0
    reviewer = login("ester")
    second = login("soroush")
    key = general(reviewer, "Existing website record")
    other_key = general(second, "Other website record")
    common = {"mode": "import", "comment": "Reviewed spacing feedback", "kind": "finding",
              "document": "historical-01", "rule": "P023", "reviewer_safe": True}
    rows = [
        {**common, "source": "email", "source_key": "E-1"},
        {**common, "source": "worksheet", "source_key": "W-1"},
        {"mode": "link", "target": key, "source": "ledger", "source_key": "L-1",
         "status": "implemented", "message": "Applied change", "implementation": "build-a"},
        {"mode": "pending", "source": "review", "source_key": "R-1",
         "reconciliation_reason": "Identity unconfirmed."},
    ]
    manifest = {"version": 1, "reviewed": True, "reviewer": "ester",
                "administrator": "operator", "records": rows}
    dry = migration.reconcile(manifest)
    assert dry["new_imports"] == 1 and dry["linked_sources"] == 1 and dry["deduplicated"] == 1
    assert "Reviewed spacing feedback" not in reviewer.get(ME).text
    assert migration.reconcile(manifest, apply=True)["total_imported"] == 1
    resumed = migration.reconcile(manifest, apply=True)
    assert resumed["already_recorded"] == 4 and resumed["total_resolved_verified"] == 0
    assert "Reviewed spacing feedback" in reviewer.get(ME).text
    assert "Reviewed spacing feedback" not in second.get(ME).text
    assert "Identity unconfirmed" not in reviewer.get(ME).text
    assert "Identity unconfirmed" in login("operator", "admin").get(ADMIN).text
    with auth._connection() as db:
        all_items = store.feedback_items(db, ester, {})
        assert len(all_items) == 2
        assert any(i["item_key"] == key and i["status"] == "implemented" for i in all_items)
        assert len(store.feedback_items(db, other, {})) == 1
        assert db.execute("SELECT count(*) FROM workspace_feedback_events").fetchone()[0] == 1

    bad = {"mode": "link", "source": "ledger", "source_key": "bad", "target": other_key}
    with pytest.raises(ValueError, match="unavailable for this account"):
        migration.reconcile({**manifest, "records": [bad]}, apply=True)
    with pytest.raises(ValueError, match="direct case evidence"):
        migration.reconcile({**manifest, "records": [{
            **common, "source": "email", "source_key": "unverified", "status": "verified",
            "message": "Broad proof only", "implementation": "build-a",
        }]}, apply=True)


def test_secure_transport_and_old_sessions(database, monkeypatch):
    reviewer = login("ester")
    secure = reviewer.cookies.get("__Host-njit-reviewer")
    assert secure
    assert reviewer.get(WORKSPACE).status_code == 200
    insecure = TestClient(web_app.app, base_url="http://testserver")
    assert insecure.get(WORKSPACE).status_code == 404
    assert insecure.get("/reviewer/login").status_code == 503
    monkeypatch.delenv("NJIT_AUDITOR_REVIEWER_WORKSPACE_ENABLED")
    old = login("ester", origin="http://testserver")
    old_token = old.cookies.get("njit-reviewer-beta")
    monkeypatch.setenv("NJIT_AUDITOR_REVIEWER_WORKSPACE_ENABLED", "1")
    unauthorized = TestClient(web_app.app, base_url=ORIGIN)
    unauthorized.cookies.set("__Host-njit-reviewer", old_token)
    assert unauthorized.get(WORKSPACE).status_code == 403
    monkeypatch.setenv("NJIT_AUDITOR_ADMIN_HTTPS_VERIFIED", "0")
    assert reviewer.get(WORKSPACE).status_code == 404
    assert reviewer.get("/reviewer/login").status_code == 503


def test_comparison_identifies_added_and_removed_findings():
    finding = {"rule_id": "P014", "severity": "WARNING", "page": 3, "issue": "synthetic"}
    initial = [{**finding, "message": "Original result"}] * 2
    updated = [{**finding, "message": "Revised result"}, {**finding, "message": "Original result"}]
    changes = workspace._diff(initial, updated)
    assert [(row["change"], row["message"], row["count"]) for row in changes] == [
        ("Added", "Revised result", 1), ("Removed", "Original result", 1),
    ]


def test_feature_matrix_defaults_dependencies_and_https(database, monkeypatch):
    https = Request({"type": "http", "app": web_app.app, "scheme": "https",
                     "server": ("testserver", 443), "headers": [], "path": "/"})
    http = Request({**https.scope, "scheme": "http", "server": ("testserver", 80)})
    flags = list(Feature)
    for feature in flags:
        monkeypatch.delenv(f"NJIT_AUDITOR_WORKSPACE_{feature.value}")
    assert not auth.workspace_enabled(https)
    assert not auth._enabled(https)
    for bits in itertools.product((False, True), repeat=len(flags)):
        configured = {flag for flag, bit in zip(flags, bits, strict=True) if bit}
        set_workspace_features(monkeypatch, *configured)
        expected = configured - {Feature.HISTORICAL_MIGRATION}
        if Feature.AUDIT_HISTORY not in expected:
            expected.discard(Feature.DOCUMENT_STORAGE)
        assert {f for f in flags if auth.workspace_feature_enabled(https, f)} == expected
        assert not any(auth.workspace_feature_enabled(http, flag) for flag in flags)
        assert auth.workspace_enabled(https) == bool(
            expected & {Feature.FEEDBACK_HISTORY, Feature.AUDIT_HISTORY}
        )
        assert auth._enabled(https) == (Feature.ADMIN_MANAGEMENT in expected)
        assert auth.workspace_feature_configured(Feature.HISTORICAL_MIGRATION) == (
            Feature.HISTORICAL_MIGRATION in configured
        )
    monkeypatch.setenv("NJIT_AUDITOR_ADMIN_ENABLED", "0")
    assert auth._reviewer_enabled(https)
    assert not auth._enabled(https)
    monkeypatch.setenv("NJIT_AUDITOR_ADMIN_HTTPS_VERIFIED", "0")
    assert not auth._reviewer_enabled(https)
    assert not auth._enabled(https)


def test_feedback_only_denies_existing_content(database, tmp_path, monkeypatch):
    runtime = tmp_path / "pilot-runtime"
    monkeypatch.setattr(web_app, "RUNTIME_DIR", runtime)
    reviewer = login("ester")
    second = login("soroush")
    administrator = login("operator", "admin")
    token = csrf(reviewer.get(WORKSPACE).text)
    uploads = WORKSPACE + "/audits"
    pdf = sample_pdf()
    saved = post(reviewer, uploads, {"csrf_token": token, "retention": "save"},
                 {"file": ("saved-sensitive-name.pdf", pdf)}).headers["location"]
    finding = post(reviewer, saved + "/findings/0/feedback", {
        "csrf_token": token, "classification": "false_positive", "comment": "Saved finding",
    }).headers["location"]
    key = general(reviewer, "General with evidence", {"attachment": ("hidden-support.pdf", pdf)},
                  retain_attachments="yes")
    item = f"{ME}/{key}"
    admin_item = f"{ADMIN}/{key}"
    token_admin = csrf(administrator.get(admin_item).text)
    post(administrator, admin_item, {"csrf_token": token_admin, "action": "private",
                                    "message": "Private internal evidence"})
    post(administrator, admin_item, {
        "csrf_token": token_admin, "action": "status",
        "status_seq": sequence(administrator.get(admin_item).text),
        "status": "clarification", "message": "Developer-visible response",
        "request": "Please describe which heading was flagged.",
    })
    with auth._connection() as db:
        document_id = db.execute("SELECT id FROM workspace_documents").fetchone()[0]
        original = db.execute("SELECT id FROM general_feedback").fetchone()[0]
    doc = f"{WORKSPACE}/documents/{document_id}"

    set_workspace_features(monkeypatch, Feature.FEEDBACK_HISTORY, Feature.RESPONSES,
                           Feature.ADMIN_MANAGEMENT)
    page = reviewer.get(WORKSPACE).text
    assert "Action Required From You" in page and "which heading was flagged" in page
    assert "Verified and deployed" in page
    assert 'value="save"' not in page and "saved-sensitive-name" not in page
    assert reviewer.get(ME, params={"q": "sensitive-name"}).text.count("Saved finding") == 0
    assert "saved-sensitive-name" not in reviewer.get(finding).text
    assert "hidden-support.pdf" not in reviewer.get(item).text
    assert "hidden-support.pdf" not in reviewer.get("/reviewer/general-feedback").text
    assert "hidden-support.pdf" not in administrator.get(admin_item).text
    assert "Developer-visible response" in reviewer.get(item).text
    assert "Private internal evidence" not in reviewer.get(item).text
    assert second.get(item).status_code == 404
    assert second.get(ADMIN).status_code == 403
    assert TestClient(web_app.app, base_url=ORIGIN).get(ME).status_code == 403
    for path in (doc, doc + "/download", saved, uploads, f"{item}/files/{original}",
                 f"{admin_item}/files/{original}",
                 f"/reviewer/general-feedback/{original}/attachment",
                 "/feedback/fake-receipt/attachments/fake-id"):
        assert (administrator if path.startswith(ADMIN) else reviewer).get(path).status_code == 404
        assert reviewer.head(path).status_code in (404, 405)
    for path in (doc + "/delete", doc + "/rerun", saved + "/findings/0/feedback"):
        post(reviewer, path, {"csrf_token": token, "confirm": "yes"}, expected=404)
    post(reviewer, uploads, {"csrf_token": token, "retention": "save"}, {
        "file": ("blocked.pdf", pdf),
    }, expected=404)
    assert post(reviewer, "/audits", files={"file": ("no-public-copy.pdf", pdf)}).headers[
        "location"
    ] == WORKSPACE + "#upload"
    ephemeral = post(reviewer, uploads, {"csrf_token": token, "retention": "discard"}, {
        "file": ("transient.pdf", pdf),
    }, expected=200)
    assert "These results are available on this screen only" in ephemeral.text
    assert "Submit finding feedback" not in ephemeral.text
    assert ephemeral.headers["cache-control"] == "no-store"
    assert not runtime.exists()
    reply = item + "/reply"
    form = {"csrf_token": token, "status_seq": sequence(reviewer.get(item).text),
            "message": "The first level heading."}
    post(reviewer, reply, form, {"attachment": ("blocked.pdf", pdf)}, expected=404)
    post(reviewer, reply, form, expected=403, origin="https://other.example")
    post(second, reply, {**form, "csrf_token": csrf(second.get(WORKSPACE).text)}, expected=404)
    post(reviewer, reply, form)
    assert "The first level heading." in administrator.get(admin_item).text
    assert "Under review" in reviewer.get(item).text
    post(reviewer, "/reviewer/general-feedback", {"csrf_token": token, "comment": "Text only"})
    post(reviewer, "/reviewer/general-feedback", {"csrf_token": token},
         {"attachment": ("blocked.pdf", pdf)}, expected=404)
    with auth._connection() as db:
        for table in ("workspace_documents", "workspace_audits", "workspace_audit_reports"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM workspace_reply_attachments").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM general_feedback WHERE attachment_data IS NOT NULL"
                          ).fetchone()[0] == 1

    # Metadata history can reopen independently, with previous filenames and detailed reports gated.
    set_workspace_features(monkeypatch, Feature.AUDIT_HISTORY)
    detail = reviewer.get(saved)
    assert detail.status_code == 200
    assert "saved-sensitive-name" not in detail.text and "metadata history" in detail.text
    assert reviewer.get(saved, params={"compare": saved.rsplit("/", 1)[1]}).status_code == 404
    assert reviewer.get(uploads).status_code == 200
    assert reviewer.get(ME).status_code == 404
    assert reviewer.get("/reviewer/finding-feedback").status_code == 404
    assert administrator.get(ADMIN).status_code == 404
    assert administrator.get("/admin/feedback").status_code == 403


def test_responses_independent_of_admin_and_history(database, monkeypatch):
    reviewer = login("ester")
    administrator = login("operator", "admin")
    key = general(reviewer, "Feedback for staged response")
    detail = f"{ME}/{key}"
    manage = f"{ADMIN}/{key}"
    set_workspace_features(monkeypatch, Feature.ADMIN_MANAGEMENT, Feature.RESPONSES)
    assert reviewer.get(detail).status_code == 404
    assert reviewer.get("/reviewer/login").status_code == 503
    token = csrf(administrator.get(manage).text)
    post(administrator, manage, {"csrf_token": token, "action": "response",
                                "message": "Reviewed explanation"})
    set_workspace_features(monkeypatch, Feature.FEEDBACK_HISTORY, Feature.ADMIN_MANAGEMENT)
    assert reviewer.get(detail).status_code == 200
    assert "Reviewed explanation" not in reviewer.get(detail).text
    assert "Reviewed explanation" in administrator.get(manage).text
    post(reviewer, detail + "/reply", expected=404)
    post(administrator, manage, {"csrf_token": token, "action": "response",
                                "message": "Rejected response"}, expected=404)
    post(administrator, manage, {"csrf_token": token, "action": "status", "status_seq": "0",
                                "status": "clarification", "request": "Rejected request"},
         expected=404)
    post(administrator, manage, {"csrf_token": token, "action": "status", "status_seq": "0",
                                "status": "implemented", "implementation": "isolated revision"})
    assert "isolated revision" in reviewer.get(detail).text
    set_workspace_features(monkeypatch, Feature.FEEDBACK_HISTORY, Feature.RESPONSES)
    assert "Reviewed explanation" in reviewer.get(detail).text
    assert administrator.get(manage).status_code == 404
    with pytest.raises(ValueError, match="migration is disabled"):
        migration.reconcile({}, apply=True)

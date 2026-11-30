"""End-to-end reviewer and administrator workflows on a loopback HTTPS server."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_about_browser import guard_external
from test_admin_feedback_browser import BOOTSTRAP, admin_site

from njit_auditor.admin_feedback import WorkspaceFeature
from njit_auditor.synthetic_sample import sample_pdf

WORKSPACE = "/reviewer/workspace"
WORKSPACE_BOOTSTRAP = BOOTSTRAP.replace(
    "job_id = sys.argv[3]",
    """from njit_auditor.reviewer_workspace_store import provision
from pathlib import Path
admin_accounts.create_account('ester', os.environ.pop('NJIT_TEST_REVIEWER_PASSWORD'),
                              role='reviewer')
provision(Path(sys.argv[2]) / 'before.sqlite3')
job_id = sys.argv[3]""",
)
REVIEWER_PASSWORD = "synthetic-browser-reviewer-password"


def test_workspace_https_browser(tmp_path: Path) -> None:
    api = pytest.importorskip("playwright.sync_api")
    pdf = {"name": "synthetic.pdf", "mimeType": "application/pdf", "buffer": sample_pdf()}
    environment = {"NJIT_AUDITOR_REVIEWER_WORKSPACE_ENABLED": "1",
                   "NJIT_TEST_REVIEWER_PASSWORD": REVIEWER_PASSWORD,
                   **{f"NJIT_AUDITOR_WORKSPACE_{flag.value}": "1" for flag in WorkspaceFeature}}
    with admin_site(tmp_path, bootstrap=WORKSPACE_BOOTSTRAP, extra_env=environment) as site:
        origin, password = site
        with api.sync_playwright() as runner:
            browser = runner.chromium.launch()
            try:
                reviewer = browser.new_context(ignore_https_errors=True,
                                               viewport={"width": 390, "height": 844})
                administrator = browser.new_context(ignore_https_errors=True)
                unexpected = guard_external(reviewer)
                unexpected_admin = guard_external(administrator)
                page = reviewer.new_page()
                page.goto(origin + "/reviewer/login")
                page.get_by_label("Username").fill("ester")
                page.get_by_label("Password").fill(REVIEWER_PASSWORD)
                page.get_by_role("button", name="Log in").click()
                page.wait_for_url(origin + WORKSPACE)
                discard = page.get_by_label("Do not retain this document after processing.")
                assert discard.is_checked()

                page.get_by_label("Select PDF").set_input_files(pdf)
                page.get_by_label("Save this document to my account for future access.").check()
                with page.expect_response(
                    lambda res: res.request.method == "POST" and res.url.endswith("/audits"),
                ) as submitted:
                    page.get_by_role("button", name="Start audit").click()
                assert submitted.value.status == 303, page.locator("body").inner_text()
                page.wait_for_url(origin + WORKSPACE + "/audits/*")
                page.get_by_role("link", name="synthetic.pdf").click()
                doc = page.url
                with page.expect_download() as saved:
                    page.get_by_role("link", name="Download saved PDF").click()
                assert Path(saved.value.path()).read_bytes() == sample_pdf()
                page.get_by_role("button", name="Rerun with current version").click()
                page.wait_for_url(origin + WORKSPACE + "/audits/*")
                page.goto(doc)
                page.get_by_role("link", name="Compare with latest").click()
                assert page.get_by_text("The two audits reported the same findings.").is_visible()
                page.get_by_text("Give feedback on this finding").first.click()
                page.get_by_label("Classification").first.select_option("false_positive")
                page.get_by_label("Your feedback").first.fill("Synthetic workspace report")
                page.get_by_role("button", name="Submit finding feedback").first.click()
                page.wait_for_url(origin + WORKSPACE + "/feedback/finding-*")
                feedback = page.url
                key = feedback.rsplit("/", 1)[1]

                operator = administrator.new_page()
                operator.goto(origin + "/admin/login")
                operator.get_by_label("Administrator username").fill("browserreviewer")
                operator.get_by_label("Administrator password").fill(password)
                operator.get_by_role("button", name="Log in").click()
                operator.get_by_role("link", name="Manage feedback", exact=True).click()
                operator.get_by_role("link", name=key, exact=False).click()
                operator.get_by_label("New status").select_option("example")
                operator.get_by_label("Reviewer-visible explanation").fill("Provide an excerpt.")
                operator.get_by_label("Information the reviewer should provide").fill(
                    "Attach a synthetic PDF with one example."
                )
                operator.get_by_role("button", name="Record status update").click()

                page.goto(origin + WORKSPACE)
                assert page.get_by_role("heading", name="Action Required From You").is_visible()
                assert page.get_by_text("Attach a synthetic PDF with one example.").is_visible()
                page.get_by_role("link", name="Reply to this request").click()
                page.get_by_label("Your reply").fill("Here is the requested page.")
                page.get_by_label("Supporting files").set_input_files(pdf)
                page.get_by_label("I authorize retention", exact=False).check()
                page.get_by_role("button", name="Submit reply").click()
                assert page.get_by_text("Here is the requested page.").is_visible()
                operator.reload()
                assert operator.get_by_text("Here is the requested page.").is_visible()
                operator.get_by_label("New status").select_option("verified")
                operator.get_by_label("Reviewer-visible explanation").fill("Verified this issue.")
                operator.get_by_label("Implementation version").fill("synthetic-revision")
                operator.get_by_label("Verification result and scope").fill("Exact synthetic case.")
                operator.get_by_role("button", name="Record status update").click()

                page.goto(doc)
                page.get_by_label("Delete this PDF and its detailed audit history.").check()
                page.get_by_role("button", name="Delete saved document").click()
                assert page.get_by_text("You have no saved documents.").is_visible()
                page.goto(feedback)
                assert page.get_by_text("Synthetic workspace report").is_visible()
                assert page.get_by_text("Verified this issue.").is_visible()
                assert not unexpected and not unexpected_admin
            finally:
                browser.close()


def test_feedback_only_https_browser(tmp_path: Path) -> None:
    api = pytest.importorskip("playwright.sync_api")
    enabled = {WorkspaceFeature.FEEDBACK_HISTORY, WorkspaceFeature.RESPONSES,
               WorkspaceFeature.ADMIN_MANAGEMENT}
    environment = {
        "NJIT_AUDITOR_REVIEWER_WORKSPACE_ENABLED": "1",
        "NJIT_TEST_REVIEWER_PASSWORD": REVIEWER_PASSWORD,
        **{f"NJIT_AUDITOR_WORKSPACE_{flag.value}": str(int(flag in enabled))
           for flag in WorkspaceFeature},
    }
    with (
        admin_site(tmp_path, bootstrap=WORKSPACE_BOOTSTRAP, extra_env=environment) as site,
        api.sync_playwright() as runner,
    ):
        origin, password = site
        browser = runner.chromium.launch()
        try:
            reviewer = browser.new_context(ignore_https_errors=True)
            administrator = browser.new_context(ignore_https_errors=True)
            unexpected = guard_external(reviewer)
            unexpected_admin = guard_external(administrator)
            page = reviewer.new_page()
            page.goto(origin + "/reviewer/login")
            page.get_by_label("Username").fill("ester")
            page.get_by_label("Password").fill(REVIEWER_PASSWORD)
            page.get_by_role("button", name="Log in").click()
            page.wait_for_url(origin + WORKSPACE)
            assert not page.get_by_label("Save this document", exact=False).count()
            assert reviewer.request.get(origin + WORKSPACE + "/audits").status == 404

            page.goto(origin + "/reviewer/general-feedback")
            page.get_by_label("Your feedback").fill("Synthetic pilot feedback")
            assert not page.locator('input[type="file"]').count()
            page.get_by_role("button", name="Send general feedback").click()
            page.goto(origin + WORKSPACE + "/feedback")
            page.get_by_role("link", name="general-", exact=False).click()
            feedback = page.url
            key = feedback.rsplit("/", 1)[1]
            assert page.get_by_text("Synthetic pilot feedback").is_visible()

            operator = administrator.new_page()
            operator.goto(origin + "/admin/login")
            operator.get_by_label("Administrator username").fill("browserreviewer")
            operator.get_by_label("Administrator password").fill(password)
            operator.get_by_role("button", name="Log in").click()
            operator.goto(origin + "/admin/feedback-progress/" + key)
            operator.get_by_label("New status").select_option("clarification")
            operator.get_by_label("Reviewer-visible explanation").fill(
                "We need the heading level to reproduce this finding."
            )
            operator.get_by_label("Information the reviewer should provide").fill(
                "Tell us whether the heading belongs to the contents or the list of figures."
            )
            operator.get_by_role("button", name="Record status update").click()

            page.goto(origin + WORKSPACE)
            page.get_by_role("link", name="Reply to this request").click()
            assert not page.get_by_label("Supporting files").count()
            page.get_by_label("Your reply").fill("It is the list of figures heading.")
            page.get_by_role("button", name="Submit reply").click()
            assert page.get_by_text("It is the list of figures heading.").is_visible()
            operator.reload()
            assert operator.get_by_text("It is the list of figures heading.").is_visible()
            operator.get_by_label("New status").select_option("verified")
            operator.get_by_label("Reviewer-visible explanation").fill(
                "The example now passes the heading check."
            )
            operator.get_by_label("Implementation version").fill("synthetic-revision")
            operator.get_by_label("Verification result and scope").fill("Exact synthetic case.")
            operator.get_by_label("Deployment version").fill("synthetic-staging")
            operator.get_by_role("button", name="Record status update").click()
            page.goto(feedback)
            assert page.get_by_text("The example now passes the heading check.").is_visible()
            assert page.get_by_text("synthetic-staging", exact=False).first.is_visible()
            assert not unexpected and not unexpected_admin
        finally:
            browser.close()

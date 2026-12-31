"""FastAPI web application for the NJIT thesis auditor upload UI."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from _thread import LockType
from collections.abc import Callable, Mapping
from contextlib import ExitStack, asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.datastructures import UploadFile
from starlette.types import Receive, Scope, Send

from njit_auditor.analytics import web as analytics_web
from njit_auditor.analytics.runtime import AnalyticsRuntime, AnalyticsSettings, build_runtime
from njit_auditor.analytics.schema import Source
from njit_auditor.audit_runner import (
    AuditError,
    _exception_location,
    classify_pdf_text_layer,
    run_audit_for_uploaded_file,
)
from njit_auditor.coverage_disclosure import (
    COVERAGE_AREAS,
    COVERAGE_HEADING,
    COVERAGE_INTRO,
)
from njit_auditor.desktop_process import is_link_or_junction
from njit_auditor.highlight_targeting import parse_highlight_bboxes_from_details
from njit_auditor.incomplete_audit import (
    FAILED_CHECK_COUNT_KEY,
    INCOMPLETE_AUDIT_TITLE,
    incomplete_audit_notice,
)
from njit_auditor.issue_type_explanations import (
    explain_issue_type,
    has_curated_issue_type_title,
    issue_type_title,
)
from njit_auditor.models import AuditFinding
from njit_auditor.p018_guidance import P018_WRAPPED_TITLE_FIX
from njit_auditor.pdf_highlight import (
    HighlightBox,
    build_highlighted_pdf,
    build_highlighted_single_page_pdf,
    build_single_page_pdf,
    get_pdf_page_sizes,
    is_drawable_bbox,
)
from njit_auditor.pdf_publication import complete_pdf, file_digest, pdf_signature
from njit_auditor.report_outputs import (
    _high_volume_pattern_note,
    _websafe_rule_text,
    build_audit_report,
    category_display_label,
    compact_page_list,
    public_display_rule_id,
    sanitize_report_for_web_export,
    write_markdown_report,
)
from njit_auditor.report_text import _manuscript_page_labels
from njit_auditor.report_view import (
    SORT_MODE_DEFAULT,
    build_report_view,
    normalize_sort_mode,
    parse_finding_id,
    report_view_to_dict,
    sort_findings,
    sort_grouped_problems,
)
from njit_auditor.resource_paths import package_path, resource_path
from njit_auditor.student_cards import CONFIDENCE_NOTE, student_card_fields, student_fix
from njit_auditor.student_pdf_report import (
    build_combined_student_pdf_report,
    build_comments_pdf_report,
    render_student_report_text,
)
from njit_auditor.toc_order_evidence import P062_ISSUE
from njit_auditor.upload_handling import (
    UploadValidationError,
    sanitize_upload_filename,
    upload_display_name,
    validate_upload_path,
)
from njit_auditor.windows_download import windows_download

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

_UPLOAD_REQUIRED_ERROR = "Please upload your document to start an audit."

_DEFAULT_RUNTIME = Path(".runtime") / "web_audits"
_DEFAULT_JOB_TTL_SECONDS = 86400

_logger = logging.getLogger(__name__)

RUNTIME_DIR = Path(os.environ.get("NJIT_AUDITOR_WEB_RUNTIME_DIR", str(_DEFAULT_RUNTIME)))
MAX_UPLOAD_MB: int = int(os.environ.get("NJIT_AUDITOR_WEB_MAX_UPLOAD_MB", "50"))
MAX_UPLOAD_BYTES: int = MAX_UPLOAD_MB * 1024 * 1024
ENVIRONMENT_NAME: str = os.environ.get("NJIT_AUDITOR_WEB_ENVIRONMENT", "local-dev")

# Captured once per process (at import time) so /version reports when this
# worker actually started, not the time of the current request.
_PROCESS_START_TIME: datetime = datetime.now(timezone.utc)


def _read_git_metadata() -> tuple[str, str]:
    """Return (commit, branch) from local Git metadata, or ("unknown", "unknown").

    Deployment may run from a source tree without a usable Git checkout
    (e.g. an exported archive), so any failure here must degrade to
    "unknown" rather than raise.
    """
    if getattr(sys, "frozen", False):
        from njit_auditor.desktop_metadata import desktop_build_info

        return str(desktop_build_info().get("commit", "unknown")), "packaged-desktop"
    repo_root = Path(__file__).resolve().parent.parent.parent
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout.strip()
        return commit or "unknown", branch or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown", "unknown"


_GIT_COMMIT, _GIT_BRANCH = _read_git_metadata()


def _parse_positive_int_env(name: str, default: int) -> int:
    """Parse a positive integer environment variable, falling back safely."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


JOB_TTL_SECONDS: int = _parse_positive_int_env(
    "NJIT_AUDITOR_WEB_JOB_TTL_SECONDS",
    _DEFAULT_JOB_TTL_SECONDS,
)


# How often the background retention sweeper deletes expired jobs. The sweep
# runs independently of incoming requests, so an idle server still deletes
# expired uploads; the worst-case lifetime of a finished job's files is about
# JOB_TTL_SECONDS + CLEANUP_INTERVAL_SECONDS.
_DEFAULT_CLEANUP_INTERVAL_SECONDS = 300

CLEANUP_INTERVAL_SECONDS: int = _parse_positive_int_env(
    "NJIT_AUDITOR_WEB_CLEANUP_INTERVAL_SECONDS",
    _DEFAULT_CLEANUP_INTERVAL_SECONDS,
)


def _format_ttl(seconds: int) -> str:
    """Convert a TTL in seconds to a human-readable string like 'about 1 hour'."""
    if seconds < 3600:
        mins = max(1, round(seconds / 60))
        unit = "minute" if mins == 1 else "minutes"
        return f"about {mins} {unit}"
    hours = round(seconds / 3600)
    unit = "hour" if hours == 1 else "hours"
    return f"about {hours} {unit}"


# ---------------------------------------------------------------------------
# Job store (in-memory + runtime files on disk)
# ---------------------------------------------------------------------------

_PDF_ONLY_ERROR = "Only PDF files are supported in the web interface. Please upload a PDF file."


@dataclass
class JobState:
    job_id: str
    state: str  # pending | running | complete | failed | cancelled (desktop only)
    created_at: str
    file_name: str
    audit_type: str = "pdf"
    finished_at: str | None = None
    finding_count: int = 0
    warn_count: int = 0
    fail_count: int = 0
    error_message: str = ""
    text_layer_quality: str = ""  # "text_layer_ok" | "low_text" | "image_only" | ""
    failed_check_count: int = 0  # PDF checks that raised and were skipped
    pdf_page_count: int = 0
    pdf_page_sizes: list[tuple[float, float]] = field(default_factory=list)
    manuscript_page_labels: dict[int, str] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    grouped_summary: list[dict[str, Any]] = field(default_factory=list)
    report_view: dict[str, Any] = field(default_factory=dict)
    md_preview: str = ""

    def to_status_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "state": self.state,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "finding_count": self.finding_count,
            "file_name": "" if self.state == "failed" else self.file_name,
        }


_jobs: dict[str, JobState] = {}
_jobs_lock = threading.Lock()
# Active desktop export leases prevent retention/deletion from erasing live inputs.
_export_leases: dict[str, int] = {}
_student_pdf_locks: WeakValueDictionary[str, LockType] = WeakValueDictionary()


def _student_pdf_lock(job_id: str) -> LockType:
    # Concurrent requests must recheck the cache after the first writer publishes
    # PDF, metadata and stamp. Windows cannot replace a PDF held by a downloader.
    # Weak references release idle locks without accumulating expired job IDs.
    with _jobs_lock:
        lock = _student_pdf_locks.get(job_id)
        if lock is None:
            lock = threading.Lock()
            _student_pdf_locks[job_id] = lock
        return lock


def _get_job(job_id: str) -> JobState | None:
    with _jobs_lock:
        return _jobs.get(job_id)


def _set_job(job: JobState) -> None:
    with _jobs_lock:
        _jobs[job.job_id] = job


def _job_dir(job_id: str) -> Path:
    return RUNTIME_DIR / job_id


def _job_pdf_path(jdir: Path) -> Path:
    """Return the on-disk path for a job's uploaded PDF."""
    return jdir / "upload.pdf"


def _parse_job_timestamp(value: str) -> datetime:
    """Parse an ISO timestamp from job state, defaulting to epoch UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_under_runtime(path: Path) -> bool:
    """Return True when *path* resolves inside the configured runtime directory."""
    try:
        path.resolve().relative_to(RUNTIME_DIR.resolve())
    except (ValueError, OSError, RuntimeError):
        return False
    return True


def _is_deletable_workspace(path: Path) -> bool:
    """Return True when *path* is a real job directory strictly inside RUNTIME_DIR.

    Symlinks are never deleted or followed, and the runtime root itself is
    never a deletion target.
    """
    try:
        if is_link_or_junction(path) or not path.is_dir():
            return False
        root = RUNTIME_DIR.resolve()
        resolved = path.resolve()
    except OSError:
        return False
    return resolved != root and resolved.parent == root


def _remove_workspace(path: Path) -> bool:
    """Delete one job workspace; return False when it is still present afterwards."""
    if not _is_deletable_workspace(path):
        return True
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


def _delete_job_workspace(job_id: str) -> bool:
    """Delete a job workspace directory when it is safely under RUNTIME_DIR.

    Returns False only when a deletable workspace could not be removed.
    """
    with _jobs_lock:
        if _export_leases.get(job_id):
            return False
    return _remove_workspace(_job_dir(job_id))


_last_cleanup_failures = 0


def cleanup_expired_jobs(now: datetime | None = None) -> int:
    """Evict expired in-memory jobs and delete their runtime workspaces.

    Jobs in ``pending`` or ``running`` state are never removed, even when older
    than the TTL. Orphan directories under :data:`RUNTIME_DIR` without an
    in-memory job (for example after a restart, or a partially written upload)
    are removed when their mtime exceeds the TTL. Symlinks and anything outside
    the runtime directory are never deleted. Filesystem errors are tolerated:
    an entry that cannot be removed now is retried on the next sweep. Returns
    the number of evicted jobs plus removed orphan directories.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    expired_ids: list[str] = []
    with _jobs_lock:
        for job_id, job in list(_jobs.items()):
            if job.state in ("pending", "running") or _export_leases.get(job_id):
                continue
            created = _parse_job_timestamp(job.created_at)
            if (now - created).total_seconds() > JOB_TTL_SECONDS:
                expired_ids.append(job_id)
        for job_id in expired_ids:
            _jobs.pop(job_id, None)

    removed = len(expired_ids)
    failures = sum(1 for job_id in expired_ids if not _delete_job_workspace(job_id))

    try:
        children = list(RUNTIME_DIR.iterdir())
    except OSError:
        children = []
    for child in children:
        if not _is_deletable_workspace(child):
            continue
        with _jobs_lock:
            if child.name in _jobs:
                continue
        try:
            mtime = datetime.fromtimestamp(child.lstat().st_mtime, tz=timezone.utc)
        except OSError:
            continue  # removed concurrently or unreadable; retried next sweep
        if (now - mtime).total_seconds() > JOB_TTL_SECONDS:
            if _remove_workspace(child):
                removed += 1
            else:
                failures += 1

    global _last_cleanup_failures
    if failures and failures != _last_cleanup_failures:
        # Counts only: job ids are access tokens and must not reach the logs.
        # Logged when the count changes, so a stuck entry does not repeat every sweep.
        _logger.warning("Retention cleanup could not delete %d job workspace(s).", failures)
    _last_cleanup_failures = failures
    return removed


class RetentionSweeper:
    """Background thread that runs a retention sweep every *interval_seconds*.

    The sweep runs independently of HTTP traffic, so expired uploads are
    deleted even while the server is idle. It is a daemon thread that blocks on
    an :class:`threading.Event`, so :meth:`stop` wakes and ends it immediately.
    A failing sweep is logged once (exception type only) and retried on the
    next interval; it never stops the thread.
    """

    def __init__(self, sweep: Callable[[], int], interval_seconds: float) -> None:
        self._sweep = sweep
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failing = False

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running and not self._stop.is_set():
            return
        # A fresh event per thread: a previous thread still finishing a slow
        # sweep after a timed-out stop() keeps its own (set) event and exits,
        # instead of being revived alongside the new one.
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(self._stop,), name="njit-auditor-retention-sweeper",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if not self._thread.is_alive():
                self._thread = None

    def run_once(self) -> None:
        try:
            self._sweep()
        except Exception as exc:  # noqa: BLE001
            if not self._failing:
                _logger.warning("Retention sweep failed (%s); will retry.", type(exc).__name__)
            self._failing = True
        else:
            self._failing = False

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(self._interval):
            self.run_once()


def _web_export_metadata(metadata: dict[str, str]) -> dict[str, str]:
    """Return metadata with filesystem paths reduced to basenames for web export."""
    exported = dict(metadata)
    for key in ("input_file_path", "main_tex_path"):
        value = exported.get(key, "").strip()
        if value:
            exported[key] = Path(value).name
    return exported


def _web_export_findings(findings: list[AuditFinding]) -> list[AuditFinding]:
    """Return findings with source file paths reduced to basenames for web export."""
    exported: list[AuditFinding] = []
    for finding in findings:
        details = dict(finding.details)
        file_path = details.get("file", "").strip()
        if file_path:
            details["file"] = Path(file_path).name
        exported.append(
            AuditFinding(
                rule_id=finding.rule_id,
                severity=finding.severity,
                message=finding.message,
                page=finding.page,
                details=details,
            )
        )
    return exported


def _new_job_id() -> str:
    """Create a new job id after sweeping expired jobs."""
    cleanup_expired_jobs()
    return secrets.token_urlsafe(16)


def _expired_job_notice() -> str:
    """Body text for the 'audit result no longer available' notice banner."""
    ttl = _format_ttl(JOB_TTL_SECONDS)
    return (
        f"This result may have expired or the server may have restarted — "
        f"results are kept for {ttl}. "
        f"Please upload the file again to start a new audit."
    )


# ---------------------------------------------------------------------------
# FastAPI app + templates
# ---------------------------------------------------------------------------


_retention_sweeper = RetentionSweeper(cleanup_expired_jobs, CLEANUP_INTERVAL_SECONDS)
_after_audit_task: Callable[[str], None] | None = None


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _retention_sweeper.run_once()
    _retention_sweeper.start()
    analytics_runtime = None
    try:
        offline = getattr(_app.state, "offline_mode", False)
        analytics_runtime = None if offline else getattr(_app.state, "analytics_runtime", None)
        if analytics_runtime is None:
            settings = AnalyticsSettings.from_environment(
                public_web=_app is app and not offline,
                environment=ENVIRONMENT_NAME,
                test_mode=("pytest" in sys.modules or "starlette.testclient" in sys.modules
                           or "PYTEST_CURRENT_TEST" in os.environ),
            )
            analytics_runtime = build_runtime(settings, app_mode="offline" if offline else "web")
        _app.state.analytics_runtime = analytics_runtime
        analytics_runtime.start()
    except Exception:  # noqa: BLE001
        pass
    try:
        yield
    finally:
        try:
            if analytics_runtime is not None:
                analytics_runtime.stop()
        except Exception:  # noqa: BLE001
            pass
        _retention_sweeper.stop()


app = FastAPI(
    title="NJIT Thesis Auditor",
    docs_url=None,
    redoc_url=None,
    # Keep native OpenTelemetry off for documents handled by this local-first app.
    telemetry={"tracing": False, "metrics": False, "logs": False, "auto_configure": False},
    lifespan=_lifespan,
)
app.add_middleware(analytics_web.PageObserver)
_templates = Jinja2Templates(directory=str(package_path("templates")))


def _retention_notice() -> str:
    """Student-facing sentence describing when uploads and results are deleted."""
    return (
        "Your uploaded PDF and the results made from it are deleted automatically "
        f"{_format_ttl(JOB_TTL_SECONDS)} after you upload it; the server checks for expired "
        f"files every {_format_ttl(CLEANUP_INTERVAL_SECONDS).removeprefix('about ')}, "
        "even when nobody is using it. "
        "An audit that is still running is not deleted until it finishes. If the server "
        "restarts, your result link stops working, and deletion of the leftover files can "
        "take up to one more retention period."
    )


_templates.env.globals["retention_notice"] = _retention_notice()

# ---------------------------------------------------------------------------
# Rule catalog helpers (canonical structured data)
# ---------------------------------------------------------------------------

_RULES_JSON_PATH = resource_path("data", "processed", "rules", "project_added_rules.json")

_P_RULE_RE = re.compile(r"^P\d+$")


def _is_p_rule_id(rule_id: str) -> bool:
    """Return True when rule_id follows the P### pattern."""
    return bool(rule_id) and bool(_P_RULE_RE.match(rule_id))


# Register as a Jinja2 global so templates can call it directly.
_templates.env.globals["is_p_rule_id"] = _is_p_rule_id
_templates.env.globals["student_fix"] = student_fix
_templates.env.globals["confidence_note"] = CONFIDENCE_NOTE
_templates.env.globals["coverage_heading"] = COVERAGE_HEADING
_templates.env.globals["coverage_intro"] = COVERAGE_INTRO
_templates.env.globals["coverage_areas"] = COVERAGE_AREAS

# ---------------------------------------------------------------------------
# PDF finding links (plain page-anchor vs. highlighted-PDF endpoint)
# ---------------------------------------------------------------------------


def _pdf_highlight_url(
    job_id: str,
    *,
    page: int | None,
    rule_id: str = "",
    issue_type: str = "",
    finding_id: str = "",
    finding_index: int | None = None,
) -> str:
    """Return the one-page PDF URL for a finding (highlighted, or plain if no bbox).

    ``/highlighted-page.pdf`` always extracts a true single page -- it draws a
    highlight box when one is available and otherwise falls back to a plain
    single-page extract (see ``serve_job_highlighted_page_pdf``) -- so this same
    URL builder is correct for both the "highlight" and "original_page" action
    kinds. This deliberately avoids ``#page=N`` fragment navigation into the
    full multi-page PDF, which mobile PDF viewers do not reliably honor.

    ``finding_id`` (preferred, from :func:`njit_auditor.report_view.make_finding_id`)
    identifies the finding by a stable per-audit id rather than its
    display/storage position, which can drift after sorting or grouping;
    ``finding_index`` is kept only as a legacy fallback for old links.
    """
    params: dict[str, str] = {}
    if page is not None:
        params["page"] = str(page)
    if rule_id:
        params["rule_id"] = rule_id
    if issue_type:
        params["issue_type"] = issue_type
    if finding_id:
        params["finding_id"] = finding_id
    elif finding_index is not None:
        params["finding_index"] = str(finding_index)
    return f"/audits/{job_id}/highlighted-page.pdf?{urllib.parse.urlencode(params)}"


def _pdf_action_url(
    job_id: str,
    *,
    page: int | None,
    action_kind: str,
    rule_id: str = "",
    issue_type: str = "",
    finding_id: str = "",
    finding_index: int | None = None,
) -> str:
    if action_kind in ("highlight", "original_page") and page is not None:
        return _pdf_highlight_url(
            job_id,
            page=page,
            rule_id=rule_id,
            issue_type=issue_type,
            finding_id=finding_id,
            finding_index=finding_index,
        )
    return ""


_templates.env.globals["pdf_finding_url"] = _pdf_highlight_url
_templates.env.globals["pdf_action_url"] = _pdf_action_url

# ---------------------------------------------------------------------------
# Category humanization
# ---------------------------------------------------------------------------

def _humanize_cat(category: str) -> str:
    """Return a student-friendly display label for a raw category key."""
    return category_display_label(category)


_templates.env.filters["humanize_cat"] = _humanize_cat
# Every place a rule id is displayed as text/aria-label to a student must go
# through this filter (Ester requested Rxxx terminology; the catalog/tests
# keep the internal Pxxx id -- see public_display_rule_id's docstring).
_templates.env.filters["display_rule_id"] = public_display_rule_id


def humanize_detail_key(value: str) -> str:
    """Replace underscores with spaces for student-facing display of raw detail keys."""
    return str(value).replace("_", " ")


_templates.env.filters["humanize_detail_key"] = humanize_detail_key


def _category_slug(category: str) -> str:
    """Return a stable URL slug for a finding category."""
    return str(category).strip().replace("_", "-")


_templates.env.filters["category_slug"] = _category_slug


def _issue_type_slug(issue_type: str) -> str:
    """Return a stable URL slug for a finding issue_type."""
    return str(issue_type).strip().replace("_", "-")


def _issue_type_from_slug(slug: str) -> str:
    """Recover the original issue_type from its URL slug."""
    return str(slug).strip().replace("-", "_")


_templates.env.filters["issue_type_slug"] = _issue_type_slug


_CATEGORY_EXPLANATIONS: dict[str, str] = {
    "abstract_language": (
        "These examples point to abstract wording or structure that should be checked manually."
    ),
    "abstract_length": (
        "These examples relate to abstract length limits for the degree type detected in the PDF."
    ),
    "abstract_structure": (
        "These examples point to abstract structure issues that often affect "
        "approval-ready formatting."
    ),
    "annotations": (
        "These examples show comments or annotations that should usually be "
        "removed before submission."
    ),
    "capitalization_case": (
        "These examples show capitalization patterns that may be inconsistent with NJIT formatting "
        "expectations."
    ),
    "committee_approval_page": (
        "These examples focus on the approval page and similar "
        "committee-signature formatting details."
    ),
    "figure_format": (
        "These examples point to figure formatting issues that may need visual review in the PDF."
    ),
    "figure_table_format": (
        "These examples cover figure and table layout problems that often repeat across a document."
    ),
    "font_format": (
        "These examples show font-related issues such as inconsistent "
        "body-text sizing or family usage."
    ),
    "formatting_override": (
        "These examples point to formatting overrides that may break consistent document styling."
    ),
    "frontmatter_structure": (
        "This group covers several different front-matter and appendix-heading "
        "checks (ordering, dedication formatting, biosketch order, appendix "
        "letter labeling, and similar structure problems). Each example below "
        "shows its exact issue type so you can see precisely which check it "
        "failed."
    ),
    "heading_title": (
        "These examples point to heading or title formatting problems that can "
        "repeat across sections."
    ),
    "indentation": (
        "These examples show indentation patterns that may need review for "
        "consistent paragraph formatting."
    ),
    "labels_references": (
        "These examples relate to labels or cross-references that may need a manual check."
    ),
    "latex_linter": (
        "These examples come from source-side linting checks and are shown only when that audit "
        "type is used."
    ),
    "table_of_contents": "These examples concern Table of Contents entries.",
    "list_of_tables": "These examples concern table titles and List of Tables entries.",
    "list_of_figures": "These examples concern figure descriptions and List of Figures entries.",
    "list_of_tables_figures_toc": (
        "These examples cover the table of contents and list pages, where formatting often repeats."
    ),
    "margin_or_overflow": (
        "These examples show text or objects that may be too close to the margins or spilling "
        "outside them."
    ),
    "page_numbering": (
        "These examples show page-numbering problems such as missing, misplaced, or inconsistent "
        "page numbers."
    ),
    "punctuation": (
        "These examples point to punctuation patterns that may not match the expected formatting "
        "style."
    ),
    "references_citations": (
        "These examples relate to references or citations that may need manual formatting review."
    ),
    "spacing_blank_lines": (
        "These examples show spacing or blank-line patterns that may be inconsistent."
    ),
    "table_format": (
        "These examples focus on table formatting problems that may need layout review."
    ),
    "title_page_metadata": (
        "These examples focus on title-page details that often affect submission formatting."
    ),
}


def _category_explanation(category: str) -> str:
    """Return simple student-facing help text for a category page."""
    return _CATEGORY_EXPLANATIONS.get(
        category,
        f'These examples show findings in the "{_humanize_cat(category)}" group.',
    )


def _input_label(rule: dict[str, Any]) -> str:
    """Return a web-facing input label for a rule.

    This website only ever runs the PDF path, so a rule that also has a
    CLI-only source-side implementation (e.g. P021) is still labeled "PDF
    (compiled)" here — the source-only label is reserved for rules that
    have no PDF path at all and are therefore excluded from this catalog.
    """
    inp = rule.get("input_required") or []
    if isinstance(inp, list):
        if "compiled_pdf" in inp or "pdf" in inp:
            return "PDF (compiled)"
        if "tex_source" in inp:
            return "TeX / ZIP source"
    phase = rule.get("phase", "") or ""
    if phase == "tex_source":
        return "TeX / ZIP source"
    return "PDF (compiled)"


def _severity_label(severity: str) -> str:
    """Map an internal severity code to a simple public label.

    Public-facing pages only distinguish "needs review" from "informational" —
    see the website wording simplification task for rationale.
    """
    mapping = {"fail": "Problem", "warning": "Problem", "info": "Information"}
    return mapping.get((severity or "").lower(), "Information" if severity else "—")


def _checkability_label(checkability: str | None) -> str:
    mapping = {
        "deterministic": "Exact check",
        "heuristic": "Pattern-based",
        "visual": "Visual check",
        "manual": "Manual review",
    }
    return mapping.get(checkability or "", "Pattern-based")


def _rule_technical_classification(rule: dict[str, Any]) -> str | None:
    """Return the technical-classification reason for *rule*, or None if it's student-facing.

    Single source of truth backing both `_classify_rule()` and `_technical_reason()`
    below — they used to independently re-derive this same if/elif chain (see
    docs/RULE_ARCHITECTURE.md "Known duplication"), which meant nothing enforced
    that they could never disagree. Deriving both from one function makes
    disagreement structurally impossible instead of merely tested-for.
    """
    phase = (rule.get("phase", "") or "").lower()
    notes = (rule.get("notes", "") or "").lower()
    rule_type = (rule.get("rule_type", "") or "").lower()

    if phase == "evaluation_task" or rule_type == "evaluation_task":
        return "Evaluation task — no detector, no student findings"
    if rule_type == "infrastructure":
        return "Infrastructure capability — no standalone findings"
    if rule_type == "reporting_refinement":
        return "Reporting refinement — extends existing summaries, no new findings"
    if "experimental" in rule_type:
        # Experimental/opt-in rules (e.g. P082) are never enabled by default and
        # this website never passes an AuditOptions with them turned on, so they
        # never produce findings on a web PDF audit.
        return "Experimental / opt-in — not enabled in this website's PDF audit"
    if "infrastructure-only" in notes:
        return "Infrastructure scaffold — no standalone findings in this phase"
    if "reporting-only" in notes:
        return "Reporting-only refinement — no new raw findings"
    if phase == "docx_comments":
        return "DOCX comment extraction infrastructure"
    return None


def _classify_rule(rule: dict[str, Any]) -> str:
    """Return 'student' or 'technical'."""
    return "technical" if _rule_technical_classification(rule) is not None else "student"


_HIDDEN_PUBLIC_RULE_IDS = frozenset({"P015", "P018", "P026", "P039"})

# Parent rules whose TOC/LoT/LoF student-facing coverage is delegated to P018A–P018S.
_P018_DELEGATED_PARENT_RULE_IDS = frozenset(
    {"P018", "P024", "P032", "P036", "P039", "P042", "P046", "P048"}
)

_P018_PUBLIC_CARD_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "P018A",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q049",),
        "issue_types": ("toc_level_capitalization",),
        "title": (
            "In the Table of Contents, are all level-1 chapter titles displayed in all caps?"
        ),
        "how_to_correct": (
            "Change all level-1 chapter titles in the Table of Contents to all caps."
        ),
    },
    {
        "id": "P018B",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q050",),
        "issue_types": ("toc_level_capitalization",),
        "title": (
            "In the Table of Contents, are all level-2 section titles displayed in title case?"
        ),
        "how_to_correct": (
            "Change all level-2 section titles in the Table of Contents to title case."
        ),
    },
    {
        "id": "P018C",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q051",),
        "issue_types": ("toc_level_capitalization",),
        "title": (
            "In the Table of Contents, are all level-3 section titles displayed in "
            "sentence case?"
        ),
        "how_to_correct": (
            "Change all level-3 section titles in the Table of Contents to sentence case."
        ),
    },
    {
        "id": "P018D",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q052",),
        "issue_types": ("inconsistent_leader_dots",),
        # P075 owns Table of Contents leader style; this P018 check now runs
        # only on List of Tables and List of Figures pages.
        "title": (
            "Is each List of Tables and List of Figures entry connected to its page "
            "number by a consistent leader style?"
        ),
        "how_to_correct": "Right-align page numbers and use one consistent leader style.",
    },
    {
        "id": "P018E",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q053",),
        "issue_types": ("wrapped_entry_internal_spacing",),
        "title": (
            "Is every wrapped level-1 Table of Contents entry single-spaced internally?"
        ),
        "how_to_correct": "Single-space every wrapped level-1 Table of Contents entry.",
    },
    {
        "id": "P018F",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q054",),
        "issue_types": ("wrapped_entry_internal_spacing",),
        "title": (
            "Is every wrapped level-2 Table of Contents entry single-spaced internally?"
        ),
        "how_to_correct": "Single-space every wrapped level-2 Table of Contents entry.",
    },
    {
        "id": "P018G",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q055",),
        "issue_types": ("wrapped_entry_internal_spacing",),
        "title": (
            "Is every wrapped level-3 Table of Contents entry single-spaced internally?"
        ),
        "how_to_correct": "Single-space every wrapped level-3 Table of Contents entry.",
    },
    {
        "id": "P018H",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q056",),
        "issue_types": (
            "toc_l2_not_indented_relative_to_l1",
            "toc_l3_not_indented_relative_to_l2",
            "inconsistent_hierarchy_indent",
        ),
        "title": (
            "Are level-2 and level-3 Table of Contents entries indented to show hierarchy?"
        ),
        "how_to_correct": (
            "Indent level-2 and level-3 Table of Contents entries to show hierarchy."
        ),
    },
    {
        "id": "P018I",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q057",),
        "issue_types": ("toc_inter_entry_spacing_too_tight",),
        "title": (
            "Is there visible double spacing between consecutive Table of Contents "
            "section-title entries?"
        ),
        "how_to_correct": (
            "Add visible double spacing or a blank line between consecutive Table of "
            "Contents entries."
        ),
    },
    {
        "id": "P018J",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q058",),
        "issue_types": ("single_appendix_missing_title",),
        "title": (
            "If only one appendix is listed in the Table of Contents, does it begin with "
            "'APPENDIX' followed by its title?"
        ),
        "how_to_correct": (
            "Rename the single appendix entry to begin with 'APPENDIX' followed by its "
            "title."
        ),
    },
    {
        "id": "P018K",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q059",),
        "issue_types": ("multiple_appendix_missing_letter",),
        "title": (
            "If multiple appendices are listed in the Table of Contents, are they "
            "identified by letters?"
        ),
        "how_to_correct": (
            "Rename the appendix entries in the Table of Contents to use letter "
            "designations."
        ),
    },
    {
        "id": "P018L",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q067",),
        "issue_types": ("lot_inter_entry_spacing_too_tight",),
        "title": (
            "Is there visible double spacing between consecutive List of Tables entries?"
        ),
        "how_to_correct": (
            "Add visible double spacing or a blank line between consecutive List of Tables "
            "entries."
        ),
    },
    {
        "id": "P018M",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q068",),
        "issue_types": ("lot_entry_number_column_misaligned",),
        "title": (
            "Are all table numbers in the List of Tables aligned vertically in one left "
            "column?"
        ),
        "how_to_correct": (
            "Align all table numbers in the List of Tables into one vertical left column."
        ),
    },
    {
        "id": "P018N",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q069",),
        "issue_types": ("lot_page_number_column_misaligned", "misaligned_page_number_column"),
        "title": (
            "Are all List of Tables page numbers aligned vertically in one right column?"
        ),
        "how_to_correct": (
            "Align all List of Tables page numbers into one vertical right column."
        ),
    },
    {
        "id": "P018O",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q077",),
        "issue_types": ("lof_inter_entry_spacing_too_tight",),
        "title": (
            "Is there visible double spacing between consecutive List of Figures entries?"
        ),
        "how_to_correct": (
            "Add visible double spacing or a blank line between consecutive List of "
            "Figures entries."
        ),
    },
    {
        "id": "P018P",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q078",),
        "issue_types": ("lof_entry_number_column_misaligned",),
        "title": (
            "Are all figure numbers in the List of Figures aligned vertically in one left "
            "column?"
        ),
        "how_to_correct": (
            "Align all figure numbers in the List of Figures into one vertical left column."
        ),
    },
    {
        "id": "P018Q",
        "parent_rule_id": "P018",
        "source_q_rule_ids": ("Q079",),
        "issue_types": ("lof_page_number_column_misaligned", "misaligned_page_number_column"),
        "title": (
            "Are all List of Figures page numbers aligned vertically in one right column?"
        ),
        "how_to_correct": (
            "Align all List of Figures page numbers into one vertical right column."
        ),
    },
    # Ester's 2026-09-23 clarifications (no Q-sheet row), with the November 18
    # allowance for rightward second- and third-line continuation indentation.
    {
        "id": "P018R",
        "parent_rule_id": "P018",
        "source_q_rule_ids": (),
        "issue_types": ("wrapped_title_continuation_misaligned",),
        "title": (
            "Do continuation lines of a wrapped Table of Contents title start at "
            "or to the right of the first word of the title text?"
        ),
        "how_to_correct": P018_WRAPPED_TITLE_FIX,
    },
    {
        "id": "P018S",
        "parent_rule_id": "P018",
        "source_q_rule_ids": (),
        "issue_types": (
            "title_to_leader_gap_too_wide",
            "leader_dots_before_final_title_line",
        ),
        "title": (
            "In the Table of Contents, List of Tables, and List of Figures, do leader "
            "dots begin right after the title (after its final line), with at most "
            "one space?"
        ),
        "how_to_correct": (
            "Start the leader dots right after the last letter of the title, on the "
            "title's final line, leaving no more than one space."
        ),
    },
)

_P024_REMAINING_PUBLIC_CARD_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "P024D",
        "parent_rule_id": "P024",
        "source_q_rule_ids": ("Q065",),
        "issue_types": ("list_of_tables_title_case",),
        "title": "In the List of Tables, are table titles displayed in title case?",
        "how_to_correct": "Change List of Tables entry titles to title case.",
    },
    {
        "id": "P024E",
        "parent_rule_id": "P024",
        "source_q_rule_ids": ("Q074",),
        "issue_types": ("list_of_figures_title_case",),
        "title": "In the List of Figures, are figure descriptions written in sentence case?",
        "how_to_correct": (
            "Use sentence case for figure descriptions in the List of Figures. Capitalize the "
            "first word and proper names; preserve acronyms and technical notation."
        ),
    },
)

_P032_REMAINING_PUBLIC_CARD_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "P032B",
        "parent_rule_id": "P032",
        "source_q_rule_ids": ("Q066",),
        "issue_types": ("wrapped_entry_internal_spacing",),
        "title": (
            "Does every wrapped List of Tables entry stay single-spaced between its first "
            "line and continuation line?"
        ),
        "how_to_correct": "Single-space each wrapped List of Tables entry internally.",
    },
    {
        "id": "P032C",
        "parent_rule_id": "P032",
        "source_q_rule_ids": ("Q076",),
        "issue_types": ("wrapped_entry_internal_spacing",),
        "title": (
            "Does every wrapped List of Figures entry stay single-spaced between its first "
            "line and continuation line?"
        ),
        "how_to_correct": "Single-space each wrapped List of Figures entry internally.",
    },
)

_P018_ENTRY_LEVEL_TO_CARD = {
    "1": "P018A",
    "2": "P018B",
    "3": "P018C",
}
_P018_Q_RULE_TO_CARD = {
    "Q049": "P018A",
    "Q050": "P018B",
    "Q051": "P018C",
    "Q052": "P018D",
    "Q053": "P018E",
    "Q054": "P018F",
    "Q055": "P018G",
    "Q056": "P018H",
    "Q057": "P018I",
    "Q058": "P018J",
    "Q059": "P018K",
    "Q067": "P018L",
    "Q068": "P018M",
    "Q069": "P018N",
    "Q077": "P018O",
    "Q078": "P018P",
    "Q079": "P018Q",
}
_P018_ENTRY_KIND_TO_CARD = {
    "toc_level_1": "P018E",
    "toc_level_2": "P018F",
    "toc_level_3": "P018G",
}
_P018_BACKEND_ISSUE_MAP: dict[tuple[str, str], str] = {
    ("P018", "inconsistent_leader_dots"): "P018D",
    ("P018", "inconsistent_hierarchy_indent"): "P018H",
    ("P018", "wrapped_title_continuation_misaligned"): "P018R",
    ("P018", "title_to_leader_gap_too_wide"): "P018S",
    ("P018", "leader_dots_before_final_title_line"): "P018S",
    ("P039", "toc_l2_not_indented_relative_to_l1"): "P018H",
    ("P039", "toc_l3_not_indented_relative_to_l2"): "P018H",
    ("P036", "toc_inter_entry_spacing_too_tight"): "P018I",
    ("P036", "lot_inter_entry_spacing_too_tight"): "P018L",
    ("P036", "lof_inter_entry_spacing_too_tight"): "P018O",
    ("P042", "single_appendix_missing_title"): "P018J",
    ("P042", "multiple_appendix_missing_letter"): "P018K",
    ("P046", "lot_entry_number_column_misaligned"): "P018M",
    ("P046", "lof_entry_number_column_misaligned"): "P018P",
    ("P048", "lot_page_number_column_misaligned"): "P018N",
    ("P048", "lof_page_number_column_misaligned"): "P018Q",
}

_PUBLIC_RULE_ISSUE_REFERENCE: dict[tuple[str, str], str] = {
    ("P015", "unexpected_opening_indent"): "P015A",
    ("P015", "missing_later_indent"): "P015B",
    ("P026", "possible_body_font_family_issue"): "P026A",
    ("P026", "possible_body_font_size_issue"): "P026B",
    # P024 is a hidden internal parent; its List of Tables and List of
    # Figures capitalization findings belong to the visible atomic cards.
    ("P024", "list_of_tables_title_case"): "P024D",
    ("P024", "list_of_figures_title_case"): "P024E",
}


def _detail_str(details: Mapping[str, Any] | None, key: str) -> str:
    if not details:
        return ""
    return str(details.get(key, "")).strip()


def _resolve_p018_public_card(
    rule_id: str,
    issue_type: str,
    *,
    source_q_rule_id: str = "",
    details: Mapping[str, Any] | None = None,
) -> str:
    """Map backend TOC/List findings to their public cards (P018A–P018S, or P075)."""
    clean_rule_id = str(rule_id).strip()
    clean_issue_type = str(issue_type).strip()
    clean_q_rule = str(source_q_rule_id).strip()
    entry_level = _detail_str(details, "entry_level")
    entry_kind = _detail_str(details, "entry_kind")
    section_type = _detail_str(details, "section_type")

    # P018 records the page kind as ``page_type``; ``section_type`` is the
    # key other TOC/List detectors use.
    page_kind = section_type or _detail_str(details, "page_type")
    if clean_issue_type == "misaligned_page_number_column":
        if page_kind == "list_of_tables":
            return "P018N"
        if page_kind == "list_of_figures":
            return "P018Q"
    # On the Table of Contents, page-number alignment and presence are part
    # of Q052 ("Every TOC entry must connect to a right-aligned page
    # number ..."), whose public TOC card is P075. Ester gave List of Tables
    # and List of Figures alignment their own rows (Q069/Q079 above) but not
    # page-number presence, so a list-page missing_page_number stays unmapped.
    if (
        clean_rule_id == "P018"
        and page_kind == "table_of_contents"
        and clean_issue_type in {"misaligned_page_number_column", "missing_page_number"}
    ):
        return "P075"
    if (
        clean_rule_id == "P018"
        and page_kind in {"list_of_tables", "list_of_figures"}
        and clean_issue_type == "missing_page_number"
    ):
        return ""

    # Precedence: the context-specific page-number routing above, then the
    # source-Q table, then the issue-type table below, then the rule's own
    # public card (in _public_rule_reference_id). The source-Q table only
    # speaks for the P018 family, whose public coverage is delegated to the
    # P018 cards. A rule with its own public card keeps it even when its
    # findings cite a Q row shared with a P018 card: P075 (TOC leader style,
    # Q052 -- P018D covers lists only), P054 (TOC terminal period, Q050) and
    # P063 (body appendix headings, Q058/Q059).
    if clean_rule_id in _P018_DELEGATED_PARENT_RULE_IDS and clean_q_rule in _P018_Q_RULE_TO_CARD:
        return _P018_Q_RULE_TO_CARD[clean_q_rule]

    if clean_issue_type == "toc_level_capitalization":
        if entry_level in _P018_ENTRY_LEVEL_TO_CARD:
            return _P018_ENTRY_LEVEL_TO_CARD[entry_level]

    if clean_issue_type == "wrapped_entry_internal_spacing":
        if entry_kind in _P018_ENTRY_KIND_TO_CARD:
            return _P018_ENTRY_KIND_TO_CARD[entry_kind]
        if section_type == "list_of_tables":
            return "P032B"
        if section_type == "list_of_figures":
            return "P032C"
        if section_type == "table_of_contents" or clean_rule_id == "P032":
            return "P018E"

    mapped = _P018_BACKEND_ISSUE_MAP.get((clean_rule_id, clean_issue_type))
    if mapped:
        return mapped

    return ""


def _atomic_public_card_dict(
    enriched: dict[str, Any],
    spec: dict[str, Any],
) -> dict[str, Any]:
    card = dict(enriched)
    card["id"] = spec["id"]
    card["title"] = spec["title"]
    card["what_it_checks"] = spec["title"]
    card["how_to_correct"] = spec["how_to_correct"]
    card["parent_rule_id"] = spec.get("parent_rule_id", "")
    card["source_q_rule_ids"] = list(spec.get("source_q_rule_ids", ()) or ())
    card["issue_types"] = list(spec.get("issue_types", ()) or ())
    if spec["id"] in {"P018I", "P018L", "P018O"}:
        card["what_it_checks"] = (
            "The auditor flags a short gap between separate entries when measured spacing "
            "on the page establishes the expected gap. Review ambiguous pairs manually."
        )
    return card


def _public_rule_reference_id(
    rule_id: str,
    *,
    issue_type: str = "",
    source_q_rule_id: str = "",
    details: Mapping[str, Any] | None = None,
) -> str:
    """Map a backend finding/rule to the student-facing /rules anchor ID."""
    clean_rule_id = str(rule_id).strip()
    clean_issue_type = str(issue_type).strip()
    clean_q_rule = str(source_q_rule_id).strip()

    p018_card = _resolve_p018_public_card(
        clean_rule_id,
        clean_issue_type,
        source_q_rule_id=clean_q_rule,
        details=details,
    )
    if p018_card:
        return p018_card

    mapped = _PUBLIC_RULE_ISSUE_REFERENCE.get((clean_rule_id, clean_issue_type))
    if mapped is not None:
        return mapped
    if clean_rule_id in _HIDDEN_PUBLIC_RULE_IDS:
        return ""
    return clean_rule_id if clean_rule_id in _public_rule_lookup() else ""


def _public_rule_reference_href(
    rule_id: str,
    *,
    issue_type: str = "",
    source_q_rule_id: str = "",
    details: Mapping[str, Any] | None = None,
) -> str:
    anchor_id = _public_rule_reference_id(
        rule_id,
        issue_type=issue_type,
        source_q_rule_id=source_q_rule_id,
        details=details,
    )
    return f"/rules#{anchor_id}" if anchor_id else ""


_templates.env.globals["public_rule_reference_id"] = _public_rule_reference_id
_templates.env.globals["public_rule_reference_href"] = _public_rule_reference_href


def _build_rule_catalog() -> dict[str, Any]:
    """Load P-rules from canonical source and classify for the rules page."""
    try:
        raw = json.loads(_RULES_JSON_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = []
    text_fields = (
        "title", "question", "section", "severity", "checkability", "rule_definition",
        "remediation", "implementation_status", "phase", "notes", "rule_type",
    )
    if not isinstance(raw, list) or any(
        not isinstance(rule, dict)
        or not isinstance(rule.get("id"), str)
        or not rule["id"].strip()
        or any(rule.get(field) is not None and not isinstance(rule[field], str)
               for field in text_fields)
        or (
            rule.get("input_required") is not None
            and (not isinstance(rule["input_required"], list)
                 or not all(isinstance(item, str) for item in rule["input_required"]))
        )
        for rule in raw
    ):
        raw = []

    student_rules: list[dict[str, Any]] = []
    technical_rules: list[dict[str, Any]] = []

    for rule in raw:
        rule_id = rule.get("id", "")
        if not _is_p_rule_id(rule_id):
            continue

        # This website accepts PDF uploads only, so source-only checks (TeX / ZIP
        # input, no PDF path) never produce findings here. Keep them out of the
        # public catalog entirely; they remain available to the CLI's source audit.
        if _input_label(rule) == "TeX / ZIP source":
            continue

        notes = (rule.get("notes", "") or "")
        is_experimental = any(
            kw in notes.lower()
            for kw in ("experimental", "opt-in", "disabled by default")
        ) or "experimental" in (rule.get("rule_type", "") or "").lower()
        is_active_default = not is_experimental

        enriched: dict[str, Any] = {
            "id": rule_id,
            "title": _websafe_rule_text(
                rule_id, "question", rule.get("question", rule.get("title", rule_id))
            ),
            "section": rule.get("section", ""),
            "input_label": _input_label(rule),
            "severity_code": (rule.get("severity", "") or "").lower(),
            "severity_label": _severity_label(rule.get("severity", "")),
            "checkability": rule.get("checkability") or "",
            "checkability_label": _checkability_label(rule.get("checkability")),
            "what_it_checks": _websafe_rule_text(
                rule_id, "rule_definition", rule.get("rule_definition", "")
            ),
            "how_to_correct": _websafe_rule_text(
                rule_id, "remediation", rule.get("remediation", "")
            ),
            "is_experimental": is_experimental,
            "is_active_default": is_active_default,
            "implementation_status": rule.get("implementation_status", ""),
        }

        classification = _classify_rule(rule)
        if classification == "student":
            if rule_id in _P018_DELEGATED_PARENT_RULE_IDS:
                if rule_id == "P018":
                    student_rules.extend(
                        _atomic_public_card_dict(enriched, spec)
                        for spec in _P018_PUBLIC_CARD_SPECS
                    )
                elif rule_id == "P024":
                    student_rules.extend(
                        _atomic_public_card_dict(enriched, spec)
                        for spec in _P024_REMAINING_PUBLIC_CARD_SPECS
                    )
                elif rule_id == "P032":
                    student_rules.extend(
                        _atomic_public_card_dict(enriched, spec)
                        for spec in _P032_REMAINING_PUBLIC_CARD_SPECS
                    )
                continue
            if rule_id == "P026":
                # Public rules page splits P026 into two student-facing cards:
                # P026A (font family) and P026B (font size). Findings remain P026.
                p026a = dict(enriched)
                p026a["id"] = "P026A"
                p026a["title"] = (
                    "Does body text use an accepted font family "
                    "(Times New Roman, Arial, Computer Modern, or Latin Modern)?"
                )
                p026a["what_it_checks"] = (
                    "Checks ordinary body-text spans for font family outside accepted "
                    "options: Times New Roman, Arial, Computer Modern, Latin Modern, "
                    "and common near-equivalent serifs."
                )
                p026a["how_to_correct"] = (
                    "Set the source-document body font family to Times New Roman or Arial, "
                    "or use Computer Modern/Latin Modern in approved thesis templates."
                )

                p026b = dict(enriched)
                p026b["id"] = "P026B"
                p026b["title"] = (
                    "Does body text use 12pt font size "
                    "(11.0-13.0pt tolerance)?"
                )
                p026b["what_it_checks"] = (
                    "Checks ordinary body-text spans for font size outside the accepted "
                    "11.0-13.0pt range around a 12pt requirement."
                )
                p026b["how_to_correct"] = (
                    "Set body text to 12pt throughout the document."
                )

                student_rules.extend([p026a, p026b])
            elif rule_id == "P015":
                # Public rules page splits P015 into two student-facing cards:
                # P015A (first paragraph after heading flush-left) and P015B
                # (later body paragraphs indented). Findings remain P015.
                p015a = dict(enriched)
                p015a["id"] = "P015A"
                p015a["title"] = (
                    "Is the first paragraph after a level 1, 2, 3, or 4 heading "
                    "not indented?"
                )
                p015a["what_it_checks"] = p015a["title"]
                p015a["how_to_correct"] = (
                    "Remove the first-line indent from the first paragraph after the heading."
                )

                p015b = dict(enriched)
                p015b["id"] = "P015B"
                p015b["title"] = (
                    "Are all body paragraphs indented, excluding the first paragraph "
                    "after a heading?"
                )
                p015b["what_it_checks"] = p015b["title"]
                p015b["how_to_correct"] = (
                    "Apply a first-line indent to each body paragraph after the first "
                    "paragraph in the section."
                )

                student_rules.extend([p015a, p015b])
            else:
                student_rules.append(enriched)
        else:
            enriched["technical_reason"] = _technical_reason(rule)
            technical_rules.append(enriched)

    categories = sorted({r["section"] for r in student_rules if r["section"]})
    input_types = sorted({r["input_label"] for r in student_rules})
    severities = sorted({r["severity_label"] for r in student_rules if r["severity_label"] != "—"})

    return {
        "student_rules": student_rules,
        "technical_rules": technical_rules,
        "categories": categories,
        "input_types": input_types,
        "severities": severities,
        "total_student": len(student_rules),
        "total_technical": len(technical_rules),
    }


def _technical_reason(rule: dict[str, Any]) -> str:
    return _rule_technical_classification(rule) or "Technical entry"


class _RuleCatalogUnavailable(Exception):
    """Keep failed catalog reads out of the public lookup cache."""


@lru_cache(maxsize=1)
def _cached_public_rule_lookup() -> dict[str, dict[str, Any]]:
    rules = {
        str(rule.get("id", "")): rule
        for rule in _build_rule_catalog()["student_rules"]
    }
    if not rules:
        raise _RuleCatalogUnavailable
    return rules


def _public_rule_lookup() -> dict[str, dict[str, Any]]:
    """Return public PDF rules keyed by rule ID, retrying after a failed read."""
    try:
        return _cached_public_rule_lookup()
    except _RuleCatalogUnavailable:
        return {}


def _coerce_page_number(raw_page: Any) -> int | None:
    """Convert a stored page value to an integer when possible."""
    if raw_page is None or isinstance(raw_page, bool):
        return None
    try:
        return int(raw_page)
    except (TypeError, ValueError):
        return None


def _student_location_text(finding: dict[str, Any]) -> str:
    """Return a simple location label for a student-facing example card."""
    page = _coerce_page_number(finding.get("page"))
    location_label = str(finding.get("location_label", "")).strip()
    if page is not None:
        if not location_label or location_label == str(page):
            return str(finding.get("page_display_label", "")).strip() or f"Page {page}"
        if location_label.lower().startswith(
            ("page ", "pages ", "pdf page ", "document page:")
        ):
            return location_label
        page_label = str(finding.get("page_display_label", "")).strip() or f"Page {page}"
        return f"{page_label} - {location_label}"
    if location_label:
        return location_label
    return "Document-wide overview"


def _card_fields(
    finding: Mapping[str, Any], details: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Recompute legacy cards conservatively; reuse current presentation fields."""
    return student_card_fields(finding, details)



def _short_rule_explanation(rule: dict[str, Any] | None) -> str:
    """Return a compact student-facing explanation for a rule group."""
    if not isinstance(rule, dict):
        return "These examples show all findings for this formatting check."

    text = " ".join(str(rule.get("what_it_checks", "")).split()).strip()
    if not text:
        return "These examples show all findings for this formatting check."

    sentence_parts = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)
    first_sentence = sentence_parts[0].strip()
    if first_sentence and len(first_sentence) <= 220:
        return first_sentence
    return text[:217].rstrip() + "..."


def _available_job_categories(job: JobState) -> list[str]:
    """Return distinct finding categories available for a completed job."""
    categories = {
        str(finding.get("category", "")).strip()
        for finding in job.findings
        if str(finding.get("category", "")).strip()
    }
    return sorted(categories)


def _distinct_issue_types(findings: list[dict[str, Any]]) -> list[str]:
    """Return the distinct, non-empty issue_type values among *findings*."""
    return sorted(
        {
            str(finding.get("issue_type", "")).strip()
            for finding in findings
            if str(finding.get("issue_type", "")).strip()
        }
    )


def _single_issue_type_override(
    matching_findings: list[dict[str, Any]],
    *,
    curated_only: bool = False,
) -> tuple[str, str] | None:
    """Return a precise (title, explanation) when all findings share one issue type.

    A category page label is always a broad umbrella (e.g. "Front matter /
    appendix structure" covers ordering, dedication formatting, and appendix
    letter labeling), so it should switch to an issue-specific title whenever
    exactly one issue type is present, whether or not that title is hand
    curated. A rule page's canonical title is usually already specific to one
    check, so *curated_only* restricts the override there to hand-curated
    titles only — this avoids replacing an already-precise rule title (e.g.
    "Page-number candidates detected for verification") with a less specific,
    auto-generated one. Returns None when zero or more than one distinct
    issue type is present, or (if curated_only) no curated title exists.
    """
    issue_types = _distinct_issue_types(matching_findings)
    if len(issue_types) != 1:
        return None
    issue_type = issue_types[0]
    rule_id = next(
        (
            str(finding.get("rule_id", "")).strip()
            for finding in matching_findings
            if str(finding.get("issue_type", "")).strip() == issue_type
        ),
        "",
    )
    if curated_only and not has_curated_issue_type_title(rule_id, issue_type):
        return None
    return issue_type_title(rule_id, issue_type), explain_issue_type(rule_id, issue_type)


_MULTI_ISSUE_TYPE_NOTE = (
    "This page includes several different issue types under one heading. Each "
    "example below identifies its own exact issue type and explains what was "
    "observed, what NJIT expects, and what to fix."
)


def _with_multi_issue_type_note(
    explanation: str, matching_findings: list[dict[str, Any]]
) -> str:
    """Append a note clarifying that a broad group page mixes several issue types."""
    if len(_distinct_issue_types(matching_findings)) > 1:
        return f"{explanation} {_MULTI_ISSUE_TYPE_NOTE}"
    return explanation


def _action_label_with_page(example: dict[str, Any]) -> str:
    """Append the finding's page number to its action label (e.g. "...page 4").

    Both "highlighted-page.pdf" and the plain "/pdf#page=N" route open a single,
    specific page -- appending the number makes that unambiguous on mobile
    viewers, which don't show a hover tooltip.
    """
    label = str(example.get("action_label", "")).strip()
    page_suffix = str(example.get("page_action_suffix", "")).strip()
    if page_suffix:
        return f"{label} {page_suffix}"
    page = example.get("page")
    return f"{label} {page}" if page is not None else label


def _problem_group_examples(
    job: JobState,
    *,
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build template-ready example cards for a problem-group page.

    Trusts each finding's canonical ``has_highlight`` / ``action_kind`` /
    ``action_label`` fields (computed once in report_view.py and stored in
    job.findings) rather than recomputing bbox eligibility here, so every
    drill-down page applies the exact same PDF-action policy as the main
    results page.
    """
    rule_lookup = _public_rule_lookup()
    problem_number_by_identity = {
        id(finding): index
        for index, finding in enumerate(job.findings, start=1)
    }
    examples: list[dict[str, Any]] = []
    for finding in findings:
        rule_id = str(finding.get("rule_id", "")).strip()
        issue_type = str(finding.get("issue_type", "")).strip()
        page = _coerce_page_number(finding.get("page"))
        rule = rule_lookup.get(rule_id, {})
        has_highlight = bool(finding.get("has_highlight", False))
        action_kind = str(finding.get("action_kind", "")).strip() or "explanation"
        action_label = str(finding.get("action_label", "")).strip() or "Read explanation"
        no_highlight_reason = str(finding.get("no_highlight_reason", "")).strip()
        detailed_explanation = str(finding.get("detailed_explanation", "")).strip()
        issue_type_label = str(finding.get("issue_type_label", "")).strip()
        issue_type_explanation = str(finding.get("issue_type_explanation", "")).strip()
        problem_number_raw = finding.get("problem_number")
        if isinstance(problem_number_raw, int) and problem_number_raw > 0:
            problem_number = problem_number_raw
        else:
            problem_number = problem_number_by_identity.get(id(finding), 0)
        confidence_level = str(finding.get("confidence_level", "")).strip()
        confidence_label = str(finding.get("confidence_label", "")).strip()
        confidence_css_class = str(finding.get("confidence_css_class", "")).strip()
        pdf_page_url = _pdf_action_url(
            job.job_id,
            page=page,
            action_kind=action_kind,
            rule_id=rule_id,
            issue_type=issue_type,
            finding_id=str(finding.get("finding_id", "")).strip(),
        )
        problem_anchor = (
            str(finding.get("problem_anchor", "")).strip()
            or (f"problem-{problem_number}" if problem_number > 0 else "")
        )
        examples.append(
            {
                "problem_number": problem_number,
                "problem_anchor": problem_anchor,
                "rule_id": rule_id,
                "rule_title": str(rule.get("title", "")).strip(),
                "category": str(finding.get("category", "")).strip(),
                "issue_type": issue_type,
                "polished_comment": str(finding.get("polished_comment", "")).strip(),
                "suggested_fix": str(finding.get("suggested_fix", "")).strip(),
                "location_text": _student_location_text(finding),
                "page": page,
                "page_display_label": str(
                    finding.get("page_display_label", "")
                ).strip(),
                "page_action_suffix": str(
                    finding.get("page_action_suffix", "")
                ).strip(),
                "confidence_level": confidence_level,
                "confidence_label": confidence_label,
                "confidence_css_class": confidence_css_class,
                "pdf_page_url": pdf_page_url,
                "highlighted": has_highlight,
                "action_kind": action_kind,
                "action_label": action_label,
                "no_highlight_reason": no_highlight_reason,
                "detailed_explanation": detailed_explanation,
                "issue_type_label": issue_type_label,
                "issue_type_explanation": issue_type_explanation,
                **_card_fields(finding),
            }
        )

    return sorted(
        examples,
        key=lambda example: (
            example["page"] if example["page"] is not None else 10**9,
            example["rule_id"],
            example["location_text"],
            example["polished_comment"],
        ),
    )


_GROUP_KIND_KICKERS: dict[str, str] = {
    "issue_type": "Examples of this exact problem",
    "rule": "Examples for this rule",
    "category": "Problems in this category",
    "page": "Every problem on this page",
}
_GROUP_KIND_HEADINGS: dict[str, str] = {
    "issue_type": "Examples of this exact problem",
    "rule": "All examples for this rule",
    "category": "All examples in this category",
    "page": "All problems on this page, together",
}


def _build_page_legend(examples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assign a stable 1-based marker number to each distinct (rule_id,
    issue_type) present in *examples*, in first-seen order, and stamp that
    number onto each matching example as ``legend_number``.

    Used only by the per-page composite view so several findings that share
    a page can be told apart by a numbered marker (not color alone, for
    accessibility) while still using a stable identity per problem type.
    """
    seen: dict[tuple[str, str], int] = {}
    legend: list[dict[str, Any]] = []
    for example in examples:
        key = (str(example.get("rule_id", "")).strip(), str(example.get("issue_type", "")).strip())
        number = seen.get(key)
        if number is None:
            number = len(seen) + 1
            seen[key] = number
            label = (
                str(example.get("issue_type_label", "")).strip()
                or str(example.get("issue_type", "")).strip().replace("_", " ")
                or str(example.get("rule_title", "")).strip()
                or key[0]
            )
            legend.append({"number": number, "rule_id": key[0], "label": label})
        example["legend_number"] = number
    return legend


def _group_pattern_note(examples: list[dict[str, Any]], pages: list[int]) -> str:
    """Explain why a problem-group page lists many examples, when safe.

    Mirrors the main results page's high-volume framing: only fires when every
    example on this drill-down page shares the same (rule_id, issue_type) pair,
    so the note never claims a single pattern for a page that actually mixes
    several distinct issues.
    """
    if len(examples) <= 1:
        return ""
    rule_ids = {str(example.get("rule_id", "")).strip() for example in examples}
    issue_types = {str(example.get("issue_type", "")).strip() for example in examples}
    if len(rule_ids) != 1 or len(issue_types) != 1:
        return ""
    rule_id = next(iter(rule_ids))
    issue_type = next(iter(issue_types))
    if not rule_id or not issue_type:
        return ""
    return _high_volume_pattern_note(
        rule_id,
        issue_type,
        len(examples),
        "Pages",
        compact_page_list(pages) if pages else "",
    )


def _problem_group_context(
    *,
    job: JobState,
    group_title: str,
    group_kind: str,
    group_key: str,
    group_explanation: str,
    examples: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build template context for a category-, rule-, or issue-type-specific problem page.

    ``group_kind`` controls how broad the page's scope actually is — "rule" and
    "category" pages can span multiple distinct issue types, so their kicker/heading
    text must not claim to show the exact same problem (only "issue_type" pages do).
    """
    pages = sorted(
        {
            page
            for page in (_coerce_page_number(example.get("page")) for example in examples)
            if page is not None
        }
    )
    hero_action_kind = "none"
    hero_action_label = ""
    hero_action_url = ""
    for example in examples:
        if example.get("action_kind") == "highlight" and example.get("pdf_page_url"):
            hero_action_kind = "highlight"
            hero_action_label = _action_label_with_page(example)
            hero_action_url = str(example["pdf_page_url"])
            break
    if hero_action_kind == "none":
        for example in examples:
            if example.get("action_kind") == "original_page" and example.get("pdf_page_url"):
                hero_action_kind = "original_page"
                hero_action_label = _action_label_with_page(example)
                hero_action_url = str(example["pdf_page_url"])
                break
    if hero_action_kind == "none" and examples:
        hero_action_kind = "explanation"
        hero_action_label = "Read explanation"
        hero_action_url = "#examples"
    return {
        "job_id": job.job_id,
        "file_name": job.file_name,
        "audit_page_url": f"/audits/{job.job_id}",
        "group_title": group_title,
        "group_kind": group_kind,
        "group_key": group_key,
        "group_explanation": group_explanation,
        "pattern_note": _group_pattern_note(examples, pages),
        "group_kicker": _GROUP_KIND_KICKERS.get(group_kind, "Examples of this problem"),
        "group_examples_heading": _GROUP_KIND_HEADINGS.get(group_kind, "Examples of this problem"),
        "example_count": len(examples),
        "pages_to_review": compact_page_list(pages) if pages else "",
        "examples": examples,
        "hero_action_kind": hero_action_kind,
        "hero_action_label": hero_action_label,
        "hero_action_url": hero_action_url,
        "legend": [],
    }


def _render(
    request: Request,
    template: str,
    context: dict[str, Any],
    status_code: int = 200,
) -> HTMLResponse:
    """Render a Jinja2 template using the Starlette 1.x API."""
    if template == "index.html":
        context = {**context, "windows_download": windows_download()}
    templates = getattr(request.app.state, "templates", _templates)
    context = {**context, "offline_mode": getattr(request.app.state, "offline_mode", False)}
    if not context["offline_mode"]:
        from njit_auditor.admin_feedback import (
            WorkspaceFeature,
            _enabled,
            _reviewer_enabled,
            feedback_attachments_allowed,
            reviewer_session,
            session,
            workspace_enabled,
            workspace_feature_enabled,
        )

        admin_session = session(request)
        reviewer_auth = reviewer_session(request)
        context["admin_mode"] = admin_session is not None
        context["admin_csrf_token"] = admin_session["csrf_token"] if admin_session else ""
        context["reviewer_beta_enabled"] = _reviewer_enabled(request)
        context["reviewer_workspace"] = workspace_enabled(request)
        context["admin_workspace"] = workspace_feature_enabled(
            request, WorkspaceFeature.ADMIN_MANAGEMENT,
        )
        context["admin_login_available"] = _enabled(request)
        context["workspace_history"] = workspace_feature_enabled(
            request, WorkspaceFeature.FEEDBACK_HISTORY,
        )
        context["workspace_responses"] = workspace_feature_enabled(
            request, WorkspaceFeature.RESPONSES,
        )
        context["workspace_audit_history"] = workspace_feature_enabled(
            request, WorkspaceFeature.AUDIT_HISTORY,
        )
        context["workspace_storage"] = workspace_feature_enabled(
            request, WorkspaceFeature.DOCUMENT_STORAGE,
        )
        context["feedback_attachments"] = feedback_attachments_allowed(request)
        context["reviewer_mode"] = reviewer_auth is not None
        context["reviewer_csrf_token"] = reviewer_auth["csrf_token"] if reviewer_auth else ""
    if context["offline_mode"]:
        context["csrf_token"] = request.app.state.csrf_token
        context["deletion_status"] = request.query_params.get("deletion", "")
    response = templates.TemplateResponse(request=request, name=template, context=context,
                                          status_code=status_code)
    if context.get("admin_mode") or context.get("reviewer_mode"):
        response.headers["Cache-Control"] = "no-store"
    return response




def _job_page_context(job: JobState, sort_mode: str = SORT_MODE_DEFAULT) -> dict[str, Any]:
    """Build template context for the job results page (PDF audits only).

    ``sort_mode`` must already be normalized via ``normalize_sort_mode``. Sorting is
    applied to a shallow copy of the cached report view so ``job.report_view`` (shared
    across every request for this job) is never mutated.
    """
    report_view = job.report_view or {}
    grouped_problems = report_view.get("grouped_problems", []) or []
    sorted_grouped_problems = sort_grouped_problems(grouped_problems, sort_mode)
    if report_view:
        report_view = {**report_view, "grouped_problems": sorted_grouped_problems}
    sorted_findings = [
        {**finding, **_card_fields(finding)}
        for finding in sort_findings(job.findings, sort_mode)
    ]
    pages = report_view.get("pages", []) or []
    counts_by_rule = report_view.get("counts_by_rule", {}) or {}
    counts_by_category = report_view.get("counts_by_category", {}) or {}

    category_pages: dict[str, list[int]] = {}
    for finding in job.findings:
        cat = str(finding.get("category", "")).strip()
        page = finding.get("page")
        if cat and page is not None:
            category_pages.setdefault(cat, []).append(int(page))

    category_summary = sorted(
        [
            {
                "category": cat,
                "count": count,
                "pages_compact": compact_page_list(sorted(set(category_pages.get(cat, [])))),
                "explanation": _category_explanation(cat),
            }
            for cat, count in counts_by_category.items()
        ],
        key=lambda r: (-r["count"], r["category"]),
    )

    filter_rules = sorted({str(f.get("rule_id", "")) for f in job.findings if f.get("rule_id")})
    filter_categories = sorted(
        {str(f.get("category", "")) for f in job.findings if f.get("category")}
    )
    filter_pages = sorted(
        {str(f.get("page")) for f in job.findings if f.get("page") is not None},
        key=lambda x: int(x),
    )

    return {
        "job_id": job.job_id,
        "state": job.state,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
        "file_name": job.file_name,
        "finding_count": job.finding_count,
        "warn_count": job.warn_count,
        "fail_count": job.fail_count,
        "error_message": job.error_message,
        "findings": sorted_findings,
        "grouped_summary": job.grouped_summary,
        "report_view": report_view,
        "md_preview": job.md_preview,
        "sort_mode": sort_mode,
        "problems_found_count": job.fail_count + job.warn_count,
        "pages_affected": len(pages),
        "rules_flagged": len(counts_by_rule),
        "grouped_problem_count": len(report_view.get("grouped_problems", []) or []),
        "filter_rules": filter_rules,
        "filter_categories": filter_categories,
        "filter_pages": filter_pages,
        "text_layer_quality": job.text_layer_quality,
        "failed_check_count": job.failed_check_count,
        "incomplete_audit_title": INCOMPLETE_AUDIT_TITLE,
        "incomplete_audit_notice": incomplete_audit_notice(job.failed_check_count),
        "category_summary": category_summary,
        "inventory_finding_count": len(report_view.get("inventory_findings", []) or []),
    }


def _submission_error(error: str, status_code: int = 400) -> RedirectResponse:
    query = urllib.parse.urlencode({"error": error, "error_status": status_code})
    return RedirectResponse(url=f"/?{query}", status_code=303)


def _queue_pdf_audit(
    request: Request, background_tasks: BackgroundTasks, content: bytes, filename: str,
    *, source: Source,
) -> RedirectResponse:
    """Validate a PDF copy and start the ordinary temporary audit lifecycle."""
    job_id = _new_job_id()
    jdir = _job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)

    upload_path = _job_pdf_path(jdir)
    upload_path.write_bytes(content)

    try:
        validate_upload_path(upload_path, MAX_UPLOAD_BYTES)
    except UploadValidationError as exc:
        shutil.rmtree(jdir, ignore_errors=True)
        return _submission_error(str(exc))

    job = JobState(
        job_id=job_id,
        state="pending",
        created_at=datetime.now(timezone.utc).isoformat(),
        file_name=upload_display_name(filename),
    )
    _set_job(job)
    prepare_audit = getattr(request.app.state, "prepare_audit", None)
    if prepare_audit is not None:
        prepare_audit(job_id)
    executor = getattr(request.app.state, "audit_executor", _run_audit_task)
    runtime = None
    internal = False
    try:
        runtime = analytics_web.runtime_for(request.app)
        internal = analytics_web.is_internal_activity()
    except Exception:  # noqa: BLE001
        pass
    if runtime is not None and executor is _run_audit_task:
        background_tasks.add_task(_run_web_audit, job_id, runtime, source, internal)
    else:
        background_tasks.add_task(executor, job_id)
    try:
        analytics_web.accepted_upload(runtime, source, internal)
    except Exception:  # noqa: BLE001
        pass

    return RedirectResponse(url=f"/audits/{job_id}", status_code=303)


def _index_error(request: Request, error: str, status_code: int = 400) -> HTMLResponse:
    return _render(
        request,
        "index.html",
        {"error": error, "max_upload_mb": MAX_UPLOAD_MB},
        status_code=status_code,
    )


def _index_notice(
    request: Request,
    notice: str,
    status_code: int = 404,
    *,
    title: str = "",
    audit_url: str = "",
) -> HTMLResponse:
    return _render(
        request,
        "index.html",
        {
            "notice": notice,
            "notice_title": title,
            "notice_audit_url": audit_url,
            "max_upload_mb": MAX_UPLOAD_MB,
        },
        status_code=status_code,
    )


def _pdf_export_failure_notice(
    request: Request, message: str, job_id: str, *, status_code: int
) -> HTMLResponse:
    return _index_notice(
        request,
        message,
        status_code=status_code,
        title="PDF export failed.",
        audit_url=f"/audits/{job_id}",
    )


# ---------------------------------------------------------------------------
# Background audit task
# ---------------------------------------------------------------------------

def _analytics_signal(action: str) -> None:
    try:
        analytics_web.signal(action)
    except Exception:  # noqa: BLE001
        pass


def _run_web_audit(
    job_id: str, runtime: AnalyticsRuntime, source: Source, internal: bool,
) -> None:
    # Operational identity stays here; the observation gets only bounded dimensions.
    stack = ExitStack()
    try:
        stack.enter_context(analytics_web.task_context(runtime, source, internal))
    except Exception:  # noqa: BLE001
        pass
    try:
        _run_audit_task(job_id)
    finally:
        try:
            stack.close()
        except Exception:  # noqa: BLE001
            pass


def _run_audit_task(job_id: str) -> None:
    """Execute an upload audit in a background thread and update job state.

    Any unexpected error, including one while building reports after the audit
    itself succeeded, marks the job ``failed``. A job left ``running`` would
    never become eligible for retention cleanup, so its upload would outlive
    the TTL for the life of the process.
    """
    try:
        if ENVIRONMENT_NAME == "production":
            _execute_isolated_web_audit(job_id)
        else:
            _execute_audit_task(job_id)
    except Exception as exc:  # noqa: BLE001
        _analytics_signal("failed")
        job = _get_job(job_id)
        if job is not None and job.state in ("pending", "running"):
            _set_job(replace(
                job,
                state="failed",
                error_message="An unexpected error occurred during the audit.",
                finished_at=datetime.now(timezone.utc).isoformat(),
            ))
        _logger.warning(
            "Audit task failed after start (%s at %s).",
            type(exc).__name__, _exception_location(exc),
        )
    finally:
        if _after_audit_task is not None:
            _after_audit_task(job_id)


def _execute_isolated_web_audit(job_id: str) -> None:
    """Keep native PDF objects in one fresh interpreter for each production audit."""
    from njit_auditor.desktop_protocol import decode

    job = _get_job(job_id)
    if job is None:
        return
    _set_job(replace(job, state="running"))
    _analytics_signal("start")
    with tempfile.TemporaryDirectory(dir=_job_dir(job_id), prefix=".worker-") as folder:
        result_path = Path(folder) / "result.json"
        worker = subprocess.run(
            [sys.executable, "-m", "njit_auditor.web_audit_worker", str(result_path.resolve())],
            input=json.dumps(vars(job)).encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "NJIT_AUDITOR_WEB_RUNTIME_DIR": str(RUNTIME_DIR.resolve()),
                 "NJIT_AUDITOR_WEB_MAX_UPLOAD_MB": str(MAX_UPLOAD_MB)},
            check=False,
        )
        if worker.returncode:
            _logger.error("PDF audit worker exited with status %d", worker.returncode)
            raise RuntimeError("PDF audit worker terminated")
        completed = JobState(**decode(json.loads(result_path.read_bytes())))
    if completed.job_id != job_id or completed.state not in {"complete", "failed"}:
        raise ValueError("Invalid PDF audit worker result")
    _set_job(completed)
    _analytics_signal("completed" if completed.state == "complete" else "failed")


def _execute_audit_task(job_id: str) -> None:
    job = _get_job(job_id)
    if job is None:
        return

    _analytics_signal("start")
    running = replace(job, state="running")
    _set_job(running)
    # Readers keep the published running state while the worker prepares the result.
    job = replace(running)

    jdir = _job_dir(job_id)
    upload_path = _job_pdf_path(jdir)

    try:
        result = run_audit_for_uploaded_file(
            upload_path,
            max_size_bytes=MAX_UPLOAD_BYTES,
            work_dir=jdir,
            isolate_check_failures=True,
        )
        findings = result.findings
        job.failed_check_count = len(result.failed_checks)
        job.text_layer_quality = classify_pdf_text_layer(upload_path)
    except (UploadValidationError, AuditError) as exc:
        # Parsing errors can include the temporary upload path or PDF content.
        _set_job(replace(
            running,
            state="failed",
            error_message="Could not read this PDF. Check that it is a valid PDF and try again.",
            finished_at=datetime.now(timezone.utc).isoformat(),
        ))
        _logger.warning(
            "Audit input could not be read (%s at %s).",
            type(exc).__name__, _exception_location(exc),
        )
        _analytics_signal("failed")
        return

    pdf_page_sizes: list[tuple[float, float]] = []
    if result.audit_type == "pdf":
        try:
            pdf_page_sizes = get_pdf_page_sizes(upload_path)
        except Exception:  # noqa: BLE001
            pdf_page_sizes = []
    job.pdf_page_sizes = pdf_page_sizes
    job.pdf_page_count = len(pdf_page_sizes)

    metadata: dict[str, str] = {
        "input_file_name": job.file_name,
        "audit_type": result.audit_type,
        "job_id": job_id,
        "input_file_path": str(upload_path),
    }
    if job.failed_check_count:
        metadata[FAILED_CHECK_COUNT_KEY] = str(job.failed_check_count)

    export_metadata = _web_export_metadata(metadata)
    export_findings = _web_export_findings(findings)

    # Write JSON report (web exports use basename-only paths, source labels/refs redacted)
    json_report_path = jdir / "report.json"
    payload = build_audit_report(export_findings, export_metadata)
    # Sanitize before writing: replace raw messages embedding label/ref names with
    # generic privacy-safe descriptions for source (TeX) audits.
    web_payload = sanitize_report_for_web_export(payload)
    json_report_path.write_text(json.dumps(web_payload, indent=2), encoding="utf-8", newline="\n")

    # Write Markdown report using sanitized findings so label/ref names do not
    # appear in the downloaded .md or in the in-page preview.
    md_report_path = jdir / "report.md"
    write_markdown_report(export_findings, export_metadata, md_report_path)

    view = build_report_view(web_payload, pdf_page_sizes=pdf_page_sizes)
    view_dict = report_view_to_dict(view)
    raw_findings = web_payload.get("findings", [])
    if not isinstance(raw_findings, list):
        raw_findings = []

    margin_observations: dict[int, list[dict[str, Any]]] = {}
    for raw_finding in raw_findings:
        if isinstance(raw_finding, dict) and raw_finding.get("rule_id") == "P011":
            detail = raw_finding.get("details", {})
            page = raw_finding.get("page")
            if isinstance(detail, dict) and isinstance(page, int):
                margin_observations.setdefault(page, []).append(detail)
    serialized = []
    for fv in view_dict.get("findings", []):
        raw_details: dict[str, Any] = {}
        raw_index = parse_finding_id(str(fv.get("finding_id", "")))
        if (
            raw_index is not None
            and raw_index < len(raw_findings)
            and isinstance(raw_findings[raw_index], dict)
        ):
            details = raw_findings[raw_index].get("details", {})
            if isinstance(details, dict):
                raw_details = {str(k): v for k, v in details.items()}
        if fv.get("rule_id") == "P011" and fv.get("page") in margin_observations:
            raw_details = {**raw_details, "_margin_observations": margin_observations[fv["page"]]}
        public_ref = _public_rule_reference_id(
            str(fv.get("rule_id", "")),
            issue_type=str(fv.get("issue_type", "")),
            source_q_rule_id=str(raw_details.get("source_q_rule_id", "")),
            details=raw_details,
        )
        serialized.append(
            {
                "rule_id": fv["rule_id"],
                "public_rule_reference_id": public_ref,
                "severity": fv["severity"],
            "page": fv["page"],
            "finding_id": fv.get("finding_id", ""),
            "problem_number": fv.get("problem_number", 0),
            "problem_anchor": fv.get("problem_anchor", ""),
            "issue_type": fv["issue_type"],
            "category": fv["category"],
            "polished_comment": fv["polished_comment"],
            "suggested_fix": fv.get("suggested_fix", ""),
            "triage_tier": fv.get("triage_tier", ""),
            "confidence": fv.get("confidence", ""),
            "confidence_level": fv.get("confidence_level", ""),
            "confidence_label": fv.get("confidence_label", ""),
            "confidence_css_class": fv.get("confidence_css_class", ""),
            "source_file": fv.get("source_file", ""),
            "source_line": fv.get("source_line", ""),
            "location_label": fv.get("location_label", ""),
            "page_display_label": fv.get("page_display_label", ""),
            "page_action_suffix": fv.get("page_action_suffix", ""),
            "bbox": fv.get("bbox"),
            "action_kind": fv.get("action_kind", ""),
            "action_label": fv.get("action_label", ""),
            "has_highlight": fv.get("has_highlight", False),
            "no_highlight_reason": fv.get("no_highlight_reason", ""),
            "detailed_explanation": fv.get("detailed_explanation", ""),
            "issue_type_label": fv.get("issue_type_label", ""),
                "issue_type_explanation": fv.get("issue_type_explanation", ""),
                **_card_fields(fv, raw_details),
            }
        )

    grouped_rows = [
        {
            "rule_id": rs["rule_id"],
            "count": rs["count"],
            "category": rs["category"],
            "top_issue_types": "",
        }
        for rs in view_dict.get("rule_summaries", [])
    ]

    md_preview = md_report_path.read_text(encoding="utf-8")[:6000]

    job.audit_type = result.audit_type
    job.finding_count = view.total_findings
    job.warn_count = int(view.counts_by_severity.get("WARNING", 0))
    job.fail_count = int(view.counts_by_severity.get("FAIL", 0))
    job.findings = serialized
    job.manuscript_page_labels = _manuscript_page_labels(export_findings)
    (jdir / "report.txt").write_text(
        render_student_report_text(
            serialized,
            file_name=job.file_name,
            manuscript_page_labels=job.manuscript_page_labels,
            failed_check_count=job.failed_check_count,
        ),
        encoding="utf-8",
        newline="\n",
    )
    job.grouped_summary = grouped_rows
    job.report_view = view_dict
    job.md_preview = md_preview
    job.finished_at = datetime.now(timezone.utc).isoformat()
    job.state = "complete"
    _set_job(job)
    _analytics_signal("completed")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/healthz")
async def healthz() -> JSONResponse:
    """Lightweight liveness probe: no job lookup, no filesystem scan, no I/O."""
    return JSONResponse({"ok": True, "app": "njit-thesis-auditor", "status": "healthy"})


@app.get("/version")
async def version() -> JSONResponse:
    """Safe deployment metadata: no local paths, env vars, or upload content."""
    return JSONResponse(
        {
            "app": "njit-thesis-auditor",
            "commit": _GIT_COMMIT,
            "branch": _GIT_BRANCH,
            "process_start_time": _PROCESS_START_TIME.isoformat(),
            "python_version": platform.python_version(),
            "environment": ENVIRONMENT_NAME,
        }
    )


@app.get("/", response_class=HTMLResponse, response_model=None)
async def index(
    request: Request, error: str = "", error_status: int = 400
) -> HTMLResponse | RedirectResponse:
    if getattr(request.app.state, "offline_mode", False) and not request.query_params:
        with _jobs_lock:
            active = next(
                (job.job_id for job in reversed(list(_jobs.values()))
                 if job.state in {"pending", "running"}), None
            )
        if active is not None:
            return RedirectResponse(url=f"/audits/{active}", status_code=303)
    return _render(
        request,
        "index.html",
        {"error": error, "max_upload_mb": MAX_UPLOAD_MB},
        status_code=(413 if error_status == 413 else 400) if error else 200,
    )


@app.post("/audits", response_model=None)
async def submit_audit(
    request: Request,
    background_tasks: BackgroundTasks,
) -> RedirectResponse | HTMLResponse:
    from njit_auditor.admin_feedback import reviewer_session, workspace_enabled

    if workspace_enabled(request) and reviewer_session(request):
        return RedirectResponse("/reviewer/workspace#upload", 303,
                                headers={"Cache-Control": "no-store"})
    try:
        analytics_web.submission_attempt(request.app, "upload")
    except Exception:  # noqa: BLE001
        pass
    # Reject old clients explicitly, even when they also attach a valid file.
    # Inspect all values so duplicate legacy fields cannot bypass the policy.
    async with request.form() as form:
        file = form.get("file")
        if any(
            str(value).strip()
            for key, value in form.multi_items()
            if key.lower() in {"pdf_url", "document_url", "doc_url", "url"}
        ) or not isinstance(file, UploadFile):
            return _submission_error(_UPLOAD_REQUIRED_ERROR)
        filename = file.filename or "upload.bin"
        if Path(filename).suffix.lower() != ".pdf":
            return _submission_error(_PDF_ONLY_ERROR)
        content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        return _submission_error(f"File exceeds the {MAX_UPLOAD_MB} MB limit.", status_code=413)

    return _queue_pdf_audit(request, background_tasks, content, filename, source="upload")


@app.post("/sample-audits", response_model=None)
async def submit_sample_audit(
    request: Request, background_tasks: BackgroundTasks,
) -> RedirectResponse:
    """Audit one approved local sample using the ordinary PDF upload pipeline."""
    if getattr(request.app.state, "offline_mode", False):
        return _submission_error("Sample audits are unavailable in offline mode.")

    try:
        analytics_web.submission_attempt(request.app, "approved_sample")
    except Exception:  # noqa: BLE001
        pass
    form = await request.form(max_files=0, max_fields=1, max_part_size=1024)
    fields = form.multi_items()
    if (len(fields) != 1 or fields[0][0] != "sample_id"
            or not isinstance(fields[0][1], str)):
        return _submission_error("Select an approved sample document.")
    sample_id = fields[0][1]
    if sample_id == "synthetic_example":
        from njit_auditor.synthetic_sample import sample_pdf

        content = sample_pdf()
        filename = "synthetic-example.pdf"
    else:
        from njit_auditor.web_samples import read_public_sample

        try:
            info, content = read_public_sample(sample_id, MAX_UPLOAD_BYTES)
        except (FileNotFoundError, ValueError, OSError):
            return _submission_error("Selected sample is unavailable.")
        filename = f"historical-sample-{info.sample_id[-1]}.pdf"

    if len(content) > MAX_UPLOAD_BYTES:
        return _submission_error(f"File exceeds the {MAX_UPLOAD_MB} MB limit.", status_code=413)
    return _queue_pdf_audit(request, background_tasks, content, filename, source="approved_sample")


@app.post("/audits/url", response_model=None)
@app.post("/audits/sample", response_model=None)
async def reject_shortcut_audit() -> RedirectResponse:
    """Keep legacy clients on a refresh-safe error page without creating a job."""
    return _submission_error(_UPLOAD_REQUIRED_ERROR)


@app.get("/sample.pdf")
async def download_synthetic_sample(request: Request) -> Response:
    """Offer a local synthetic file to download and upload; never start an audit."""
    from njit_auditor.synthetic_sample import sample_pdf

    prepared = getattr(request.app.state, "synthetic_sample_pdf", None)
    return Response(
        prepared if prepared is not None else sample_pdf(),
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="synthetic-example.pdf"'},
    )


@app.get("/samples/{sample_id}.pdf", response_model=None)
async def download_historical_sample(sample_id: str) -> FileResponse | JSONResponse:
    """Download one approved historical sample for manual PDF upload."""
    from njit_auditor.web_samples import get_public_sample

    try:
        sample = get_public_sample(sample_id)
    except (FileNotFoundError, ValueError):
        return JSONResponse({"detail": "Sample unavailable."}, status_code=404)
    return FileResponse(
        path=str(sample.abs_path), media_type="application/pdf",
        filename=sample.abs_path.name,
    )


@app.get("/audits/url", response_model=None)
async def get_audits_url_guard() -> RedirectResponse:
    """Redirect accidental GET /audits/url to the upload page.

    A browser issues GET /audits/url when the user navigates back/forward after a
    failed URL-form submission (the POST error response leaves /audits/url in the
    address bar).  Without this guard the path would be matched by the parameterised
    /audits/{job_id} route with job_id="url", producing a confusing "job not found"
    error message.
    """
    return RedirectResponse(url="/", status_code=302)


@app.get("/audits/sample", response_model=None)
async def get_audits_sample_guard() -> RedirectResponse:
    """Redirect accidental GET /audits/sample to the upload page.

    Same route-collision class as get_audits_url_guard above: without this guard,
    GET /audits/sample would be matched by the parameterised /audits/{job_id} route
    with job_id="sample", producing a confusing "job not found" error message.
    """
    return RedirectResponse(url="/", status_code=302)


@app.get("/audits/{job_id}", response_class=HTMLResponse)
async def job_page(request: Request, job_id: str, sort: str = SORT_MODE_DEFAULT) -> HTMLResponse:
    cleanup_expired_jobs()
    job = _get_job(job_id)
    if job is None:
        return _index_notice(request, _expired_job_notice(), status_code=404)

    sort_mode = normalize_sort_mode(sort)
    context = _job_page_context(job, sort_mode=sort_mode)
    from njit_auditor.admin_feedback import (
        _FINDING_MAX_FILES,
        CLASSIFICATIONS,
        MAX_ATTACHMENT_BYTES,
        _general_auth,
        feedback_attachments_allowed,
        list_feedback_for_audit,
    )

    auth, reviewer = _general_auth(request)
    response_private = auth is not None and job.state == "complete"
    if auth is not None and response_private:
        by_finding: dict[str, list[dict[str, Any]]] = {}
        owner_id = auth["admin_id"] if reviewer else None
        allow_attachments = feedback_attachments_allowed(request)
        for record in list_feedback_for_audit(job_id, owner_id=owner_id):
            if not allow_attachments:
                record["attachments"] = []
            if reviewer and not record["attachments"]:
                continue
            by_finding.setdefault(record["finding_ref"], []).append(record)
        context.update(
            finding_feedback_enabled=True,
            finding_feedback_role="Reviewer" if reviewer else "Administrator",
            finding_feedback_csrf=auth["csrf_token"],
            admin_feedback_by_finding=by_finding,
            admin_feedback_classifications=CLASSIFICATIONS,
            feedback_notice=request.query_params.get("feedback") == "saved",
            feedback_max_files=_FINDING_MAX_FILES,
            feedback_max_bytes=MAX_ATTACHMENT_BYTES,
        )
    response = _render(request, "job.html", context)
    if response_private:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/audits/{job_id}/problems/category/{category_slug}", response_class=HTMLResponse)
async def category_problem_page(
    request: Request, job_id: str, category_slug: str
) -> HTMLResponse:
    cleanup_expired_jobs()
    job = _get_job(job_id)
    if job is None:
        return _index_notice(request, _expired_job_notice(), status_code=404)
    if job.state != "complete" or job.audit_type != "pdf":
        return _index_error(
            request,
            "This problem group is not available for that audit.",
            status_code=404,
        )

    matched_category = next(
        (
            category
            for category in _available_job_categories(job)
            if _category_slug(category) == category_slug
        ),
        "",
    )
    if not matched_category:
        return _index_error(
            request,
            "That problem group was not found for this audit.",
            status_code=404,
        )

    matching_findings = [
        finding
        for finding in job.findings
        if str(finding.get("category", "")).strip() == matched_category
    ]
    if not matching_findings:
        return _index_error(
            request,
            "That problem group was not found for this audit.",
            status_code=404,
        )

    override = _single_issue_type_override(matching_findings)
    if override is not None:
        group_title, group_explanation = override
    else:
        group_title = _humanize_cat(matched_category)
        group_explanation = _with_multi_issue_type_note(
            _category_explanation(matched_category), matching_findings
        )
    context = _problem_group_context(
        job=job,
        group_title=group_title,
        group_kind="category",
        group_key=matched_category,
        group_explanation=group_explanation,
        examples=_problem_group_examples(job, findings=matching_findings),
    )
    return _render(request, "problem_group.html", context)


@app.get("/audits/{job_id}/problems/rule/{rule_id}", response_class=HTMLResponse)
async def rule_problem_page(request: Request, job_id: str, rule_id: str) -> HTMLResponse:
    cleanup_expired_jobs()
    job = _get_job(job_id)
    if job is None:
        return _index_notice(request, _expired_job_notice(), status_code=404)
    if job.state != "complete" or job.audit_type != "pdf":
        return _index_error(
            request,
            "This problem group is not available for that audit.",
            status_code=404,
        )

    matching_findings = [
        finding for finding in job.findings if str(finding.get("rule_id", "")).strip() == rule_id
    ]
    if not matching_findings:
        return _index_error(
            request,
            "That problem group was not found for this audit.",
            status_code=404,
        )

    rule = _public_rule_lookup().get(rule_id, {})
    override = _single_issue_type_override(matching_findings, curated_only=True)
    if override is not None:
        group_title, group_explanation = override
    else:
        group_title = str(rule.get("title", "")).strip() or f"Rule {rule_id}"
        group_explanation = _with_multi_issue_type_note(
            _short_rule_explanation(rule), matching_findings
        )
    context = _problem_group_context(
        job=job,
        group_title=group_title,
        group_kind="rule",
        group_key=rule_id,
        group_explanation=group_explanation,
        examples=_problem_group_examples(job, findings=matching_findings),
    )
    return _render(request, "problem_group.html", context)


@app.get("/audits/{job_id}/problems/page/{page_number}", response_class=HTMLResponse)
async def page_problem_page(request: Request, job_id: str, page_number: int) -> HTMLResponse:
    """Show every counted finding on a single physical page together.

    A composite view for pages with several unrelated findings (e.g. a page
    with both a missing page number and an indent inconsistency) -- each
    distinct (rule_id, issue_type) gets a stable numbered marker via
    ``_build_page_legend`` so cards can be told apart without relying on
    color alone. Read-only: does not change what counts as a finding, its
    page, or any other detector output.
    """
    cleanup_expired_jobs()
    job = _get_job(job_id)
    if job is None:
        return _index_notice(request, _expired_job_notice(), status_code=404)
    if job.state != "complete" or job.audit_type != "pdf":
        return _index_error(
            request,
            "This problem group is not available for that audit.",
            status_code=404,
        )

    matching_findings = [
        finding
        for finding in job.findings
        if _coerce_page_number(finding.get("page")) == page_number
    ]
    if not matching_findings:
        return _index_error(
            request,
            "That page was not found for this audit.",
            status_code=404,
        )

    examples = _problem_group_examples(job, findings=matching_findings)
    legend = _build_page_legend(examples)
    rule_ids = sorted({str(ex.get("rule_id", "")).strip() for ex in examples if ex.get("rule_id")})
    group_explanation = (
        f"Every counted problem finding on page {page_number}, shown together "
        f"so you can review them in one pass instead of jumping between "
        f"{'a single rule' if len(rule_ids) == 1 else f'{len(rule_ids)} different rules'}."
    )
    context = _problem_group_context(
        job=job,
        group_title=f"Page {page_number}",
        group_kind="page",
        group_key=str(page_number),
        group_explanation=group_explanation,
        examples=examples,
    )
    context["legend"] = legend
    return _render(request, "problem_group.html", context)


@app.get(
    "/audits/{job_id}/problems/rule/{rule_id}/issue-type/{issue_type_slug}",
    response_class=HTMLResponse,
)
async def issue_type_problem_page(
    request: Request, job_id: str, rule_id: str, issue_type_slug: str
) -> HTMLResponse:
    """Show all findings for a specific (rule_id, issue_type) combination."""
    cleanup_expired_jobs()
    job = _get_job(job_id)
    if job is None:
        return _index_notice(request, _expired_job_notice(), status_code=404)
    if job.state != "complete" or job.audit_type != "pdf":
        return _index_error(
            request,
            "This problem group is not available for that audit.",
            status_code=404,
        )

    issue_type = _issue_type_from_slug(issue_type_slug)
    matching_findings = [
        f
        for f in job.findings
        if str(f.get("rule_id", "")).strip() == rule_id
        and str(f.get("issue_type", "")).strip() == issue_type
    ]
    if not matching_findings:
        return _index_error(
            request,
            "That problem group was not found for this audit.",
            status_code=404,
        )

    group_title = issue_type_title(rule_id, issue_type)
    group_explanation = explain_issue_type(rule_id, issue_type)
    context = _problem_group_context(
        job=job,
        group_title=group_title,
        group_kind="issue_type",
        group_key=issue_type,
        group_explanation=group_explanation,
        examples=_problem_group_examples(job, findings=matching_findings),
    )
    return _render(request, "problem_group.html", context)


@app.get("/audits/{job_id}/status")
async def job_status(job_id: str) -> JSONResponse:
    job = _get_job(job_id)
    if job is None:
        return JSONResponse({"error": "job not found"}, status_code=404)
    return JSONResponse(job.to_status_dict())


@app.get("/audits/{job_id}/download/json", response_model=None)
async def download_json(job_id: str) -> FileResponse | JSONResponse:
    job = _get_job(job_id)
    if job is None or job.state != "complete":
        return JSONResponse({"error": "report not available"}, status_code=404)
    report_path = _job_dir(job_id) / "report.json"
    if not _is_under_runtime(report_path) or not report_path.exists():
        return JSONResponse({"error": "report file missing"}, status_code=404)
    return FileResponse(
        path=str(report_path),
        media_type="application/json",
        filename=f"audit_{job_id[:8]}.json",
    )


@app.get("/audits/{job_id}/download/markdown", response_model=None)
async def download_markdown(job_id: str) -> FileResponse | JSONResponse:
    job = _get_job(job_id)
    if job is None or job.state != "complete":
        return JSONResponse({"error": "report not available"}, status_code=404)
    report_path = _job_dir(job_id) / "report.md"
    if not _is_under_runtime(report_path) or not report_path.exists():
        return JSONResponse({"error": "report file missing"}, status_code=404)
    return FileResponse(
        path=str(report_path),
        media_type="text/markdown",
        filename=f"audit_{job_id[:8]}.md",
    )


@app.get("/audits/{job_id}/download/text", response_model=None)
async def download_text(job_id: str) -> FileResponse | JSONResponse:
    job = _get_job(job_id)
    if job is None or job.state != "complete":
        return JSONResponse({"error": "report not available"}, status_code=404)
    report_path = _job_dir(job_id) / "report.txt"
    if not _is_under_runtime(report_path) or not report_path.exists():
        return JSONResponse({"error": "report file missing"}, status_code=404)
    return FileResponse(
        path=str(report_path),
        media_type="text/plain; charset=utf-8",
        filename=f"thesis_audit_report_{job_id[:8]}.txt",
    )


def _release_pdf_response(job_id: str) -> None:
    with _jobs_lock:
        count = _export_leases[job_id] - 1
        if count:
            _export_leases[job_id] = count
        else:
            del _export_leases[job_id]
    if _after_audit_task is not None:
        _after_audit_task(job_id)


class _LeasedPdfResponse(FileResponse):
    """Keep the job's files alive through all streaming and disconnect paths."""

    def __init__(self, original: FileResponse, job_id: str) -> None:
        super().__init__(
            original.path, status_code=original.status_code,
            headers=dict(original.headers), media_type=original.media_type,
        )
        self.job_id = job_id
        self.export_cleanup = original.background

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            # Keep file I/O within the response lifetime even on servers
            # that support delegating a path to their transport.
            extensions = {k: v for k, v in scope.get("extensions", {}).items()
                          if k != "http.response.pathsend"}
            await super().__call__({**scope, "extensions": extensions}, receive, send)
        finally:
            try:
                if self.export_cleanup is not None:
                    await self.export_cleanup()
            finally:
                _release_pdf_response(self.job_id)


async def _dispatch_pdf_export(
    request: Request, job_id: str, kind: str, params: dict[str, Any],
) -> FileResponse | HTMLResponse:
    cleanup_expired_jobs()
    with _jobs_lock:
        if job_id not in _jobs:
            return _index_notice(request, _expired_job_notice(), status_code=404)
        _export_leases[job_id] = _export_leases.get(job_id, 0) + 1
    transferred = False
    try:
        manager = getattr(request.app.state, "pdf_export_executor", None)
        if manager is not None:
            response = await manager.response(request, job_id, kind, params)
        elif kind == "student":
            response = _prepare_student_pdf(request, job_id)
        else:
            with _student_pdf_lock(job_id):
                if kind == "comments":
                    response = _prepare_comments_pdf(request, job_id)
                elif kind == "highlighted":
                    response = _prepare_highlighted_pdf(request, job_id, **params)
                else:
                    response = _prepare_highlighted_page_pdf(request, job_id, **params)
        if isinstance(response, FileResponse):
            leased = _LeasedPdfResponse(response, job_id)
            transferred = True
            return leased
        return response
    finally:
        if not transferred:
            _release_pdf_response(job_id)


@app.get("/audits/{job_id}/download/student-report.pdf", response_model=None)
async def download_student_pdf_report(request: Request, job_id: str) -> FileResponse | HTMLResponse:
    return await _dispatch_pdf_export(request, job_id, "student", {})


def _prepare_student_pdf(
    request: Request, job_id: str, *, output_dir: Path | None = None,
    raw_findings: list[dict[str, Any]] | None = None,
) -> FileResponse | HTMLResponse:
    """Download the complete thesis followed by numbered formatting problems."""
    job = _get_job(job_id)
    if job is None or job.state != "complete":
        return _index_notice(request, _expired_job_notice(), status_code=404)
    if job.audit_type != "pdf":
        return _index_notice(
            request, "The complete PDF report is only available for PDF audits.", status_code=404
        )
    jdir = _job_dir(job_id)
    source = _job_pdf_path(jdir)
    if not _is_deletable_workspace(jdir) or is_link_or_junction(source) or not source.is_file():
        return _index_notice(request, _expired_job_notice(), status_code=404)
    jdir = output_dir or jdir
    if not _is_under_runtime(jdir):
        return _index_notice(request, _expired_job_notice(), status_code=404)
    try:
        output = _prepare_combined_cache(job, source, jdir, raw_findings)
    except Exception as exc:  # noqa: BLE001
        # Paths, job IDs, and input-derived text can occur in exception messages.
        _logger.warning("Combined student PDF generation failed (%s).", type(exc).__name__)
        return _pdf_export_failure_notice(
            request,
            "The complete PDF report could not be prepared. Please try again.",
            job_id,
            status_code=500,
        )
    safe_name = sanitize_upload_filename(job.file_name or "thesis.pdf")
    download_name = f"{Path(safe_name).stem}_NJIT_Formatting_Audit.pdf"
    return FileResponse(path=str(output), media_type="application/pdf", filename=download_name)


def _prepare_combined_cache(
    job: JobState, source: Path, jdir: Path, raw_findings: list[dict[str, Any]] | None,
) -> Path:
    raw = _report_json_findings_for_highlight(job) if raw_findings is None else raw_findings
    inputs = [
        "combined-layout-v2",
        job.findings, raw, job.file_name, job.manuscript_page_labels, job.failed_check_count,
    ]
    with _student_pdf_lock(job.job_id):
        signature = pdf_signature(source, inputs)
        output = jdir / f"student-report-{signature}.pdf"
        stamp = output.with_suffix(".sha256")
        metadata_path = jdir / "student-report-metadata.json"
        if not all(_is_under_runtime(path) for path in (output, stamp, metadata_path)):
            raise ValueError("Invalid export path")
        try:
            if _valid_export_stamp(output, stamp, signature):
                return output
        except (OSError, ValueError):
            pass
        boxes_by_problem: dict[int, list[HighlightBox]] = {}
        other_pages_by_problem: dict[int, dict[int, list[HighlightBox]]] = {}
        for finding in job.findings:
            number = int(finding.get("problem_number") or 0)
            page = _coerce_page_number(finding.get("page"))
            if not number or page is None:
                continue
            rule = str(finding.get("rule_id", ""))
            raw_index = parse_finding_id(str(finding.get("finding_id", "")))
            if rule == "P011":
                matched = [
                    f
                    for f in raw
                    if _coerce_page_number(f.get("page")) == page
                    and str(f.get("rule_id", "")) == rule
                ]
            elif raw_index is not None and raw_index < len(raw):
                matched = [raw[raw_index]]
            else:
                matched = [
                    f
                    for f in raw
                    if _coerce_page_number(f.get("page")) == page
                    and str(f.get("rule_id", "")) == rule
                    and _finding_issue_type(f) == str(finding.get("issue_type", ""))
                ][:1]
            page_boxes = _highlight_boxes_by_page(matched)
            boxes_by_problem[number] = page_boxes.pop(page, [])
            if page_boxes:
                other_pages_by_problem[number] = page_boxes
        with tempfile.TemporaryDirectory(prefix=".pdf-combined-", dir=jdir) as name:
            stage = Path(name)
            generated = stage / "report.pdf"
            result = build_combined_student_pdf_report(
                source, generated, job.findings, boxes_by_problem=boxes_by_problem,
                other_pages_by_problem=other_pages_by_problem,
                file_name=job.file_name,
                manuscript_page_labels=job.manuscript_page_labels,
                failed_check_count=job.failed_check_count,
            )
            if (
                not complete_pdf(generated, pages=result.thesis_pages + result.report_pages)
                or pdf_signature(source, inputs) != signature
            ):
                raise ValueError("Invalid or stale export")
            metadata = stage / "metadata.json"
            metadata.write_text(json.dumps(asdict(result), indent=2), encoding="utf-8")
            signature_file = stage / "signature"
            signature_file.write_text(f"{signature} {file_digest(generated)}", encoding="ascii")
            # A sidecar failure leaves every previously published PDF intact.
            os.replace(metadata, metadata_path)
            os.replace(signature_file, stamp)
            os.replace(generated, output)
            return output


def _valid_export_stamp(output: Path, stamp: Path, signature: str) -> bool:
    if output.is_symlink() or stamp.is_symlink() or not output.is_file() or not stamp.is_file():
        return False
    return stamp.read_text(encoding="ascii") == f"{signature} {file_digest(output)}"


def _inline_pdf_disposition(file_name: str) -> str:
    """Supply a safe ASCII fallback and a UTF-8 display basename."""
    name = upload_display_name(file_name)
    fallback = sanitize_upload_filename(name, default_ext=".pdf")
    value = f'inline; filename="{fallback}"'
    if name != fallback:
        value += f"; filename*=UTF-8''{urllib.parse.quote(name, safe='')}"
    return value


@app.get("/audits/{job_id}/pdf", response_model=None)
async def serve_job_pdf(job_id: str) -> FileResponse | JSONResponse:
    """Serve the uploaded PDF inline (not as a forced download) for the embedded viewer."""
    job = _get_job(job_id)
    if job is None or job.state != "complete":
        return JSONResponse({"error": "not available"}, status_code=404)
    if job.audit_type != "pdf":
        return JSONResponse({"error": "not a PDF audit"}, status_code=404)
    pdf_path = _job_pdf_path(_job_dir(job_id))
    if not _is_under_runtime(pdf_path) or not pdf_path.exists():
        return JSONResponse({"error": "PDF not found"}, status_code=404)
    return FileResponse(
        path=str(pdf_path),
        media_type="application/pdf",
        headers={"Content-Disposition": _inline_pdf_disposition(job.file_name)},
    )


def _coerce_bbox(raw: Any) -> tuple[float, float, float, float] | None:
    """Coerce a stored finding bbox value into a 4-tuple of floats, if drawable."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        box = (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
    except (TypeError, ValueError):
        return None
    return box if is_drawable_bbox(box) else None


def _bbox_from_finding_entry(
    finding: Mapping[str, Any],
) -> tuple[float, float, float, float] | None:
    """Return a drawable bbox from a serialized finding's bbox or details rect."""
    bbox = _coerce_bbox(finding.get("bbox"))
    if bbox is not None:
        return bbox
    details = finding.get("details", {})
    if not isinstance(details, Mapping):
        return None
    for key in ("bbox", "rect"):
        raw = str(details.get(key, "")).strip()
        if not raw:
            continue
        parts = [part.strip() for part in raw.split(",")]
        if len(parts) != 4:
            continue
        try:
            box = (float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3]))
        except ValueError:
            continue
        if is_drawable_bbox(box):
            return box
    return None


def _finding_issue_type(finding: Mapping[str, Any]) -> str:
    issue_type = str(finding.get("issue_type", "")).strip()
    if issue_type:
        return issue_type
    details = finding.get("details", {})
    if isinstance(details, Mapping):
        return str(details.get("issue_type", "")).strip()
    return ""


def _report_json_findings_for_highlight(job: JobState) -> list[dict[str, Any]]:
    """Load raw audit findings for highlight box extraction."""
    jdir = _job_dir(job.job_id)
    json_path = jdir / "report.json"
    if (
        not _is_deletable_workspace(jdir) or is_link_or_junction(json_path)
        or not json_path.is_file()
    ):
        return job.findings
    try:
        payload = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return job.findings
    raw_findings = payload.get("findings", []) if isinstance(payload, dict) else None
    if not isinstance(raw_findings, list):
        return job.findings
    enriched: list[dict[str, Any]] = []
    for finding in raw_findings:
        if not isinstance(finding, Mapping):
            continue
        entry = dict(finding)
        bbox = _bbox_from_finding_entry(entry)
        if bbox is not None:
            entry["bbox"] = bbox
        entry["issue_type"] = _finding_issue_type(entry)
        enriched.append(entry)
    return enriched or job.findings


def _matching_findings_for_highlight(
    job: JobState,
    *,
    page: int | None,
    rule_id: str,
    issue_type: str,
    finding_id: str = "",
    finding_index: int | None = None,
    raw_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return job findings matching the highlight request's filters.

    ``finding_id`` (preferred) resolves by a stable per-audit id -- exact and
    unambiguous, immune to sort/grouping order. ``finding_index`` is a legacy
    fallback for old links: a stale/out-of-range id or index still falls
    through to the page/rule/issue_type filter below rather than 404ing.
    """
    source_findings = (
        _report_json_findings_for_highlight(job) if raw_findings is None else raw_findings
    )
    if finding_id:
        raw_index = parse_finding_id(finding_id)
        if raw_index is not None and 0 <= raw_index < len(source_findings):
            return [source_findings[raw_index]]
    if finding_index is not None and 0 <= finding_index < len(job.findings):
        visible = job.findings[finding_index]
        page_no = _coerce_page_number(visible.get("page"))
        rule = str(visible.get("rule_id", "")).strip()
        issue = str(visible.get("issue_type", "")).strip()
        matches = source_findings
        if page_no is not None:
            matches = [f for f in matches if _coerce_page_number(f.get("page")) == page_no]
        if rule:
            matches = [f for f in matches if str(f.get("rule_id", "")) == rule]
        if issue:
            matches = [f for f in matches if _finding_issue_type(f) == issue]
        return matches

    matches = source_findings
    if page is not None:
        matches = [f for f in matches if _coerce_page_number(f.get("page")) == page]
    if rule_id:
        matches = [f for f in matches if str(f.get("rule_id", "")) == rule_id]
    if issue_type:
        matches = [f for f in matches if _finding_issue_type(f) == issue_type]
    return matches


def _highlight_boxes_by_page(
    findings: list[dict[str, Any]],
) -> dict[int, list[HighlightBox]]:
    """Group parsed bounding boxes by 1-based page number across matched findings."""
    boxes_by_page: dict[int, list[HighlightBox]] = {}
    for finding in findings:
        page = _coerce_page_number(finding.get("page"))
        if page is None:
            continue
        details_raw = finding.get("details", {})
        details = (
            {str(k): str(v) for k, v in details_raw.items()}
            if isinstance(details_raw, Mapping)
            else {}
        )
        rule_id = str(finding.get("rule_id", ""))
        issue_type = _finding_issue_type(finding)
        parsed_boxes = parse_highlight_bboxes_from_details(
            details,
            rule_id=rule_id,
            issue_type=issue_type,
        )
        boxes: list[HighlightBox] = [
            box if isinstance(box, HighlightBox) else HighlightBox.from_tuple(box)
            for box in parsed_boxes
        ]
        if not boxes and not details.get("title_case_changes"):
            bbox = _bbox_from_finding_entry(finding)
            if bbox is not None:
                boxes = [HighlightBox.from_tuple(bbox)]
        for box in boxes:
            boxes_by_page.setdefault(page, []).append(box)
        if rule_id == "P087" and issue_type == "toc_generic_title_repeated":
            for item in details.get("continuation_page_bboxes", "").split("|"):
                page_text, _, coords = item.partition(":")
                target_page = _coerce_page_number(page_text)
                if target_page is None or target_page <= page:
                    continue
                for target in parse_highlight_bboxes_from_details({"bbox": coords}):
                    boxes_by_page.setdefault(target_page, []).append(
                        HighlightBox.from_tuple(target)
                    )
        if rule_id == "P062" and issue_type == P062_ISSUE:
            preceding_page = _coerce_page_number(details.get("preceding_entry_page"))
            following_page = _coerce_page_number(details.get("following_entry_page"))
            if following_page == page and preceding_page is not None and 0 < preceding_page < page:
                preceding_boxes = parse_highlight_bboxes_from_details({
                    "bbox": details.get("preceding_entry_bbox", ""),
                })
                for target in preceding_boxes:
                    boxes_by_page.setdefault(preceding_page, []).append(
                        HighlightBox.from_tuple(target)
                    )
    return boxes_by_page


def _highlight_geometry_key(boxes: list[HighlightBox]) -> list[list[float | str]]:
    return [[*box, box.kind] for box in boxes]


@app.get("/audits/{job_id}/download/comments.pdf", response_model=None)
async def download_comments_pdf(request: Request, job_id: str) -> FileResponse | HTMLResponse:
    return await _dispatch_pdf_export(request, job_id, "comments", {})


def _prepare_comments_pdf(
    request: Request, job_id: str, *, output_dir: Path | None = None,
    raw_findings: list[dict[str, Any]] | None = None,
) -> FileResponse | HTMLResponse:
    """Build comments from the same student findings in either export process."""
    job = _get_job(job_id)
    if job is None or job.state != "complete" or job.audit_type != "pdf":
        return _index_notice(request, _expired_job_notice(), status_code=404)
    jdir = _job_dir(job_id)
    if not _is_deletable_workspace(jdir):
        return _index_notice(request, _expired_job_notice(), status_code=404)
    destination = output_dir or jdir
    if not _is_under_runtime(destination):
        return _index_notice(request, _expired_job_notice(), status_code=404)
    findings = deepcopy(job.findings)
    labels = job.manuscript_page_labels.copy()
    failed_check_count = job.failed_check_count
    inputs = [findings, labels, failed_check_count]

    def render(path: Path) -> bool:
        build_comments_pdf_report(
            path, findings, manuscript_page_labels=labels, failed_check_count=failed_check_count,
        )
        return True

    try:
        path = _prepare_pdf_cache(destination, "comments", inputs, render)
        if path is None:
            raise ValueError("Invalid comments export")
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Comments PDF generation failed (%s).", type(exc).__name__)
        return _pdf_export_failure_notice(
            request,
            "The Comments PDF could not be prepared. Please try again.",
            job_id,
            status_code=500,
        )
    return FileResponse(path, media_type="application/pdf", filename="NJIT_Comments.pdf")


def _prepare_pdf_cache(
    jdir: Path, filename_prefix: str, inputs: object, render: Callable[[Path], bool],
    *, source: Path | None = None, pages: int | None = None,
) -> Path | None:
    signature = pdf_signature(source, inputs)
    output = jdir / f"{filename_prefix}-{signature}.pdf"
    stamp = output.with_suffix(".sha256")
    if not _is_under_runtime(output) or not _is_under_runtime(stamp):
        return None
    try:
        if _valid_export_stamp(output, stamp, signature):
            return output
    except (OSError, ValueError):
        pass
    with tempfile.TemporaryDirectory(prefix=".pdf-export-", dir=output.parent) as name:
        stage = Path(name)
        generated = stage / "output.pdf"
        if (
            not render(generated)
            or not complete_pdf(generated, pages=pages)
            or pdf_signature(source, inputs) != signature
        ):
            return None
        signature_file = stage / "signature"
        signature_file.write_text(f"{signature} {file_digest(generated)}", encoding="ascii")
        os.replace(signature_file, stamp)
        os.replace(generated, output)
    return output


def _prepare_highlight_cache(
    jdir: Path, source: Path, kind: str, geometry: object,
    render: Callable[[Path], bool], *, pages: int | None = None,
) -> Path | None:
    return _prepare_pdf_cache(
        jdir, f"highlighted-{kind}", [kind, geometry], render, source=source, pages=pages
    )


@app.get("/audits/{job_id}/pdf/highlighted", response_model=None)
async def serve_job_pdf_highlighted(
    request: Request,
    job_id: str,
    page: int | None = None,
    rule_id: str = "",
    issue_type: str = "",
    finding_id: str = "",
    finding_index: int | None = None,
) -> FileResponse | HTMLResponse:
    return await _dispatch_pdf_export(request, job_id, "highlighted", {
        "page": page, "rule_id": rule_id.strip(), "issue_type": issue_type.strip(),
        "finding_id": finding_id.strip(), "finding_index": finding_index,
    })


def _prepare_highlighted_pdf(
    request: Request,
    job_id: str,
    page: int | None = None,
    rule_id: str = "",
    issue_type: str = "",
    finding_id: str = "",
    finding_index: int | None = None,
    *,
    output_dir: Path | None = None,
    raw_findings: list[dict[str, Any]] | None = None,
) -> FileResponse | HTMLResponse:
    """Serve the uploaded PDF inline with a highlight for a specific finding.

    Falls back to the plain (unhighlighted) PDF when the matched finding(s)
    carry no bounding-box coordinates. The original uploaded PDF is never
    modified -- highlights are always drawn on a separate generated copy.

    Errors return an HTML notice, never JSON: mobile browsers (notably
    iPhone Safari) download or display a bare JSON error payload instead of
    following/rendering it inline, which broke this student-facing route in
    production.
    """
    job = _get_job(job_id)
    if job is None or job.state != "complete":
        return _index_notice(request, _expired_job_notice(), status_code=404)
    if job.audit_type != "pdf":
        return _index_notice(
            request, "This highlighted PDF is only available for PDF audits.", status_code=404
        )

    jdir = _job_dir(job_id)
    pdf_path = _job_pdf_path(jdir)
    if not _is_deletable_workspace(jdir) or is_link_or_junction(pdf_path) or not pdf_path.is_file():
        return _index_notice(request, _expired_job_notice(), status_code=404)
    jdir = output_dir or jdir
    if not _is_under_runtime(jdir):
        return _index_notice(request, _expired_job_notice(), status_code=404)

    headers = {
        "Content-Disposition": _inline_pdf_disposition(job.file_name)
    }
    plain_response = FileResponse(
        path=str(pdf_path), media_type="application/pdf", headers=headers
    )

    # Highlight generation is a best-effort enhancement layered on top of the
    # always-available plain PDF: any unexpected failure below (bad query
    # params, an unanticipated PDF-geometry edge case, a filesystem race,
    # etc.) must fall back to the plain inline PDF rather than ever surface
    # as a 500 to the browser.
    try:
        matches = _matching_findings_for_highlight(
            job,
            page=page,
            rule_id=rule_id.strip(),
            issue_type=issue_type.strip(),
            finding_id=finding_id.strip(),
            finding_index=finding_index,
            raw_findings=raw_findings,
        )
        boxes_by_page = _highlight_boxes_by_page(matches)
        if not boxes_by_page:
            return plain_response

        geometry = {key: _highlight_geometry_key(boxes) for key, boxes in boxes_by_page.items()}
        cache_path = _prepare_highlight_cache(
            jdir, pdf_path, "document", geometry,
            lambda target: build_highlighted_pdf(pdf_path, target, boxes_by_page).has_highlight,
            pages=job.pdf_page_count or None,
        )
        if cache_path is None:
            return plain_response

        return FileResponse(path=str(cache_path), media_type="application/pdf", headers=headers)
    except Exception as exc:  # noqa: BLE001
        _logger.warning(
            "Highlighted PDF generation failed (%s); falling back to plain PDF.",
            type(exc).__name__,
        )
        return plain_response


@app.get("/audits/{job_id}/highlighted-page.pdf", response_model=None)
async def serve_job_highlighted_page_pdf(
    request: Request,
    job_id: str,
    page: int | None = None,
    rule_id: str = "",
    issue_type: str = "",
    finding_id: str = "",
    finding_index: int | None = None,
) -> FileResponse | HTMLResponse:
    return await _dispatch_pdf_export(request, job_id, "page", {
        "page": page, "rule_id": rule_id.strip(), "issue_type": issue_type.strip(),
        "finding_id": finding_id.strip(), "finding_index": finding_index,
    })


def _prepare_highlighted_page_pdf(
    request: Request,
    job_id: str,
    page: int | None = None,
    rule_id: str = "",
    issue_type: str = "",
    finding_id: str = "",
    finding_index: int | None = None,
    *,
    output_dir: Path | None = None,
    raw_findings: list[dict[str, Any]] | None = None,
) -> FileResponse | HTMLResponse:
    """Serve a one-page highlighted PDF for per-finding report links.

    Errors return an HTML notice, never JSON: mobile browsers (notably
    iPhone Safari) download or display a bare JSON error payload instead of
    following/rendering it inline, which broke this student-facing route in
    production.
    """
    job = _get_job(job_id)
    if job is None or job.state != "complete":
        return _index_notice(request, _expired_job_notice(), status_code=404)
    if job.audit_type != "pdf":
        return _index_notice(
            request, "This PDF page is only available for PDF audits.", status_code=404
        )
    if page is None:
        return _index_notice(
            request, "This PDF page link is missing a page number.", status_code=400
        )

    jdir = _job_dir(job_id)
    pdf_path = _job_pdf_path(jdir)
    if not _is_deletable_workspace(jdir) or is_link_or_junction(pdf_path) or not pdf_path.is_file():
        return _index_notice(request, _expired_job_notice(), status_code=404)
    jdir = output_dir or jdir
    if not _is_under_runtime(jdir):
        return _index_notice(request, _expired_job_notice(), status_code=404)

    headers = {
        "Content-Disposition": 'inline; filename="highlighted-page.pdf"'
    }

    def _extract_plain_single_page() -> FileResponse | HTMLResponse:
        # A transient renderer failure must not poison the highlighted cache.
        try:
            plain = _prepare_highlight_cache(
                jdir, pdf_path, "plain-page", page,
                lambda target: build_single_page_pdf(
                    pdf_path, target, source_page_number=page,
                ), pages=1,
            )
            if plain is not None:
                return FileResponse(path=str(plain), media_type="application/pdf", headers=headers)
        except Exception:
            pass
        return _index_notice(
            request, f"Page {page} could not be extracted from this audit PDF.", status_code=404
        )

    try:
        matches = _matching_findings_for_highlight(
            job,
            page=page,
            rule_id=rule_id.strip(),
            issue_type=issue_type.strip(),
            finding_id=finding_id.strip(),
            finding_index=finding_index,
            raw_findings=raw_findings,
        )
        boxes_by_page = _highlight_boxes_by_page(matches)
        page_boxes = boxes_by_page.get(page) or []

        if not page_boxes:
            return _extract_plain_single_page()
        cache_path = _prepare_highlight_cache(
            jdir, pdf_path, "page", [page, _highlight_geometry_key(page_boxes)],
            lambda target: build_highlighted_single_page_pdf(
                pdf_path, target, source_page_number=page, boxes=page_boxes,
            ).has_highlight, pages=1,
        )
        if cache_path is None:
            # Desktop supervisor distinguishes this retryable fallback from an
            # ordinary page-only export with no available highlight geometry.
            request.state.retry_export = True
            return _extract_plain_single_page()

        return FileResponse(path=str(cache_path), media_type="application/pdf", headers=headers)
    except Exception as exc:  # noqa: BLE001
        request.state.retry_export = True
        _logger.warning(
            "Page-focused highlighted PDF generation failed (%s); "
            "attempting single-page extract.",
            type(exc).__name__,
        )
        return _extract_plain_single_page()


@app.get("/help", response_class=HTMLResponse)
async def help_page(request: Request) -> HTMLResponse:
    return _render(request, "help.html", {})


@app.get("/about", response_class=HTMLResponse)
async def about_page(request: Request) -> HTMLResponse:
    context: dict[str, Any] = {}
    if getattr(request.app.state, "offline_mode", False):
        from njit_auditor.desktop_metadata import desktop_build_info

        info = desktop_build_info()
        context["desktop_version"] = info.get("build_version", info.get("version"))
        context["desktop_commit"] = info.get(
            "commit", _GIT_COMMIT if _GIT_COMMIT != "unknown" else ""
        )
        context["desktop_build_channel"] = "Packaged candidate" if getattr(
            sys, "frozen", False
        ) else "Source checkout"
    return _render(request, "about.html", context)


@app.get("/rules", response_class=HTMLResponse)
async def rules_page(request: Request) -> HTMLResponse:
    catalog = _build_rule_catalog()
    if not catalog["total_student"]:
        recovery = (
            "Quit and replace the app with a complete copy, then try again."
            if getattr(request.app.state, "offline_mode", False)
            else "Please try again later."
        )
        return _index_notice(
            request, f"The Rule Reference is unavailable. {recovery}", status_code=503
        )
    return _render(request, "rules.html", catalog)


# Registered last so the offline application can explicitly omit these web-only routes.
from njit_auditor.admin_feedback import router as admin_feedback_router  # noqa: E402
from njit_auditor.reviewer_workspace import router as reviewer_workspace_router  # noqa: E402

app.include_router(admin_feedback_router)
app.include_router(reviewer_workspace_router)

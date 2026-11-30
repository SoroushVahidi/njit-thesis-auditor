# Reviewer workspace

The workspace extends the existing account and feedback database. Reviewers use
their existing auditor credentials at `/reviewer/login`. Never use NJIT
institutional credentials in this application. Administrators sign in at
`/admin/login` to open **Manage feedback** through the existing dashboard route.

## Retention and access

| Record | Access and retention |
| --- | --- |
| Do not retain this document after processing | Default. The engine reads PDF bytes in memory. The detailed findings appear in the first response. With metadata-only audit history enabled, the workspace stores the audit date, revision, opaque references, skipped-check count, rule and issue identifiers, severity, and PDF page numbers. The feedback-only pilot processes the PDF without creating an audit history record. |
| Save this document to my account | The owner can view and download the PDF, see detailed findings, rerun the current auditor, compare runs, and open associated feedback. |
| Delete a saved document | Removes the PDF, filename, and detailed results from the active database. Metadata and submitted feedback remain. Apply the approved retention schedule to backup copies and volume snapshots. |
| Feedback and replies | The submitting reviewer and authorized administrators can read the original feedback and download authorized support files. Administrators can add private notes. The website gives administrators no route for downloading private documents or detailed workspace audit results. |

The database uses the existing owner-only database directory, foreign keys,
SQLite transactions, and secure deletion. Deployment must protect the database,
rollback journals, backups, volumes, and process memory as appropriate. Configure
TLS termination to preserve the verified HTTPS scheme only from the trusted proxy.
Keep the backend private. Avoid request-body buffering to disk, body logging, and
logging workspace URLs or queries containing reviewer identifiers. Apply an
approved crash-dump, swap, and backup policy to the service host. Use the existing
operational access boundary for anyone who can read files on the host.

## Server-side release gates

The secure workspace requires `NJIT_AUDITOR_REVIEWER_WORKSPACE_ENABLED=1`,
`NJIT_AUDITOR_ADMIN_HTTPS_VERIFIED=1`, an HTTPS request, a private account
database, and a session signing key. Enable it on the POSIX web service after
transport validation and institutional approval. Disable the legacy
`NJIT_AUDITOR_REVIEWER_HTTP_BETA_ENABLED` at cutover. The secure workspace switch
also blocks legacy reviewer login over HTTP. With that switch off, the established
legacy reviewer submission flow continues under its existing configuration.

Each capability flag below uses the prefix `NJIT_AUDITOR_WORKSPACE_` and defaults
to disabled. The workspace switch alone leaves these capabilities disabled.

| Suffix | Effect and prerequisites |
| --- | --- |
| `FEEDBACK_HISTORY` | Reviewer login, My Feedback, document-reference and rule filters, and account progress. |
| `RESPONSES` | Developer explanations and requests, reviewer-visible conversation and reviewer replies. Reviewer access also needs `FEEDBACK_HISTORY`. Administrator authorship needs `ADMIN_MANAGEMENT`. |
| `AUDIT_HISTORY` | Reviewer login and minimized history from future audit runs. Runs can be reopened as metadata. |
| `DOCUMENT_STORAGE` | With `AUDIT_HISTORY`, enables explicitly saved PDFs, detailed records, download, rerun, compare, and delete. |
| `ATTACHMENT_STORAGE` | Allows authorized support files on an otherwise permitted submission or reply. Also controls pre-existing workspace and legacy feedback attachment downloads in secure workspace mode. |
| `ADMIN_MANAGEMENT` | Advanced moderation, private notes, deployment evidence, and export. Requires `NJIT_AUDITOR_ADMIN_ENABLED=1` and an active administrator role. |
| `HISTORICAL_MIGRATION` | Allows the local reconciliation CLI preview and apply commands. Use a separately authorized operator environment. The web service needs no migration flag. |

Reviewer sessions use a secure cookie and a role-specific session key namespace.
Routes check capability, active account, role, and object ownership. Writes also
check request origin and the session CSRF token. Disabled routes block direct
access to existing records, including downloads, comparison views and uploads.

A feedback-only pilot enables `FEEDBACK_HISTORY` and `RESPONSES`. It can accept
text replies and process one-shot PDF audits in memory. An operator can enable
`ADMIN_MANAGEMENT` independently for designated administrators. Leave
`AUDIT_HISTORY`, `DOCUMENT_STORAGE`, `ATTACHMENT_STORAGE` and
`HISTORICAL_MIGRATION` disabled on the web service. Disable proxy buffering to disk
and body logging, and approve crash-dump, swap and backup policies before release.

## Workflow and counts

**My Feedback** shows account-owned website submissions and reviewed historical
items. Historical text may be a reviewed summary when the original cannot be
shared. The progress list filters by reviewer, document reference, rule, dates,
kind, and status. Its JSON export contains filtered progress metadata. Admin
responses and status changes are added to the original item history. Private
notes are visible in the administrative history. A duplicate can point to a
canonical item, and the reviewer can follow its link when both items belong to
their account.

Set a precise request when choosing either status that awaits the reviewer.
Submitting a reply moves an item awaiting the reviewer back to **Under review**.
An implementation requires a version. A verified resolution also requires
evidence for that specific case. Record the deployment separately when known.
The resolution percentage is verified items divided by total submitted receipts. The dashboard shows verified and deployed separately. Duplicate receipts contribute to submissions and follow their canonical case without adding to the verified totals. The unresolved
count excludes verified items, valid findings, duplicates, and items closed with
an explanation. Earlier legacy closures require evidence review before promotion.

## Provisioning and reconciliation

Follow the [deployment procedure](../DEPLOYMENT.md) for release qualification,
preflight, verified backup, and rollback. Use a service-specific environment
that points to the intended private database. Preserve existing reviewer IDs,
password hashes, feedback receipts, and attachment records. An authorized
operator uses the existing `njit-admin create` command to provision a separate
admin role if needed.

On an isolated staging database first, then during an approved cutover, run:

```sh
python -m njit_auditor.reviewer_workspace_migration provision --backup /private/new-backup.sqlite3
export NJIT_AUDITOR_WORKSPACE_HISTORICAL_MIGRATION=1
python -m njit_auditor.reviewer_workspace_migration reconcile /private/reviewed-manifest.json
python -m njit_auditor.reviewer_workspace_migration reconcile /private/reviewed-manifest.json --apply --backup /private/pre-import.sqlite3
unset NJIT_AUDITOR_WORKSPACE_HISTORICAL_MIGRATION
```

Provisioning is additive. It requires a fresh private backup path when the
database exists. Backup creation uses SQLite's snapshot API and verifies
integrity. Keep these backups under the same protections as the database.
Reconciliation previews counts by default. Apply requires a second fresh backup.

A version-1 manifest is a JSON object with `version`, `reviewed: true`,
`reviewer` and `administrator` usernames for existing accounts, and a `records`
array. Each record has a `source` of `email`, `worksheet`, `review`, `ledger`, or
`website` and a stable, opaque `source_key`.

| Mode | Fields and source decisions |
| --- | --- |
| `link` | Use the `target` feedback ID from the workspace for an exact existing receipt. Link multiple confirmed source locators to the same item. |
| `import` | Use `reviewer_safe: true`, `kind`, and `comment` for a distinctly attributable record with reviewed feedback text. Optional fields include `rule`, `document` (opaque reference), `page`, `finding`, `classification`, and `submitted_at` (ISO date). Leave missing fields blank. |
| `pending` | Use `reconciliation_reason` when authorship, exact receipt, or uniqueness is uncertain. Pending source locators and reasons are administrative only. Resolve a pending source by reusing its key with reviewed `link` or `import` data. |

A reviewed row can include `status`, `message`, `implementation`, `deployment`,
`verification`, and `request` as applicable. Use `exact_case_verified: true` only
when the evidence confirms the specific case. The preview and apply paths deduplicate
source keys and matching normalized standalone imports. Existing status history
takes priority over initial historical dispositions. Retain raw email, workbook,
repository evidence, and original attachment material in their approved locations.
Use minimal, reviewer-safe content in an import manifest. Keep the manifest private.

IST or the designated university authority must approve production transport, service
ownership, account and admin access, permitted document and evidence classes, backup
retention, deletion, and incident response. No institutional certification or approval
is implied by the staging implementation.

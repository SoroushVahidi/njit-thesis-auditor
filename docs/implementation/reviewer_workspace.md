# Reviewer workspace

The workspace extends the existing account and feedback database. Reviewers use
their existing auditor credentials at `/reviewer/login`. Never use NJIT
institutional credentials in this application. Administrators sign in at
`/admin/login` to open **Manage feedback** through the existing dashboard route.

## Retention and access

| Record | Access and retention |
| --- | --- |
| Do not retain this document after processing | Default. The engine reads PDF bytes in memory. The detailed findings appear in the first response. The workspace stores the audit date, revision, opaque audit and document references, the count of checks that could not run, rule and issue identifiers, severity, and PDF page numbers. |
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

Only enable `NJIT_AUDITOR_REVIEWER_WORKSPACE_ENABLED=1` on the POSIX web service
after HTTPS validation and release approval, with
`NJIT_AUDITOR_ADMIN_ENABLED=1` and `NJIT_AUDITOR_ADMIN_HTTPS_VERIFIED=1`.
Disable `NJIT_AUDITOR_REVIEWER_HTTP_BETA_ENABLED` on that service at cutover.
The workspace flag also blocks reviewer login over HTTP even if the legacy flag
is present. HTTPS reviewer sessions use a separate secure cookie and session
key namespace. Reviewer sessions check role, account activity, and expiration.
Write actions also check the request origin and session CSRF token.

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
The resolution percentage is verified items divided by total items. The unresolved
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
python -m njit_auditor.reviewer_workspace_migration reconcile /private/reviewed-manifest.json
python -m njit_auditor.reviewer_workspace_migration reconcile /private/reviewed-manifest.json --apply --backup /private/pre-import.sqlite3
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

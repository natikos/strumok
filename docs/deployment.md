# Deployment

## Platform

The app is deployed to [FastAPI Cloud](https://fastapicloud.com). FastAPI Cloud supports FastAPI backend deployments only — it does not host frontends separately.

## Ways to deploy

Production is the only environment; there is no staging. All deploys go
through `.github/workflows/deployment.yml`, which is the only supported path
(nobody runs `fastapi deploy` or migrations from a laptop).

| Way | How | Backup + migrations | When to use |
| --- | --- | --- | --- |
| **Tag release** (normal) | `git tag vX.Y.Z && git push origin vX.Y.Z` on a `main` commit with green CI. Claude Code's `/deploy` picks the version and does this after confirmation. | yes | every regular release |
| **Manual run** | Actions → Deployment → *Run workflow*, `tag` = an existing `v*` tag reachable from `main` | yes | re-run a release whose tag already exists |
| **Rollback** | Same manual run with `rollback` ticked and an older tag | skipped | the new release is broken and the schema is still compatible with the old code (see [operations.md](operations.md#failed-release)) |

**Versions.** The tag is the release version. Before tagging, `version` in
`frontend/package.json` and `backend/pyproject.toml` (and the `strumok` entry in
`backend/uv.lock`) must equal it without the `v`. Land that as a
`chore(deps): set package versions to X.Y.Z` PR first; `/deploy` stops if they
differ. The major version moves only when the head declares a new major release.

Not deploy paths: `ci.yml` (runs on PRs and `main`, deploys nothing),
`db-backup.yml` (backups only), `keep-alive.yml`. Running locally is covered in
[development.md](development.md).

## Frontend Strategy

The Vue.js frontend is served by FastAPI as static files. This means:

- The frontend is built (`bun run build` → `dist/`) and the output is mounted in FastAPI using `StaticFiles`
- A SPA fallback serves `index.html` for all non-API routes
- Both frontend and backend share the same origin, so no CORS configuration is needed and cookie-based auth works seamlessly
- Frontend updates require redeploying the backend

## Deployment Flow

Deployments are triggered automatically via GitHub Actions when a version tag is pushed:

```bash
git tag v1.2.3
git push origin v1.2.3
```

The workflow (`.github/workflows/deployment.yml`) runs these jobs in order, one
release at a time (`production-release` concurrency group, never cancelled):

1. `preflight`: the tag must be `v*` and reachable from `main`; `ci.yml` must
   have succeeded on its commit; `backend/scripts/check_migrations.py
   --allow-behind` (read-only) reads production's revision. Production at a
   revision the tag doesn't know fails the release.
2. `backup`: calls `db-backup.yml` (`release/release-<tag>-<timestamp>.dump.age`
   in the backup bucket), so every release has a fresh pre-migration dump.
3. `migrate` (only if migrations are unapplied): `alembic upgrade head` with
   `PROD_DATABASE_URL`, then re-runs the check. Alembic on Postgres
   applies the whole upgrade in one transaction, so a failed migration leaves
   production at the revision it started from.
4. `deploy`: builds the frontend and runs `uv run fastapi deploy`
   (`.github/actions/deploy`).
5. `smoke`: polls `$APP_ORIGIN/health` for 3 minutes. It proves the app is up
   and reaches Postgres, not which version is running.
6. `release-failed` (only if migrate succeeded and deploy or smoke failed):
   fails the run with a pointer to the runbook. Nothing is redeployed or
   restored automatically: the schema stays at head, and whether the previous
   tag runs on it depends on whether a `# contract:` migration was applied.
   Migrations are **never** downgraded automatically: most downgrades drop
   tables or columns holding ledger data, and `0013` cannot be undone. Restoring
   the release dump is manual, see [operations.md](operations.md#failed-release).

### Migrations

Migrations now run as part of the release; do **not** run them by hand first.
Every migration must stay backward-compatible with the previously deployed
code (add first, remove in a later release), because a failed release leaves the
new schema running under the old code. CI enforces this
(`backend/tests/test_migration_safety.py`, from `0019` on): a migration that
drops, renames or alters something, adds a required column without a server
default, or runs `DROP`/`RENAME` SQL fails the test unless it has a
`# contract: <why>` comment. A marked migration is allowed, but a failed release
that applied it needs manual recovery.

**One-time prod baseline:** `0000` was generated from the models, not from prod.
Diff a `pg_dump --schema-only` of prod against a fresh `alembic upgrade 0000`
schema, fix any drift in a new migration, then `alembic stamp 0000` in prod
(do not run `0000` there). `0001` adds a unique index on
`electricity_rates.effective_from` and fails if prod has duplicates.

You can also trigger a deployment manually from the GitHub Actions UI
(**workflow_dispatch**). It needs a `tag` input. Tick `rollback` to redeploy an
older tag as-is, skipping backup and migrations.

### Required GitHub Secrets

| Secret                 | Description                  |
| ---------------------- | ---------------------------- |
| `FASTAPI_CLOUD_TOKEN`  | FastAPI Cloud deploy token   |
| `FASTAPI_CLOUD_APP_ID` | FastAPI Cloud app identifier |
| `PROD_DATABASE_URL` | Production connection string, the one database secret. Used by the preflight check, the backup, and the `migrate` job. Use the Supabase *session* pooler string (Alembic needs session semantics; the direct host is IPv6-only and runners are IPv4). Prefer storing it in the `production` GitHub environment, restricted to `v*` tags |

The `Cron tick` workflow also needs a **repository** secret `CRON_SECRET` (not
the `production` environment, which is limited to `v*` tags).

### Required GitHub variable and environment

- **Variable `APP_ORIGIN`** (Settings → Secrets and variables → Actions →
  Variables): the public app origin, e.g. `https://example.fastapicloud.dev`.
  `preflight` fails the release when it is empty, so a missing value can't
  turn a good deploy into a failed smoke check.
- **Environment `production`** (Settings → Environments): the `migrate` and
  `deploy` jobs declare it. GitHub creates it unprotected on first use, so
  create it up front, restrict deployment tags to `v*`, and keep
  `PROD_DATABASE_URL` there as an environment secret rather than a
  repository secret.

## Backups

The database is backed up on day 6 and day 11 of each month and before every release by `.github/workflows/db-backup.yml`. Setup, restore, and
the quarterly drill are in [operations.md](operations.md#database-backups).

## Push Reminders

The app scales to zero, so nothing inside it runs on a timer. The
`.github/workflows/cron-tick.yml` workflow calls `POST /internal/cron/tick`
(header `X-Cron-Secret`) at 05:30 and 06:30 UTC, but only on Kyiv days 1, 5, 6
and 16-18, to spare the Hobby compute allowance. Those two times are 08:30 Kyiv
in summer and winter, so one run lands on or after 08:30 whatever the DST
regime (GitHub cron is UTC only); the other is a no-op. The request wakes the
instance and runs the jobs inside it. From 08:30 Kyiv it sends the `opening`
variant on day 1 and the `final` variant on day 5 to every user with an
unsubmitted plot; a run before 08:30 sends nothing, and a late GitHub run still
catches up within the same Kyiv day. Users are claimed in
`NotificationLog` before sending, so repeated or overlapping calls notify each
`(user, period, variant)` at most once. A Postgres advisory lock per job also
reports `busy` instead of running twice at once. Re-run the workflow by hand
(Actions → Cron tick) if a run was missed.

## Bank Statement Inbox

The same tick runs the inbox check when the `IMAP_*` variables are set. It reads
the mailbox read-only for messages from the allow-listed
senders in the last 45 days. A message is imported only if the receiving
server's top `Authentication-Results` (authserv-id `IMAP_AUTHSERV_ID`) shows
`dmarc=pass` for the sender's domain (or a `dkim=pass` aligned with it) and it carries a `.csv` attachment under
1 MB. Imported credits go to the review queue like an upload. Each message is
recorded once in `bank_mail_fetches` (`received`, `imported` or `rejected` with
a reason code). Admins can also run `POST /admin/bank-statements/check-inbox`.

**Gmail trigger.** `scripts/gmail-inbox-trigger.gs` runs in Google Apps Script on
the co-op mailbox (time trigger every 5–15 min). When an allow-listed sender's
`.csv` email is waiting, it calls `POST /internal/inbox/check` with `X-Cron-Secret` (its own `INBOX_TRIGGER_SECRET`),
then labels the thread `strumok-notified`; a failed call is retried next run.
Set `APP_ORIGIN`, `INBOX_TRIGGER_SECRET` and `ALLOWED_SENDERS` as Script Properties. Without
this script mail that arrives between cron days waits up to about a week, so
treat it as part of the release checklist. The
tick still checks the inbox as a fallback on its days.
Gmail needs 2-step verification to issue the app password.

## Environment Variables

| Variable                 | Description                                                                       |
| ------------------------ | --------------------------------------------------------------------------------- |
| `DATABASE_URL`           | PostgreSQL connection string                                                      |
| `AUTH_SECRET_KEY`        | JWT signing secret                                                                |
| `AUTH_ALGORITHM`         | JWT algorithm (default: `HS256`)                                                  |
| `AUTH_ACCESS_TOKEN_EXPIRATION` | Access token lifetime in minutes (default: `60`); refreshed via `/auth/refresh` |
| `CORS_ORIGINS`           | Comma-separated list of allowed origins                                           |
| `ENVIRONMENT`            | **Required.** `development` or `production` — no default, startup fails otherwise. `e2e` exists only for the Playwright suite (shifted clock, test-only routes) and refuses any non-local database; never set it here |
| `CRON_SECRET`            | Shared secret for `POST /internal/cron/tick`. Must equal the GitHub repository secret of the same name; unset hides the route (404) |
| `INBOX_TRIGGER_SECRET`   | Secret for `POST /internal/inbox/check`, held only by the Gmail Apps Script. Must equal its Script Property of the same name; unset hides the route (404) |
| `TEST_MODE`              | Default `true`: the app shows the test-mode banner (`GET /app-config`) and sends no reminder or billing emails (the fallback for users without push). Set `false` at launch. Auth emails (verification, email change, password reset, invites) are sent either way |
| `BREVO_API_KEY`          | Brevo transactional email API key                                                 |
| `BREVO_SENDER_EMAIL`     | Verified Brevo sender address                                                     |
| `BREVO_APP_BASE_URL`     | Public app origin used to build verification links                                |
| `PUSH_VAPID_PUBLIC_KEY`  | VAPID public key for Web Push notifications                                       |
| `PUSH_VAPID_PRIVATE_KEY` | VAPID private key for Web Push notifications                                      |
| `PUSH_VAPID_SUBJECT`     | Contact URI (`mailto:` or URL) sent with Web Push requests                        |
| `IMAP_USER`              | Co-op mailbox that receives the accountant's statement (ingest is off until set)  |
| `IMAP_PASSWORD`          | Gmail app password for `IMAP_USER`. Secret: never log it or commit it             |
| `IMAP_ALLOWED_SENDERS`   | Comma-separated sender addresses whose `.csv` attachments are imported            |
| `IMAP_HOST`              | IMAP server (default `imap.gmail.com`)                                            |
| `IMAP_AUTHSERV_ID`       | Receiving server whose `Authentication-Results` is trusted (default `mx.google.com`) |
| `IMAP_FOLDER`            | Mailbox folder to read (default `INBOX`)                                          |

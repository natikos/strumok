# Domain

How Strumok models the co-op's billing. Keep this file current: update it in the
same change that adds or changes a concept, not as separate cleanup later.
(CLAUDE.md imports it, so Claude Code reads it on every session.)

Contents: [Language](#language) · [Core concepts](#core-concepts) · [Submission window](#submission-window) ·
[Billing ledger](#billing-ledger) · [Closing a period](#closing-a-period) ·
[Estimates](#estimates) ·
[Baselines and meter replacement](#baselines-and-meter-replacement) ·
[Ownership](#ownership) · [Balances and payments](#balances-and-payments) ·
[Bank statements](#bank-statements) · [Shortfall notices](#shortfall-notices) ·
[Reminders](#reminders) · [Test mode](#test-mode) · [Imports](#imports)

## Language

The app is Ukrainian only (a co-op in Lviv). There is a single locale file
(`frontend/src/features/i18n/locales/ua.json`), no language preference, and numbers
and dates always format as `uk-UA` (`APP_LOCALE` in `frontend/src/shared/utils/format.ts`),
whatever the device says. Emails, push reminders and billing notifications are
single Ukrainian templates. `users.language` and the `languagecode` enum were
dropped by migration `0022`.

## Core concepts

- A `User` owns zero or more `Household`s (garden plots on the shared bill). A
  household has at most one owning user.
- A user can hold several households; the frontend tracks a "current household"
  in localStorage.
- Each month a resident submits one `MeterReading` per household for the prior
  period: cumulative day/night meter values, from which usage is derived.
- The administrator uses readings across all households to reconcile the one shared
  utility bill.
- A resident can't edit or delete a submitted reading (`periodAlreadySubmitted`); this is
  a product decision, not a gap. The administrator corrects it with the reading editor
  (audited); the submitted view no longer says so.
- A reading carries only meter values (plus `source`). Usage is derived
  (`derive_reading_usage`); charges live in `household_charges`.

## Submission window

Days 1–5 of the month, Kyiv time. The window is computed client-side in Kyiv time
(`frontend/src/shared/utils/deadline.ts`), not the device's timezone. The backend
(`backend/app/core/domain/billing.py`) uses Kyiv time for the current period but
does not enforce the window.

## Billing ledger

- `MeterReading` is a raw fact (meter values + `source`). Usage comes from
  consecutive readings (`derive_usage`); the first reading is a baseline.
- A reading **lower than the previous one gives negative usage** and a credit, as in the
  co-op's sheet, after an estimate or after a real reading alike. The next month is
  measured from the lower value, so counting the drop as zero would bill it twice:
  1200 → 1150 → 1300 bills −50 and then +150, 100 in all. A resident's reading below
  the last real one is flagged `decrease`, and the period does not close until the
  administrator reviews or acknowledges it, so a typo is not credited unseen.
- A period is `open` or `closed` (`billing_periods`). Closing writes immutable
  `household_charges` rows (DB triggers reject UPDATE, DELETE and TRUNCATE; the same holds for
  `charge_adjustments`, `audit_log` and `opening_balance_corrections`. Only the
  e2e reset and tests lift the TRUNCATE guard, per transaction), computed by
  the pure `compute_period_statement` in `backend/app/core/domain/billing.py`.
- Amounts round `ROUND_HALF_UP` once per final line.
- `GET /billing/statements` returns a household's closed charges plus a read-time
  `provisional` line for the open period (never stored).
- History before go-live was backfilled as closed periods.
- A rate can be edited or deleted until a closed period was billed with it.

## Closing a period

- Closing needs the utility bill (`PUT /admin/periods/{period}/bill`).
- Charges are a **flat tariff**: usage × rate, rounded once. The bill is not
  spread over households. The gap between the bill and the sum of tariffs
  (`loss_uah`, possibly negative) is shown to the administrator as information
  and billed to nobody; the `loss_share`, `penalty` and `penalty_credit` columns
  of new charges are always 0.00 (older rows keep their values).
- `POST /admin/periods/{period}/close` closes the period.
- Periods close **in order**: while a month after the last closed one is still open,
  a later one is refused (`earlierPeriodOpen`), because usage is measured from the
  previous reading and the skipped month would be billed twice.

## Estimates

At close, `create_estimates` writes a `source='estimate'` reading for each active
household that has a reading history but none for the period (owner or not). It
is a virtual cumulative value: the previous reading plus the estimated usage.

- **Estimated usage** = the average real monthly usage over the last 12 months
  (day and night separately) × 1.30, rounded once to 2 decimals
  (`estimate_usage`). Only *real* months count: a month is eligible when its
  reading is real and follows a real reading of the immediately preceding month
  (estimated, trued-up and gap months are skipped). The history belongs to the
  plot, not the owner. The charge is the plain tariff of that usage.
- The 30% is a **deferral, not a penalty**: the next real reading is measured
  against the virtual one, so the over-estimate comes back as a credit (usage can
  be negative).
- The estimate is **zero** (a reading equal to the previous one, billed 0.00)
  when the previous month was itself estimated (never two estimates in a row;
  the next real reading then covers all the months), when it is worth less than
  50 UAH (`ESTIMATE_MIN_CHARGE_UAH`), or when there is no real month to average.
  A plot that hardly consumes therefore pays nothing, and a new plot with no
  history is not billed. The co-op median fallback is gone.
- If the meter was **replaced** in the estimated month, the virtual value is on the new
  meter's scale (new start + what the estimate leaves after the old meter's final
  value).
- Households with no reading at all are skipped; their ids go into the
  `periodClosed` audit entry (`households_without_history`).
- The close response lists `unowned_estimated` households (estimated, no owner,
  so the charge has `owner_user_id=None`); the admin close card shows them as a
  warning.

## Baselines and meter replacement

- **Baseline:** a household's opening values, a reading with `kind='baseline'`
  (`POST /admin/households/{id}/readings`, or the starting-values fields on
  household creation). Never billed; the first resident reading is measured
  against it.
- Left empty, a new household gets a 0/0 baseline, as for a brand-new meter. Its
  first resident reading is billed in full and flagged `zeroBaseline` for the
  head's review before close.
- **Meter replacement** is a `meter_segments` row
  (`POST /admin/households/{id}/meter-change`). The period's usage is
  (old final − previous reading) + (reading − new start). It clears a `decrease`
  flag unless the reading is below the new meter's start.

## Ownership

Ownership is history: `household_ownerships` (`valid_from`/`valid_to`, one open row
per household). `households.user_id` mirrors the open row, so **change owners only
through `app.core.ownership.set_owner`**.

- **Self-registration** (`/join`, `POST /auth/join`): a resident who has the
  link signs up and picks a plot from `GET /auth/join/households` (public:
  active plots with no owner, so a taken plot drops out of the list). The plot
  row is locked, then `set_owner` assigns it at once, with no approval and no
  handover reading. The plot's debt is not transferred. Rate-limited per IP; the
  join is audited as `residentSelfRegistered`. The admin can still invite and
  can detach an owner through the reassign flow.
- A plot can be created with no owner (`POST /admin/households` without `user_id`): no
  ownership row is written, so a resident invited onto it later is its only owner, with
  no previous owner shown. Create it that way rather than under the administrator.
- A charge's billed owner is whoever held the plot at the period's end (Kyiv).
- **Reassigning** (`PATCH /admin/households/{id}/owner`, including giving an
  unowned plot to someone other than its last owner) needs a handover meter
  reading and, if the outgoing owner owes money, `acknowledge_balance`.
- A handover on days 1–5 while the reported period is open is recorded as that
  period's reading (`source='admin'`, billed to the outgoing owner) unless one
  exists. The new owner's tenure then starts at that period; otherwise it starts at
  the handover month.
- Once a plot has changed hands, resident endpoints filter readings, charges,
  adjustments and balance to the current owner's tenure.
- `GET /me/statements` shows each owner everything they were billed, including
  plots they gave up (`has_previous_owner` marks a plot someone else held first).
- The dashboard tells an old owner they no longer own the plot. History lists
  gave-up plots read-only under "Past households" and tells a new owner that earlier
  records belong to the previous owner. The balance strip still counts debt on
  gave-up plots.
- A user whose plots were all handed over is not locked out: `/auth/me` reports
  `has_past_households`, and the app shows only the gave-up plots' bills and
  balance, with a Pay sheet for that debt (`GET /billing/payment-details` serves any
  past or current owner).

## Balances and payments

- **Opening balance:** `opening_balances`, one row per household (signed
  `amount_uah`, positive = owes, plus `as_of`). Set once via
  `POST /admin/households/{id}/opening-balance` or
  `backend/scripts/import_opening_balances.py` (the sheet's "Стан рахунку", sign
  flipped).
- `get_balance` adds the opening balance to what is owed; payments settle it before
  any period.
- A wrong opening balance is never edited. It is corrected by an append-only,
  audited, signed `opening_balance_corrections` row with a required reason
  (`POST /admin/households/{id}/opening-balance/corrections`), billed to the
  opening balance's owner.
- **Balance cutover:** the sheet's balance already contains the backfilled months,
  so the opening balance plus those months' charges counts them twice. A later
  `balance_cutovers` row (script only: `backend/scripts/set_balance_cutover.py`, dry
  run by default, prints each household's balance before and after) replaces the
  opening balance: periods ending on or before its `as_of` and payments dated on or
  before it stop counting, and only later months stay payable. The latest `as_of`
  wins; corrections written before the cutover are superseded. Bank credits dated
  on or before the opening balance or cutover are rejected (`settled_through`).
- **Payment details:** the co-op's IBAN, recipient and required EDRPOU (8 digits) or ІПН (10)
  (`payment_details`, one row) are set by the administrator via `PUT /admin/payment-details`
  (audited, UA IBAN checksum validated) and read by residents at
  `GET /billing/payment-details` (a legacy row without the code reads as unset). The dashboard's Pay sheet shows them with copy
  buttons next to the current plot's balance.
- There are no bank deep links yet (unverified), and payment status stays manual.

## Bank statements

**Upload.** An admin uploads the accountant's statement at
`POST /admin/bank-statements` (multipart `.csv`, 1 MB, 5,000 rows, parsed in memory
and never stored). Credits are inserted idempotently (re-uploading the same sha256
or overlapping files adds nothing); debits are skipped. The response reports
new/duplicate/skipped counts and `covered_through`.

**Email inbox.** With the `IMAP_*` env set, `backend/app/api/bank/inbox.py` fetches
the accountant's emailed `.csv` from allow-listed, DMARC/DKIM-authenticated senders
when a statement email arrives (Gmail Apps Script trigger), on the cron tick
that runs on due days, and on `POST /admin/bank-statements/check-inbox`, through the same
`import_statement` (system actor, no uploader). Each message is recorded once in
`bank_mail_fetches` as received/imported/rejected with a reason code. Each import is
audited with counts only, and admins are notified when rows join the review queue. Admins are also notified when a message is rejected (once per run); the admin Bank
tab lists the 20 newest fetches (`GET /admin/bank-statements/inbox-fetches`) with the
reason and has a Check inbox button.

**Automatic confirmation** (`backend/app/api/bank/auto_confirm.py`). Right after
an import (upload or inbox), a credit whose purpose names exactly one active household
(its meter number with its surname, or an `STR-<id>`, see Matching) is confirmed as a `transfer` payment through the same
`confirm` path, with no recorder (the audit entry has no actor). Everything else
(no, several or unknown references, dates on or before the
household's settled-through date) stays queued, and admins are notified only when
a file leaves rows in the queue.

**Review queue** (`/admin/bank-transactions`, `backend/app/api/bank/review.py`).
Credits that were not auto-confirmed become payments only here. An admin can:

- **Confirm** a credit: all-or-nothing split across households, sum equals the row.
  Creates a `transfer` payment owned by whoever held the plot on the operation date;
  rejected on or before the household's `opening_balances.as_of`.
- **Link** it to an existing manual transfer (same amount, within 5 days).
- **Dismiss** it.

A credit's state is derived, not stored: live linked payment = confirmed,
`dismissed_at` = dismissed, else queued. Each action locks the row, and a repeat
returns 409 `bankTransactionResolved`. Voiding one payment of a confirmed credit
voids its siblings, so the credit returns to the queue. Payer name and purpose never
reach `Payment.note` or the audit log.

**Matching** (`backend/app/api/bank/matching`) is deterministic, computed on read, no
LLM. It reads only the purpose; the payer's name, tax IDs and IBANs are never used,
because one person often pays for several plots.

| In the purpose | Result |
| --- | --- |
| Meter number and that plot's surname | reference: booked automatically |
| `STR-<household id>` (legacy) | reference: booked automatically |
| Several numbers, each with its surname | references: the admin splits the amount |
| A number that contradicts the surname, is unknown, or has no surname | nothing: the admin decides |
| Only a surname | `name` suggestion: the admin confirms |

- The number is written as `#11`, `№11`, `лічильник 11`, `ліч. 11`, `по 11 лічильнику`
  or `ділянка 11`, anywhere, or as a bare `11` at the start. A bare leading number
  without its plot's surname is ignored (it may be an amount), and dates never count.
  "Meter number" is the household id.
- The surname is the first word of the household's `name`. Latin `i`/`I` is folded to
  `і`, endings are tolerated, and so is a typo in surnames of 5+ letters (similarity
  ≥ 0.85, "Петрнко" finds "Петренко"). With a number, words in brackets also count.
- Without a number, exact forms win over typos, and bracketed names are used only when
  no plot has that surname. A first initial separates plots sharing a surname, but only
  as the capitalised word next to it. Zero or several matches suggest nothing.

A lone reference is booked by the automatic confirmation above; several
references only pre-fill the confirm dialog for the admin; a credit with no reference
and no name match waits in the queue unmatched. The Pay sheet's
purpose reads `<id> <payer surname>` and names only the id of the plot being paid, i.e. the current
plot (or, with no plot left, the gave-up plots that owe), so the amount and the
reference agree (`frontend/src/shared/utils/paymentPurpose.ts` mirrors `household_reference`).

**Import outcome** (`backend/app/api/bank/outcome.py`, admin Bank tab). For one
statement file (`GET /admin/bank-statements`, `.../{file_id}/outcome`) every credit
it first imported (`first_file_id`) falls in one group: *auto-confirmed* (a live
payment and its latest `bankTransactionConfirmed` audit row has no actor, so an admin who
voids and re-confirms takes it over; a null
`recorded_by_user_id` alone is not enough, since linking an old payment could leave
it), *needs attention* (queued with a reference or name suggestion), *unmatched*
(queued, no suggestion), or a count of those an admin already confirmed or
dismissed. Derived on read; a voided auto payment returns its credit to the queue.
Read-only: actions stay in the queue below.

**Coverage.** `GET /billing/bank-coverage` reports the max `covered_through` over
imported files and `awaiting_statement` (true when none was ever imported or the
newest is more than 21 days old, since statements arrive about days 1–6 and ~17).
Admins also get `last_imported_at`. The dashboard and the admin Bank tab show
"payments included up to DD.MM" or an awaiting notice (`BankCoverageNotice`).

## Shortfall notices

Code: `backend/app/api/billing/shortfall.py`.

- Each *app-closed* period (`closed_by_user_id` set; backfilled periods have none)
  is due on the 20th after the month following it (or the next 20th after a late
  close).
- The window is the newest such period whose due date max `covered_through` has
  reached, provided no queued credit dated on or before that date remains. Closing a
  later period therefore does not hide an earlier one.
- `notify_shortfall` runs after each import, close, and queue confirm/link/dismiss.
  It tells each owner who still owes their overdue amount (balance minus unpaid later
  periods) once per (user, period) via `NotificationLog`. Overpaid owners get
  nothing; indebted ownerless households go to admins.
- `GET /billing/shortfall` drives the dashboard's persistent `ShortfallNotice` while
  the household owes.

## Reminders

Deadline push reminders go out on days 1 and 5 from 08:30 Kyiv, the same for every
user (there is no per-user time; `users.reminder_hour` was dropped by migration `0023`).
Users with no push subscription, or only expired ones, get the reminder by email
(Brevo) instead, except in test mode.

## Test mode

`TEST_MODE` (default `true`) is the single switch for the pre-launch period. The
frontend reads it from the public `GET /app-config` and shows the scrolling
test-mode banner; the backend skips the email fallback of reminders and billing
notifications. A skipped email counts as delivered, so nothing is sent later when
test mode ends. Push notifications and auth emails are unaffected. The trigger is a GitHub Actions call at 05:30 and 06:30 UTC on the days
anything is due, one of which is past 08:30 Kyiv in either DST regime; see
[deployment.md](deployment.md#push-reminders).

## Install prompt

The dashboard offers installing the PWA (`frontend/src/features/pwa`): the browser's
`beforeinstallprompt` where it exists, Share → Add to Home Screen steps on iPhone
(where push needs the installed app). Dismissal is remembered per device in
localStorage.

## Imports

The spreadsheet import (`backend/scripts/import_meter_history.py`) writes the
reading plus a closed period and a charge with the sheet's exact amount, never
recomputed from rates, and refuses future periods. A month nobody reported (zero billed
amount, non-zero average) becomes an `estimate`: the sheet's virtual reading (P/Q),
average usage (M/N) and average amount (H), so the next month is measured from it and it
never counts as a real month.

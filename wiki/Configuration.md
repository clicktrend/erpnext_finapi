# Configuration

## 0. Where to find everything

Installing the app adds a **finAPI** tile to the Desk launcher (`/desk`) and a **finAPI
workspace** (`/app/finapi`) with shortcuts to Settings, Bank Connections, finAPI Users, the Sync
Log, and the native Bank Transactions / Bank Reconciliation Tool.

Both are visible to **System Manager** and **Accounts Manager** only, and both are re-created on
every `bench migrate` (Frappe builds app tiles on install only, so a migrated site would otherwise
lose the tile).

## 1. finAPI Settings (single)

Go to **finAPI Settings**. All credentials are stored in **encrypted** password fields — never
in `.env`, never in the repo.

| Field | Meaning |
|---|---|
| **Default Environment** | Preselected for a new finAPI User, and what **Test Connection** falls back to. It restricts nothing — see below. |
| **API Version** | `V2` (read-only). Your finAPI mandator must be scoped to V2 — see [finAPI Account Setup](finAPI-Account-Setup.md). |
| **Sandbox Credentials** | Data Client ID/Secret + optional Admin Client ID/Secret for `sandbox.finapi.io` (free, for development). |
| **Live Credentials** | The same four fields for `live.finapi.io` — your production contract. |
| **Redirect URL** | WebForm 2.0 callback URL (must be whitelisted in the finAPI portal). |
| **Enable Scheduled Sync** | Main switch for all scheduled runs, bank fetches and reads. Leave it off until your accounts are linked. |
| **Initial Sync (days)** | How far back the first sync of each linked account reads (default 90). |
| **Sync Overlap (days)** | Safety overlap re-read on every run (default 2). Duplicates are filtered by finAPI transaction id. |
| **Consent Warning (days)** | How early to warn before the PSD2 consent expires (default 14). |

Click **Test Connection** to verify the stored client credentials. Every *configured* environment
is tested, one line each under *Last Connection Test* — with Sandbox and Live side by side, a green
light for one says nothing about the other.

> ⚠️ **Two clients, two roles.** Using the admin client for data operations (or vice versa)
> returns `403`. The app keeps them separate; just paste each pair into its own field.

### Sandbox and Live live side by side

The environment is **not** a global mode. Both credential sets are stored at once, and the
environment of the **finAPI User** decides which one is used — for registration, bank search, SCA
and every sync. So you can keep a sandbox user for experiments next to the live one that does the
work, without swapping credentials.

Ask for an environment that has no credentials and the error says so, by name, before any request
goes out (`no Live credentials configured …`). The finAPI User form warns about it up front.

> Upgrading from ≤ 0.0.2? The single credential set is moved into the half your old *Environment*
> switch named, automatically, on `bench migrate`
> (`patches/v0_0_3/split_client_credentials_per_environment.py`). Check the result once, then
> fill in the other environment if you want it.

## 2. finAPI User

One **finAPI User** per ERPNext Company (and per environment — sandbox and live are separate
user pools).

- Set a **finAPI Username** (the finAPI user id/login) and optionally a password.
- Use the **Register at finAPI** action to create the user at finAPI (`POST /api/v2/users` via the
  data client). The returned finAPI user id and any generated password are stored back.
- **Already have a finAPI user?** Enter its username and password, tick *Registered*, and skip
  registration — re-creating it would fail.

This user owns the bank connections and is used for the password-grant **user token**.

### Sync with finAPI

Several systems can share one finAPI contract, each with its own users. **Sync with finAPI** on the
finAPI User list brings all of them in, for every environment that has an **admin client**
configured. It only reads; nothing is changed or deleted at finAPI.

| Field | Meaning |
|---|---|
| **In This Setup** | *Connected*: a bank connection is set up here. *Credentials Only*: password stored, no connection yet. *External*: belongs to another system. |
| **Connections** | Counted by finAPI, whichever system uses them. |
| **Status at finAPI** | *Active*, *Locked*, or *Not Found* when a registered user no longer exists there. |
| **Used By** | Free text, never touched by the sync. finAPI does not say which system a user belongs to. |

- Company, password and *Used By* of existing records are left alone.
- An *External* user needs no company. Enter its password and a company to use it here.
- Users already deleted at finAPI are skipped: finAPI masks their ids.
- The username is unique across Sandbox and Live. If the other environment already has a record of
  that name, the sync reports it and skips the user.
- Deleting a finAPI User in ERPNext does not delete it at finAPI. The next sync brings it back.

## 3. Bank Connection

**Already have connections at finAPI?** Run **Discover Bank Connections** on the finAPI User. It
adopts them (with their accounts) instead of forcing a second SCA consent.

Otherwise create a **finAPI Bank Connection**, pick the finAPI User, hit **Search Bank** (the button
sits in the form, right above *finAPI Bank Name*), save, and run **Import Connection (SCA)** — see
[SCA Flows](SCA-Flows.md).

> Search by the **BLZ from your IBAN**: big banks have dozens of near-identical directory entries.
> Picking a result also corrects the *Banking Interface* to one the bank actually offers. On a
> sandbox user the directory deliberately returns finAPI's **test banks**.

Either way the connection's `Accounts` table is then populated. Each finAPI account must point at a
native ERPNext **Bank Account**:

- accounts are matched **by IBAN** automatically;
- if your Bank Accounts have no IBAN stored (common), pick the Bank Account by hand in the table —
  the finAPI account id is mirrored onto `Bank Account.integration_id` either way.

**Accounts without a Bank Account are skipped by the sync** — that is the deliberate safety valve,
not an error.

## 4. Sync

Two things happen separately: finAPI **fetches from the bank**, and ERPNext **reads from finAPI**.

| Field on the connection | Meaning |
|---|---|
| **Role** | `Read Only` (default) never asks the bank. `Master` does, at the times below. Only **one installation** may be the Master for a bank; the others use the same finAPI User. |
| **Bank Fetch Times** | Master only. One to four times a day, counted together for all connections to the same bank. The Master reads right after each fetch. |
| **Read from finAPI Every (Minutes)** | How often to read what finAPI already holds. Does not count against the bank's limit. |
| **Monitoring URL** | Master only, System Manager only, optional. See below. |

- **Scheduled:** `erpnext_finapi.tasks.sync_due_connections` checks every 5 minutes what is due, for
  every connection with *Include in Scheduled Sync*, provided *Enable Scheduled Sync* is on.
  A Master in `Error` after transient outages (network, `5xx`, invalid replies) keeps retrying on
  schedule; rejected credentials pause after 4 consecutive attempts until credentials/settings are
  saved; connections in `Update Required` wait for a person to renew consent.
- **Manual:** **Read from finAPI** on the connection (queued in the background). It never asks the bank:
  a fetch by hand would use up one that is planned for later that day.
- **Upgrade to 0.0.6:** connections that were syncing become Master with 7, 11, 15 and 19 o'clock.
  If *Enable Scheduled Sync* was off, they become Read Only and nothing starts by itself.
- The run waits until finAPI has finished the download. If it failed for a linked account, or takes
  too long, the log says **Partial** and names the reason; the next run tries again.
- **Adjusting entries** that finAPI adds itself to make a balance add up are skipped and counted.
- Each bank fetch, and each read that found something or failed, writes a **finAPI Sync Log** (fetched / created / already known / waiting for a decision /
  status / error). *Fetched* is the sum of the other three counts.

### Alarm when the bank fetch fails

Set **Monitoring URL** on the Master to a check of [Healthchecks.io](https://healthchecks.io) or any
tool with the same format. After each bank fetch the app calls it:

| Call | When |
|---|---|
| `<url>` | the bank delivered |
| `<url>/fail`, reason as text | TAN needed, login rejected, an account without new data, any other failure |
| no call | server down, scheduled sync off, or fetches paused — the monitor notices the silence |

Let the check alarm after the **longest gap** between two *Bank Fetch Times* plus an hour (7, 11, 15 and
19 o'clock: 13 hours). The reasons are fixed texts, without account names, bank messages or transactions.

### Transactions that are already on the account

A transaction may have reached the Bank Account before the feed fetched it: a statement file, the
CSV or MT940 import, another app. The sync does not create it again.

- **Recognised for sure** (same account, currency, amount and booking or value date, and the text
  agrees): nothing is created and nothing on the existing Bank Transaction is changed.
- **In doubt** (for example a cut purpose, dates a few days apart, only date and amount known, or a
  collective booking against its single amounts): nothing is created. The transaction waits in
  **finAPI Transaction Match** with status *Open*, and accountants are notified. Open it and choose
  **Is the same** or **Is a new one**. Until then it is missing from the reconciliation.
- **Wrongly recognised?** Records with status *Known* offer **Is a new one**, too.
- If the Bank Transaction a fetched transaction was matched to is cancelled or deleted, the next
  sync looks at that transaction again.

Each existing Bank Transaction stands for at most one fetched transaction, so two equal payments of
one day stay two.

The other direction is not covered: a file imported *after* the feed has run is checked by whatever
does that import.

> The cadence is a PSD2 constraint: **unattended bank updates are capped at 4 per 24h** per
> connection. Do not schedule it more often.

### Consent

PSD2 consent expires after at most **180 days** (`SCA Consent Expiry` on the connection). finAPI's own
date is used when it reports one; otherwise the app assumes 90 days. A daily task warns the Accounts Managers beforehand and
flags an expired connection as `Update Required`. Renew with **Update Connection** — otherwise the
sync stops delivering new transactions **silently**.

# erpnext_finapi

**Self-hosted [finAPI](https://www.finapi.io/) bank-account integration for ERPNext — bring your own finAPI contract, sync transactions, reconcile natively.**

> ⚠️ **Status: Beta.** The feed is complete and works: SCA bank import, account mapping, and the two-stage scheduled sync into native `Bank Transaction`s. It is verified against a **production** finAPI mandator: live SCA import of a German savings bank with a real chipTAN, real transactions, no duplicates on re-run. Still open: the finAPI-hosted **WebForm 2.0** flow (blocked on finAPI enabling the product). See [ROADMAP.md](ROADMAP.md).
>
> The direct SCA flow accepts PIN/TAN **on your own server** (transient, cache-only, never written to the database) and asks finAPI to store the login so that scheduled updates work. That is a deliberate self-hosted trade-off — read [SCA Flows](wiki/SCA-Flows.md) before using it in production.
>
> ⚠️ **Check your finAPI contract first.** finAPI documents the import without its Web Form as [for licensed customers only](https://documentation.finapi.io/access/licensed-vs-unlicensed). The Web Form is not built into this app yet, so ask finAPI whether your contract covers the direct flow before you plan a live setup.

---

## What it does

`erpnext_finapi` connects your German/EU bank accounts to ERPNext via the **finAPI Access** PSD2/XS2A API and feeds real bank transactions into ERPNext's **native** accounting stack:

```
 finAPI Access ──▶  erpnext_finapi  ──▶  Bank Transaction  ──▶  Bank Reconciliation Tool
  (your contract)    (this app)          (native ERPNext)        (native ERPNext)
                                                                  → Payment Entry → clears Invoice
```

It is, in essence, **"the ERPNext Plaid integration, but with finAPI"** — same target DocTypes, same reconciliation, built for the German market (Sparkassen, Volksbanken, chipTAN/SCA, FinTS).

## Where it fits in ERPNext (important)

ERPNext uses the word *"payments"* for two unrelated things. finAPI belongs to **one** of them:

| Native ERPNext surface | Direction | Purpose | This app? |
|---|---|---|---|
| **Payment Gateway** (`payments` app: Stripe, PayPal, Razorpay, GoCardless) | outbound | let customers pay *you* online | ❌ no |
| **Bank Transaction + Bank Reconciliation Tool** (Accounting core) | inbound | read what hit your account, match against vouchers | ✅ **yes** |

finAPI is an **Account Information Service (AIS)** — it *reads* what happened on your bank account. This app writes native `Bank Transaction` records and lets ERPNext's built-in reconciliation (incl. automatic & fuzzy party matching) do the rest. **We do not reinvent matching, reconciliation, or payment entries.**

## Why this app exists

If you run ERPNext and already have (or want) a finAPI contract, this app connects the two. Your server talks to finAPI directly, and you pay finAPI directly.

> **Good to know:** PSD2 access has to be re-confirmed with a TAN regularly, **at the latest every 180 days**. finAPI is a party in between: it sees your transactions and, for unattended updates, stores your banking login.

## Features

- 🔌 **Bank connection import with SCA** — chipTAN / Strong Customer Authentication
  - **Direct multi-step** (`510` challenge–response driven by a Desk wizard) — *works*
  - **WebForm 2.0** (finAPI-hosted, PIN/TAN never touches your server) — *planned*
- 🔄 **Scheduled transaction sync** → native `Bank Transaction` (deduplicated)
  - **the bank** is asked at times you choose, at most four a day (PSD2); **finAPI** is read as
    often as you like, on an interval and by button
  - **two-stage**: it makes finAPI fetch from your bank first, waits for the result, then reads —
    a read-only sync silently freezes on the snapshot taken at import time
- 👑 **Master and Read Only** — several installations can share one finAPI user: one fetches from the
  bank, the others only read
- 🪞 **No doubles with other sources** — what a statement file or import already brought in is
  recognised; doubtful cases wait for your decision
- 🏦 Maps finAPI accounts to native ERPNext **Bank Account** (by IBAN or by hand)
- 🔎 **Discovers connections** your finAPI user already has — no second SCA consent
- 🚨 **Outside alarm** — reports each bank fetch to Healthchecks.io or a compatible monitor
- ⏰ **Consent watchdog** — warns before PSD2 consent lapses instead of failing silently
- 🔐 Credentials in **encrypted** DocType fields (never in the repo, never in `.env`)
- 🧭 Own **Desk app tile + workspace** (`/app/finapi`), visible to System Manager / Accounts Manager
- 🧪 **Sandbox and live side by side** — separate credentials per environment. We verified the app against a live contract; an end-to-end run against the finAPI sandbox is still open
- ♻️ Reuses ERPNext-native **Bank Reconciliation Tool**
- 🧮 Hands every new batch to ERPNext's own **Bank Transaction Rules** (v16+) right after the sync,
  like the built-in statement import does — the rules only classify, a person still confirms

## Requirements

- [Frappe](https://github.com/frappe/frappe) **v16**
- [ERPNext](https://github.com/frappe/erpnext) **v16** (provides `Bank`, `Bank Account`, `Bank Transaction`, Bank Reconciliation Tool)
- A finAPI Access account — [sandbox is free](https://finapi.io/), live needs a contract

## Installation

```bash
# In your bench directory
bench get-app https://github.com/clicktrend/erpnext_finapi
bench --site your-site.local install-app erpnext_finapi
bench --site your-site.local migrate
```

## Quickstart (sandbox)

1. Create a free finAPI **sandbox** account and register a *data* client and an *admin* client.
2. In ERPNext open **finAPI Settings**, paste both client id/secret pairs into **Sandbox Credentials**, leave *Default Environment* on `Sandbox`, click **Test Connection**.
3. Create a **finAPI User** for your Company (registers a finAPI user via the data client).
4. Open **finAPI Bank Connection → New**, **Search Bank**, save, run **Import Connection (SCA)**.
   *(Already have connections at finAPI? Use **Discover Bank Connections** on the finAPI User instead.)*
5. Point each finAPI account in the connection's account table at an ERPNext **Bank Account**.
6. Set the connection's **Role** to `Master`, enter the **Bank Fetch Times** and turn on *Enable Scheduled Sync* in
   finAPI Settings. **Read from finAPI** reads what is already there → transactions appear as native **Bank Transaction**s.
7. Open the native **Bank Reconciliation Tool** and match them.

See the [Wiki](wiki/Home.md) for the full setup, configuration, and architecture.

## Documentation

- 📖 [Wiki Home](wiki/Home.md) · [Installation](wiki/Installation.md) · [Configuration](wiki/Configuration.md)
- 🏦 [finAPI account setup](wiki/finAPI-Account-Setup.md) · [SCA flows](wiki/SCA-Flows.md)
- 🏗️ [Architecture](wiki/Architecture.md) · 🗺️ [Roadmap](ROADMAP.md) · 🤝 [Contributing](CONTRIBUTING.md)

## Licence

[GPL-3.0-or-later](LICENSE).

## Disclaimer

This project is **not affiliated with, endorsed by, or supported by finAPI GmbH**. "finAPI" is a trademark of its respective owner. Use of the finAPI API is subject to your own agreement with finAPI. Handling bank credentials and PSD2 data carries legal and security responsibility — review before any production use.

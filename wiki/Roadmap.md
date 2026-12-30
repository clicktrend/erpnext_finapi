# Roadmap

The canonical, always-current roadmap lives in [`ROADMAP.md`](../ROADMAP.md) at the repo root.

In short:

1. **Foundation & connection** ✅ — data model, `FinApiClient`, Test Connection, bank search,
   direct multi-step SCA import, account mapping, connection discovery
2. **Sync & reconciliation** ✅ — two-stage sync → native `Bank Transaction` (deduplicated),
   Sync Log, manual sync, consent watchdog and re-consent flow, ERPNext's own Bank
   Transaction Rules queued after every run that created rows (v16+)
3. **WebForm 2.0 & live** — hosted SCA (blocked on finAPI enabling the product); the direct import
   and the read path are live-verified against a production mandator
4. **Release & polish** — unit tests ✅ and CI ✅; marketplace listing and translations open.
   Public beta; WebForm 2.0 becomes the recommended path once it is built
5. **Optional** — EBICS as a second provider, Payment Initiation (PIS)

See [SCA Flows](SCA-Flows.md) for the import state machines and [Architecture](Architecture.md) for how
the feed maps onto native ERPNext.

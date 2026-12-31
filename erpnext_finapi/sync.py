# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Transaction sync: finAPI ──▶ native ``Bank Transaction``.

**There are two stages, and never running the first one is the classic failure mode:**

	Stage 1  update_bank_connection()   finAPI ◀── bank   (fetch fresh data)
	Stage 2  get_transactions()         us     ◀── finAPI (read what finAPI holds)

Stage 2 alone never fails loudly — it just keeps returning the same snapshot taken at
import time, so the sync reports "nothing new" forever while the account fills up. The
predecessor system lost months to exactly this.

Stage 1 is scarce: without a person present a bank is asked at most four times a day, whoever
asks. So it runs only at the times set on a connection whose role is ``Master``, and never by a
button. Stage 2 is free and runs at an interval, on every installation that shares the finAPI
user. See :func:`enqueue_due` and :mod:`erpnext_finapi.finapi.schedule`.

Everything downstream of ``Bank Transaction`` (matching, Payment Entries, clearing) is
native ERPNext and deliberately not reimplemented here. The one thing we do after a run
that created rows is to hand them to ERPNext's own ``Bank Transaction Rule`` evaluation
(v16+), exactly like the built-in statement import does — see
:func:`run_bank_transaction_rules`.
"""

from __future__ import annotations

import contextlib
import time
from collections import Counter
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, flt, get_datetime, getdate, now_datetime, today

from erpnext_finapi import monitoring
from erpnext_finapi.finapi import constants as c
from erpnext_finapi.finapi import matching, schedule
from erpnext_finapi.finapi.exceptions import FinApiError, ScaChallengeRequired
from erpnext_finapi.finapi.mapping import (
	TRANSACTION_ID_PREFIX,
	map_transaction,
	parse_date,
	transaction_id,
)
from erpnext_finapi.sca import explicit_consent_expiry
from erpnext_finapi.session import get_user_session

MASTER = "Master"
READ_ONLY = "Read Only"
DEFAULT_READ_INTERVAL = 60
# After rejected credentials a read-only connection tries again this much later at the earliest.
AUTH_RETRY_INTERVAL = 240

MATCH = "finAPI Transaction Match"
AUTH_RETRY_FIELD = "consecutive_auth_errors"
MAX_CONSECUTIVE_AUTH_ERRORS = c.PSD2_UNATTENDED_UPDATES_PER_DAY
CREDENTIAL_ERROR_CODES = frozenset({400, 401, 403, 422})

# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #


def _consent_expired(consent_expiry) -> bool:
	if not consent_expiry:
		return False
	return get_datetime(consent_expiry) <= now_datetime()


def _is_credential_error(exc: Exception) -> bool:
	"""Only rejected credentials or PINs need a person; outages and corrupt replies recover alone."""
	return (
		isinstance(exc, FinApiError)
		and not isinstance(exc, ScaChallengeRequired)
		and exc.status_code in CREDENTIAL_ERROR_CODES
	)


def _update_required_hint(doc) -> str:
	if _consent_expired(doc.consent_expiry):
		return _("PSD2 consent has expired. Run 'Update connection' manually.")
	return _("The bank requires strong authentication (TAN). Run 'Update connection' manually.")


def reset_error_retries(*, finapi_user: str | None = None) -> None:
	"""Re-arm scheduled retries after credentials or settings were updated."""
	if not frappe.db.exists("DocType", "finAPI Bank Connection"):
		return
	if not frappe.db.has_column("finAPI Bank Connection", AUTH_RETRY_FIELD):
		return
	filters: dict = {AUTH_RETRY_FIELD: [">", 0]}
	if finapi_user:
		filters["finapi_user"] = finapi_user
	for name in frappe.get_all("finAPI Bank Connection", filters=filters, pluck="name"):
		frappe.db.set_value("finAPI Bank Connection", name, AUTH_RETRY_FIELD, 0, update_modified=False)


def bank_key(connection) -> tuple:
	"""What the limit of four a day is applied to.

	finAPI's documentation says "4 updates per day" and that the *bank* counts them, but not per
	what. Two connections to one bank therefore share the four here, to be on the safe side.
	"""
	environment = frappe.db.get_value("finAPI User", connection.finapi_user, "environment")
	return environment, connection.finapi_bank_id or connection.name


def _bank_fetches_today(doc) -> int:
	"""Fetches this installation has already made at the bank of ``doc`` today."""
	key = bank_key(doc)
	same_bank = [
		row.name
		for row in frappe.get_all("finAPI Bank Connection", fields=["name", "finapi_user", "finapi_bank_id"])
		if bank_key(row) == key
	]
	return frappe.db.count(
		"finAPI Sync Log",
		{"bank_connection": ["in", same_bank], "bank_fetch": 1, "sync_start": [">=", today()]},
	)


def enqueue_due() -> list[str]:
	"""Queue every connection whose bank fetch or read is due. Called by the scheduler."""
	if not frappe.db.get_single_value("finAPI Settings", "auto_sync"):
		return []

	queued = []
	for name in frappe.get_all(
		"finAPI Bank Connection",
		filters={"sync_enabled": 1, "finapi_connection_id": ["is", "set"]},
		pluck="name",
	):
		if not any(_due(frappe.get_doc("finAPI Bank Connection", name))):
			continue
		# One job per connection: a slow bank must neither hold up the others nor be asked twice.
		frappe.enqueue(
			"erpnext_finapi.sync.run_due",
			queue="long",
			timeout=1500,
			job_id=f"finapi-sync-{name}",
			deduplicate=True,
			connection=name,
		)
		queued.append(name)
	return queued


def run_due(connection: str) -> dict | None:
	"""Do what is due for one connection. Decided again here, because the job may have waited."""
	doc = frappe.get_doc("finAPI Bank Connection", connection)
	bank_fetch, read = _due(doc)
	if not (bank_fetch or read):
		return None

	if bank_fetch and _consent_expired(doc.consent_expiry):
		doc.db_set(
			{
				"status": "Update Required",
				"last_error": _("PSD2 consent has expired. Run 'Update connection' manually."),
			},
			update_modified=False,
		)
		monitoring.report_bank_fetch(doc, monitoring.tan_needed())
		return None

	if bank_fetch and _bank_fetches_today(doc) >= c.PSD2_UNATTENDED_UPDATES_PER_DAY:
		# Only possible after the times were changed during the day.
		bank_fetch = False
		if not read:
			return None

	return sync_connection(connection, update_bank=bank_fetch, log_if_nothing_new=False)


def _due(doc) -> tuple[bool, bool]:
	"""Whether the bank fetch and whether the read of this connection is due now."""
	now = now_datetime()
	auth_failures = int(doc.get(AUTH_RETRY_FIELD) or 0)
	if doc.status not in ("Connected", "Error"):
		return False, False
	if doc.status == "Error" and auth_failures >= MAX_CONSECUTIVE_AUTH_ERRORS:
		return False, False

	interval = int(doc.read_interval or DEFAULT_READ_INTERVAL)
	last_read = get_datetime(doc.last_read) if doc.last_read else None

	if doc.role != MASTER:
		if auth_failures:
			interval = max(interval, AUTH_RETRY_INTERVAL)
		return False, schedule.read_due(interval, now, last_read)

	bank_fetch = schedule.bank_fetch_due(
		[row.fetch_time for row in doc.fetch_times],
		now,
		get_datetime(doc.last_bank_fetch) if doc.last_bank_fetch else None,
		get_datetime(doc.schedule_changed_on) if doc.schedule_changed_on else None,
	)
	# A master in Error waits for its next bank fetch: only that shows whether the cause is gone.
	return bank_fetch, doc.status == "Connected" and schedule.read_due(interval, now, last_read)


def sync_connection(connection: str, *, update_bank: bool = False, log_if_nothing_new: bool = True) -> dict:
	"""Read one connection from finAPI and write a ``finAPI Sync Log``.

	``update_bank`` makes finAPI fetch from the bank first. Only the schedule passes it, and it
	has no effect unless the connection is the master.
	"""
	doc = frappe.get_doc("finAPI Bank Connection", connection)
	settings = frappe.get_single("finAPI Settings")
	has_retry_column = frappe.db.has_column("finAPI Bank Connection", AUTH_RETRY_FIELD)

	log = frappe.new_doc("finAPI Sync Log")
	log.bank_connection = doc.name
	log.sync_start = now_datetime()
	is_master = doc.role == MASTER
	update_bank = bool(update_bank and is_master and doc.finapi_connection_id)
	stamps = {"last_read": log.sync_start}
	if update_bank:
		stamps["last_bank_fetch"] = log.sync_start
	doc.db_set(stamps, update_modified=False)
	if update_bank and not frappe.flags.in_test:
		# A worker that dies during the download must not ask the bank again for the same time.
		frappe.db.commit()  # nosemgrep

	# Filled while the run goes on, so an aborted run still reports what it did.
	counts = Counter()
	problem = None

	try:
		client, token = get_user_session(doc.finapi_user)

		updated = False
		if update_bank:
			log.bank_fetch = 1
			updated = _update_bank_connection(doc, client=client, token=token)
		elif not is_master and doc.finapi_connection_id:
			_refresh_consent_expiry(doc, client=client, token=token)
		# On a master a mere read proves nothing about the bank access, so it clears no error.
		conclusive = updated or not is_master

		stale = _wait_for_download(doc, client=client, token=token) if updated else None

		# Even after a failed download finAPI may hold something new, so read in any case.
		warning = _import_transactions(doc, settings, client=client, token=token, counts=counts)
		if counts["created"]:
			run_bank_transaction_rules()

		# The cursor only moves when the data behind it is complete.
		if not stale and not warning and (conclusive or not doc.last_error):
			doc.db_set("last_sync", now_datetime(), update_modified=False)
		if has_retry_column and conclusive:
			doc.db_set(AUTH_RETRY_FIELD, 0, update_modified=False)

		if conclusive and (doc.status == "Error" or not (is_master and _consent_expired(doc.consent_expiry))):
			doc.db_set("status", "Connected", update_modified=False)

		if doc.status == "Update Required":
			if not doc.last_error:
				doc.db_set("last_error", _update_required_hint(doc), update_modified=False)
			log.status = "Partial"
			log.error_message = doc.last_error or warning
			problem = monitoring.tan_needed()
		elif stale:
			doc.db_set("last_error", stale, update_modified=False)
			log.status = "Partial"
			log.error_message = stale
			problem = monitoring.not_up_to_date()
		else:
			if conclusive or warning:
				doc.db_set("last_error", warning, update_modified=False)
			log.status = "Success"
			log.error_message = warning
	except Exception as e:
		message = str(e)[:1000]
		log.status = "Error"
		log.error_message = message
		problem = monitoring.run_failed(e)
		if doc.status == "Update Required":
			problem = monitoring.tan_needed()
			if not doc.last_error:
				doc.db_set("last_error", _update_required_hint(doc), update_modified=False)
		else:
			auth_failures = int(getattr(doc, AUTH_RETRY_FIELD, 0) or 0)
			if _is_credential_error(e):
				auth_failures += 1
				problem = monitoring.login_rejected(paused=auth_failures >= MAX_CONSECUTIVE_AUTH_ERRORS)
			last_error = message
			if auth_failures >= MAX_CONSECUTIVE_AUTH_ERRORS:
				pause_note = _(
					"Scheduled sync paused after {0} consecutive authentication failures. "
					"Fix the credentials and save the finAPI User or the bank connection."
				).format(auth_failures)
				last_error = f"{message}\n{pause_note}"[:1000]
			updates: dict = {"status": "Error", "last_error": last_error}
			if has_retry_column:
				updates[AUTH_RETRY_FIELD] = auth_failures
			doc.db_set(updates, update_modified=False)
		frappe.log_error(
			title=_("finAPI sync failed for {0}").format(connection), message=frappe.get_traceback()
		)
	finally:
		for key in ("fetched", "created", "known", "unclear", "skipped"):
			log.set(f"transactions_{key}", counts[key])
		log.sync_end = now_datetime()
		nothing_new = (
			log.status == "Success"
			and not log.bank_fetch
			and not log.error_message
			and not (counts["created"] or counts["unclear"])
		)
		# Reads run up to 96 times a day; "Last Read" on the connection shows that they do.
		if log_if_nothing_new or not nothing_new:
			log.insert(ignore_permissions=True)

	if update_bank:
		monitoring.report_bank_fetch(doc, problem)

	return {
		"connection": doc.name,
		"status": log.status,
		"fetched": counts["fetched"],
		"created": counts["created"],
		"known": counts["known"],
		"unclear": counts["unclear"],
		"skipped": counts["skipped"],
		"error": log.error_message,
	}


# --------------------------------------------------------------------------- #
# Stage 1 — make finAPI fetch from the bank
# --------------------------------------------------------------------------- #


def _refresh_consent_expiry(doc, *, client, token: str) -> None:
	"""The master renews the consent; a read-only connection learns the new date from finAPI."""
	try:
		payload = client.get_bank_connection(doc.finapi_connection_id, token=token)
	except FinApiError:
		return  # Only the date is missing; the transactions are read all the same.
	expiry = explicit_consent_expiry(payload)
	if expiry and expiry != doc.consent_expiry:
		doc.db_set("consent_expiry", expiry, update_modified=False)


def _update_bank_connection(doc, *, client, token: str) -> bool:
	"""Trigger an unattended update. Returns whether fresh data was fetched.

	Inside the 90-day consent window finAPI replays the stored secrets and no human is
	needed. If the bank insists on SCA there is nothing a scheduler can do — we flag the
	connection for a manual update and still read whatever finAPI already has. Any other
	failure raises so the run is recorded as ``Error`` without advancing ``last_sync``.
	"""
	try:
		client.update_bank_connection(
			token=token,
			bank_connection_id=doc.finapi_connection_id,
			interface=doc.interface or c.INTERFACE_XS2A,
		)
		return True
	except ScaChallengeRequired:
		updates: dict = {
			"status": "Update Required",
			"last_error": _(
				"The bank requires strong authentication (TAN). Run 'Update connection' manually."
			),
		}
		if frappe.db.has_column("finAPI Bank Connection", AUTH_RETRY_FIELD):
			updates[AUTH_RETRY_FIELD] = 0
		doc.db_set(updates, update_modified=False)
		return False


def _wait_for_download(doc, *, client, token: str) -> str | None:
	"""Wait until finAPI has the bank's data. Returns why it is not up to date, or None.

	finAPI answers the update request while the download is still running. Reading too early
	misses what is about to arrive, and a download that fails afterwards leaves the old data
	in place. Neither raises an error on its own, so both have to be asked for.
	"""
	deadline = time.monotonic() + c.DOWNLOAD_TIMEOUT_SECONDS
	while True:
		connection = client.get_bank_connection(doc.finapi_connection_id, token=token)
		if connection.get("updateStatus") != c.DOWNLOAD_IN_PROGRESS:
			break
		if time.monotonic() >= deadline:
			return _("finAPI is still downloading from the bank. The next run picks up the rest.")
		time.sleep(c.DOWNLOAD_POLL_SECONDS)

	used = doc.interface or c.INTERFACE_XS2A
	for interface in connection.get("interfaces") or []:
		outcome = interface.get("lastManualUpdate") or {}
		if interface.get("bankingInterface") != used or outcome.get("result") in (None, "OK"):
			continue
		raise FinApiError(
			_("The bank update failed: {0}").format(outcome.get("errorMessage") or outcome["result"]),
			# Counts towards the retry cap: repeating a rejected login can lock the bank access.
			status_code=422 if outcome["result"] == c.BANK_SERVER_REJECTION else None,
		)

	# "OK" above only means that the login worked; each account has its own result.
	linked = {str(row.finapi_account_id): row.bank_account for row in doc.accounts or [] if row.bank_account}
	failed = [
		linked[str(account.get("id"))]
		for account in client.get_accounts(token=token)
		if str(account.get("id")) in linked
		and any(
			i.get("bankingInterface") == used and i.get("status") == c.ACCOUNT_DOWNLOAD_FAILED
			for i in account.get("interfaces") or []
		)
	]
	if failed:
		return _("finAPI could not download new transactions from the bank for: {0}").format(
			", ".join(sorted(failed))
		)
	return None


# --------------------------------------------------------------------------- #
# Stage 2 — read finAPI and write native Bank Transactions
# --------------------------------------------------------------------------- #


def _import_transactions(doc, settings, *, client, token: str, counts: Counter) -> str | None:
	"""Create what is not on the account yet; count every transaction as created, known or unclear."""
	accounts = {
		str(row.finapi_account_id): row.bank_account for row in (doc.accounts or []) if row.bank_account
	}
	if not accounts:
		return _("No finAPI account is linked to an ERPNext Bank Account — nothing to import.")

	windows: dict[str, list[int]] = {}
	for account_id, bank_account in accounts.items():
		if account_id.isdigit():
			windows.setdefault(_sync_since(doc, settings, bank_account), []).append(int(account_id))

	transactions = []
	for since, account_ids in windows.items():
		page = client.get_transactions(token=token, account_ids=account_ids, min_import_date=since)
		if not isinstance(page, list) or not all(
			isinstance(t, dict) and t.get("id") not in (None, "") for t in page
		):
			raise FinApiError(_("finAPI did not return a valid transaction list."))
		transactions.extend(page)

	fetched = {}
	for transaction in transactions:
		bank_account = accounts.get(str(transaction.get("accountId")))
		if bank_account:
			fetched[transaction_id(transaction.get("id"))] = (transaction, bank_account)

	lock_bank_accounts(accounts.values())
	todo, records = _sort_out(fetched, set(accounts.values()), counts)

	new_questions = []
	for bank_account, items in todo.items():
		incoming = [_entry_of_transaction(transaction, bank_account) for transaction in items]
		decisions = matching.plan(incoming, _rows(bank_account, incoming, fetched))
		for transaction, entry, decision in zip(items, incoming, decisions, strict=True):
			record = records.get(entry.key)
			if decision.state == matching.NEW:
				name = create_bank_transaction(transaction, bank_account)
				if record:
					save_match(record, status="New", bank_transaction=name, reason=None)
				counts["created" if name else "known"] += 1
				continue
			unclear = decision.state == matching.UNCLEAR
			record = record or frappe.new_doc(MATCH)
			is_new_question = unclear and record.status != "Open"
			save_match(
				record,
				status="Open" if unclear else "Known",
				bank_transaction=decision.row,
				reason=decision.reason,
				collective=int(decision.collective),
				**_match_values(transaction, bank_account, doc.name),
			)
			if is_new_question:
				new_questions.append(record.name)
			counts["unclear" if unclear else "known"] += 1

	if new_questions:
		_notify_accountants(
			subject=_("finAPI: {0} transaction(s) wait for your decision").format(len(new_questions)),
			message=_(
				"They may be on the bank account already, so they have not been created. "
				"Open the list 'finAPI Transaction Match' and decide for each one."
			),
			document_name=doc.name,
		)

	_stamp_last_integration_date(accounts.values())
	return None


def forget_bank_transaction(doc, method=None) -> None:
	"""``on_trash`` of ``Bank Transaction``: what was matched to it is looked at again by the next sync."""
	frappe.db.set_value(MATCH, {"bank_transaction": doc.name}, "bank_transaction", None)


def lock_bank_accounts(bank_accounts) -> None:
	"""One writer per account: two syncs at once would both see the account without the new rows.

	Commits first, so that what is read after the lock includes what the other one committed.
	"""
	if not frappe.flags.in_test:
		frappe.db.commit()  # nosemgrep
	frappe.db.sql(
		"select `name` from `tabBank Account` where `name` in %(names)s order by `name` for update",
		{"names": sorted(set(bank_accounts))},
	)


def _sort_out(fetched: dict, bank_accounts: set, counts: Counter) -> tuple[dict, dict]:
	"""What has to be compared with the account, per bank account; and the records to update.

	Settled already are transactions this feed created and those it remembers. A remembered row that
	was cancelled or deleted since answers for nothing any more, so its transaction is looked at again,
	whether finAPI delivers it again or not.
	"""
	# Only the records this run needs: there is one for every transaction ever recognised.
	records = {r.transaction_id: r for r in _match_records({"transaction_id": ["in", list(fetched)]})}
	orphaned = frappe.db.sql(
		"""
		select m.`name` from `tabfinAPI Transaction Match` m
		left join `tabBank Transaction` t on t.`name` = m.`bank_transaction`
		where m.`bank_account` in %(accounts)s and (t.`name` is null or t.`docstatus` = 2)
		""",
		{"accounts": sorted(bank_accounts)},
		pluck=True,
	)

	items = dict(fetched)
	for name in orphaned:
		record = frappe.get_doc(MATCH, name)
		records[record.transaction_id] = record
		if record.transaction_id not in items:
			items[record.transaction_id] = (frappe.parse_json(record.payload), record.bank_account)

	todo = {}
	for key, (transaction, bank_account) in items.items():
		record = records.get(key)
		if frappe.db.exists("Bank Transaction", {"transaction_id": key}):
			if key in fetched:
				counts["fetched"] += 1
				counts["known"] += 1
			continue
		counts["fetched"] += 1
		if transaction.get("isAdjustingEntry"):
			# Invented by finAPI to make balance and transactions add up; the bank never booked it.
			counts["skipped"] += 1
			continue
		if record and _live(record.bank_transaction):
			counts["unclear" if record.status == "Open" else "known"] += 1
			continue
		todo.setdefault(bank_account, []).append(transaction)
	return todo, records


def _match_records(filters: dict) -> list:
	if not filters["transaction_id"][1]:
		return []
	return [frappe.get_doc(MATCH, name) for name in frappe.get_all(MATCH, filters, pluck="name")]


def _live(bank_transaction: str | None) -> bool:
	if not bank_transaction:
		return False
	return frappe.db.get_value("Bank Transaction", bank_transaction, "docstatus") in (0, 1)


def _rows(bank_account: str, incoming: list, fetched: dict) -> list[matching.Entry]:
	"""The transactions on the account that do not answer for a fetched one yet."""
	days = [day for entry in incoming for day in (entry.date, entry.value_date) if day]
	if not days:
		return []
	rows = frappe.get_all(
		"Bank Transaction",
		filters={
			"bank_account": bank_account,
			"docstatus": ["<", 2],
			"date": [
				"between",
				[add_days(min(days), -matching.NEAR_DAYS), add_days(max(days), matching.NEAR_DAYS)],
			],
		},
		fields=[
			"name",
			"date",
			"deposit",
			"withdrawal",
			"currency",
			"description",
			"reference_number",
			"bank_party_name",
			"bank_party_iban",
			"transaction_id",
		],
		order_by="date asc, name asc",
	)
	taken = set()
	if rows:
		taken = set(
			frappe.get_all(
				MATCH,
				{
					"bank_account": bank_account,
					"bank_transaction": ["in", [r.name for r in rows]],
					"status": ["in", ["Open", "Known", "Same"]],
				},
				pluck="bank_transaction",
			)
		)
	return [
		matching.Entry(
			key=row.name,
			date=getdate(row.date),
			amount=_money(flt(row.deposit) - flt(row.withdrawal)),
			currency=row.currency or "",
			party=row.bank_party_name or "",
			iban=row.bank_party_iban or "",
			purpose=row.description or "",
			reference=row.reference_number or "",
			feed=(row.transaction_id or "").startswith(TRANSACTION_ID_PREFIX),
		)
		for row in rows
		if row.name not in taken and row.transaction_id not in fetched
	]


def _money(value) -> Decimal:
	return Decimal(f"{flt(value):.2f}")


def _entry_of_transaction(transaction: dict, bank_account: str) -> matching.Entry:
	values = map_transaction(transaction, bank_account)
	return matching.Entry(
		key=values["transaction_id"],
		date=values["date"],
		value_date=parse_date(transaction.get("valueDate")),
		amount=_money(values["deposit"] - values["withdrawal"]),
		currency=values["currency"] or "",
		party=values["bank_party_name"] or "",
		iban=values["bank_party_iban"] or "",
		purpose=transaction.get("purpose") or "",
		reference=transaction.get("endToEndReference") or "",
	)


def _match_values(transaction: dict, bank_account: str, connection: str) -> dict:
	values = map_transaction(transaction, bank_account)
	return {
		"transaction_id": values["transaction_id"],
		"bank_account": bank_account,
		"bank_connection": connection,
		"date": values["date"],
		"value_date": parse_date(transaction.get("valueDate")),
		"amount": values["deposit"] - values["withdrawal"],
		"currency": values["currency"],
		"party_name": (values["bank_party_name"] or "")[:140],
		"party_iban": (values["bank_party_iban"] or "")[:140],
		"purpose": transaction.get("purpose"),
		"reference": values["reference_number"],
		"payload": frappe.as_json(transaction),
	}


def save_match(match, **values) -> None:
	match.update(values)
	match.flags.from_feed = True
	# The rights belong to the action that leads here, not to the record.
	match.save(ignore_permissions=True)


def _sync_since(doc, settings, bank_account: str) -> str:
	"""The ``minImportDate`` cursor.

	Filtering on finAPI's *import* date is what makes this incremental: a transaction the
	bank booked days ago but only delivered today is still picked up. The overlap re-reads
	a little on purpose — duplicates cost nothing, gaps are silent.

	``last_sync`` belongs to the connection. An account linked later has never been read, which
	its empty ``last_integration_date`` tells, and gets the full initial window.
	"""
	if doc.last_sync and frappe.db.get_value("Bank Account", bank_account, "last_integration_date"):
		overlap = int(settings.sync_overlap_days or 2)
		return str(getdate(add_days(doc.last_sync, -overlap)))

	initial = int(settings.initial_sync_days or 90)
	return str(getdate(add_days(today(), -initial)))


def create_bank_transaction(transaction: dict, bank_account: str) -> str | None:
	"""Create and submit one native ``Bank Transaction``. Returns its name, or None if the id exists.

	The ``transaction_id`` check is the last line of defence; what other sources wrote is
	recognised before, in :mod:`erpnext_finapi.finapi.matching`.
	"""
	external_id = transaction_id(transaction.get("id"))
	if frappe.db.exists("Bank Transaction", {"transaction_id": external_id}):
		return None

	doc = frappe.get_doc(map_transaction(transaction, bank_account))
	frappe.db.savepoint("finapi_transaction")
	try:
		doc.insert(ignore_permissions=True)
		doc.submit()
	except Exception:
		# No draft stays behind: it would pass for imported at the next run.
		# After a deadlock the database has dropped the savepoint already; the cause must
		# reach the log, not the complaint about the savepoint.
		with contextlib.suppress(Exception):
			frappe.db.rollback(save_point="finapi_transaction")
		raise
	return doc.name


def _stamp_last_integration_date(bank_accounts) -> None:
	"""Keep the native ``last_integration_date`` current, like ERPNext's own feeds do."""
	for bank_account in set(bank_accounts):
		frappe.db.set_value("Bank Account", bank_account, "last_integration_date", today())


# --------------------------------------------------------------------------- #
# Stage 3 — let ERPNext's Bank Transaction Rules classify what we just imported
# --------------------------------------------------------------------------- #

# Private on purpose: the public ``run_rule_evaluation`` is the whitelisted button handler
# (permission check + enqueue). Feeds and the built-in statement import need the worker.
RULE_EVALUATION = "erpnext.accounts.doctype.bank_transaction_rule.bank_transaction_rule._run_rule_evaluation"


def run_bank_transaction_rules(*, now: bool = False) -> bool:
	"""Queue ERPNext's own rule evaluation for the transactions this run created.

	ERPNext v16 ships ``Bank Transaction Rule`` (from Mint): a prioritised list of
	description and amount conditions that classifies an unreconciled transaction as
	Bank Entry, Payment Entry or Transfer. It only records the match
	(``matched_transaction_rule``) — nothing is posted, a person still confirms it in
	the banking UI. Mint's statement import runs the rules right after importing, and a
	bank feed must behave the same; otherwise the feed's transactions sit unclassified
	until someone presses "Run Rules" or enables the hourly job in Accounts Settings.

	Evaluation is idempotent (``is_rule_evaluated``), so overlapping runs cost nothing.
	Returns whether an evaluation was queued. ``now`` runs it inline (tests, CLI).
	"""
	if not frappe.db.exists("DocType", "Bank Transaction Rule"):
		return False  # ERPNext < v16 — nothing to run
	if not frappe.db.count("Bank Transaction Rule"):
		return False

	try:
		evaluate = frappe.get_attr(RULE_EVALUATION)
	except (ImportError, AttributeError):
		# A silent no-op would be the worst outcome: say loudly that the hook moved.
		frappe.log_error(
			title=_("finAPI: Bank Transaction Rule evaluation not found"),
			message=f"{RULE_EVALUATION} does not exist on this ERPNext version — rules were not run.",
		)
		return False

	try:
		# The new rows are still inside this transaction; a worker must not start
		# before they are committed or it evaluates against an empty set.
		frappe.enqueue(evaluate, force_evaluate=False, now=now, enqueue_after_commit=not now)
	except Exception:
		# The import itself succeeded — record the rule failure, do not fail the sync.
		frappe.log_error(
			title=_("finAPI: could not queue Bank Transaction Rule evaluation"),
			message=frappe.get_traceback(),
		)
		return False
	return True


# --------------------------------------------------------------------------- #
# PSD2 consent watchdog
# --------------------------------------------------------------------------- #


def check_consent_expiry() -> list[str]:
	"""Warn before a 90-day consent lapses — an expired consent kills the sync silently."""
	settings = frappe.get_single("finAPI Settings")
	warning_days = int(settings.consent_warning_days or 14)
	deadline = add_days(now_datetime(), warning_days)

	connections = frappe.get_all(
		"finAPI Bank Connection",
		filters={
			# Only the master can renew the consent, so only there somebody has to act.
			"role": MASTER,
			"sync_enabled": 1,
			"status": ["in", ["Connected", "Error", "Update Required"]],
			"consent_expiry": ["<=", deadline],
		},
		fields=["name", "connection_name", "consent_expiry", "last_error"],
	)

	for connection in connections:
		expired = getdate(connection.consent_expiry) <= getdate(today())
		if expired:
			updates: dict = {"status": "Update Required"}
			if not connection.last_error:
				updates["last_error"] = _("PSD2 consent has expired. Run 'Update connection' manually.")
			frappe.db.set_value("finAPI Bank Connection", connection.name, updates)

		_notify_accountants(
			subject=(
				_("finAPI: consent for {0} has expired").format(connection.connection_name)
				if expired
				else _("finAPI: consent for {0} expires on {1}").format(
					connection.connection_name, connection.consent_expiry
				)
			),
			message=_(
				"PSD2 requires renewed strong authentication at regular intervals. "
				"Open the bank connection and run 'Update connection' — without it the "
				"transaction sync stops delivering new transactions."
			),
			document_name=connection.name,
		)

	return [connection.name for connection in connections]


def _notify_accountants(*, subject: str, message: str, document_name: str) -> None:
	users = frappe.get_all(
		"Has Role",
		filters={"role": ["in", ["Accounts Manager", "System Manager"]], "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)

	for user in set(users):
		if not frappe.db.get_value("User", user, "enabled"):
			continue
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"subject": subject,
				"email_content": message,
				"for_user": user,
				"type": "Alert",
				"document_type": "finAPI Bank Connection",
				"document_name": document_name,
			}
		).insert(ignore_permissions=True)

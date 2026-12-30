# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Scheduled sync error recovery, unattended retry cap, consent skip, and corrupt responses.

Exercises the full path from ``tasks.sync_all_bank_connections`` through ``FinApiClient`` and
``requests`` against an in-process localhost HTTP server. All data is invented; no external
network call is made.
"""

from __future__ import annotations

import itertools
import json
import random
import socket
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.utils import add_days, flt, now_datetime, today

try:
	from frappe.tests import IntegrationTestCase
except ImportError:  # frappe < v16
	from frappe.tests.utils import FrappeTestCase as IntegrationTestCase

from erpnext_finapi import sync, tasks
from erpnext_finapi.erpnext_finapi.doctype.finapi_bank_connection.finapi_bank_connection import (
	sync_now_foreground,
)
from erpnext_finapi.finapi import constants as c

BANK = "_Test finAPI Recovery Bank"
IBAN = "DE02120300000000202051"
ids = itertools.count(810000)


def _closed_local_url() -> str:
	with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
		sock.bind(("127.0.0.1", 0))
		port = sock.getsockname()[1]
	return f"http://127.0.0.1:{port}"


class _MockFinApiServer:
	"""Minimal local HTTP server speaking finAPI V2 routes for deterministic fault injection."""

	def __init__(self):
		self.requests: list[dict] = []
		self._lock = threading.Lock()
		self.routes: dict[str, list | tuple | object] = {}
		self._reset_defaults()

		outer = self

		class Handler(BaseHTTPRequestHandler):
			def do_GET(self):
				self._dispatch("GET")

			def do_POST(self):
				self._dispatch("POST")

			def _dispatch(self, method: str):
				length = int(self.headers.get("Content-Length") or 0)
				raw_body = self.rfile.read(length) if length else b""
				parsed_url = urlsplit(self.path)
				entry = {
					"method": method,
					"path": parsed_url.path,
					"query": parsed_url.query,
					"body": raw_body.decode("utf-8", "replace"),
				}
				with outer._lock:
					outer.requests.append(entry)
					spec = outer._next_response(parsed_url.path)

				status, payload = spec(entry) if callable(spec) else spec
				if isinstance(payload, bytes):
					wire = payload
					content_type = "text/html; charset=utf-8"
				elif isinstance(payload, str):
					wire = payload.encode("utf-8")
					content_type = "text/plain; charset=utf-8"
				else:
					wire = json.dumps(payload).encode("utf-8")
					content_type = "application/json"

				self.send_response(status)
				self.send_header("Content-Type", content_type)
				self.send_header("Content-Length", str(len(wire)))
				self.end_headers()
				self.wfile.write(wire)

			def log_message(self, format, *args):
				return

		self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.port = self._httpd.server_address[1]
		self.base_url = f"http://127.0.0.1:{self.port}"
		self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
		self._thread.start()

	def _reset_defaults(self):
		self.routes = {
			c.EP_TOKEN: (200, {"access_token": "tok-local"}),
			c.EP_BANK_CONNECTIONS_UPDATE: (200, {"id": 1}),
			c.EP_TRANSACTIONS: (200, {"transactions": []}),
		}

	def _next_response(self, path: str):
		configured = self.routes.get(path, (200, {}))
		if isinstance(configured, list):
			if len(configured) > 1:
				return configured.pop(0)
			return configured[0]
		return configured

	def clear_requests(self):
		with self._lock:
			self.requests.clear()

	def close(self):
		self._httpd.shutdown()
		self._httpd.server_close()
		self._thread.join(timeout=2)


class TestSyncRecovery(IntegrationTestCase):
	def setUp(self):
		self.company = frappe.db.get_value("Company", {}, "name")
		if not self.company:
			self.skipTest("no Company on this site")
		self.bank_group = (
			frappe.db.get_value(
				"Account", {"company": self.company, "account_type": "Bank", "is_group": 1}, "name"
			)
			or frappe.db.get_value(
				"Account", {"company": self.company, "account_type": "Bank", "is_group": 0}, "parent_account"
			)
			or frappe.db.get_value(
				"Account", {"company": self.company, "root_type": "Asset", "is_group": 1}, "name"
			)
		)
		if not self.bank_group:
			self.skipTest("no Asset or Bank Accounts group on this site")

		# Isolate scheduled runs from any other connection present on the bench.
		prior_enabled = frappe.get_all("finAPI Bank Connection", {"sync_enabled": 1}, pluck="name")
		for name in prior_enabled:
			frappe.db.set_value("finAPI Bank Connection", name, "sync_enabled", 0, update_modified=False)
		self.addCleanup(self._restore_enabled, prior_enabled)

		self.server = _MockFinApiServer()
		self.addCleanup(self.server.close)

		host_patch = patch.dict(c.API_HOSTS, {c.SANDBOX: self.server.base_url})
		host_patch.start()
		self.addCleanup(host_patch.stop)

		settle_patch = patch.object(c, "DOWNLOAD_POLL_SECONDS", 0)
		settle_patch.start()
		self.addCleanup(settle_patch.stop)

		rules_patch = patch.object(sync, "run_bank_transaction_rules", return_value=False)
		rules_patch.start()
		self.addCleanup(rules_patch.stop)

		settings = frappe.get_single("finAPI Settings")
		settings.environment = c.SANDBOX
		settings.sandbox_data_client_id = "sandbox-client"
		settings.sandbox_data_client_secret = "sandbox-secret"
		settings.auto_sync = 1
		settings.flags.ignore_permissions = True
		settings.save()

	@staticmethod
	def _restore_enabled(names: list[str]) -> None:
		for name in names:
			if frappe.db.exists("finAPI Bank Connection", name):
				frappe.db.set_value("finAPI Bank Connection", name, "sync_enabled", 1, update_modified=False)

	def _make_connection(self, **overrides) -> tuple[str, str, int, str]:
		suffix = frappe.generate_hash(length=8)
		if not frappe.db.exists("Bank", BANK):
			frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert(ignore_permissions=True)

		gl = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": f"_Test recovery {suffix}",
				"parent_account": self.bank_group,
				"company": self.company,
				"account_type": "Bank",
				"account_currency": "EUR",
			}
		).insert(ignore_permissions=True)

		bank_account = (
			frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": f"_Test recovery {suffix}",
					"bank": BANK,
					"is_company_account": 1,
					"company": self.company,
					"account": gl.name,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

		username = f"finapi-recovery-{suffix}"
		frappe.get_doc(
			{
				"doctype": "finAPI User",
				"company": self.company,
				"environment": c.SANDBOX,
				"finapi_username": username,
				"finapi_password": "sandbox-user-pw",
			}
		).insert(ignore_permissions=True)

		account_id = next(ids)
		connection_id = next(ids)
		values = {
			"doctype": "finAPI Bank Connection",
			"connection_name": f"_Test recovery {suffix}",
			"finapi_user": username,
			"finapi_connection_id": str(connection_id),
			"status": "Connected",
			"sync_enabled": 1,
			"accounts": [{"finapi_account_id": str(account_id), "bank_account": bank_account}],
			**overrides,
		}
		connection = frappe.get_doc(values).insert(ignore_permissions=True).name
		return connection, bank_account, account_id, username

	@staticmethod
	def _tx(account_id: int, amount: float = -42.50, **extra) -> dict:
		return {
			"id": next(ids),
			"accountId": account_id,
			"amount": amount,
			"currency": "EUR",
			"bankBookingDate": "2026-09-15",
			"valueDate": "2026-09-15",
			"purpose": f"Invoice INV-2026-{next(ids)}",
			"counterpartName": "Sample Supplier Ltd",
			"counterpartIban": IBAN,
			**extra,
		}

	@staticmethod
	def _bank_rows(bank_account: str) -> list:
		return frappe.get_all(
			"Bank Transaction",
			{"bank_account": bank_account, "docstatus": 1},
			["name", "deposit", "withdrawal", "transaction_id"],
		)

	@staticmethod
	def _logs(connection: str) -> list:
		return frappe.get_all(
			"finAPI Sync Log",
			{"bank_connection": connection},
			["name", "status", "error_message", "transactions_fetched", "transactions_created"],
			order_by="creation asc",
		)

	# -- 1. Transient errors recover on the next scheduled run -------------- #

	def test_recovers_after_unreachable_service(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		with patch.dict(c.API_HOSTS, {c.SANDBOX: _closed_local_url()}):
			first = tasks.sync_all_bank_connections()

		self.assertEqual(len(first), 1)
		self.assertEqual(first[0]["status"], "Error")
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		second = tasks.sync_all_bank_connections()
		self.assertEqual(len(second), 1)
		self.assertEqual(second[0]["status"], "Success")
		self.assertEqual(second[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_recovers_after_401_error(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TOKEN] = [
			(401, {"errors": [{"message": "Invalid user credentials"}]}),
			(200, {"access_token": "tok-local"}),
		]
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		first = tasks.sync_all_bank_connections()
		self.assertEqual(first[0]["status"], "Error")
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		second = tasks.sync_all_bank_connections()
		self.assertEqual(len(second), 1)
		self.assertEqual(second[0]["status"], "Success")
		self.assertEqual(second[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_recovers_after_500_on_transactions(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = [
			(500, {"errors": [{"message": "Upstream database error"}]}),
			(200, {"transactions": [self._tx(account_id)]}),
		]

		first = tasks.sync_all_bank_connections()
		self.assertEqual(first[0]["status"], "Error")
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		second = tasks.sync_all_bank_connections()
		self.assertEqual(len(second), 1)
		self.assertEqual(second[0]["status"], "Success")
		self.assertEqual(second[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_recovers_after_500_on_bank_update(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = [
			(500, {"errors": [{"message": "Bank connector unavailable"}]}),
			(200, {"id": 1}),
		]
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		first = tasks.sync_all_bank_connections()
		self.assertEqual(first[0]["status"], "Error")
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_sync"))
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		second = tasks.sync_all_bank_connections()
		self.assertEqual(len(second), 1)
		self.assertEqual(second[0]["status"], "Success")
		self.assertEqual(second[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	# -- 2. Permanent credential failure cap & recovery --------------------- #

	def test_permanent_auth_failure_is_capped_at_four_attempts(self):
		connection, _, _, _ = self._make_connection()
		self.server.routes[c.EP_TOKEN] = (401, {"errors": [{"message": "Bad credentials"}]})

		base = now_datetime()
		for step in range(8):
			with patch.object(sync, "now_datetime", return_value=add_days(base, step)):
				tasks.sync_all_bank_connections()

		token_calls = [r for r in self.server.requests if r["path"] == c.EP_TOKEN]
		self.assertEqual(len(token_calls), c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(len(self._logs(connection)), c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")

	def test_permanent_bank_update_rejection_is_capped_at_four_attempts(self):
		connection, _, _, _ = self._make_connection()
		self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = (
			422,
			{"errors": [{"message": "Stored bank PIN rejected"}]},
		)

		base = now_datetime()
		for step in range(8):
			with patch.object(sync, "now_datetime", return_value=add_days(base, step)):
				tasks.sync_all_bank_connections()

		update_calls = [r for r in self.server.requests if r["path"] == c.EP_BANK_CONNECTIONS_UPDATE]
		self.assertEqual(len(update_calls), c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(len(self._logs(connection)), c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")

	def test_recovers_with_german_locale_active(self):
		previous_lang = getattr(frappe.local, "lang", None)
		frappe.local.lang = "de"
		if previous_lang is None:
			self.addCleanup(delattr, frappe.local, "lang")
		else:
			self.addCleanup(setattr, frappe.local, "lang", previous_lang)

		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = [
			(500, {"errors": [{"message": "Temporary error"}]}),
			(200, {"transactions": [self._tx(account_id)]}),
		]

		first = tasks.sync_all_bank_connections()
		self.assertEqual(first[0]["status"], "Error")
		second = tasks.sync_all_bank_connections()
		self.assertEqual(second[0]["status"], "Success")
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_saving_user_credentials_resets_cap_for_next_scheduled_run(self):
		connection, bank_account, account_id, username = self._make_connection()
		self.server.routes[c.EP_TOKEN] = (401, {"errors": [{"message": "Bad credentials"}]})
		for _ in range(c.PSD2_UNATTENDED_UPDATES_PER_DAY + 1):
			tasks.sync_all_bank_connections()

		self.server.clear_requests()
		self.assertEqual(tasks.sync_all_bank_connections(), [])
		self.assertEqual(len(self.server.requests), 0)

		user_doc = frappe.get_doc("finAPI User", username)
		user_doc.finapi_password = "updated-user-pw"
		user_doc.flags.ignore_permissions = True
		user_doc.save()

		self.server.routes[c.EP_TOKEN] = (200, {"access_token": "tok-fresh"})
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		resumed = tasks.sync_all_bank_connections()
		self.assertEqual(len(resumed), 1)
		self.assertEqual(resumed[0]["status"], "Success")
		self.assertEqual(resumed[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_manual_sync_recovers_capped_connection(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TOKEN] = (401, {"errors": [{"message": "Bad credentials"}]})
		for _ in range(c.PSD2_UNATTENDED_UPDATES_PER_DAY + 1):
			tasks.sync_all_bank_connections()

		self.server.routes[c.EP_TOKEN] = (200, {"access_token": "tok-manual"})
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		manual = sync.sync_connection(
			connection, update_bank=True, psu_headers={"PSU-IP-Address": "203.0.113.9"}
		)
		self.assertEqual(manual["status"], "Success")
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		scheduled = tasks.sync_all_bank_connections()
		self.assertEqual(len(scheduled), 1)
		self.assertEqual(scheduled[0]["status"], "Success")
		self.assertEqual(len(self._bank_rows(bank_account)), 2)

	def test_existing_error_connection_in_stock_recovers(self):
		connection, bank_account, account_id, _ = self._make_connection(
			status="Error", last_error="Pre-existing outage before upgrade"
		)
		for _ in range(5):
			frappe.get_doc(
				{
					"doctype": "finAPI Sync Log",
					"bank_connection": connection,
					"status": "Error",
					"sync_start": add_days(now_datetime(), -3),
					"sync_end": add_days(now_datetime(), -3),
					"error_message": "Historical error",
				}
			).insert(ignore_permissions=True)

		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		results = tasks.sync_all_bank_connections()

		self.assertEqual(len(results), 1)
		self.assertEqual(results[0]["status"], "Success")
		self.assertEqual(results[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	# -- 3. Corrupt HTTP 200 transaction responses -------------------------- #

	def test_non_json_200_on_transactions_logs_error(self):
		connection, bank_account, _, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (200, b"<html>502 Bad Gateway</html>")

		results = tasks.sync_all_bank_connections()
		self.assertEqual(len(results), 1)
		self.assertEqual(results[0]["status"], "Error")
		self.assertTrue(results[0]["error"])
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_sync"))
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Error")
		self.assertTrue(log.error_message)

	def test_json_without_transactions_logs_error(self):
		connection, bank_account, _, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"status": "maintenance"})

		results = tasks.sync_all_bank_connections()
		self.assertEqual(len(results), 1)
		self.assertEqual(results[0]["status"], "Error")
		self.assertIn("transactions", results[0]["error"])
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_sync"))
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Error")
		self.assertIn("transactions", log.error_message)

	def test_empty_valid_transactions_list_is_success(self):
		connection, bank_account, _, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (
			200,
			{"transactions": [], "paging": {"page": 1, "perPage": 500, "pageCount": 0, "totalCount": 0}},
		)

		results = tasks.sync_all_bank_connections()
		self.assertEqual(len(results), 1)
		self.assertEqual(results[0]["status"], "Success")
		self.assertEqual(results[0]["fetched"], 0)
		self.assertEqual(results[0]["created"], 0)
		self.assertIsNone(results[0]["error"])
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNotNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_sync"))
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Success")
		self.assertIsNone(log.error_message)

	# -- 4. Connections requiring human consent / TAN are skipped at night -- #

	def test_update_required_connection_is_not_queried_at_night(self):
		connection, _, _, _ = self._make_connection(status="Update Required")

		results = tasks.sync_all_bank_connections()
		self.assertEqual(results, [])
		self.assertEqual(len(self.server.requests), 0)
		self.assertEqual(len(self._logs(connection)), 0)

	def test_sca_challenge_stops_subsequent_nightly_runs(self):
		connection, _, _, _ = self._make_connection()
		self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = (
			510,
			{
				"errors": [
					{"multiStepAuthentication": {"hash": "sca-1", "status": "CHALLENGE_RESPONSE_REQUIRED"}}
				]
			},
		)
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": []})

		first = tasks.sync_all_bank_connections()
		self.assertEqual(len(first), 1)
		self.assertEqual(first[0]["status"], "Partial")
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)

		self.server.clear_requests()
		second = tasks.sync_all_bank_connections()
		self.assertEqual(second, [])
		self.assertEqual(len(self.server.requests), 0)

	def test_expired_consent_is_not_queried_at_night(self):
		connection, _, _, _ = self._make_connection(
			status="Connected", consent_expiry=add_days(now_datetime(), -1)
		)

		results = tasks.sync_all_bank_connections()
		self.assertEqual(results, [])
		self.assertEqual(len(self.server.requests), 0)
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)

	def test_check_consent_expiry_flags_expired_error_connection(self):
		connection, _, _, _ = self._make_connection(
			status="Error", consent_expiry=add_days(now_datetime(), -2)
		)

		warned = tasks.check_consent_expiry()
		self.assertIn(connection, warned)
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)

	def test_stage_one_510_and_stage_two_500_keeps_update_required(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = (
			510,
			{
				"errors": [
					{
						"multiStepAuthentication": {
							"hash": "sca-500",
							"status": "CHALLENGE_RESPONSE_REQUIRED",
						}
					}
				]
			},
		)
		self.server.routes[c.EP_TRANSACTIONS] = (
			500,
			{"errors": [{"message": "Transactions backend down"}]},
		)

		first = tasks.sync_all_bank_connections()
		self.assertEqual(len(first), 1)
		self.assertEqual(first[0]["status"], "Error")
		self.assertIn("Transactions backend down", first[0]["error"])
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)
		last_error = frappe.db.get_value("finAPI Bank Connection", connection, "last_error") or ""
		self.assertIn("TAN", last_error)
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_sync"))
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Error")
		self.assertIn("Transactions backend down", log.error_message)

		self.server.clear_requests()
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		second = tasks.sync_all_bank_connections()
		self.assertEqual(second, [])
		self.assertEqual(len(self.server.requests), 0)

	def test_update_required_sync_now_401_stays_update_required(self):
		tan_hint = "The bank requires strong authentication (TAN). Run 'Update connection' manually."
		connection, _, _, _ = self._make_connection(status="Update Required", last_error=tan_hint)
		self.server.routes[c.EP_TOKEN] = (401, {"errors": [{"message": "Bad credentials"}]})

		manual = sync_now_foreground(connection)
		self.assertEqual(manual["status"], "Error")
		self.assertIn("Bad credentials", manual["error"])
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)
		self.assertIn("TAN", frappe.db.get_value("finAPI Bank Connection", connection, "last_error") or "")

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Error")
		self.assertIn("Bad credentials", log.error_message)

		self.server.clear_requests()
		self.assertEqual(tasks.sync_all_bank_connections(), [])
		self.assertEqual(len(self.server.requests), 0)

	def test_update_required_sync_now_500_stays_update_required(self):
		tan_hint = "The bank requires strong authentication (TAN). Run 'Update connection' manually."
		connection, _, _, _ = self._make_connection(status="Update Required", last_error=tan_hint)
		self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = (
			500,
			{"errors": [{"message": "Bank update server error"}]},
		)

		manual = sync_now_foreground(connection)
		self.assertEqual(manual["status"], "Error")
		self.assertIn("Bank update server error", manual["error"])
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)
		self.assertIn("TAN", frappe.db.get_value("finAPI Bank Connection", connection, "last_error") or "")

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Error")
		self.assertIn("Bank update server error", log.error_message)

		self.server.clear_requests()
		self.assertEqual(tasks.sync_all_bank_connections(), [])
		self.assertEqual(len(self.server.requests), 0)

	def test_update_required_sync_now_transactions_500_stays_update_required(self):
		tan_hint = "The bank requires strong authentication (TAN). Run 'Update connection' manually."
		connection, _, _, _ = self._make_connection(status="Update Required", last_error=tan_hint)
		self.server.routes[c.EP_TRANSACTIONS] = (
			500,
			{"errors": [{"message": "Transactions read error"}]},
		)

		manual = sync_now_foreground(connection)
		self.assertEqual(manual["status"], "Error")
		self.assertIn("Transactions read error", manual["error"])
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)
		self.assertIn("TAN", frappe.db.get_value("finAPI Bank Connection", connection, "last_error") or "")

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Error")
		self.assertIn("Transactions read error", log.error_message)

		self.server.clear_requests()
		self.assertEqual(tasks.sync_all_bank_connections(), [])
		self.assertEqual(len(self.server.requests), 0)

	def test_update_required_sync_now_unreachable_stays_update_required(self):
		tan_hint = "The bank requires strong authentication (TAN). Run 'Update connection' manually."
		connection, _, _, _ = self._make_connection(status="Update Required", last_error=tan_hint)

		with patch.dict(c.API_HOSTS, {c.SANDBOX: _closed_local_url()}):
			manual = sync_now_foreground(connection)

		self.assertEqual(manual["status"], "Error")
		self.assertTrue(manual["error"])
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Update Required"
		)
		self.assertIn("TAN", frappe.db.get_value("finAPI Bank Connection", connection, "last_error") or "")

		(log,) = self._logs(connection)
		self.assertEqual(log.status, "Error")

		self.server.clear_requests()
		self.assertEqual(tasks.sync_all_bank_connections(), [])
		self.assertEqual(len(self.server.requests), 0)

	# -- 5. Extended outages (> 4 runs) & mixed auth/outage sequences ------- #

	def test_recovers_after_six_unreachable_runs(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		with patch.dict(c.API_HOSTS, {c.SANDBOX: _closed_local_url()}):
			for _ in range(6):
				outage = tasks.sync_all_bank_connections()
				self.assertEqual(len(outage), 1)
				self.assertEqual(outage[0]["status"], "Error")

		self.assertEqual(len(self._logs(connection)), 6)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		recovered = tasks.sync_all_bank_connections()
		self.assertEqual(len(recovered), 1)
		self.assertEqual(recovered[0]["status"], "Success")
		self.assertEqual(recovered[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_recovers_after_six_503_runs(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (
			503,
			{"errors": [{"message": "Service temporarily unavailable"}]},
		)

		for _ in range(6):
			outage = tasks.sync_all_bank_connections()
			self.assertEqual(len(outage), 1)
			self.assertEqual(outage[0]["status"], "Error")

		self.assertEqual(len(self._logs(connection)), 6)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Error")
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		recovered = tasks.sync_all_bank_connections()
		self.assertEqual(len(recovered), 1)
		self.assertEqual(recovered[0]["status"], "Success")
		self.assertEqual(recovered[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_recovers_after_six_corrupt_response_runs(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (200, b"<html>502 Bad Gateway</html>")

		for _ in range(6):
			outage = tasks.sync_all_bank_connections()
			self.assertEqual(len(outage), 1)
			self.assertEqual(outage[0]["status"], "Error")

		self.assertEqual(len(self._logs(connection)), 6)
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_sync"))
		self.assertEqual(len(self._bank_rows(bank_account)), 0)

		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		recovered = tasks.sync_all_bank_connections()
		self.assertEqual(len(recovered), 1)
		self.assertEqual(recovered[0]["status"], "Success")
		self.assertEqual(recovered[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_outages_after_transient_401_do_not_trigger_cap(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TOKEN] = [
			(401, {"errors": [{"message": "Transient auth hiccup"}]}),
			(200, {"access_token": "tok-local"}),
		]
		self.server.routes[c.EP_TRANSACTIONS] = (
			503,
			{"errors": [{"message": "Upstream maintenance"}]},
		)

		for _ in range(5):
			res = tasks.sync_all_bank_connections()
			self.assertEqual(len(res), 1)
			self.assertEqual(res[0]["status"], "Error")

		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		recovered = tasks.sync_all_bank_connections()
		self.assertEqual(len(recovered), 1)
		self.assertEqual(recovered[0]["status"], "Success")
		self.assertEqual(recovered[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_outages_between_401_errors_do_not_reset_or_trigger_cap(self):
		connection, _, _, _ = self._make_connection()
		auth_attempts = 0

		def schedule_step(kind: str):
			nonlocal auth_attempts
			self.server._reset_defaults()
			if kind == "401":

				def reject_token(_entry):
					nonlocal auth_attempts
					auth_attempts += 1
					return 401, {"errors": [{"message": "Bad credentials"}]}

				self.server.routes[c.EP_TOKEN] = reject_token
				return tasks.sync_all_bank_connections()
			if kind == "503":
				self.server.routes[c.EP_TOKEN] = (503, {"errors": [{"message": "Gateway unavailable"}]})
				return tasks.sync_all_bank_connections()
			if kind == "corrupt":
				self.server.routes[c.EP_TRANSACTIONS] = (200, b"<html>truncated</html>")
				return tasks.sync_all_bank_connections()
			with patch.dict(c.API_HOSTS, {c.SANDBOX: _closed_local_url()}):
				return tasks.sync_all_bank_connections()

		for kind in ("401", "503", "401", "unreachable", "401", "corrupt", "401"):
			res = schedule_step(kind)
			self.assertEqual(len(res), 1)
			self.assertEqual(res[0]["status"], "Error")

		self.assertEqual(auth_attempts, c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(len(self._logs(connection)), 7)

		self.server.clear_requests()
		for _ in range(4):
			self.assertEqual(schedule_step("401"), [])
		self.assertEqual(auth_attempts, c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(len(self.server.requests), 0)

	def test_outages_between_stage_one_pin_rejections_keep_four_attempt_cap(self):
		connection, _, _, _ = self._make_connection()
		pin_rejections = 0

		def reject_pin(_entry):
			nonlocal pin_rejections
			pin_rejections += 1
			return 422, {"errors": [{"message": "Stored bank PIN rejected"}]}

		for kind in ("422", "503", "422", "503", "422", "503", "422"):
			if kind == "422":
				self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = reject_pin
			else:
				self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = (
					503,
					{"errors": [{"message": "Bank connector down"}]},
				)
			res = tasks.sync_all_bank_connections()
			self.assertEqual(len(res), 1)
			self.assertEqual(res[0]["status"], "Error")

		self.assertEqual(pin_rejections, c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(len(self._logs(connection)), 7)

		self.server.clear_requests()
		self.server.routes[c.EP_BANK_CONNECTIONS_UPDATE] = reject_pin
		for _ in range(4):
			self.assertEqual(tasks.sync_all_bank_connections(), [])
		self.assertEqual(pin_rejections, c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(len(self.server.requests), 0)

	def test_stock_connection_with_full_legacy_error_counter_recovers(self):
		connection, bank_account, account_id, _ = self._make_connection(
			status="Error",
			last_error="finAPI request failed (503)\nScheduled sync paused after 4 consecutive errors.",
		)
		if frappe.db.has_column("finAPI Bank Connection", "consecutive_errors"):
			frappe.db.set_value(
				"finAPI Bank Connection",
				connection,
				"consecutive_errors",
				c.PSD2_UNATTENDED_UPDATES_PER_DAY,
				update_modified=False,
			)
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		results = tasks.sync_all_bank_connections()
		self.assertEqual(len(results), 1)
		self.assertEqual(results[0]["status"], "Success")
		self.assertEqual(results[0]["created"], 1)
		self.assertEqual(frappe.db.get_value("finAPI Bank Connection", connection, "status"), "Connected")
		self.assertIsNone(frappe.db.get_value("finAPI Bank Connection", connection, "last_error"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	# -- 5. Seeded random property check against a reference oracle --------- #

	def test_random_fault_and_recovery_sequences_match_oracle(self):
		rng = random.Random(20261225)
		_connection, bank_account, account_id, username = self._make_connection()

		delivered: dict[int, Decimal] = {}
		pending_at_finapi: list[tuple[dict, Decimal]] = []
		consecutive_errors = 0

		steps = [
			"valid",
			"err_500",
			"valid",
			"corrupt_html",
			"corrupt_json",
			"empty",
			"err_401",
			"err_500",
			"err_401",
			"valid",
		]
		steps.extend(
			rng.choice(["valid", "empty", "err_401", "err_500", "corrupt_html", "corrupt_json"])
			for _ in range(12)
		)
		# Guarantee a permanent-error streak exceeding the 4-attempt cap, followed by credential fix.
		steps.extend(["err_401"] * 6 + ["fix_credentials", "valid"])

		for step in steps:
			self.server.clear_requests()
			self.server._reset_defaults()

			if step == "fix_credentials":
				user_doc = frappe.get_doc("finAPI User", username)
				user_doc.finapi_password = f"pw-{rng.randint(1000, 9999)}"
				user_doc.flags.ignore_permissions = True
				user_doc.save()
				consecutive_errors = 0
				continue

			if step == "valid":
				cents = rng.choice([-1, 1]) * rng.randint(105, 95000)
				amount = Decimal(cents) / Decimal(100)
				tx = self._tx(account_id, amount=float(amount))
				pending_at_finapi.append((tx, amount))

			if consecutive_errors >= c.PSD2_UNATTENDED_UPDATES_PER_DAY:
				results = tasks.sync_all_bank_connections()
				self.assertEqual(results, [])
				self.assertEqual(len(self.server.requests), 0)
				continue

			if step in ("valid", "empty"):
				self.server.routes[c.EP_TRANSACTIONS] = (
					200,
					{"transactions": [item[0] for item in pending_at_finapi]},
				)
				results = tasks.sync_all_bank_connections()
				self.assertEqual(len(results), 1)
				self.assertEqual(results[0]["status"], "Success")
				for tx, amount in pending_at_finapi:
					delivered[tx["id"]] = amount
				pending_at_finapi.clear()
				consecutive_errors = 0
			else:
				if step == "err_401":
					self.server.routes[c.EP_TOKEN] = (401, {"errors": [{"message": "Auth failed"}]})
				elif step == "err_500":
					self.server.routes[c.EP_TRANSACTIONS] = (500, {"errors": [{"message": "Server fail"}]})
				elif step == "corrupt_html":
					self.server.routes[c.EP_TRANSACTIONS] = (200, b"<html>broken</html>")
				elif step == "corrupt_json":
					self.server.routes[c.EP_TRANSACTIONS] = (200, {"unexpected": True})

				results = tasks.sync_all_bank_connections()
				self.assertEqual(len(results), 1)
				self.assertEqual(results[0]["status"], "Error")
				if step == "err_401":
					consecutive_errors += 1

			rows = self._bank_rows(bank_account)
			self.assertEqual(len(rows), len(delivered))
			actual_net = sum(
				(Decimal(f"{flt(r.deposit):.2f}") - Decimal(f"{flt(r.withdrawal):.2f}") for r in rows),
				Decimal("0.00"),
			)
			self.assertEqual(actual_net, sum(delivered.values(), Decimal("0.00")))

	# -- The download itself: finished, failed, or still running ------------- #

	def _finapi_state(self, connection: str, account_id: int, *, result="OK", account_status="UPDATED"):
		"""Let finAPI report how the last download went."""
		remote_id = frappe.db.get_value("finAPI Bank Connection", connection, "finapi_connection_id")
		self.server.routes[f"{c.EP_BANK_CONNECTIONS}/{remote_id}"] = (
			200,
			{
				"updateStatus": "READY",
				"interfaces": [{"bankingInterface": "XS2A", "lastManualUpdate": {"result": result}}],
			},
		)
		self.server.routes[c.EP_ACCOUNTS] = (
			200,
			{
				"accounts": [
					{
						"id": account_id,
						"interfaces": [{"bankingInterface": "XS2A", "status": account_status}],
					}
				]
			},
		)
		return f"{c.EP_BANK_CONNECTIONS}/{remote_id}"

	def _value(self, connection: str, field: str):
		return frappe.db.get_value("finAPI Bank Connection", connection, field)

	def test_waits_until_the_download_has_finished(self):
		connection, bank_account, account_id, _ = self._make_connection()
		path = self._finapi_state(connection, account_id)
		ready = self.server.routes[path]
		self.server.routes[path] = [(200, {"updateStatus": "IN_PROGRESS"})] * 2 + [ready]
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		(result,) = tasks.sync_all_bank_connections()

		self.assertEqual(result["status"], "Success")
		paths = [r["path"] for r in self.server.requests]
		self.assertEqual(paths.count(path), 3)
		self.assertGreater(paths.index(c.EP_TRANSACTIONS), max(i for i, p in enumerate(paths) if p == path))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_a_download_that_never_ends_is_not_a_success(self):
		connection, _, account_id, _ = self._make_connection()
		path = self._finapi_state(connection, account_id)
		self.server.routes[path] = (200, {"updateStatus": "IN_PROGRESS"})

		with patch.object(c, "DOWNLOAD_TIMEOUT_SECONDS", 0):
			(result,) = tasks.sync_all_bank_connections()

		self.assertEqual(result["status"], "Partial")
		self.assertIsNone(self._value(connection, "last_sync"))

	def test_failed_account_download_is_reported_and_retried(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self._finapi_state(connection, account_id, account_status="DOWNLOAD_FAILED")
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})

		(result,) = tasks.sync_all_bank_connections()

		self.assertEqual(result["status"], "Partial")
		self.assertIn(bank_account, result["error"])
		self.assertEqual(result["created"], 1)
		self.assertIsNone(self._value(connection, "last_sync"))
		self.assertEqual(self._value(connection, "status"), "Connected")
		self.assertIn(bank_account, self._value(connection, "last_error"))

		self._finapi_state(connection, account_id)
		(result,) = tasks.sync_all_bank_connections()
		self.assertEqual(result["status"], "Success")
		self.assertIsNone(self._value(connection, "last_error"))
		self.assertIsNotNone(self._value(connection, "last_sync"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_failed_download_of_an_unlinked_account_does_not_matter(self):
		connection, _, _, _ = self._make_connection()
		self._finapi_state(connection, next(ids), account_status="DOWNLOAD_FAILED")
		(result,) = tasks.sync_all_bank_connections()
		self.assertEqual(result["status"], "Success")

	def test_login_rejected_during_the_download_is_capped(self):
		connection, _, account_id, _ = self._make_connection()
		self._finapi_state(connection, account_id, result="BANK_SERVER_REJECTION")
		for _ in range(c.PSD2_UNATTENDED_UPDATES_PER_DAY + 3):
			tasks.sync_all_bank_connections()
		updates = [r for r in self.server.requests if r["path"] == c.EP_BANK_CONNECTIONS_UPDATE]
		self.assertEqual(len(updates), c.PSD2_UNATTENDED_UPDATES_PER_DAY)
		self.assertEqual(self._value(connection, "status"), "Error")

	def test_technical_failure_of_the_download_keeps_retrying(self):
		connection, _, account_id, _ = self._make_connection()
		self._finapi_state(connection, account_id, result="INTERNAL_SERVER_ERROR")
		for _ in range(c.PSD2_UNATTENDED_UPDATES_PER_DAY + 2):
			(result,) = tasks.sync_all_bank_connections()
			self.assertEqual(result["status"], "Error")
		self.assertIsNone(self._value(connection, "last_sync"))

	# -- How far back an account is read ------------------------------------- #

	def _windows(self) -> dict:
		"""``{finAPI account id: minImportDate}`` of the transaction reads so far."""
		reads = [parse_qs(r["query"]) for r in self.server.requests if r["path"] == c.EP_TRANSACTIONS]
		return {i: q["minImportDate"][0] for q in reads for i in q["accountIds"][0].split(",")}

	def test_a_run_before_any_account_is_linked_does_not_use_up_the_initial_window(self):
		connection, bank_account, account_id, _ = self._make_connection()
		doc = frappe.get_doc("finAPI Bank Connection", connection)
		doc.accounts[0].db_set("bank_account", None)
		tasks.sync_all_bank_connections()
		self.assertIsNone(self._value(connection, "last_sync"))

		doc.accounts[0].db_set("bank_account", bank_account)
		tasks.sync_all_bank_connections()
		self.assertEqual(self._windows()[str(account_id)], str(add_days(today(), -90)))

	def test_an_account_linked_later_is_read_from_the_start(self):
		connection, _, account_id, _ = self._make_connection()
		_, later_account, later_id, _ = self._make_connection(sync_enabled=0)
		tasks.sync_all_bank_connections()

		doc = frappe.get_doc("finAPI Bank Connection", connection)
		doc.append("accounts", {"finapi_account_id": str(later_id), "bank_account": later_account})
		doc.save(ignore_permissions=True)
		self.server.clear_requests()
		tasks.sync_all_bank_connections()

		windows = self._windows()
		self.assertEqual(windows[str(later_id)], str(add_days(today(), -90)))
		self.assertEqual(windows[str(account_id)], str(add_days(today(), -2)))

	# -- Entries finAPI invents ---------------------------------------------- #

	def test_adjusting_entries_are_not_booked(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (
			200,
			{"transactions": [self._tx(account_id), self._tx(account_id, 12.0, isAdjustingEntry=True)]},
		)
		(result,) = tasks.sync_all_bank_connections()
		self.assertEqual((result["fetched"], result["created"], result["skipped"]), (2, 1, 1))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)
		self.assertEqual(
			frappe.get_all("finAPI Sync Log", {"bank_connection": connection}, pluck="transactions_skipped"),
			[1],
		)

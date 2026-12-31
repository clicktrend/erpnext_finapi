# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Who may ask the bank, and when: master, read-only connections and the schedule."""

from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.utils import add_days, get_datetime

from erpnext_finapi import sca, sync, user_sync
from erpnext_finapi.erpnext_finapi.doctype.finapi_bank_connection.finapi_bank_connection import (
	read_now,
	read_now_foreground,
)
from erpnext_finapi.finapi import constants as c
from erpnext_finapi.patches.v0_0_6 import set_connection_role
from erpnext_finapi.test_sync_recovery import TestSyncRecovery as _Recovery
from erpnext_finapi.test_sync_recovery import _run_bank_fetches

DAY = "2026-12-31"


class ConnectionRoleCase(_Recovery):
	"""Only the site and server setup of the recovery tests, not the tests themselves."""


for _name in [n for n in dir(_Recovery) if n.startswith("test_")]:
	setattr(ConnectionRoleCase, _name, None)
del _Recovery


class TestConnectionRole(ConnectionRoleCase):
	def _read_only(self, **values):
		return self._make_connection(role=sync.READ_ONLY, fetch_times=[], **values)

	def _bank_calls(self) -> int:
		return len([r for r in self.server.requests if r["path"] == c.EP_BANK_CONNECTIONS_UPDATE])

	def _tick(self, connection: str, clock: str):
		"""One scheduler tick for a connection at a given time of day."""
		with patch.object(sync, "now_datetime", return_value=get_datetime(f"{DAY} {clock}")):
			return sync.run_due(connection)

	def _reset(self, connection: str, **values):
		# The test connections are created "now"; the clock of these tests is another one.
		frappe.db.set_value(
			"finAPI Bank Connection",
			connection,
			{"schedule_changed_on": None, "last_read": None, "last_bank_fetch": None, **values},
			update_modified=False,
		)

	# -- The master ----------------------------------------------------------- #

	def test_master_fetches_at_its_times_and_reads_in_between(self):
		connection, _, _, _ = self._make_connection(
			fetch_times=[{"fetch_time": "07:00:00"}, {"fetch_time": "15:00:00"}]
		)
		self._reset(connection, last_read=f"{DAY} 06:30:00")

		self.assertIsNone(self._tick(connection, "06:55:00"))
		self._tick(connection, "07:00:00")
		self.assertEqual(self._bank_calls(), 1)
		self.assertIsNone(self._tick(connection, "07:05:00"))

		self.server.clear_requests()
		self.assertEqual(self._tick(connection, "08:00:00")["status"], "Success")
		self.assertEqual(self._bank_calls(), 0)

		self._tick(connection, "15:00:00")
		self.assertEqual(self._bank_calls(), 1)

		# Reads that brought nothing leave no log, bank fetches always do.
		logs = frappe.get_all("finAPI Sync Log", {"bank_connection": connection}, pluck="bank_fetch")
		self.assertEqual(logs, [1, 1])

	def test_four_a_day_also_when_the_times_are_changed(self):
		connection, _, _, _ = self._make_connection()
		self._reset(connection, last_read=f"{DAY} 06:50:00")
		for hour in range(4):
			frappe.get_doc(
				{
					"doctype": "finAPI Sync Log",
					"bank_connection": connection,
					"bank_fetch": 1,
					"sync_start": f"{DAY} 0{hour}:00:00",
				}
			).insert(ignore_permissions=True)
		with patch.object(sync, "today", return_value=DAY):
			self.assertIsNone(self._tick(connection, "07:00:00"))
			self.assertEqual(self._bank_calls(), 0)
		with patch.object(sync, "today", return_value=str(add_days(DAY, 1))[:10]):
			self._tick(connection, "07:00:00")
		self.assertEqual(self._bank_calls(), 1)

	def test_master_in_error_waits_for_the_next_bank_fetch(self):
		connection, _, _, _ = self._make_connection(status="Error")
		self._reset(connection)
		self.assertIsNone(self._tick(connection, "12:00:00"))
		self.assertEqual(len(self.server.requests), 0)
		self._tick(connection, "07:00:00")
		self.assertEqual(self._value(connection, "status"), "Connected")

	def test_no_button_asks_the_bank(self):
		connection, bank_account, account_id, _ = self._make_connection()
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		read_now_foreground(connection)
		self.assertEqual(self._bank_calls(), 0)
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

		with patch.object(frappe, "enqueue") as enqueue:
			read_now(connection)
		self.assertNotIn("update_bank", enqueue.call_args.kwargs)

	# -- Read-only connections -------------------------------------------------- #

	def test_read_only_is_the_default(self):
		connection, _, _, _ = self._make_connection(role=None, fetch_times=[])
		self.assertEqual(self._value(connection, "role"), sync.READ_ONLY)

	def test_read_only_never_asks_the_bank(self):
		connection, bank_account, account_id, _ = self._read_only()
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		sync.sync_connection(connection, update_bank=True)
		_run_bank_fetches()
		self._reset(connection)
		for clock in ("07:00:00", "11:00:00", "15:00:00"):
			self._tick(connection, clock)
		self.assertEqual(self._bank_calls(), 0)
		self.assertIsNone(self._value(connection, "last_bank_fetch"))
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_read_only_reads_at_its_interval(self):
		connection, _, _, _ = self._read_only(read_interval="30")
		self._reset(connection)
		self.assertIsNotNone(self._tick(connection, "10:00:00"))
		self.assertIsNone(self._tick(connection, "10:25:00"))
		self.assertIsNotNone(self._tick(connection, "10:30:00"))

	def test_read_only_goes_on_when_the_stored_consent_date_has_passed(self):
		connection, _, account_id, _ = self._read_only(consent_expiry=add_days(DAY, -10))
		path = self._finapi_state(connection, account_id)
		self.server.routes[path] = (
			200,
			{
				"interfaces": [
					{"bankingInterface": "XS2A", "aisConsent": {"expiresAt": "2027-06-01T10:00:00Z"}}
				]
			},
		)
		self._reset(connection)
		self.assertEqual(self._tick(connection, "10:00:00")["status"], "Success")
		self.assertEqual(self._value(connection, "status"), "Connected")
		self.assertEqual(self._value(connection, "consent_expiry"), datetime(2027, 6, 1, 10))

	def test_a_missing_consent_date_does_not_stop_the_reading(self):
		connection, bank_account, account_id, _ = self._read_only()
		self.server.routes[self._finapi_state(connection, account_id)] = (500, {"errors": []})
		self.server.routes[c.EP_TRANSACTIONS] = (200, {"transactions": [self._tx(account_id)]})
		self.assertEqual(read_now_foreground(connection)["status"], "Success")
		self.assertEqual(len(self._bank_rows(bank_account)), 1)

	def test_only_the_master_is_warned_about_the_consent_and_renews_it(self):
		connection, _, _, _ = self._read_only(consent_expiry=add_days(DAY, -400))
		self.assertNotIn(connection, sync.check_consent_expiry())
		self.assertRaises(frappe.ValidationError, sca.start, connection, [], mode="update")

	def test_rejected_credentials_are_not_repeated_every_interval(self):
		connection, _, _, _ = self._read_only(read_interval="15")
		self._reset(connection)
		self.server.routes[c.EP_TOKEN] = (401, {"errors": [{"message": "Bad credentials"}]})
		self.assertEqual(self._tick(connection, "08:00:00")["status"], "Error")
		self.assertIsNone(self._tick(connection, "11:55:00"))
		self.server.routes[c.EP_TOKEN] = (200, {"access_token": "tok"})
		self.assertEqual(self._tick(connection, "12:00:00")["status"], "Success")
		self.assertEqual(self._value(connection, "status"), "Connected")
		self.assertEqual(self._value(connection, "consecutive_auth_errors"), 0)

	def test_becoming_read_only_ends_the_wait_for_a_tan(self):
		connection, _, _, _ = self._make_connection(status="Update Required", last_error="TAN")
		doc = frappe.get_doc("finAPI Bank Connection", connection)
		doc.role = sync.READ_ONLY
		doc.save()
		self.assertEqual((doc.status, doc.last_error), ("Connected", None))

	# -- The times --------------------------------------------------------------- #

	def _times(self, *times):
		return [{"fetch_time": t} for t in times]

	def test_master_needs_one_to_four_different_times(self):
		for times in ((), ("07:00:00", "7:00:00"), ("07:00", "09:00", "11:00", "13:00", "15:00")):
			with self.assertRaises(frappe.ValidationError):
				self._make_connection(fetch_times=self._times(*times))
		self._make_connection(fetch_times=self._times("07:00", "09:00", "11:00", "13:00"))

	def test_connections_to_one_bank_share_the_four_times(self):
		bank_id = frappe.generate_hash(length=8)
		self._make_connection(finapi_bank_id=bank_id, fetch_times=self._times("07:00", "11:00", "15:00"))
		self._make_connection(finapi_bank_id=bank_id, fetch_times=self._times("09:00"))
		with self.assertRaises(frappe.ValidationError):
			self._make_connection(finapi_bank_id=bank_id, fetch_times=self._times("17:00"))
		self._make_connection(finapi_bank_id="another-bank", fetch_times=self._times("17:00"))

	def test_changing_the_times_does_not_fetch_for_a_time_already_passed(self):
		connection, _, _, _ = self._make_connection()
		self._reset(connection, last_read=f"{DAY} 07:00:00")
		module = "erpnext_finapi.erpnext_finapi.doctype.finapi_bank_connection.finapi_bank_connection"
		doc = frappe.get_doc("finAPI Bank Connection", connection)
		doc.set("fetch_times", self._times("07:10:00"))
		with patch(f"{module}.now_datetime", return_value=get_datetime(f"{DAY} 07:30:00")):
			doc.save()
		self.assertIsNone(self._tick(connection, "07:35:00"))

	# -- The scheduler ------------------------------------------------------------- #

	def test_enqueue_due_queues_one_job_per_due_connection(self):
		due, _, _, _ = self._read_only()
		later, _, _, _ = self._read_only()
		off, _, _, _ = self._read_only(sync_enabled=0)
		frappe.db.set_value("finAPI Bank Connection", later, "last_read", sync.now_datetime())
		with patch.object(frappe, "enqueue") as enqueue:
			queued = sync.enqueue_due()
		self.assertIn(due, queued)
		self.assertNotIn(later, queued)
		self.assertNotIn(off, queued)
		self.assertEqual(enqueue.call_count, len(queued))
		self.assertTrue(all(call.kwargs["deduplicate"] for call in enqueue.call_args_list))

		frappe.db.set_single_value("finAPI Settings", "auto_sync", 0)
		self.assertEqual(sync.enqueue_due(), [])

	# -- The warning ----------------------------------------------------------------- #

	def test_master_shows_users_of_other_systems_with_a_bank_connection(self):
		connection, _, _, _ = self._make_connection()
		for name, count in (("other-with", 2), ("other-without", 0)):
			frappe.get_doc(
				{
					"doctype": "finAPI User",
					"environment": c.SANDBOX,
					"finapi_username": f"{name}-{connection}",
					"company": "",
					"is_registered": 1,
					"used_by": "Old ERP",
					"remote_connection_count": count,
				}
			).insert(ignore_permissions=True)
		names = [
			u.finapi_username
			for u in frappe.get_doc("finAPI Bank Connection", connection).other_finapi_users()
		]
		self.assertIn(f"other-with-{connection}", names)
		self.assertNotIn(f"other-without-{connection}", names)

	# -- Upgrade ------------------------------------------------------------------------ #

	def _upgrade(self, *connections):
		frappe.db.delete("finAPI Bank Fetch Time", {"parent": ["in", connections]})
		frappe.db.set_value("finAPI Bank Connection", {"name": ["in", connections]}, "role", None)
		set_connection_role.execute()
		docs = [frappe.get_doc("finAPI Bank Connection", name) for name in connections]
		return [(doc.role, [str(row.fetch_time) for row in doc.fetch_times]) for doc in docs]

	def test_upgrade_keeps_a_running_schedule(self):
		connection, _, _, _ = self._make_connection()
		self.assertEqual(
			self._upgrade(connection), [("Master", ["7:00:00", "11:00:00", "15:00:00", "19:00:00"])]
		)
		frappe.get_doc("finAPI Bank Connection", connection).save()

	def test_upgrade_starts_nothing_where_the_sync_was_off(self):
		connection, _, _, _ = self._make_connection()
		frappe.db.set_single_value("finAPI Settings", "auto_sync", 0)
		self.assertEqual(self._upgrade(connection), [("Read Only", [])])

	def test_upgrade_shares_the_times_between_connections_to_one_bank(self):
		bank_id = frappe.generate_hash(length=8)
		first = self._read_only(finapi_bank_id=bank_id)[0]
		second = self._read_only(finapi_bank_id=bank_id)[0]
		roles = self._upgrade(first, second)
		self.assertEqual({role for role, _times in roles}, {"Master"})
		self.assertEqual(sorted(len(times) for _role, times in roles), [2, 2])

# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Mandator users → finAPI User records. finAPI itself is always mocked."""

from unittest.mock import MagicMock, patch

import frappe
import requests

try:
	from frappe.tests import IntegrationTestCase
except ImportError:  # frappe < v16
	from frappe.tests.utils import FrappeTestCase as IntegrationTestCase

from erpnext_finapi import user_sync
from erpnext_finapi.erpnext_finapi.doctype.finapi_user.finapi_user import sync_with_finapi
from erpnext_finapi.finapi.exceptions import FinApiError


def remote(user_id, **values):
	return {"userId": user_id, "bankConnectionCount": 0, "isLocked": False, **values}


class TestUserSync(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, "Administrator")
		self.company = frappe.db.get_value("Company", {}, "name")
		if not self.company:
			self.skipTest("no Company on this site")
		# Rolled back with the test; a developer's own users must not take part.
		frappe.db.delete("finAPI User")
		frappe.db.delete("finAPI Bank Connection")

	def tearDown(self):
		frappe.db.rollback()

	def make_user(self, name, **values):
		return frappe.get_doc(
			{
				"doctype": "finAPI User",
				"company": self.company,
				"environment": "Live",
				"finapi_username": name,
				**values,
			}
		).insert()

	def make_connection(self, user, connection_id="4711"):
		return frappe.get_doc(
			{
				"doctype": "finAPI Bank Connection",
				"connection_name": f"Test {user}",
				"finapi_user": user,
				"finapi_connection_id": connection_id,
				"status": "Connected",
			}
		).insert()

	def sync(self, **by_environment):
		def get_client(environment):
			client = MagicMock()
			answer = by_environment[environment]
			if isinstance(answer, Exception):
				client.list_mandator_users.side_effect = answer
			else:
				client.list_mandator_users.return_value = answer
			return client

		with (
			patch.object(user_sync, "configured_environments", return_value=list(by_environment)),
			patch.object(user_sync, "get_client", side_effect=get_client),
		):
			return {r["environment"]: r for r in sync_with_finapi()["results"]}

	def status(self, name, field="setup_status"):
		return frappe.db.get_value("finAPI User", name, field)

	def test_unknown_users_arrive_as_external_without_a_company(self):
		result = self.sync(
			Live=[remote("other-system", bankConnectionCount=2, lastActiveDate="2026-12-30", isLocked=True)]
		)

		self.assertEqual(result["Live"]["created"], ["other-system"])
		doc = frappe.get_doc("finAPI User", "other-system")
		self.assertEqual(doc.setup_status, "External")
		self.assertFalse(doc.company)
		self.assertEqual(doc.remote_status, "Locked")
		self.assertEqual(doc.remote_connection_count, 2)
		self.assertEqual(str(doc.last_active_on), "2026-12-30")

	def test_a_second_sync_creates_nothing(self):
		self.sync(Live=[remote("a")])
		result = self.sync(Live=[remote("a")])
		self.assertEqual((result["Live"]["created"], result["Live"]["updated"]), ([], ["a"]))

	def test_existing_user_keeps_what_was_entered_here(self):
		self.make_user("mine", finapi_password="secret", used_by="Shop")
		self.sync(Live=[remote("mine", bankConnectionCount=1)])

		doc = frappe.get_doc("finAPI User", "mine")
		self.assertEqual((doc.company, doc.used_by), (self.company, "Shop"))
		self.assertEqual(doc.get_password("finapi_password"), "secret")
		self.assertEqual(doc.is_registered, 1)
		self.assertEqual(doc.setup_status, "Credentials Only")

	def test_sync_leaves_the_error_state_of_connections_alone(self):
		self.make_user("mine", finapi_password="secret")
		connection = self.make_connection("mine")
		connection.db_set("consecutive_auth_errors", 2)
		self.sync(Live=[remote("mine")])
		self.assertEqual(
			frappe.db.get_value("finAPI Bank Connection", connection.name, "consecutive_auth_errors"), 2
		)

	def test_status_follows_the_bank_connection(self):
		self.make_user("mine", finapi_password="secret")
		self.assertEqual(self.status("mine"), "Credentials Only")
		connection = self.make_connection("mine")
		self.assertEqual(self.status("mine"), "Connected")
		connection.delete()
		self.assertEqual(self.status("mine"), "Credentials Only")

	def test_status_follows_a_connection_to_another_user(self):
		self.make_user("one", finapi_password="secret")
		self.make_user("two", finapi_password="secret")
		connection = self.make_connection("one")
		connection.finapi_user = "two"
		connection.save()
		self.assertEqual((self.status("one"), self.status("two")), ("Credentials Only", "Connected"))

	def test_deleted_users_are_skipped(self):
		result = self.sync(Live=[remote("kXXXXy", deletionDate="2021-04-01")])
		self.assertEqual(result["Live"]["created"], [])
		self.assertFalse(frappe.db.exists("finAPI User", "kXXXXy"))

	def test_a_vanished_user_is_marked_and_kept(self):
		self.make_user("gone", finapi_password="secret", is_registered=1)
		self.make_user("draft")
		result = self.sync(Live=[])
		self.assertEqual(result["Live"]["not_found"], ["gone"])
		self.assertEqual(self.status("gone", "remote_status"), "Not Found")
		self.assertFalse(self.status("draft", "remote_status"))

	def test_environments_do_not_mix(self):
		self.make_user("live-user", finapi_password="secret", is_registered=1)
		result = self.sync(Sandbox=[remote("live-user"), remote("sandbox-user")])
		self.assertEqual(result["Sandbox"]["conflicts"], ["live-user"])
		self.assertEqual(result["Sandbox"]["created"], ["sandbox-user"])
		self.assertEqual(result["Sandbox"]["not_found"], [])
		self.assertFalse(self.status("live-user", "remote_status"))

	def test_one_failing_environment_does_not_stop_the_other(self):
		result = self.sync(Sandbox=FinApiError("no admin client"), Live=[remote("a")])
		self.assertEqual(result["Sandbox"]["error"], "no admin client")
		self.assertEqual(result["Live"]["created"], ["a"])

	def test_missing_secret_and_network_error_stay_within_their_environment(self):
		def get_client(environment):
			if environment == "Sandbox":
				frappe.throw("no secret")
			client = MagicMock()
			client.list_mandator_users.side_effect = requests.ConnectionError("offline")
			return client

		with (
			patch.object(user_sync, "configured_environments", return_value=["Sandbox", "Live"]),
			patch.object(user_sync, "get_client", side_effect=get_client),
		):
			results = sync_with_finapi()["results"]
		self.assertEqual([r["error"] for r in results], ["no secret", "offline"])

	def test_using_an_external_user_needs_a_company(self):
		self.sync(Live=[remote("other-system")])
		doc = frappe.get_doc("finAPI User", "other-system")
		doc.used_by = "Shop"
		doc.save()

		doc.finapi_password = "secret"
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		doc.reload()
		doc.finapi_password = "secret"
		doc.company = self.company
		doc.save()
		self.assertEqual(doc.setup_status, "Credentials Only")

	def test_a_new_draft_needs_a_company(self):
		with self.assertRaises(frappe.ValidationError):
			self.make_user("draft", company="")

	def test_unprivileged_caller_is_refused_before_finapi_is_asked(self):
		frappe.set_user("Guest")
		with patch.object(user_sync, "sync_users") as sync_users:
			with self.assertRaises(frappe.PermissionError):
				sync_with_finapi()
		sync_users.assert_not_called()

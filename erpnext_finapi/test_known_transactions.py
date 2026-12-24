# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""A transaction that is already on the bank account is not created a second time.

"Already there" may come from anywhere: a statement file, ERPNext's CSV/MT940 import, another feed
or an earlier finAPI run. All data is invented; no finAPI endpoint is called.
"""

import itertools
from unittest.mock import patch

import frappe

try:
	from frappe.tests import IntegrationTestCase
except ImportError:  # frappe < v16
	from frappe.tests.utils import FrappeTestCase as IntegrationTestCase

from erpnext_finapi import sync

BANK = "_Test finAPI Bank"
MATCH = "finAPI Transaction Match"
IBAN = "DE02120300000000202051"
OTHER_IBAN = "DE02500105170137075030"
ids = itertools.count(700000)


class FakeClient:
	def __init__(self, transactions):
		self.transactions = transactions

	def get_transactions(self, **kwargs):
		return [dict(t) for t in self.transactions]


class TestKnownTransactions(IntegrationTestCase):
	def setUp(self):
		company = frappe.db.get_value("Company", {}, "name")
		if not company:
			self.skipTest("no Company on this site")
		group = frappe.db.get_value(
			"Account", {"company": company, "account_type": "Bank", "is_group": 1}, "name"
		)
		if not group:
			self.skipTest("no Bank Accounts group on this site")

		suffix = frappe.generate_hash(length=8)
		if not frappe.db.exists("Bank", BANK):
			frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert(ignore_permissions=True)
		gl = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": f"_Test feed {suffix}",
				"parent_account": group,
				"company": company,
				"account_type": "Bank",
				"account_currency": "EUR",
			}
		).insert(ignore_permissions=True)
		self.bank_account = (
			frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": f"_Test feed {suffix}",
					"bank": BANK,
					"is_company_account": 1,
					"company": company,
					"account": gl.name,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		user = f"finapi-known-{suffix}"
		frappe.get_doc(
			{"doctype": "finAPI User", "company": company, "environment": "Sandbox", "finapi_username": user}
		).insert(ignore_permissions=True)
		self.account_id = next(ids)
		self.connection = (
			frappe.get_doc(
				{
					"doctype": "finAPI Bank Connection",
					"connection_name": f"_Test feed {suffix}",
					"finapi_user": user,
					"status": "Connected",
					"accounts": [
						{"finapi_account_id": str(self.account_id), "bank_account": self.bank_account}
					],
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	# -- helpers ------------------------------------------------------------ #

	def tx(self, **values):
		"""One transaction the way finAPI delivers it."""
		return {
			"id": next(ids),
			"accountId": self.account_id,
			"amount": -49.9,
			"currency": "EUR",
			"bankBookingDate": "2026-09-10",
			"valueDate": "2026-09-10",
			"purpose": "Invoice RE-2026-0042 customer 4711",
			"counterpartName": "Sample Supplier Ltd",
			"counterpartIban": IBAN,
			**values,
		}

	def run_sync(self, *transactions):
		with (
			patch.object(sync, "get_user_session", return_value=(FakeClient(list(transactions)), "token")),
			patch.object(sync, "run_bank_transaction_rules"),
		):
			return sync.sync_connection(self.connection, update_bank=False)

	def fetch(self, *transactions):
		result = self.run_sync(*transactions)
		self.assertIsNone(result["error"])
		return result

	def from_file(self, **values):
		"""A transaction another source wrote: statement file, CSV/MT940 import or another app."""
		doc = frappe.get_doc(
			{
				"doctype": "Bank Transaction",
				"bank_account": self.bank_account,
				"date": "2026-09-10",
				"withdrawal": 49.9,
				"currency": "EUR",
				"description": "Invoice RE-2026-0042 customer 4711",
				"bank_party_name": "Sample Supplier Ltd",
				"bank_party_iban": IBAN,
				**values,
			}
		).insert(ignore_permissions=True)
		doc.submit()
		return doc.name

	def cancel(self, name):
		frappe.get_doc("Bank Transaction", name).cancel()

	def rows(self):
		return frappe.get_all(
			"Bank Transaction",
			{"bank_account": self.bank_account, "docstatus": ["<", 2]},
			["name", "transaction_id"],
		)

	def assertCounts(self, result, created, known, unclear):
		self.assertEqual(
			(result["fetched"], result["created"], result.get("known"), result.get("unclear")),
			(created + known + unclear, created, known, unclear),
		)

	def open_matches(self):
		return frappe.get_all(MATCH, {"bank_connection": self.connection, "status": "Open"}, pluck="name")

	def decide(self, name, same):
		from erpnext_finapi.erpnext_finapi.doctype.finapi_transaction_match import (
			finapi_transaction_match as match,
		)

		with patch.object(sync, "run_bank_transaction_rules"):
			(match.is_same if same else match.is_new)(name)

	# -- orders ------------------------------------------------------------- #

	def test_file_first_then_fetch(self):
		name = self.from_file()
		self.assertCounts(self.fetch(self.tx()), created=0, known=1, unclear=0)
		self.assertEqual([r.name for r in self.rows()], [name])

	def test_fetch_twice(self):
		tx = self.tx()
		self.assertCounts(self.fetch(tx), created=1, known=0, unclear=0)
		self.assertCounts(self.fetch(tx), created=0, known=1, unclear=0)
		self.assertEqual(len(self.rows()), 1)

	def test_fetch_file_fetch(self):
		old, new = self.tx(), self.tx(purpose="Membership 2026 no 88", amount=-12.0)
		self.fetch(old)
		self.from_file(withdrawal=12.0, description="Membership 2026 no 88")
		self.assertCounts(self.fetch(old, new), created=0, known=2, unclear=0)
		self.assertEqual(len(self.rows()), 2)

	def test_foreign_identifier_is_never_overwritten(self):
		name = self.from_file(transaction_id="other-app:123")
		self.assertCounts(self.fetch(self.tx()), created=0, known=1, unclear=0)
		self.assertEqual(frappe.db.get_value("Bank Transaction", name, "transaction_id"), "other-app:123")

	def test_two_equal_on_one_day_stay_two(self):
		a, b = self.tx(), self.tx()
		self.assertCounts(self.fetch(a, b), created=2, known=0, unclear=0)
		self.assertCounts(self.fetch(a, b), created=0, known=2, unclear=0)
		self.assertEqual(len(self.rows()), 2)

	def test_one_of_two_equal_is_already_there(self):
		self.from_file()
		a, b = self.tx(), self.tx()
		self.assertCounts(self.fetch(a, b), created=1, known=1, unclear=0)
		self.assertCounts(self.fetch(a, b), created=0, known=2, unclear=0)
		self.assertEqual(len(self.rows()), 2)

	def test_second_equal_one_arriving_later_is_created(self):
		self.from_file()
		self.assertCounts(self.fetch(self.tx()), created=0, known=1, unclear=0)
		self.assertCounts(self.fetch(self.tx()), created=1, known=0, unclear=0)
		self.assertEqual(len(self.rows()), 2)

	# -- dates, states, text ------------------------------------------------ #

	def test_source_used_the_value_date(self):
		self.from_file(date="2026-09-08")
		self.assertCounts(self.fetch(self.tx(valueDate="2026-09-08")), created=0, known=1, unclear=0)

	def test_date_off_by_days_is_asked(self):
		self.from_file(date="2026-09-08")
		self.assertCounts(self.fetch(self.tx()), created=0, known=0, unclear=1)
		self.assertEqual(len(self.rows()), 1)

	def test_cancelled_does_not_count(self):
		self.cancel(self.from_file())
		self.assertCounts(self.fetch(self.tx()), created=1, known=0, unclear=0)

	def test_reconciled_counts(self):
		name = self.from_file()
		frappe.db.set_value("Bank Transaction", name, {"status": "Reconciled", "unallocated_amount": 0})
		self.assertCounts(self.fetch(self.tx()), created=0, known=1, unclear=0)

	def test_other_bank_account_does_not_count(self):
		name = self.from_file()
		frappe.db.set_value("Bank Transaction", name, "bank_account", "somewhere else")
		self.assertCounts(self.fetch(self.tx()), created=1, known=0, unclear=0)

	def test_cut_text_is_asked(self):
		self.from_file(description="Invoice RE-2026-0042 cust")
		self.assertCounts(self.fetch(self.tx()), created=0, known=0, unclear=1)
		self.assertEqual(len(self.rows()), 1)

	def test_only_date_and_amount_is_asked(self):
		self.from_file(description="", bank_party_name="", bank_party_iban="")
		self.assertCounts(self.fetch(self.tx()), created=0, known=0, unclear=1)

	def test_other_iban_is_new(self):
		self.from_file(bank_party_iban=OTHER_IBAN)
		self.assertCounts(self.fetch(self.tx()), created=1, known=0, unclear=0)

	def test_collective_booking_is_asked(self):
		total = self.from_file(
			withdrawal=30, description="Collective transfer", bank_party_name="", bank_party_iban=""
		)
		parts = self.tx(amount=-10.0, purpose="Fee A"), self.tx(amount=-20.0, purpose="Fee B")
		self.assertCounts(self.fetch(*parts), created=0, known=0, unclear=2)
		for name in self.open_matches():
			self.decide(name, same=True)
		self.assertCounts(self.fetch(*parts), created=0, known=2, unclear=0)
		self.assertEqual([r.name for r in self.rows()], [total])

	def test_collective_fetch_of_single_rows_is_asked(self):
		self.from_file(withdrawal=10, description="Fee A")
		self.from_file(withdrawal=20, description="Fee B")
		collective = self.tx(amount=-30.0, purpose="Collective")
		self.assertCounts(self.fetch(collective), created=0, known=0, unclear=1)

	# -- decisions ---------------------------------------------------------- #

	def test_decide_same(self):
		name = self.from_file(description="Something else", transaction_id="other-app:9")
		tx = self.tx()
		self.assertCounts(self.fetch(tx), created=0, known=0, unclear=1)
		self.assertCounts(self.fetch(tx), created=0, known=0, unclear=1)
		(match,) = self.open_matches()
		self.decide(match, same=True)
		self.assertCounts(self.fetch(tx), created=0, known=1, unclear=0)
		self.assertEqual([(r.name, r.transaction_id) for r in self.rows()], [(name, "other-app:9")])

	def test_decide_new(self):
		self.from_file(description="Something else")
		tx = self.tx()
		self.fetch(tx)
		(match,) = self.open_matches()
		self.decide(match, same=False)
		self.assertEqual(len(self.rows()), 2)
		self.assertRaises(frappe.ValidationError, self.decide, match, False)
		self.assertCounts(self.fetch(tx), created=0, known=1, unclear=0)
		self.assertEqual(len(self.rows()), 2)

	def test_open_question_survives_the_cursor_moving_on(self):
		"""finAPI is only asked for recent imports; a decision must not depend on seeing it again."""
		self.from_file(description="Something else")
		self.fetch(self.tx())
		self.assertCounts(self.fetch(), created=0, known=0, unclear=0)
		(match,) = self.open_matches()
		self.decide(match, same=False)
		self.assertEqual(len(self.rows()), 2)

	def test_known_row_cancelled_later_is_created_from_memory(self):
		name = self.from_file()
		self.fetch(self.tx())
		self.cancel(name)
		self.assertCounts(self.fetch(), created=1, known=0, unclear=0)
		self.assertEqual(len(self.rows()), 1)

	def test_open_question_whose_row_was_cancelled_is_created(self):
		name = self.from_file(description="Something else")
		self.fetch(self.tx())
		self.cancel(name)
		self.assertCounts(self.fetch(), created=1, known=0, unclear=0)
		self.assertFalse(self.open_matches())

	def test_deleted_row_is_forgotten(self):
		"""Frappe reuses the name of the last deleted document for the next one."""
		name = self.from_file()
		self.fetch(self.tx())
		self.cancel(name)
		frappe.delete_doc("Bank Transaction", name, ignore_permissions=True)
		self.assertFalse(frappe.db.exists(MATCH, {"bank_transaction": name}))
		unrelated = self.from_file(withdrawal=7, description="Unrelated 2026 booking 99")
		self.assertCounts(self.fetch(), created=1, known=0, unclear=0)
		self.assertIn(unrelated, [r.name for r in self.rows()])
		self.assertEqual(len(self.rows()), 2)

	# -- aborts, stock, rights ---------------------------------------------- #

	def test_abort_in_the_middle_leaves_nothing_half_done(self):
		good = self.tx(amount=-1.0, purpose="First one")
		bad = self.tx(amount=-2.0, purpose="Second one", currency="CHF")
		result = self.run_sync(good, bad)
		self.assertEqual(result["status"], "Error")
		self.assertEqual(result["created"], 1)
		self.assertEqual(len(self.rows()), 1)  # no draft of the failed one stays behind
		# The text of the failed run stays on the connection until the bank is updated again.
		self.assertCounts(self.run_sync(good, {**bad, "currency": "EUR"}), created=1, known=1, unclear=0)
		self.assertEqual(len(self.rows()), 2)

	def test_stock_from_an_earlier_version_is_recognised(self):
		tx = self.tx()
		self.from_file(transaction_id=f"finapi:{tx['id']}")
		self.assertCounts(self.fetch(tx), created=0, known=1, unclear=0)

	def test_new_finapi_id_for_the_same_movement_is_asked(self):
		"""A connection imported again numbers its transactions anew."""
		self.fetch(self.tx())
		self.assertCounts(self.fetch(self.tx()), created=0, known=0, unclear=1)

	def test_decision_needs_permission(self):
		self.from_file(description="Something else")
		self.fetch(self.tx())
		(match,) = self.open_matches()
		with self.set_user("Guest"):
			self.assertRaises(frappe.PermissionError, self.decide, match, False)
		self.assertEqual(len(self.rows()), 1)

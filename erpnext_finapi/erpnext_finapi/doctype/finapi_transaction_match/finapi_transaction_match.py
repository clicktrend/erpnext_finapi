# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""What the feed remembers about a transaction that it did not simply create.

Either it is on the bank account already (``Known``, ``Same``), or nobody can tell yet (``Open``)
and a person decides: :func:`is_same` or :func:`is_new`. The feed reads only recent imports, so the
record keeps the fetched transaction; a decision never depends on seeing it again.
"""

import frappe
from frappe import _
from frappe.model.document import Document

from erpnext_finapi import sync

OPEN, KNOWN, SAME, NEW = "Open", "Known", "Same", "New"


class finAPITransactionMatch(Document):
	def validate(self):
		if not self.flags.from_feed:
			frappe.throw(_("These records are changed with their buttons only."))


@frappe.whitelist(methods=["POST"])
def is_same(name: str) -> None:
	"""The fetched transaction is the one already on the account. Nothing is created or changed there."""
	match = _locked(name, allowed=(OPEN,))
	row = frappe.db.get_value("Bank Transaction", match.bank_transaction, "docstatus", for_update=True)
	if row is None or row == 2:
		frappe.throw(_("That bank transaction is cancelled or gone. The next sync looks again."))
	if not match.collective and frappe.db.get_value(
		"finAPI Transaction Match",
		{"bank_transaction": match.bank_transaction, "status": ["in", [KNOWN, SAME]]},
		for_update=True,
	):
		frappe.throw(_("That bank transaction already stands for another fetched transaction."))
	sync.save_match(match, status=SAME)


@frappe.whitelist(methods=["POST"])
def is_new(name: str) -> None:
	"""The fetched transaction is another one: create it. Also corrects a wrong ``Known``."""
	frappe.has_permission("Bank Transaction", "create", throw=True)
	match = _locked(name, allowed=(OPEN, KNOWN))
	created = sync.create_bank_transaction(frappe.parse_json(match.payload), match.bank_account)
	sync.save_match(
		match,
		status=NEW,
		bank_transaction=created
		or frappe.db.get_value("Bank Transaction", {"transaction_id": match.transaction_id}),
		reason=None,
	)
	if created:
		sync.run_bank_transaction_rules()


def _locked(name: str, *, allowed: tuple):
	"""The record, with the bank account locked against a sync or a second click."""
	match = frappe.get_doc("finAPI Transaction Match", name)
	match.check_permission("write")
	frappe.has_permission("Bank Account", "read", doc=match.bank_account, throw=True)
	sync.lock_bank_accounts([match.bank_account])
	match = frappe.get_doc("finAPI Transaction Match", name, for_update=True)
	if match.status not in allowed:
		frappe.throw(_("This has been decided already."))
	return match

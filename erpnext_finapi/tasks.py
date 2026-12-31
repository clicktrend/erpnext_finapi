# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Scheduled tasks for erpnext_finapi.

The actual work lives in :mod:`erpnext_finapi.sync`; these are the thin entry points
the scheduler calls. Both are safe on a site that has no connection configured yet.
"""

import frappe

from erpnext_finapi import sync


def sync_due_connections():
	"""Queue the bank connections whose bank fetch or read is due (every 5 minutes).

	The task itself asks nobody: the times and the interval are set on each connection.
	"""
	# Between a code update and its migrate the schedule is unknown, so nothing may run.
	if not frappe.db.exists("DocType", "finAPI Bank Fetch Time"):
		return

	return sync.enqueue_due()


def check_consent_expiry():
	"""Warn before a 90-day PSD2 consent lapses (daily)."""
	if not frappe.db.exists("DocType", "finAPI Bank Connection"):
		return

	return sync.check_consent_expiry()

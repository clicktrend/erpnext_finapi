# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Fill ``setup_status`` for users that existed before the field did.

The bank connection form only offers users with a status that can be used here, so an empty
value would hide a working user until somebody saves it.
"""

import frappe

from erpnext_finapi import user_sync


def execute():
	for name in frappe.get_all("finAPI User", pluck="name"):
		user_sync.refresh_setup_status(name)

# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Keep what each site did before connections had a role.

Until 0.0.5 every connection in the scheduled sync fetched from the bank at 7, 11, 15 and 19.
Where that was running, the connection becomes the master with the same times; everywhere
else nothing was fetched on schedule, and nothing starts to be.

The four times are shared out if several connections belong to one bank, because four a day is
all that a bank is asked for now.
"""

import frappe

from erpnext_finapi import sync

FORMER_TIMES = ("07:00:00", "11:00:00", "15:00:00", "19:00:00")


def execute():
	auto_sync = frappe.db.get_single_value("finAPI Settings", "auto_sync")
	banks: dict = {}
	for connection in frappe.get_all(
		"finAPI Bank Connection",
		fields=["name", "finapi_user", "finapi_bank_id", "finapi_connection_id", "sync_enabled"],
		order_by="creation asc",
	):
		if auto_sync and connection.sync_enabled and connection.finapi_connection_id:
			banks.setdefault(sync.bank_key(connection), []).append(connection.name)
		else:
			_set_role(connection.name, sync.READ_ONLY)

	for names in banks.values():
		for position, name in enumerate(names):
			times = FORMER_TIMES[position :: len(names)]
			_set_role(name, sync.MASTER if times else sync.READ_ONLY)
			if frappe.db.exists("finAPI Bank Fetch Time", {"parent": name}):
				continue
			for idx, fetch_time in enumerate(times, start=1):
				frappe.get_doc(
					{
						"doctype": "finAPI Bank Fetch Time",
						"parent": name,
						"parenttype": "finAPI Bank Connection",
						"parentfield": "fetch_times",
						"idx": idx,
						"fetch_time": fetch_time,
					}
				).db_insert()


def _set_role(name: str, role: str) -> None:
	frappe.db.set_value("finAPI Bank Connection", name, "role", role, update_modified=False)

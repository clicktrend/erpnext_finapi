# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Bring the users of the finAPI mandator into ``finAPI User``.

Several systems can share one finAPI contract, each with its own users. The admin client
sees them all, this site only holds credentials for its own — so every record says whether
the user is set up *here*, next to what finAPI reports about it.

One-way: nothing in this module writes to finAPI.
"""

from __future__ import annotations

import frappe
import requests
from frappe import _
from frappe.utils import now_datetime

from erpnext_finapi.erpnext_finapi.doctype.finapi_settings.finapi_settings import (
	configured_environments,
	get_client,
)
from erpnext_finapi.finapi.exceptions import FinApiError

CONNECTED = "Connected"
CREDENTIALS_ONLY = "Credentials Only"
EXTERNAL = "External"

ACTIVE = "Active"
LOCKED = "Locked"
NOT_FOUND = "Not Found"


def setup_status(user) -> str:
	"""What this site can do with a finAPI User (document or row).

	Without a stored password there is no user token, hence no access to its accounts. A
	record that is neither registered nor has a password is a draft and gets no status.
	"""
	if not user.finapi_password:
		return EXTERNAL if user.is_registered else ""

	has_connection = user.name and frappe.db.exists(
		"finAPI Bank Connection", {"finapi_user": user.name, "finapi_connection_id": ("is", "set")}
	)
	return CONNECTED if has_connection else CREDENTIALS_ONLY


def refresh_setup_status(name: str | None) -> None:
	"""Recompute the stored status, e.g. after a bank connection came or went."""
	user = name and frappe.db.get_value(
		"finAPI User", name, ["name", "finapi_password", "is_registered", "setup_status"], as_dict=True
	)
	if not user:
		return
	status = setup_status(user)
	if status != (user.setup_status or ""):
		_write(name, {"setup_status": status})


def sync_users() -> dict:
	"""Sync every configured environment and report what happened in each.

	One environment failing (wrong admin secret, say) does not stop the other.
	"""
	environments = configured_environments()
	if not environments:
		frappe.throw(_("finAPI Settings: no credentials configured yet."))

	results = []
	for environment in environments:
		try:
			remote_users = get_client(environment).list_mandator_users()
		except (FinApiError, requests.RequestException) as e:
			results.append({"environment": environment, "error": str(e)})
			continue
		except frappe.ValidationError as e:
			# get_client() throws on a missing secret. Reported with the results, so the
			# message must not pop up a second time.
			frappe.clear_last_message()
			results.append({"environment": environment, "error": str(e)})
			continue
		results.append({"environment": environment, **_apply(environment, remote_users)})
	return {"results": results}


def _apply(environment: str, remote_users: list[dict]) -> dict:
	result = {"created": [], "updated": [], "not_found": [], "conflicts": []}
	now = now_datetime()

	records = frappe.get_all(
		"finAPI User",
		fields=["name", "environment", "finapi_username", "finapi_user_id", "is_registered"],
	)
	local = {}
	for record in records:
		if record.environment == environment:
			local[(record.finapi_user_id or record.finapi_username).casefold()] = record
	# The username is the document name, across environments.
	taken = {record.name.casefold() for record in records}

	seen = set()
	for remote in remote_users:
		if remote.get("deletionDate"):
			continue

		user_id = remote["userId"]
		values = {
			"finapi_user_id": user_id,
			"is_registered": 1,
			"remote_status": LOCKED if remote.get("isLocked") else ACTIVE,
			"remote_connection_count": remote.get("bankConnectionCount") or 0,
			"last_active_on": remote.get("lastActiveDate"),
			"last_synced_on": now,
		}

		record = local.get(user_id.casefold())
		if record:
			seen.add(record.name)
			_write(record.name, values)
			refresh_setup_status(record.name)
			result["updated"].append(record.name)
		elif user_id.casefold() in taken:
			result["conflicts"].append(user_id)
		else:
			doc = frappe.new_doc("finAPI User")
			# This user may belong to another system. Empty string, not None: insert() fills
			# a None with the site's default company.
			doc.update({"environment": environment, "finapi_username": user_id, "company": "", **values})
			doc.insert()
			result["created"].append(doc.name)

	for record in local.values():
		# A draft was never at finAPI, so it cannot have gone missing there.
		if record.name not in seen and record.is_registered:
			_write(
				record.name,
				{"remote_status": NOT_FOUND, "remote_connection_count": 0, "last_synced_on": now},
			)
			result["not_found"].append(record.name)

	return result


def _write(name: str, values: dict) -> None:
	# Not doc.save(): its on_update clears the error state of the user's bank connections,
	# which has to stay the result of a person changing something.
	frappe.db.set_value("finAPI User", name, values, update_modified=False)

# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Tell an outside monitor how each bank fetch went.

The log and the notifications in ERPNext only help if someone looks, and none of them can report
that nothing ran at all. So a master can call a URL after each bank fetch: ``<url>`` when fresh
data arrived, ``<url>/fail`` with a short reason otherwise. That is the format of Healthchecks.io
and of the tools that copy it; they raise the alarm, also when the call stays away.

The reasons are fixed texts. Messages from finAPI, account names and transactions stay in the log,
because a monitor passes on what it gets to chats and mails.
"""

import frappe
import requests
from frappe import _

TIMEOUT_SECONDS = 10


def report_bank_fetch(connection, problem: str | None = None) -> bool:
	"""``problem`` is None after a good fetch. Never raises: supervision must not break the sync."""
	url = (connection.get("monitoring_url") or "").strip().rstrip("/")
	if not url:
		return False
	body = f"{connection.connection_name}: {problem}" if problem else "OK"
	try:
		response = requests.post(
			f"{url}/fail" if problem else url, data=body.encode("utf-8"), timeout=TIMEOUT_SECONDS
		)
		response.raise_for_status()
	except requests.RequestException as e:
		# A lost call needs no handling here: the monitor misses it and raises the alarm.
		# Only the class name, because the URL may contain a key.
		frappe.logger("erpnext_finapi").warning(f"monitoring call lost: {type(e).__name__}")
		return False
	return True


def tan_needed() -> str:
	return _("The bank asks for a TAN. Run 'Update Connection' on the finAPI Bank Connection.")


def login_rejected(paused: bool) -> str:
	text = _("The login was rejected.")
	return f"{text} {_('No further bank fetches until the credentials are fixed.')}" if paused else text


def not_up_to_date() -> str:
	return _("The bank did not deliver new data for every account. See the finAPI Sync Log.")


def run_failed(error: Exception) -> str:
	return _("The bank fetch failed ({0}). See the finAPI Sync Log.").format(type(error).__name__)

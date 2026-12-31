# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""When a bank connection is due. Frappe-free, so it is tested without a site.

Two clocks, because only one of them is scarce:

* the **bank fetch** (finAPI ◀── bank) runs at fixed times, at most four a day, and
* the **read** (us ◀── finAPI) runs at an interval and costs nothing.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, time, timedelta

# A time missed by more than this (server down, queue stuck) is skipped. Catching up later would
# move the fetch close to the next one and waste one of the four.
MAX_DELAY = timedelta(hours=1)


def as_time(value) -> time:
	"""The database returns a time of day as ``timedelta``, a form sends ``"7:00:00"``."""
	if isinstance(value, datetime):
		return value.time().replace(microsecond=0)
	if isinstance(value, time):
		return value.replace(microsecond=0)
	if isinstance(value, timedelta):
		return (datetime.min + value).time().replace(microsecond=0)
	hour, minute, second = (*str(value).split(".")[0].split(":"), "0", "0")[:3]
	return time(int(hour), int(minute), int(second))


def bank_fetch_due(times: Iterable, now: datetime, *after: datetime | None) -> bool:
	"""Whether one of the ``times`` has come and was not served yet.

	``after`` are moments that settle every earlier time: the last fetch, and the last change of
	the schedule (a time that had already passed when it was entered is not meant for today).
	"""
	settled = max((moment for moment in after if moment), default=datetime.min)
	for value in times:
		at = as_time(value)
		# Yesterday as well: a time shortly before midnight is served after it.
		for day in (now.date(), now.date() - timedelta(days=1)):
			slot = datetime.combine(day, at)
			if settled < slot <= now and now - slot <= MAX_DELAY:
				return True
	return False


def read_due(interval_minutes: int, now: datetime, last_read: datetime | None) -> bool:
	return not last_read or now - last_read >= timedelta(minutes=interval_minutes)

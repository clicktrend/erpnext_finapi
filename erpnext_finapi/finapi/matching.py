# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Which fetched transactions are already on the bank account — whoever put them there.

Frappe-free like :mod:`.mapping`, so every rule is testable without a site.

A transaction that is wrongly taken as known is missing from the books; a needless question only
costs a click. So :data:`KNOWN` needs agreement in everything both sides state, and whatever is
merely possible is :data:`UNCLEAR` and decided by a person. Each row on the account answers for at
most one fetched transaction.
"""

from __future__ import annotations

import datetime
import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache

NEW, KNOWN, UNCLEAR = "New", "Known", "Unclear"

# Booking and value date differ between sources; a weekend with holidays spans this much.
NEAR_DAYS = 5
# Above this number of items of one day, only their total is compared, not every combination.
MAX_COMBINED = 16

EQUAL, SIMILAR, DIFFER, UNKNOWN = "equal", "similar", "differ", "unknown"
NO_REFERENCE = {"notprovided", "nonref", "notapplicable"}

REASON_DETAILS = "Same day and amount, but the details do not prove that it is the same transaction."
REASON_DATE = "Same amount a few days apart."
REASON_TOTAL = "May be one part of a collective booking that is on the account as a single amount."
REASON_PARTS = "May be a collective booking whose single amounts are on the account already."


@dataclass(frozen=True)
class Entry:
	"""A fetched transaction (``key``: its id) or a row of the account (``key``: its name)."""

	key: str
	date: datetime.date | None
	amount: Decimal
	value_date: datetime.date | None = None
	currency: str = ""
	party: str = ""
	iban: str = ""
	purpose: str = ""
	reference: str = ""
	# A row this feed wrote itself, under another id.
	feed: bool = False


@dataclass(frozen=True)
class Decision:
	state: str
	row: str | None = None
	reason: str = ""
	# Several fetched transactions may be "the same" as this one row.
	collective: bool = False


@lru_cache(maxsize=4096)
def normalise(text: str) -> str:
	"""Banks and formats break lines and spell umlauts as they like."""
	text = (text or "").casefold()
	for umlaut, spelled in (("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
		text = text.replace(umlaut, spelled)
	return re.sub(r"\s+", "", text)


def _compare(a: str, b: str) -> str:
	a, b = normalise(a), normalise(b)
	if not a or not b:
		return UNKNOWN
	if a == b:
		return EQUAL
	shorter, longer = sorted((a, b), key=len)
	return SIMILAR if len(shorter) >= 6 and shorter in longer else DIFFER


def _purpose(purpose: str, description: str) -> str:
	"""Like :func:`_compare`, but the purpose may be one whole line of the description."""
	wanted = normalise(purpose)
	if wanted and any(normalise(line) == wanted for line in (description or "").splitlines()):
		return EQUAL
	return _compare(purpose, description)


def _reference(text: str) -> str:
	return "" if normalise(text) in NO_REFERENCE else text


@dataclass(frozen=True)
class _Evidence:
	iban: str
	party: str
	purpose: str
	reference: str

	@classmethod
	def of(cls, tx: Entry, row: Entry):
		iban = _compare(tx.iban, row.iban)
		return cls(
			iban=DIFFER if iban == SIMILAR else iban,
			party=_compare(tx.party, row.party),
			purpose=_purpose(tx.purpose, row.purpose),
			reference=_compare(_reference(tx.reference), _reference(row.reference)),
		)

	def values(self):
		return (self.iban, self.party, self.purpose, self.reference)


def _comparable(tx: Entry, row: Entry) -> bool:
	return bool(
		tx.date
		and row.date
		and tx.amount == row.amount
		and (not tx.currency or not row.currency or tx.currency == row.currency)
	)


def _days_apart(tx: Entry, row: Entry) -> int:
	return min(abs((row.date - day).days) for day in (tx.date, tx.value_date) if day)


def _sure(tx: Entry, row: Entry, seen: _Evidence) -> bool:
	if row.feed or _days_apart(tx, row) or DIFFER in (seen.iban, seen.reference):
		return False
	if seen.iban != EQUAL and seen.party in (DIFFER, SIMILAR):
		return False
	same_party = EQUAL in (seen.iban, seen.party)
	if seen.purpose == EQUAL:
		text = normalise(tx.purpose)
		return same_party or (len(text) >= 20 and any(char.isdigit() for char in text))
	return seen.purpose == UNKNOWN and seen.reference == EQUAL and same_party


def _possible(tx: Entry, row: Entry, seen: _Evidence) -> bool:
	if seen.iban == DIFFER:
		return False
	apart = _days_apart(tx, row)
	if row.feed:
		# Same source, same wording: any difference means another transaction.
		return not apart and all(value in (EQUAL, UNKNOWN) for value in seen.values())
	if not apart:
		return True
	if apart > NEAR_DAYS:
		return False
	if {seen.purpose, seen.reference} & {EQUAL, SIMILAR}:
		return True
	if seen.purpose == DIFFER or seen.reference == DIFFER:
		return False
	return bool({seen.iban, seen.party} & {EQUAL, SIMILAR}) or set(seen.values()) == {UNKNOWN}


def _rank(tx: Entry, row: Entry, seen: _Evidence) -> tuple:
	return (
		row.date != tx.date,
		_days_apart(tx, row),
		-seen.values().count(EQUAL),
		-seen.values().count(SIMILAR),
		row.key,
	)


def _assign(
	incoming: list[Entry], rows: list[Entry], open_: list[int], used: set, accept
) -> dict[int, Entry]:
	"""As many pairs as possible, one row each (augmenting paths), the best candidate first."""
	edges = {}
	for index in open_:
		tx = incoming[index]
		found = []
		for row in rows:
			if row.key in used or not _comparable(tx, row):
				continue
			seen = _Evidence.of(tx, row)
			if accept(tx, row, seen):
				found.append((_rank(tx, row, seen), row))
		edges[index] = sorted(found, key=lambda item: item[0])

	owner: dict[str, int] = {}
	taken: dict[int, Entry] = {}

	def place(start) -> None:
		# Breadth first, not recursive: a day may hold thousands of equal amounts.
		reached: dict[str, tuple] = {}
		queue = [start]
		for index in queue:
			for _, row in edges[index]:
				if row.key in reached:
					continue
				reached[row.key] = (index, row)
				if row.key in owner:
					queue.append(owner[row.key])
					continue
				key = row.key
				while key:
					index, row = reached[key]
					previous = taken.get(index)
					owner[key], taken[index] = index, row
					key = previous.key if previous else None
				return

	# Strongest first: a later one only moves an earlier one if it has no free row left.
	for index in sorted(open_, key=lambda i: (edges[i][0][0][:-1] if edges[i] else (True,), i)):
		place(index)
	return taken


def _combination(items: list[tuple], target: Decimal) -> list:
	"""Two or more of ``(key, amount)`` of one sign that add up to ``target``; else nothing."""
	if len(items) < 2:
		return []
	if len(items) > MAX_COMBINED:
		return [key for key, _ in items] if sum(amount for _, amount in items) == target else []
	reach: dict[Decimal, list] = {Decimal(0): []}
	for key, amount in items:
		for total, keys in list(reach.items()):
			new = total + amount
			if abs(new) <= abs(target) and len(keys) + 1 > len(reach.get(new, [])):
				reach[new] = [*keys, key]
	found = reach.get(target, [])
	return found if len(found) > 1 else []


def plan(incoming: list[Entry], rows: list[Entry]) -> list[Decision]:
	"""One decision per fetched transaction, in their order. ``rows`` are those nobody else answers for."""
	decisions = [Decision(NEW) for _ in incoming]
	used: set[str] = set()

	for index, row in _assign(incoming, rows, list(range(len(incoming))), used, _sure).items():
		decisions[index] = Decision(KNOWN, row.key)
		used.add(row.key)

	open_ = [i for i, d in enumerate(decisions) if d.state == NEW]
	for index, row in _assign(incoming, rows, open_, used, _possible).items():
		reason = REASON_DATE if _days_apart(incoming[index], row) else REASON_DETAILS
		decisions[index] = Decision(UNCLEAR, row.key, reason)
		used.add(row.key)

	_collective(incoming, rows, decisions, used)
	return decisions


def _collective(incoming, rows, decisions, used) -> None:
	def fits(tx, row) -> bool:
		return bool(
			row.date in (tx.date, tx.value_date)
			and (tx.amount > 0) == (row.amount > 0)
			and (not tx.currency or not row.currency or tx.currency == row.currency)
		)

	foreign = [row for row in rows if not row.feed and row.date]

	# One row on the account for several fetched transactions.
	for row in foreign:
		if row.key in used:
			continue
		items = [
			(i, tx.amount)
			for i, tx in enumerate(incoming)
			if decisions[i].state == NEW and tx.date and fits(tx, row)
		]
		for index in _combination(items, row.amount):
			decisions[index] = Decision(UNCLEAR, row.key, REASON_TOTAL, collective=True)
			used.add(row.key)

	# One fetched transaction for several rows.
	for index, tx in enumerate(incoming):
		if decisions[index].state != NEW or not tx.date:
			continue
		by_day = defaultdict(list)
		for row in foreign:
			if row.key not in used and fits(tx, row):
				by_day[row.date].append((row.key, row.amount))
		for items in by_day.values():
			keys = _combination(items, tx.amount)
			if keys:
				decisions[index] = Decision(UNCLEAR, keys[0], REASON_PARTS)
				used.update(keys)
				break

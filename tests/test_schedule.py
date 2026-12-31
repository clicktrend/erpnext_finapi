# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

import importlib.util
import pathlib
import unittest
from datetime import datetime, time, timedelta

# Loaded by path, like the other tests here: importing the package would need Frappe.
_path = pathlib.Path(__file__).parent.parent / "erpnext_finapi" / "finapi" / "schedule.py"
_spec = importlib.util.spec_from_file_location("finapi_schedule", _path)
schedule = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(schedule)

TIMES = ["07:00:00", "11:00:00", "15:00:00", "19:00:00"]


def at(text: str) -> datetime:
	return datetime.fromisoformat(f"2026-12-{text}")


class TestBankFetchDue(unittest.TestCase):
	def test_not_before_the_time(self):
		self.assertFalse(schedule.bank_fetch_due(TIMES, at("31 06:59:59"), at("30 19:00:05")))

	def test_due_once_per_time(self):
		self.assertTrue(schedule.bank_fetch_due(TIMES, at("31 07:00:00"), at("30 19:00:05")))
		self.assertFalse(schedule.bank_fetch_due(TIMES, at("31 07:05:00"), at("31 07:00:04")))
		self.assertTrue(schedule.bank_fetch_due(TIMES, at("31 11:00:00"), at("31 07:00:04")))

	def test_first_fetch_ever(self):
		self.assertTrue(schedule.bank_fetch_due(TIMES, at("31 07:03:00"), None, None))

	def test_a_time_missed_for_long_is_skipped(self):
		self.assertTrue(schedule.bank_fetch_due(TIMES, at("31 08:00:00"), at("30 19:00:05")))
		self.assertFalse(schedule.bank_fetch_due(TIMES, at("31 08:00:01"), at("30 19:00:05")))

	def test_a_time_entered_after_it_passed_starts_tomorrow(self):
		changed = at("31 07:20:00")
		self.assertFalse(schedule.bank_fetch_due(TIMES, at("31 07:25:00"), None, changed))
		self.assertTrue(schedule.bank_fetch_due(TIMES, at("31 11:00:00"), None, changed))

	def test_shortly_before_midnight(self):
		self.assertTrue(schedule.bank_fetch_due(["23:58:00"], at("31 00:02:00"), at("29 23:58:10")))
		self.assertFalse(schedule.bank_fetch_due(["23:58:00"], at("31 00:02:00"), at("30 23:58:10")))

	def test_a_day_of_ticks_gives_four_fetches(self):
		now, last, fetches = at("30 00:00:00"), None, []
		while now < at("31 00:00:00"):
			if schedule.bank_fetch_due(TIMES, now, last):
				last = now
				fetches.append(now.hour)
			now += timedelta(minutes=5)
		self.assertEqual(fetches, [7, 11, 15, 19])

	def test_no_times_no_fetch(self):
		self.assertFalse(schedule.bank_fetch_due([], at("31 07:00:00")))


class TestReadDue(unittest.TestCase):
	def test_interval(self):
		self.assertTrue(schedule.read_due(60, at("31 07:00:00"), None))
		self.assertFalse(schedule.read_due(60, at("31 07:59:59"), at("31 07:00:00")))
		self.assertTrue(schedule.read_due(60, at("31 08:00:00"), at("31 07:00:00")))


class TestAsTime(unittest.TestCase):
	def test_all_forms(self):
		for value in (timedelta(hours=7, minutes=30), "7:30:00", "07:30", "07:30:00.000000", time(7, 30)):
			self.assertEqual(schedule.as_time(value), time(7, 30), value)


if __name__ == "__main__":
	unittest.main()

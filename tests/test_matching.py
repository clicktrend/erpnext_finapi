# Copyright (c) 2026, Adomio and contributors
# For license information, please see license.txt

"""Which fetched transactions are already on the bank account. No site needed, all data invented."""

import datetime
import unittest
from decimal import Decimal

from erpnext_finapi.finapi.matching import KNOWN, NEW, UNCLEAR, Entry, plan

DAY = datetime.date(2026, 9, 10)
IBAN = "DE02120300000000202051"


def day(offset):
	return DAY + datetime.timedelta(days=offset)


def fetched(key="1", amount="-49.90", **values):
	return Entry(
		key=f"finapi:{key}",
		amount=Decimal(amount),
		**{
			"date": DAY,
			"value_date": DAY,
			"currency": "EUR",
			"party": "Sample Supplier Ltd",
			"iban": IBAN,
			"purpose": "Invoice RE-2026-0042 customer 4711",
			**values,
		},
	)


def row(name="BT-1", amount="-49.90", **values):
	return Entry(
		key=name,
		amount=Decimal(amount),
		**{
			"date": DAY,
			"currency": "EUR",
			"party": "Sample Supplier Ltd",
			"iban": IBAN,
			"purpose": "Invoice RE-2026-0042 customer 4711",
			**values,
		},
	)


def states(incoming, rows):
	return [(d.state, d.row) for d in plan(incoming, rows)]


class TestSure(unittest.TestCase):
	def test_identical(self):
		self.assertEqual(states([fetched()], [row()]), [(KNOWN, "BT-1")])

	def test_spacing_case_and_umlauts_do_not_matter(self):
		existing = row(purpose="INVOICE RE-2026-0042 cus tomer 4711", party="SAMPLE SUPPLIER LTD")
		self.assertEqual(states([fetched()], [existing])[0][0], KNOWN)
		self.assertEqual(states([fetched(party="Müller")], [row(party="MUELLER")])[0][0], KNOWN)

	def test_purpose_as_one_line_of_a_longer_description(self):
		"""Some sources put name, purpose and booking type on lines of their own."""
		text = "Sample Supplier Ltd\nInvoice RE-2026-0042 customer 4711\nTransfer"
		self.assertEqual(states([fetched()], [row(purpose=text)])[0][0], KNOWN)

	def test_only_a_whole_line_counts(self):
		text = "Sample Supplier Ltd\nInvoice RE-2026-0042 customer 47112\nTransfer"
		self.assertEqual(states([fetched()], [row(purpose=text)])[0][0], UNCLEAR)

	def test_long_purpose_with_a_number_needs_no_party(self):
		self.assertEqual(states([fetched()], [row(party="", iban="")])[0][0], KNOWN)

	def test_short_purpose_without_party_is_asked(self):
		self.assertEqual(
			states([fetched(purpose="Gift")], [row(purpose="Gift", party="", iban="")])[0][0], UNCLEAR
		)

	def test_end_to_end_reference_with_party(self):
		existing = row(purpose="", reference="E2E-2026-7")
		self.assertEqual(states([fetched(reference="E2E-2026-7")], [existing])[0][0], KNOWN)

	def test_placeholder_reference_is_no_evidence(self):
		existing = row(purpose="Other text", reference="NOTPROVIDED")
		self.assertEqual(states([fetched(reference="NOTPROVIDED")], [existing])[0][0], UNCLEAR)

	def test_value_date(self):
		self.assertEqual(states([fetched(value_date=day(-2))], [row(date=day(-2))])[0][0], KNOWN)


class TestNeverSure(unittest.TestCase):
	def test_contradictions_are_asked(self):
		for changed in (
			{"purpose": "Invoice RE-2026-0043 customer 4711"},
			{"purpose": "Invoice RE-2026-0042 cust"},
			{"party": "Somebody Else", "iban": ""},
			{"reference": "A-1"},
			{"date": day(-3)},
			{"purpose": "", "party": "", "iban": ""},
		):
			with self.subTest(changed=changed):
				incoming = fetched(reference="B-2")
				self.assertEqual(states([incoming], [row(**changed)])[0][0], UNCLEAR)

	def test_one_invoice_number_inside_another(self):
		incoming = fetched(purpose="Invoice 2026-1", party="", iban="")
		self.assertEqual(states([incoming], [row(purpose="Invoice 2026-11")])[0][0], UNCLEAR)


class TestNew(unittest.TestCase):
	def test_other_amount_sign_currency_or_iban(self):
		for changed in (
			row(amount="-49.91"),
			row(amount="49.90"),
			row(currency="CHF"),
			row(iban="DE02500105170137075030"),
			row(date=day(-6)),
		):
			with self.subTest(row=changed):
				self.assertEqual(states([fetched()], [changed]), [(NEW, None)])

	def test_same_amount_a_few_days_apart_with_other_text(self):
		existing = row(date=day(-3), purpose="Fuel 07.09. 08:11")
		self.assertEqual(states([fetched(purpose="Fuel 10.09. 17:40")], [existing]), [(NEW, None)])

	def test_no_date(self):
		self.assertEqual(states([fetched(date=None, value_date=None)], [row()]), [(NEW, None)])


class TestOneForOne(unittest.TestCase):
	def test_two_equal_and_one_there(self):
		self.assertEqual(states([fetched("1"), fetched("2")], [row()]), [(KNOWN, "BT-1"), (NEW, None)])

	def test_two_equal_and_two_there(self):
		result = states([fetched("1"), fetched("2")], [row("BT-1"), row("BT-2")])
		self.assertEqual(sorted(result), [(KNOWN, "BT-1"), (KNOWN, "BT-2")])

	def test_the_better_candidate_wins(self):
		result = states(
			[fetched("1", purpose="Something else"), fetched("2")],
			[row()],
		)
		self.assertEqual(result, [(NEW, None), (KNOWN, "BT-1")])

	def test_nobody_is_left_out_by_the_order(self):
		# The first one fits both rows, the second only the first row.
		result = states(
			[fetched("1", value_date=day(-1)), fetched("2", date=DAY, value_date=DAY)],
			[row("BT-1"), row("BT-2", date=day(-1))],
		)
		self.assertEqual(result, [(KNOWN, "BT-2"), (KNOWN, "BT-1")])


class TestFeedRows(unittest.TestCase):
	"""Rows this feed wrote under another finAPI id."""

	def test_identical_is_asked_never_assumed(self):
		self.assertEqual(states([fetched("2")], [row(feed=True)]), [(UNCLEAR, "BT-1")])

	def test_other_text_is_new(self):
		self.assertEqual(states([fetched("2", purpose="Another")], [row(feed=True)]), [(NEW, None)])

	def test_other_day_is_new(self):
		self.assertEqual(states([fetched("2")], [row(feed=True, date=day(-1))]), [(NEW, None)])


class TestCollective(unittest.TestCase):
	def test_one_row_for_several_fetched(self):
		parts = [fetched("1", "-10", purpose="Fee A"), fetched("2", "-20", purpose="Fee B")]
		total = row(amount="-30", purpose="Collective", party="", iban="")
		result = plan([*parts, fetched("3", "-7")], [total])
		self.assertEqual([(d.state, d.row) for d in result], [(UNCLEAR, "BT-1")] * 2 + [(NEW, None)])
		self.assertTrue(result[0].collective)

	def test_several_rows_for_one_fetched(self):
		rows = [row("BT-1", "-10", purpose="Fee A"), row("BT-2", "-20", purpose="Fee B")]
		(decision,) = plan([fetched(amount="-30")], rows)
		self.assertEqual((decision.state, decision.row), (UNCLEAR, "BT-1"))
		self.assertFalse(decision.collective)

	def test_large_day_is_only_compared_as_a_whole(self):
		parts = [fetched(str(n), "-1", purpose=f"Fee {n}") for n in range(40)]
		total = row(amount="-40", purpose="Collective", party="", iban="")
		self.assertEqual({d.state for d in plan(parts, [total])}, {UNCLEAR})


class TestVolume(unittest.TestCase):
	def test_many_equal_amounts_on_one_day(self):
		incoming = [fetched(str(n), party=f"Member {n}", iban="", purpose="Dues") for n in range(1100)]
		rows = [row(f"BT-{n:04d}", party="", iban="", purpose="Dues") for n in range(1050)]
		result = plan(incoming, rows)
		self.assertEqual(sum(d.state == UNCLEAR for d in result), 1050)
		self.assertEqual(sum(d.state == NEW for d in result), 50)
		self.assertEqual(len({d.row for d in result if d.row}), 1050)

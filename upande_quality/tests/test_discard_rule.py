"""The shared discard rule (upande_quality/discard.py) used by the nightly job, Fetch Buckets and the app list."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from upande_quality import discard


def _shelf(bucket, since, variety="Mirabel"):
	return frappe._dict(
		bucket_id=bucket, since=since, variety=variety, shelf="K1", farm="Karen", date_source="harvest"
	)


class TestShelfBuckets(unittest.TestCase):
	def _run(self, shelf_rows, allocations, age=6, processed=(), quality_b=0, released=()):
		resolver = lambda _item=None: age  # noqa: E731

		def sql(query, *a, **k):
			if "Bucket Allocation Status" in query:
				return [frappe._dict(x) for x in allocations]
			if "Pick List Item" in query:
				return [frappe._dict(bucket=b, sales_order=so) for b, so in processed]
			return shelf_rows

		fake = SimpleNamespace(db=SimpleNamespace(sql=sql, sql_list=lambda *a, **k: list(released)))
		with (
			patch.object(discard, "frappe", fake),
			patch.object(discard, "discard_age_resolver", return_value=resolver),
			patch.object(discard, "nowdate", return_value="2026-11-11"),
			patch.object(discard, "grade_b_days", return_value=quality_b),
		):
			return discard.shelf_buckets(["Karen"])

	def test_old_enough_and_free_is_discardable(self):
		out = self._run([_shelf("a1", "2026-11-04")], [])
		self.assertTrue(out["A1"].discardable)
		self.assertEqual(out["A1"].age_days, 7)

	def test_at_the_discard_age_is_not_yet(self):
		# 6 days old at a 6-day discard age is not older than it
		self.assertFalse(self._run([_shelf("a6", "2026-11-05")], [])["A6"].discardable)

	def test_quality_b_days_come_first(self):
		# discard age 6 + Quality B 1: older than 7 days
		self.assertFalse(self._run([_shelf("q7", "2026-11-04")], [], quality_b=1)["Q7"].discardable)
		self.assertTrue(self._run([_shelf("q8", "2026-11-03")], [], quality_b=1)["Q8"].discardable)
		# discard age 5 + Quality B 1: older than 6 days
		self.assertFalse(self._run([_shelf("f6", "2026-11-05")], [], age=5, quality_b=1)["F6"].discardable)
		self.assertTrue(self._run([_shelf("f7", "2026-11-04")], [], age=5, quality_b=1)["F7"].discardable)

	def test_released_from_an_order_in_the_last_day_is_not(self):
		out = self._run([_shelf("s1", "2026-11-01")], [], released=["s1"])
		self.assertFalse(out["S1"].discardable)
		self.assertTrue(self._run([_shelf("s1", "2026-11-01")], [])["S1"].discardable)

	def test_its_order_delivery_date_passing_tonight_is_not(self):
		line = {
			"bucket_id": "s2",
			"harvest_date": "2026-11-01",
			"sales_order": "SO-1",
			"sales_order_item": "SOI-1",
			"quantity_allocated": 100,
			"delivery_date": "2026-11-10",
		}
		self.assertFalse(self._run([_shelf("s2", "2026-11-01")], [line])["S2"].discardable)
		line["delivery_date"] = "2026-11-08"
		self.assertTrue(self._run([_shelf("s2", "2026-11-01")], [line])["S2"].discardable)

	def test_too_young_is_not(self):
		self.assertFalse(self._run([_shelf("a1", "2026-11-06")], [])["A1"].discardable)

	def test_allocation_for_current_harvest_blocks_even_partly(self):
		out = self._run(
			[_shelf("X03UBD", "2026-11-04")], [{"bucket_id": "x03ubd", "harvest_date": "2026-11-04"}]
		)
		self.assertTrue(out["X03UBD"].allocated)
		self.assertFalse(out["X03UBD"].discardable)

	def test_allocation_from_an_earlier_harvest_is_ignored(self):
		out = self._run(
			[_shelf("37X52V", "2026-11-04")], [{"bucket_id": "37X52V", "harvest_date": "2026-10-27"}]
		)
		self.assertFalse(out["37X52V"].allocated)
		self.assertTrue(out["37X52V"].discardable)

	def test_bucket_on_two_shelves_uses_the_latest_line(self):
		out = self._run([_shelf("b2", "2026-11-09"), _shelf("b2", "2026-11-01")], [])
		self.assertEqual(str(out["B2"].since), "2026-11-09")
		self.assertFalse(out["B2"].discardable)

	def test_allocation_to_a_past_due_order_does_not_hold(self):
		out = self._run(
			[_shelf("P1", "2026-11-04")],
			[
				{
					"bucket_id": "p1",
					"harvest_date": "2026-11-04",
					"sales_order": "SO-1",
					"sales_order_item": "soi1",
					"delivery_date": "2026-11-09",
				}
			],
		)
		self.assertFalse(out["P1"].allocated)
		self.assertEqual(len(out["P1"].past_due), 1)
		self.assertTrue(out["P1"].discardable)

	def test_past_due_order_still_holds_once_issued_or_boxed(self):
		out = self._run(
			[_shelf("P2", "2026-11-04")],
			[
				{
					"bucket_id": "p2",
					"harvest_date": "2026-11-04",
					"sales_order": "SO-2",
					"sales_order_item": "soi2",
					"delivery_date": "2026-11-09",
				}
			],
			processed=[("p2", "SO-2")],
		)
		self.assertTrue(out["P2"].allocated)
		self.assertFalse(out["P2"].discardable)

	def test_order_not_yet_due_holds(self):
		out = self._run(
			[_shelf("P3", "2026-11-04")],
			[
				{
					"bucket_id": "p3",
					"harvest_date": "2026-11-04",
					"sales_order": "SO-3",
					"sales_order_item": "soi3",
					"delivery_date": "2026-11-11",
				}
			],
		)
		self.assertTrue(out["P3"].allocated)


class TestShelfLineOutlivingItsStems(unittest.TestCase):
	"""A bucket still listed on a shelf after its stems were issued is not stock to discard or move to Grade B."""

	def _run(self, left):
		rows = [_shelf("ofvgwm", "2026-11-01", variety="Ariya")]
		rows[0].stem_qty = 100
		with patch("upande_packhouse.shelving_fill.fill_left", return_value=left):
			return TestShelfBuckets._run(self, rows, [])["OFVGWM"]

	def test_nothing_left_is_not_discardable(self):
		b = self._run({("OFVGWM", "Ariya"): 0.0})
		self.assertFalse(b.discardable)
		self.assertEqual(b.stem_qty, 0.0)

	def test_part_left_is_listed_at_what_is_left(self):
		b = self._run({("OFVGWM", "Ariya"): 40.0})
		self.assertTrue(b.discardable)
		self.assertEqual(b.stem_qty, 40.0)

	def test_nothing_gone_keeps_the_shelf_line(self):
		b = self._run({})
		self.assertTrue(b.discardable)
		self.assertEqual(b.stem_qty, 100)

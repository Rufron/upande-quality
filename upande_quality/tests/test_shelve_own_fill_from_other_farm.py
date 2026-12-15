from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api


class TestLatestFillIs(UnitTestCase):
	"""A bucket received at one farm, shelved at another without a transfer, then trucked to the hub is
	shelved on its own receiving: the refusal is only for a bucket whose latest fill is other flowers."""

	LATEST = frappe._dict(name="MAT-STE-1", creation="2026-12-14 15:14:05")
	EXPECT: ClassVar[dict] = {"item_code": "Lamira Red", "farm": "Chepsito"}

	def _is(self, items, used_since=False):
		with patch.object(api.frappe.db, "exists", return_value=used_since) as ex:
			got = api._latest_fill_is("K08XR9", self.LATEST, items, self.EXPECT)
		return got, ex

	def test_the_same_variety_received_elsewhere_is_this_fill(self):
		self.assertTrue(self._is({"MAT-STE-1": ["Lamira Red"]})[0])

	def test_another_variety_is_not(self):
		got, ex = self._is({"MAT-STE-1": ["Alicia"]})
		self.assertFalse(got)
		ex.assert_not_called()

	def test_a_fill_issued_or_harvested_again_since_is_not(self):
		got, ex = self._is({"MAT-STE-1": ["Lamira Red"]}, used_since=True)
		self.assertFalse(got)
		self.assertEqual(ex.call_args[0][1]["creation"], [">", self.LATEST.creation])


class TestHarvestedSince(UnitTestCase):
	"""K6RWXR: Nightingale received at Kapkolia on 11 Dec and issued; harvested again at Simotwo as Fuchsiana on
	14 Dec and shelved before that harvest was received. The 11 Dec receiving is not what it holds."""

	RECEIVING = frappe._dict(name="MAT-STE-OLD", creation="2026-12-11 15:13:05")

	def _since(self, harvested):
		with patch.object(api.frappe.db, "exists", return_value=harvested) as ex:
			got = api._harvested_since("K6RWXR", self.RECEIVING)
		return got, ex

	def test_harvested_after_the_receiving_is_a_new_fill(self):
		got, ex = self._since(True)
		self.assertTrue(got)
		f = ex.call_args[0][1]
		self.assertEqual(f["stock_entry_type"], "Harvesting")
		self.assertEqual(f["creation"], [">", self.RECEIVING.creation])

	def test_not_harvested_since_is_this_fill(self):
		self.assertFalse(self._since(False)[0])

	def test_no_receiving(self):
		self.assertFalse(api._harvested_since("K6RWXR", None))

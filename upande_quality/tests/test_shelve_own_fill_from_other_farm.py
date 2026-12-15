from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api


class TestLatestFillIs(UnitTestCase):
	"""A bucket received at one farm, shelved at another without a transfer, then trucked to the hub is
	shelved on its own receiving: the refusal is only for a bucket whose latest fill is other flowers."""

	LATEST = frappe._dict(name="MAT-STE-1", creation="2026-12-14 15:14:05")
	EXPECT = {"item_code": "Lamira Red", "farm": "Chepsito"}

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

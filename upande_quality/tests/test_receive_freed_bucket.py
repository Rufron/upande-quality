import datetime
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api

# 19 Dec, Tropical Amazon BAI2ZF "fail to receive": upande_production's nightly release_stale_buckets sets a
# bucket harvested on an earlier day and not yet received back to Available, and receiving then said
# "No stock entry found".


def _freed(harvests, last_receipt=None, today="2026-12-21"):
	def sql(query, *a, **k):
		if "MAX(creation)" in query:
			return [(last_receipt,)]
		return [frappe._dict(h) for h in harvests]

	with (
		patch.object(api.frappe.db, "sql", side_effect=sql),
		patch.object(api.frappe, "get_all", return_value=["Tropical Amazon"]),
		patch("frappe.utils.nowdate", return_value=today),
		patch("frappe.utils.formatdate", side_effect=str),
	):
		return api._harvest_freed_unreceived("BAI2ZF")


def _h(name, day, received=None):
	return {
		"name": name,
		"posting_date": datetime.date(2026, 12, day),
		"farm": "Chepsito",
		"custom_greenhouse": "Chepsito GH 18 - KR",
		"custom_receiving_entry": received,
	}


class UnitTestReceiveFreedBucket(UnitTestCase):
	def test_nothing_harvested_since_the_last_receipt(self):
		self.assertIsNone(_freed([]))

	def test_a_received_harvest_is_not_freed(self):
		self.assertIsNone(_freed([_h("SE-1", 20, received="SE-R")]))

	def test_yesterdays_harvest_is_received(self):
		f = _freed([_h("SE-1", 20)])
		self.assertEqual((f["latest"], f["start"], f["days"]), ("SE-1", "SE-1", 1))
		self.assertLessEqual(f["days"], api.FREED_HARVEST_DAYS)

	def test_spray_scans_of_one_session_start_at_the_first(self):
		f = _freed([_h("SE-1", 20), _h("SE-2", 20)])
		self.assertEqual((f["start"], f["latest"]), ("SE-1", "SE-2"))

	def test_an_older_unreceived_harvest_is_never_merged_in(self):
		f = _freed([_h("SE-OLD", 8), _h("SE-1", 20), _h("SE-2", 20)])
		self.assertEqual((f["start"], f["latest"]), ("SE-1", "SE-2"))

	def test_an_old_harvest_is_too_old_to_receive(self):
		f = _freed([_h("SE-1", 8)], today="2026-12-19")
		self.assertGreater(f["days"], api.FREED_HARVEST_DAYS)
		self.assertEqual(f["variety"], "Tropical Amazon")

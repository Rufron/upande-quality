import datetime
from unittest.mock import MagicMock, patch

from frappe.tests import UnitTestCase

from upande_quality import bucket_return as br

# 21 Dec: dispatched buckets whose received lot is still in a cold store on record are held for a decision: Clear
# (stale record, the bucket is dispatched) or Duplicate (the bucket carries a copy of the code; its label comes off).

LOT = {
	"receiving_entry": "SE-R",
	"received_on": datetime.datetime(2026, 12, 20, 10, 38),
	"variety": "Moonwalk",
	"stems": 200.0,
	"warehouse": "Kapkolia Receiving Cold Store - KR",
}


def _patch(where=None, lot=None):
	return (
		patch.object(br, "holding", return_value=where),
		patch.object(br, "cold_store_lot", return_value=lot),
	)


class UnitTestBucketReturnCheck(UnitTestCase):
	def setUp(self):
		# the time a decision is stamped with reads System Settings, through the get_doc these tests replace: on a
		# site that has not cached them yet they would get the replacement
		br.frappe.utils.now_datetime()

	def test_an_empty_bucket_is_added(self):
		a, b = _patch()
		with a, b:
			self.assertEqual(br.check_bucket_return("9S7VBB"), {"ok": True})

	def test_on_a_shelf_is_refused_outright(self):
		a, b = _patch(where="9S7VBB is on shelf KPK-A1T (Kapkolia) with 200 stems of Moonwalk.", lot=LOT)
		with a, b:
			r = br.check_bucket_return("9S7VBB")
		self.assertFalse(r["ok"])
		self.assertNotIn("decide", r)

	def test_a_cold_store_lot_waits_for_a_decision(self):
		a, b = _patch(lot=LOT)
		with a, b:
			r = br.check_bucket_return("9S7VBB")
		self.assertTrue(r["decide"])
		self.assertIn("200 stems of Moonwalk", r["message"])

	def test_clear_records_it_and_adds_the_bucket(self):
		doc = MagicMock()
		a, b = _patch(lot=LOT)
		with a, b, patch.object(br.frappe, "get_doc", return_value=doc) as get_doc:
			r = br.resolve_bucket_return("9S7VBB", "clear", "Simotwo")
		self.assertTrue(r["ok"])
		self.assertEqual(get_doc.call_args[0][0]["action"], "Cleared")
		doc.insert.assert_called_once()

	def test_duplicate_records_it_and_does_not_dispatch(self):
		doc = MagicMock()
		a, b = _patch(lot=LOT)
		with a, b, patch.object(br.frappe, "get_doc", return_value=doc) as get_doc:
			r = br.resolve_bucket_return("9S7VBB", "duplicate", "Simotwo")
		self.assertFalse(r["ok"])
		self.assertTrue(r["duplicate"])
		self.assertEqual(get_doc.call_args[0][0]["action"], "Duplicate")

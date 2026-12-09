from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api

BUCKET = {
	"status": "success",
	"bucket_id": "TESTWB",
	"farm": "",
	"greenhouse": "",
	"variety": "",
	"company": "",
	"stems_received": 100,
	"rejected_so_far": 0,
	"available_stems": 80,
	"is_shelved": 0,
	"source_warehouse": "",
	"receiving_entry": "",
}


class TestColdroomWholeBucket(UnitTestCase):
	def _save(self, failures, available=80, **extra):
		info = dict(BUCKET, available_stems=available)
		frappe.local.form_dict = frappe._dict(
			bucket_id="TESTWB", failures=frappe.as_json(failures), whole_bucket=1, **extra
		)
		with patch.object(api, "fetchColdroomBucket", return_value=info):
			return api.saveColdroomReject()

	def test_needs_exactly_one_reason(self):
		r = self._save([])
		self.assertEqual(r["status"], "error")
		r = self._save([{"reason": "A", "stems": 1}, {"reason": "B", "stems": 1}])
		self.assertEqual(r["status"], "error")
		self.assertIn("one reason", r["message"])

	def test_empty_bucket_refused(self):
		r = self._save([{"reason": "A", "stems": 0}], available=0)
		self.assertEqual(r["status"], "error")
		self.assertIn("no stems left", r["message"])

	def test_rejects_every_available_stem(self):
		made = []

		def capture(doc, *args, **kwargs):
			made.append(doc)
			raise RuntimeError("stop")

		with (
			patch.object(
				frappe.db, "exists", side_effect=lambda doctype, *a, **k: doctype == "QC Parameters"
			),
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(frappe, "get_doc", side_effect=capture),
			patch.object(frappe.db, "rollback"),
			patch.object(frappe, "log_error"),
		):
			r = self._save([{"reason": "Botrytis", "stems": 3}])
		self.assertEqual(r["status"], "error")
		qr = made[0]
		self.assertEqual(qr["stems_rejected"], 80)
		self.assertEqual(
			qr["quality_parameters"], [{"parameter_name": "Botrytis", "action": "Reject", "count": 80}]
		)

	def test_stems_mode_unchanged(self):
		frappe.local.form_dict = frappe._dict(
			bucket_id="TESTWB", failures=frappe.as_json([{"reason": "A", "stems": 90}])
		)
		with (
			patch.object(api, "fetchColdroomBucket", return_value=BUCKET),
			patch.object(frappe.db, "exists", return_value=True),
		):
			r = api.saveColdroomReject()
		self.assertIn("only 80 available", r["message"])

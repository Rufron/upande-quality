from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api

COLD = "Kapkolia Receiving Cold Store - KR"
QUARANTINE = "Kapkolia Receiving Quarantined - KR"


class _Receipt(SimpleNamespace):
	"""A Receiving entry: `items` is its rows, which a frappe._dict would hide behind dict.items. A field it was not
	given is None."""

	def __getattr__(self, field):
		return None

	def get(self, field):
		return getattr(self, field)


def _row(bucket, item, stems, entry):
	return frappe._dict(
		bucket_id=bucket,
		stems=stems,
		item_code=item,
		item_name=item,
		warehouse=COLD,
		basic_rate=0,
		cost_center="Main - KR",
		farm="Kapkolia",
		greenhouse="Kapkolia GH 03 - KR",
		stock_entry=entry,
	)


def _detail(entry, item, qty):
	return frappe._dict(
		parent=entry,
		item_code=item,
		item_name=item,
		qty=qty,
		t_warehouse=COLD,
		basic_rate=0,
		cost_center="Main - KR",
	)


def _sent(bucket, item, stems, entry, **kw):
	return dict(
		{"bucket_id": bucket, "item_code": item, "stems": stems, "stock_entry": entry, "warehouse": COLD},
		**kw,
	)


# C7D80F was received with 60 stems of 62cm and 40 of 72cm; 8JK2WS with 100 of one length
RECEIPTS = [
	_row("c7d80f", "Madam Bombastic", 60.0, "SE-1"),
	_row("c7d80f", "Madam Bombastic", 40.0, "SE-1"),
	_row("8JK2WS", "Madam Bombastic", 100.0, "SE-2"),
]


class UnitTestBatchBuckets(UnitTestCase):
	"""C7D80F: quality control offered 60 of its 100 stems, and only those 60 went into quarantine."""

	def test_every_length_of_a_bucket_counts(self):
		got = [(r.bucket_id, r.stems) for r in api._batch_buckets(RECEIPTS)]
		self.assertEqual(got, [("c7d80f", 100), ("8JK2WS", 100)])
		self.assertEqual(RECEIPTS[0].stems, 60)  # the rows read are left as they were

	def test_a_second_receipt_in_the_batch_is_not_added(self):
		rows = [*RECEIPTS, _row("C7D80F", "Madam Bombastic", 80.0, "SE-3")]
		self.assertEqual([r.stems for r in api._batch_buckets(rows)], [100, 100])

	def test_the_app_is_sent_every_stem(self):
		receiving = [frappe._dict(name="SE-1", batch_no="B1", farm="Kapkolia", company="Karen Roses")]
		request = MagicMock()
		request.get_json.return_value = {"bucket_id": "c7d80f"}
		response = frappe._dict()
		with (
			patch.object(api.frappe, "request", request),
			patch.object(api.frappe, "response", response),
			patch.object(api.frappe.db, "sql", side_effect=[receiving, RECEIPTS, []]),
		):
			api.getBatchByBucket()
		self.assertEqual(
			{b["bucket_id"]: b["stems"] for b in response.buckets}, {"C7D80F": 100, "8JK2WS": 100}
		)
		self.assertEqual((response.total_buckets, response.total_stems), (2, 200))


class UnitTestSplitByVariety(UnitTestCase):
	def _split(self, buckets, details):
		with patch.object(api.frappe, "get_all", return_value=details):
			return [
				(b["item_code"], b["stems"], b.get("rejected_stems", 0))
				for b in api._split_by_variety(buckets)
			]

	def test_each_variety_keeps_its_own_stems(self):
		details = [
			_detail("SE-1", "Sweet Sara", 60),
			_detail("SE-1", "Land of Fire", 20),
			_detail("SE-1", "Sweet Sara", 20),
		]
		got = self._split([_sent("0909AD", "Sweet Sara", 100, "SE-1", rejected_stems=85)], details)
		self.assertEqual(got, [("Sweet Sara", 80, 80), ("Land of Fire", 20, 5)])

	def test_never_more_stems_than_were_sent(self):
		details = [_detail("SE-1", "Sweet Sara", 60), _detail("SE-1", "Land of Fire", 40)]
		self.assertEqual(
			self._split([_sent("0909AD", "Sweet Sara", 60, "SE-1")], details), [("Sweet Sara", 60, 0)]
		)

	def test_one_variety_at_two_lengths_is_passed_on_as_it_came(self):
		details = [_detail("SE-1", "Madam Bombastic", 60), _detail("SE-1", "Madam Bombastic", 40)]
		sent = [_sent("C7D80F", "Madam Bombastic", 100, "SE-1")]
		with patch.object(api.frappe, "get_all", return_value=details):
			self.assertIs(api._split_by_variety(sent)[0], sent[0])

	def test_a_bucket_without_a_receipt_is_passed_on(self):
		sent = [_sent("C7D80F", "Madam Bombastic", 100, "")]
		with patch.object(api.frappe, "get_all") as ga:
			self.assertEqual(api._split_by_variety(sent), sent)
		ga.assert_not_called()


class UnitTestSubmitBatchQuality(UnitTestCase):
	def setUp(self):
		# the times written read System Settings: read here, before the database is replaced, or a site that has not
		# cached them yet would cache them empty for every test after
		frappe.utils.now_datetime()

	def _submit(self, buckets, details):
		"""The stems each stock entry moves, and the response, of quarantining the selected buckets."""
		request = MagicMock()
		request.get_json.return_value = {
			"batch_no": "B1",
			"batch_decision": "QUARANTINE",
			"quarantine_scope": "buckets",
			"farm": "Kapkolia",
			"company": "Karen Roses",
			"buckets": buckets,
		}
		response, made = frappe._dict(), []
		real_get_doc = frappe.get_doc

		def get_doc(*args, **kwargs):
			if args and isinstance(args[0], dict):
				made.append(args[0])
				doc = MagicMock()
				doc.flags = frappe._dict()
				doc.name = "NEW-%d" % len(made)
				return doc
			if args[0] == "Stock Entry":
				items = [d for d in details if d.parent == args[1]]
				return _Receipt(
					name=args[1], items=items, custom_receiving_batch_id="B1", company="Karen Roses"
				)
			return real_get_doc(*args, **kwargs)

		def get_all(doctype, **kwargs):
			return details if doctype == "Stock Entry Detail" else []

		with (
			patch.object(api.frappe, "request", request),
			patch.object(api.frappe, "response", response),
			patch.object(api.frappe, "get_doc", side_effect=get_doc),
			patch.object(api.frappe, "get_all", side_effect=get_all),
			patch.object(api.frappe, "log_error"),
			# no report is named yet: submitting looks for a free name until one does not exist
			patch.object(
				api.frappe.db, "exists", side_effect=lambda doctype, *a, **kw: doctype != "Quality Reporting"
			),
			patch.object(api.frappe.db, "sql", return_value=[]),
			patch.object(api.frappe.db, "set_value"),
			patch.object(api.frappe.db, "commit"),
			patch.object(api, "_stems_held_in", return_value=0),
			patch.object(api, "_farm_quarantine_warehouse", return_value=QUARANTINE),
		):
			api.submitBatchQuality()
		moves = [
			(i["item_code"], i["qty"], i["t_warehouse"])
			for d in made
			if d["doctype"] == "Stock Entry"
			for i in d["items"]
		]
		return moves, response

	def test_all_of_a_mixed_length_bucket_goes_into_quarantine(self):
		details = [_detail("SE-1", "Madam Bombastic", 60), _detail("SE-1", "Madam Bombastic", 40)]
		moves, response = self._submit(
			[_sent("C7D80F", "Madam Bombastic", 100, "SE-1", selected=True)], details
		)
		self.assertEqual(moves, [("Madam Bombastic", 100, QUARANTINE)])
		self.assertEqual(response.summary["total_quarantined"], 100)

	def test_a_bucket_of_two_varieties_moves_each_as_itself(self):
		details = [_detail("SE-1", "Sweet Sara", 60), _detail("SE-1", "Land of Fire", 40)]
		moves, response = self._submit([_sent("0909AD", "Sweet Sara", 100, "SE-1", selected=True)], details)
		self.assertEqual(moves, [("Sweet Sara", 60, QUARANTINE), ("Land of Fire", 40, QUARANTINE)])
		self.assertEqual(response.summary["total_quarantined"], 100)
		self.assertEqual(response.summary["buckets_processed"], 1)

"""The app's discard list keeps an earlier day's approved request until its buckets are discarded, showing only the
rows still to discard: the bucket on a shelf with the fill it was listed for, not discarded yet."""

import unittest
from unittest import mock

import frappe

from upande_quality.mobile import api

TODAY = "2026-12-10"
OLD = "DR-OLD"
NEW = "DR-NEW"
REQUESTS = {OLD: "2026-12-07 09:00:00", NEW: "2026-12-10 00:02:00"}


def _row(parent, bucket, discarded=0):
	return frappe._dict(
		bucket_id=bucket,
		shelf="S1",
		variety="Azore",
		stem_qty=20,
		age_days=8,
		is_shelved=1,
		greenhouse=None,
		stem_length="52cm",
		parent=parent,
		discarded=discarded,
		grade_b_moved_on=None,
	)


ROWS = [
	_row(OLD, "SAME"),  # still on its shelf with the fill it was listed for: shown
	_row(OLD, "REFILL"),  # emptied and filled again since the request: not shown
	_row(OLD, "GONE"),  # no longer on any shelf: not shown
	_row(OLD, "DONE", discarded=1),  # discarded: not shown
	_row(NEW, "TODAY"),  # today's request: every row, as before
]
SHELF = {
	"SAME": frappe._dict(shelf="S1", since="2026-12-05"),
	"REFILL": frappe._dict(shelf="S1", since="2026-12-09"),
	"TODAY": frappe._dict(shelf="S1", since="2026-12-02"),
}


def _get_all(doctype, **kw):
	if doctype == "Discard Request Bucket":
		return ROWS
	if doctype == "Discard Request":
		return [
			frappe._dict(
				name=n,
				creation=c,
				requested_date=c[:10],
				requested_by="a@x",
				approved_by="a@x",
				modified_by="a@x",
			)
			for n, c in REQUESTS.items()
		]
	return []


class TestDiscardAppList(unittest.TestCase):
	def test_an_earlier_request_shows_only_what_is_still_to_discard(self):
		with (
			mock.patch.object(api.frappe, "get_all", side_effect=_get_all),
			mock.patch.object(api, "shelf_buckets", return_value=SHELF),
			mock.patch.object(api.frappe.db, "sql", return_value=[]),
			mock.patch.object(api.frappe.utils, "nowdate", return_value=TODAY),
		):
			groups = {g["name"]: g for g in api._discard_request_groups("Kapkolia", REQUESTS)}
		self.assertEqual([b["bucket_id"] for b in groups[OLD]["buckets"]], ["SAME"])
		self.assertEqual([b["bucket_id"] for b in groups[NEW]["buckets"]], ["TODAY"])

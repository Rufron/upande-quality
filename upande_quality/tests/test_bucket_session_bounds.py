from datetime import date, datetime
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api

# A bucket's current round (what Edit Details corrects) starts after the receiving before its own: a bucket
# refilled with the same variety within days keeps the previous round's harvests out. The database is mocked.


def _se(name, kind, day, hour):
	return frappe._dict(
		name=name,
		stock_entry_type=kind,
		posting_date=date(2026, 12, day),
		posting_time="00:00:00",
		creation=datetime(2026, 12, day, hour),
		custom_stem_length="",
		custom_bunch_id="",
		farm="",
		custom_pending_reshelving=0,
		custom_greenhouse="",
		custom_cut_stage="",
	)


def _session(rows):
	details = [frappe._dict(parent=r.name, item_code="Athena") for r in rows]

	def get_all(doctype, **kw):
		return list(reversed(rows)) if doctype == "Stock Entry" else details

	with patch.object(api.frappe, "get_all", side_effect=get_all):
		return [r.name for r in api._bucket_session_entries("B1")]


class UnitTestBucketSessionBounds(UnitTestCase):
	def test_the_previous_round_is_left_out(self):
		rows = [
			_se("H1", "Harvesting", 5, 8),
			_se("R1", "Receiving", 5, 10),
			_se("H2", "Harvesting", 7, 8),
			_se("R2", "Receiving", 7, 10),
		]
		self.assertEqual(sorted(_session(rows)), ["H2", "R2"])

	def test_a_round_not_received_yet_starts_after_the_last_receiving(self):
		rows = [
			_se("H1", "Harvesting", 5, 8),
			_se("R1", "Receiving", 5, 10),
			_se("H2", "Harvesting", 7, 8),
			_se("G2", "Grading", 7, 9),
		]
		self.assertEqual(sorted(_session(rows)), ["G2", "H2"])

	def test_a_single_round_is_whole(self):
		rows = [_se("H1", "Harvesting", 5, 8), _se("H2", "Harvesting", 5, 9), _se("R1", "Receiving", 5, 10)]
		self.assertEqual(sorted(_session(rows)), ["H1", "H2", "R1"])

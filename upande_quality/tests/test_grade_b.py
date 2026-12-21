"""Grade B holding: a bucket moved to Grade B becomes discardable only after Grade B Discard Age days."""

import unittest
from unittest import mock

import frappe
from frappe.utils import add_days, now_datetime

from upande_quality import grade_b


class TestGradeBDue(unittest.TestCase):
	def _due(self, days_ago, age):
		with mock.patch.object(grade_b, "grade_b_age_days", return_value=age):
			return grade_b.is_due(add_days(now_datetime(), -days_ago))

	def test_due_the_day_it_moves(self):
		# the Quality B days are spent before the bucket goes onto a Discard Request (discard.py)
		self.assertTrue(self._due(0, 3))

	def test_due_on_the_age(self):
		self.assertTrue(self._due(3, 3))

	def test_zero_age_is_due_straight_away(self):
		self.assertTrue(self._due(0, 0))

	def test_never_moved_is_due(self):
		self.assertTrue(grade_b.is_due(None))


class TestGradeBMoveSource(unittest.TestCase):
	def test_a_transferred_bucket_is_in_the_farm_it_was_moved_to(self):
		rows = [
			("Simotwo Receiving Cold Store - KR", "Simotwo GH 17 - KR", 20),  # received
			(
				"Kapkolia Receiving Cold Store - KR",
				"Simotwo Receiving Cold Store - KR",
				20,
			),  # remote transfer
		]
		with mock.patch.object(grade_b.frappe.db, "sql", return_value=rows):
			self.assertEqual(
				grade_b._bucket_stock("B1", "Azore", "2026-12-05"), ("Kapkolia Receiving Cold Store - KR", 20)
			)

	def test_a_mixed_bucket_row_moves_its_own_variety_from_where_it_is(self):
		from types import SimpleNamespace

		import frappe

		recv = SimpleNamespace(
			creation="2026-12-05 15:00:00",
			items=[
				frappe._dict(item_code="Azore", t_warehouse="Simotwo Receiving Cold Store - KR", qty=20),
				frappe._dict(item_code="Odilia", t_warehouse="Simotwo Receiving Cold Store - KR", qty=50),
			],
			get=lambda f: None,
		)
		row = frappe._dict(name="r1", bucket_id="B1", variety="Odilia", stem_qty=60)
		seen = {}

		class Stop(Exception):
			pass

		def new_doc(_dt):
			doc = mock.MagicMock()
			doc.append.side_effect = lambda *_a, **_k: seen.setdefault("line", mock.MagicMock())
			doc.insert.side_effect = Stop
			seen["doc"] = doc
			return doc

		with (
			mock.patch.object(grade_b, "_in_grade_b", return_value=False),
			mock.patch.object(grade_b, "_latest_receiving", return_value=recv),
			mock.patch.object(grade_b, "_already_discarded", return_value=False),
			mock.patch.object(grade_b, "grade_b_warehouse", return_value="Kapkolia Grade B - KR"),
			mock.patch.object(
				grade_b, "_bucket_stock", return_value=("Kapkolia Receiving Cold Store - KR", 20.0)
			),
			mock.patch.object(grade_b.frappe.db, "get_value", return_value=37533),
			mock.patch.object(grade_b.frappe, "new_doc", side_effect=new_doc),
		):
			with self.assertRaises(Stop):
				grade_b._move_bucket(row, "Karen Roses", "Kapkolia")
		line = seen["line"]
		self.assertEqual(line.item_code, "Odilia")
		self.assertEqual(line.s_warehouse, "Kapkolia Receiving Cold Store - KR")
		self.assertEqual(line.qty, 20)  # the row says 60, the bucket holds 20


class TestGradeBLeavesWithItsBucket(unittest.TestCase):
	"""A Grade B warehouse holds only the Grade B stems still on a shelf: the rest of a bucket's goes to Rejects."""

	def _close(self, on_shelf, new_cycle=False, on_the_way=False):
		bal = frappe._dict(
			bucket_id="B1",
			item_code="Aqua",
			warehouse="Kapkolia Grade B - KR",
			qty=100.0,
			last_in="2026-12-01 08:00:00",
		)
		with (
			mock.patch.object(grade_b, "_grade_b_balances", return_value=[bal]),
			mock.patch.object(grade_b, "_new_cycle_since", return_value=new_cycle),
			mock.patch.object(grade_b, "_on_the_way", return_value=on_the_way),
			mock.patch.object(grade_b.frappe.db, "sql", return_value=[[on_shelf]]),
			mock.patch.object(grade_b.frappe.db, "savepoint"),
			mock.patch.object(grade_b, "_discard_leftover", return_value=None) as discard,
			mock.patch.object(grade_b, "_mark_closed") as mark,
		):
			out = grade_b.close_leftovers(["B1"])
		return out, discard, mark

	def test_stems_still_on_the_shelf_stay(self):
		out, discard, _ = self._close(on_shelf=100)
		self.assertEqual(out["stems"], 0)
		discard.assert_not_called()

	def test_stems_off_the_shelf_go_out_and_the_rows_close(self):
		out, discard, mark = self._close(on_shelf=0)
		self.assertEqual(out["stems"], 100)
		self.assertEqual(discard.call_args[0][1], 100)
		mark.assert_called_once_with("B1", "Aqua")

	def test_only_what_left_the_shelf_goes_out(self):
		out, _discard, mark = self._close(on_shelf=60)
		self.assertEqual(out["stems"], 40)
		mark.assert_not_called()

	def test_a_bucket_on_a_truck_keeps_its_stems(self):
		out, discard, _ = self._close(on_shelf=0, on_the_way=True)
		self.assertEqual(out["stems"], 0)
		discard.assert_not_called()

	def test_a_reused_bucket_loses_its_old_grade_b_stems(self):
		out, _, mark = self._close(on_shelf=100, new_cycle=True)
		self.assertEqual(out["stems"], 100)
		mark.assert_called_once()


class TestGradeBMoveNeedsStemsInTheBucket(unittest.TestCase):
	"""21 Dec: OFVGWM (Ariya 100) was issued on 9 Dec but stayed listed on its shelf; on 18 Dec the midnight request
	moved 100 Ariya to Grade B, out of other buckets' stock in the cold store it was received into."""

	def _move(self, left, stem_qty=100):
		from types import SimpleNamespace

		import frappe

		recv = SimpleNamespace(
			creation="2026-12-08 15:00:00",
			items=[frappe._dict(item_code="Ariya", t_warehouse="Simotwo Receiving Cold Store - KR", qty=100)],
			get=lambda f: None,
		)
		row = frappe._dict(name="r1", bucket_id="OFVGWM", variety="Ariya", stem_qty=stem_qty)
		seen = {}

		class Stop(Exception):
			pass

		def new_doc(_dt):
			doc = mock.MagicMock()
			doc.append.side_effect = lambda *_a, **_k: seen.setdefault("line", mock.MagicMock())
			doc.insert.side_effect = Stop
			return doc

		with (
			mock.patch.object(grade_b, "_in_grade_b", return_value=False),
			mock.patch.object(grade_b, "_latest_receiving", return_value=recv),
			mock.patch.object(grade_b, "_already_discarded", return_value=False),
			mock.patch.object(grade_b, "_fill_left", return_value=left),
			mock.patch.object(grade_b, "grade_b_warehouse", return_value="Kapkolia Grade B - KR"),
			mock.patch.object(grade_b, "_bucket_stock", return_value=(None, 0.0)),
			mock.patch.object(grade_b.frappe.db, "get_value", return_value=5000),
			mock.patch.object(grade_b.frappe, "new_doc", side_effect=new_doc),
		):
			try:
				return grade_b._move_bucket(row, "Karen Roses", "Kapkolia"), seen.get("line")
			except Stop:
				return None, seen.get("line")

	def test_issued_bucket_is_not_moved(self):
		why, line = self._move(left=0.0)
		self.assertIn("nothing of it left", why)
		self.assertIsNone(line)

	def test_only_what_is_left_moves(self):
		_why, line = self._move(left=30.0)
		self.assertEqual(line.qty, 30)

	def test_a_bucket_nothing_left_yet_moves_as_before(self):
		_why, line = self._move(left=None)
		self.assertEqual(line.qty, 100)

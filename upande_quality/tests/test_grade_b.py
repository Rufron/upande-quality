"""Grade B holding: a bucket moved to Grade B becomes discardable only after Grade B Discard Age days."""

import unittest
from unittest import mock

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

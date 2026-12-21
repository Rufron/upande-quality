from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api

Q = "Kapkolia Receiving Quarantined - KR"


def _row(item, qty, s, t, kind="Receiving Quarantined"):
	return frappe._dict(
		item_code=item,
		item_name=item,
		s_warehouse=s,
		t_warehouse=t,
		qty=qty,
		cost_center="Main - KR",
		basic_rate=0,
		stock_entry_type=kind,
		company="Karen Roses",
		custom_greenhouse="Simotwo GH 06 - KR",
		custom_harvester=None,
		custom_harvest_batch_no="",
	)


class TestQuarantineRows(UnitTestCase):
	def test_every_variety_with_its_own_net(self):
		rows = [
			_row("Fuchsiana", 120, "Simotwo Receiving Cold Store - KR", Q),
			_row("Amina", 80, "Simotwo Receiving Cold Store - KR", Q),
			_row("Amina", 30, Q, "Rejects - KR", "Quarantine Rejects"),
		]
		with patch.object(api.frappe.db, "sql", return_value=rows):
			out = {r.item_code: r.net for r in api._quarantine_rows("DY73YP", "B1")}
		self.assertEqual(out, {"Fuchsiana": 120, "Amina": 50})

	def test_a_quarantine_posted_twice_counts_both(self):
		rows = [_row("Fuchsiana", 200, "Simotwo Receiving Cold Store - KR", Q)] * 2
		with patch.object(api.frappe.db, "sql", return_value=rows):
			self.assertEqual(api._quarantine_rows("DY73YP", "B1")[0].net, 400)


class TestResolveBucketQuarantine(UnitTestCase):
	def _resolve(self, action, stems=None, farm=None):
		rows = [
			frappe._dict(
				item_code="Fuchsiana",
				net=120,
				entry=_row("Fuchsiana", 120, "Simotwo Receiving Cold Store - KR", Q),
			),
			frappe._dict(
				item_code="Amina", net=80, entry=_row("Amina", 80, "Simotwo Receiving Cold Store - KR", Q)
			),
		]
		for r in rows:
			r.entry.farm = farm
		made = []

		real_get_doc = frappe.get_doc

		def get_doc(d, *args, **kwargs):
			if not (isinstance(d, dict) and d.get("doctype") == "Stock Entry"):
				return real_get_doc(d, *args, **kwargs)
			doc = MagicMock()
			doc.flags = frappe._dict()
			doc.name = "SE-%d" % (len(made) + 1)
			made.append(d)
			return doc

		with (
			patch.object(api, "_quarantine_rows", return_value=rows),
			patch.object(api, "_rejects_warehouse", return_value="Rejects - KR"),
			patch.object(api.frappe, "get_doc", side_effect=get_doc),
			patch.object(
				api, "_farm_cold_store", side_effect=lambda f, c=None: f and f + " Receiving Cold Store - KR"
			),
		):
			res = api._resolve_bucket_quarantine("dy73yp", "B1", action, stems)
		moves = [
			(
				d["stock_entry_type"],
				d["items"][0]["item_code"],
				d["items"][0]["t_warehouse"],
				d["items"][0]["qty"],
			)
			for d in made
		]
		return res, moves

	def test_accept_moves_every_variety_back_to_its_cold_store(self):
		res, moves = self._resolve("accept")
		self.assertEqual(
			moves,
			[
				("Quarantine Accept", "Fuchsiana", "Simotwo Receiving Cold Store - KR", 120),
				("Quarantine Accept", "Amina", "Simotwo Receiving Cold Store - KR", 80),
			],
		)
		self.assertEqual(res["remaining_in_quarantine"], 0)

	def test_accept_goes_to_the_farm_it_was_quarantined_at(self):
		# harvested at Simotwo, quarantined at Kapkolia: accepted into Kapkolia's cold store
		_res, moves = self._resolve("accept", farm="Kapkolia")
		self.assertEqual({m[2] for m in moves}, {"Kapkolia Receiving Cold Store - KR"})

	def test_accept_part_rejects_the_rest(self):
		res, moves = self._resolve("accept", 150)
		self.assertIn(("Quarantine Rejects", "Amina", "Rejects - KR", 50), moves)
		self.assertEqual((res["accepted_stems"], res["rejected_stems"]), (150, 50))
		self.assertEqual(res["remaining_in_quarantine"], 0)

	def test_discard(self):
		res, moves = self._resolve("discard")
		self.assertEqual({m[0] for m in moves}, {"Discard"})
		self.assertEqual({m[2] for m in moves}, {"Rejects - KR"})
		self.assertEqual(res["rejected_stems"], 200)

	def test_receiving_reject_goes_to_quality_b(self):
		_, moves = self._resolve("receiving_reject", 120)
		self.assertIn(("Quarantine Rejects", "Fuchsiana", api.RECEIVING_REJECTS_WAREHOUSE, 120), moves)
		self.assertIn(("Quarantine Accept", "Amina", "Simotwo Receiving Cold Store - KR", 80), moves)

	def test_never_more_than_is_in_quarantine(self):
		with self.assertRaises(ValueError):
			self._resolve("accept", 201)

	def test_unknown_action(self):
		with self.assertRaises(ValueError):
			self._resolve("keep")


class TestStemsHeldIn(UnitTestCase):
	def test_already_there(self):
		with patch.object(api.frappe.db, "sql", return_value=[[200.0]]):
			self.assertEqual(api._stems_held_in("DY73YP", "B1", "Fuchsiana", Q), 200)

	def test_moved_out_again(self):
		with patch.object(api.frappe.db, "sql", return_value=[[None]]):
			self.assertEqual(api._stems_held_in("DY73YP", "B1", "Fuchsiana", Q), 0)

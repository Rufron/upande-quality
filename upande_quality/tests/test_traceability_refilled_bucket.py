from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api


def _se(name, kind, at, item, greenhouse, length, bunch=""):
	return frappe._dict(
		name=name,
		owner="Administrator",
		stock_entry_type=kind,
		posting_date=at.date(),
		posting_time=at.time(),
		creation=at,
		farm=greenhouse.split(" ")[0],
		custom_greenhouse=greenhouse,
		custom_stem_length=length,
		custom_bunch_id=bunch,
		item_code=item,
	)


OLD = ("Red Trendsetter", "Simotwo GH 07 - KR", "72cm")
NEW = ("Bellalinda Cerise", "Kapkolia GH 19 - KR", "82cm")
OLD_FILL = [
	_se("H1", "Harvesting", datetime(2026, 12, 21, 9, 52), *OLD),
	_se("G1", "Grading", datetime(2026, 12, 21, 9, 53), *OLD, bunch="BUNCH-OLD"),
	_se("R1", "Receiving", datetime(2026, 12, 21, 10, 46), *OLD),
]
NEW_FILL = [
	_se("H2", "Harvesting", datetime(2026, 12, 23, 15, 18), *NEW),
	_se("G2", "Grading", datetime(2026, 12, 23, 15, 19), *NEW, bunch="BUNCH-NEW"),
]
OLD_SHELVING = frappe._dict(
	shelf="KPK-J26M",
	farm="Kapkolia",
	variety="Red Trendsetter",
	stem_length="72cm",
	stem_qty=90,
	greenhouse="Simotwo GH 07 - KR",
	shelved_on=datetime(2026, 12, 21, 18, 14),
	shelved_by="Administrator",
)


class UnitTestTraceabilityRefilledBucket(UnitTestCase):
	"""9EGJQV: harvested in Kapkolia GH 19 at 82cm, not shelved yet. The header showed Simotwo GH 07 and 72cm, from
	the last shelving of the bucket's previous fill."""

	def _scan(self, entries, **scan):
		def get_all(doctype, **kw):
			if doctype == "Stock Entry":
				bunch = (kw.get("filters") or {}).get("custom_bunch_id")
				rows = [e for e in entries if not bunch or e.custom_bunch_id == bunch]
				return [frappe._dict(e, custom_bucket_id="9EGJQV") for e in reversed(rows)]
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						parent=e.name, item_code=e.item_code, qty=10, custom_stem_length=e.custom_stem_length
					)
					for e in entries
				]
			return [frappe._dict(OLD_SHELVING)] if doctype == "Shelving Log" else []

		def get_value(doctype, name=None, *args, **kwargs):
			return name.split(" ")[0] if doctype == "Warehouse" else None

		response = frappe._dict()
		with (
			patch.object(api.frappe, "form_dict", frappe._dict(scan)),
			patch.object(api.frappe, "response", response),
			patch.object(api.frappe, "get_all", side_effect=get_all),
			patch.object(api.frappe, "log_error"),
			patch.object(api.frappe.db, "exists", return_value=False),
			patch.object(api.frappe.db, "has_column", return_value=True),
			patch.object(api.frappe.db, "get_value", side_effect=get_value),
			patch.object(api.frappe.db, "sql", return_value=[]),
		):
			api.getTraceability()
		self.assertNotIn("error", response.data)
		return response.data

	def _header(self, data):
		return (data["variety"], data["farm"], data["greenhouse"], data["stem_length"])

	def test_a_refilled_bucket_shows_where_it_was_harvested_now(self):
		data = self._scan(OLD_FILL + NEW_FILL, bucket_id="9EGJQV")
		self.assertEqual(self._header(data), ("Bellalinda Cerise", "Kapkolia", "Kapkolia GH 19", "82cm"))
		self.assertNotIn("Shelving", [s["stage"] for s in data["stages"]])

	def test_an_issued_bucket_keeps_its_own_shelving(self):
		data = self._scan(OLD_FILL, bucket_id="9EGJQV")
		self.assertEqual(self._header(data), ("Red Trendsetter", "Simotwo", "Simotwo GH 07", "72cm"))
		self.assertIn("Shelving", [s["stage"] for s in data["stages"]])

	def test_a_bunch_of_the_previous_fill_keeps_its_shelving(self):
		data = self._scan(OLD_FILL + NEW_FILL, bunch_id="BUNCH-OLD")
		self.assertEqual(self._header(data), ("Red Trendsetter", "Simotwo", "Simotwo GH 07", "72cm"))
		self.assertIn("Shelving", [s["stage"] for s in data["stages"]])

	def test_nothing_to_compare_with(self):
		self.assertFalse(api._refilled_since(None, NEW_FILL, NEW_FILL[0]))
		self.assertFalse(api._refilled_since(OLD_SHELVING.shelved_on, NEW_FILL, None))

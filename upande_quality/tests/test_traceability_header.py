from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api


class TestTraceabilityHeader(UnitTestCase):
	"""TCE79V: harvested in Simotwo GH 19 with two bunches labelled from Torongo's roll, a mixed bucket of Dinara,
	Julietta Cerise and Azore. The header showed Torongo and "Julietta Cerise, 100 stems"."""

	def test_the_farm_is_the_greenhouses(self):
		with (
			patch.object(api.frappe.db, "has_column", return_value=True),
			patch.object(api.frappe.db, "get_value", return_value="Simotwo") as gv,
		):
			self.assertEqual(api._greenhouse_farm("Simotwo GH 19 - KR"), "Simotwo")
		gv.assert_called_once_with("Warehouse", "Simotwo GH 19 - KR", "custom_farm")
		self.assertIsNone(api._greenhouse_farm(""))

	def test_a_mixed_receipt_lists_each_variety_and_length(self):
		rows = [
			frappe._dict(item_code="Julietta Cerise", custom_stem_length="62cm", qty=20.0),
			frappe._dict(item_code="Dinara", custom_stem_length="62cm", qty=40.0),
			frappe._dict(item_code="Dinara", custom_stem_length="62cm", qty=20.0),
			frappe._dict(item_code="Azore", custom_stem_length="52cm", qty=20.0),
		]
		self.assertEqual(
			api._bucket_contents(None, rows),
			[
				{"variety": "Julietta Cerise", "stem_length": "62cm", "stems": 20},
				{"variety": "Dinara", "stem_length": "62cm", "stems": 60},
				{"variety": "Azore", "stem_length": "52cm", "stems": 20},
			],
		)

	def test_on_a_shelf_it_is_what_the_shelf_holds(self):
		shelf = [frappe._dict(variety="Julietta Cerise", stem_length="62cm", stem_qty=20)]
		with patch.object(api.frappe, "get_all", return_value=shelf) as ga:
			got = api._bucket_contents("TCE79V", [frappe._dict(item_code="Dinara", qty=60)])
		self.assertEqual(got, [{"variety": "Julietta Cerise", "stem_length": "62cm", "stems": 20}])
		self.assertEqual(ga.call_args.kwargs["filters"], {"bucket_id": "TCE79V"})

	def test_stems_are_whole_numbers(self):
		got = api._bucket_contents(
			None, [frappe._dict(item_code="Wham", custom_stem_length="52cm", qty="200.000")]
		)
		self.assertEqual(got[0]["stems"], 200)
		self.assertIsInstance(got[0]["stems"], int)

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api


class TestCorrectionVarieties(UnitTestCase):
	"""Edit Details lists every crop's varieties: a Mum's Altaj bucket's length could not be corrected while the
	list held roses only ("Pick a variety from the list.")."""

	def test_every_crop_is_listed(self):
		varieties = set(api._correction_varieties())
		self.assertIn("Altaj", varieties)  # Chrysanthemums - Spray
		groups = set(
			frappe.get_all(
				"Item", filters={"name": ["in", list(varieties)]}, pluck="item_group", distinct=True
			)
		)
		self.assertTrue(any(g.startswith("Spray Roses") for g in groups))
		self.assertTrue(any(g.startswith("Standard Roses") for g in groups))

	def test_legacy_groups_are_left_out(self):
		legacy = api._groups_under(api.LEGACY_GROUPS)
		items = frappe.get_all("Item", filters={"item_group": ["in", list(legacy) or [""]]}, pluck="name")
		self.assertFalse(set(items) & set(api._correction_varieties()))

	def test_a_site_without_cut_flowers_lists_its_roses(self):
		with patch.object(api, "CROP_ROOTS", ("No Such Group",)):
			varieties = api._correction_varieties()
		self.assertNotIn("Altaj", varieties)
		self.assertTrue(varieties)

	def test_the_endpoint_returns_both_lists(self):
		frappe.local.response = frappe._dict()
		api.getVarietyAndStemLengthOptions()
		data = frappe.local.response["data"]
		self.assertIn("Altaj", data["varieties"])
		self.assertTrue(data["stem_lengths"])

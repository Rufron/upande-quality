from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api

TREE = {
	api.CROP_ROOTS: {
		"Cut Flowers",
		"Chrysanthemums - Spray",
		"Spray Roses",
		"Standard Roses",
		"Cut Flowers - Legacy",
	},
	api.LEGACY_GROUPS: {"Cut Flowers - Legacy"},
	api.ROSE_ROOTS: {"Spray Roses", "Standard Roses"},
}


class TestCorrectionVarieties(UnitTestCase):
	"""Edit Details lists every crop's varieties: a Mum's Altaj bucket's length could not be corrected while the
	list held roses only ("Pick a variety from the list.")."""

	def _varieties(self, tree):
		with (
			patch.object(api, "_groups_under", side_effect=lambda roots: set(tree.get(roots, set()))),
			patch.object(api.frappe, "get_all", return_value=["Altaj"]) as get_all,
		):
			out = api._correction_varieties()
		return out, (set(get_all.call_args.kwargs["filters"]["item_group"][1]) if get_all.called else None)

	def test_every_crop_is_listed_but_legacy(self):
		out, groups = self._varieties(TREE)
		self.assertEqual(out, ["Altaj"])
		self.assertIn("Chrysanthemums - Spray", groups)
		self.assertIn("Standard Roses", groups)
		self.assertNotIn("Cut Flowers - Legacy", groups)

	def test_a_site_without_cut_flowers_lists_its_roses(self):
		_, groups = self._varieties({**TREE, api.CROP_ROOTS: set()})
		self.assertEqual(groups, {"Spray Roses", "Standard Roses"})

	def test_no_crop_groups_at_all(self):
		out, groups = self._varieties({})
		self.assertEqual(out, [])
		self.assertIsNone(groups)

	def test_the_endpoint_returns_both_lists(self):
		frappe.local.response = frappe._dict()
		with (
			patch.object(api, "_correction_varieties", return_value=["Altaj"]),
			patch.object(api, "_stem_lengths", return_value=["52cm"]),
		):
			api.getVarietyAndStemLengthOptions()
		data = frappe.local.response["data"]
		self.assertEqual(data["varieties"], ["Altaj"])
		self.assertEqual(data["stem_lengths"], ["52cm"])

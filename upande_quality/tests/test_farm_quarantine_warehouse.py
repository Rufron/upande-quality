from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase

from upande_quality.mobile import api


class IntegrationTestFarmQuarantineWarehouse(IntegrationTestCase):
	"""21 Dec: every farm's quarantine went into Kapkolia Receiving Quarantined, so an accepted Simotwo bucket
	looked trucked to Kapkolia and back, and could not be shelved where it was."""

	def setUp(self):
		if not frappe.db.exists("Warehouse", "Simotwo Receiving Quarantined - KR"):
			self.skipTest("no farm quarantine stores on this site")

	def test_each_farm_quarantines_into_its_own_store(self):
		self.assertEqual(
			api._farm_quarantine_warehouse("Simotwo", "Karen Roses"), "Simotwo Receiving Quarantined - KR"
		)
		self.assertEqual(api._farm_quarantine_warehouse("Kapkolia"), "Kapkolia Receiving Quarantined - KR")

	def test_a_store_named_quarantine_counts_too(self):
		if frappe.db.exists("Warehouse", "Chepsito Quarantine - KR"):
			self.assertEqual(api._farm_quarantine_warehouse("Chepsito"), "Chepsito Quarantine - KR")

	def test_no_farm_no_store(self):
		self.assertIsNone(api._farm_quarantine_warehouse(""))
		self.assertIsNone(api._farm_quarantine_warehouse("Nowhere"))

	def test_a_farm_cold_store(self):
		self.assertEqual(
			api._farm_cold_store("Kapkolia", "Karen Roses"), "Kapkolia Receiving Cold Store - KR"
		)
		self.assertIsNone(api._farm_cold_store(""))


class UnitTestShelvingAfterQuarantine(UnitTestCase):
	"""A bucket received at Simotwo and accepted out of quarantine at Kapkolia is shelved from Kapkolia's cold
	store, where the accept put its stems, not from the Simotwo cold store it was received into."""

	def test_shelving_starts_from_where_it_was_accepted(self):
		with patch.object(api.frappe.db, "sql", return_value=[("Kapkolia Receiving Cold Store - KR",)]):
			self.assertEqual(
				api._accepted_into("32838F", "Azore", "2026-12-21 11:15"),
				"Kapkolia Receiving Cold Store - KR",
			)

	def test_never_quarantined(self):
		with patch.object(api.frappe.db, "sql", return_value=[]):
			self.assertIsNone(api._accepted_into("32838F", "Azore", "2026-12-21 11:15"))

import frappe
from frappe.tests import IntegrationTestCase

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

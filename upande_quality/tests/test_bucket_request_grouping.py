import frappe
from frappe.tests import UnitTestCase

from upande_quality.upande_quality.doctype.production_settings.production_settings import (
	bucket_request_grouping,
)

# Production Settings: the app's Bucket Requests is grouped only by the one box ticked; none ticked is a plain list.


def _doc(**ticks):
	return frappe._dict({f"group_bucket_requests_by_{k}": v for k, v in ticks.items()})


class UnitTestBucketRequestGrouping(UnitTestCase):
	def test_none_ticked_is_a_plain_list(self):
		self.assertEqual(bucket_request_grouping(_doc()), "none")

	def test_each_box_groups_its_way(self):
		self.assertEqual(bucket_request_grouping(_doc(team=1)), "team")
		self.assertEqual(bucket_request_grouping(_doc(order=1)), "order")
		self.assertEqual(bucket_request_grouping(_doc(variety=1)), "variety")

from unittest.mock import patch

import frappe

BUCKET = "TSTLEN1"
FARM, GH, VAR = "Torongo", "Torongo GH 14 - KR", "Wendy Christy"


class _Req:
	def __init__(self, body):
		self.body = body

	def get_json(self, *a, **k):
		return self.body


def call(fn, body):
	frappe.local.response = frappe._dict()
	frappe.local.request = _Req(body)
	frappe.local.message_log = []
	try:
		fn()
	except Exception as e:
		frappe.local.response.setdefault("error", str(e))
	r = dict(frappe.local.response)
	return {k: r.get(k) for k in ("http_status_code", "status", "message", "error", "stock_entry") if r.get(k)} or {
		"data": r.get("data")
	}


def run():
	from upande_agriculture.mobile import api as agri
	from upande_quality.mobile import api as q

	emp = frappe.db.get_value("Employee", {"status": "Active"}, "name")
	harvest = {"farm": FARM, "greenhouse": GH, "harvester": emp, "item_code": VAR, "bucket_id": BUCKET}
	with patch.object(agri, "resolve_item_group_stem_limit", return_value=(200, "Standard Roses")):
		print("1 harvest 100 @52cm :", call(agri.createHarvestStockEntry, {**harvest, "quantity": 100, "stem_length": "52cm"}))
		print("2 harvest 100 @62cm :", call(agri.createHarvestStockEntry, {**harvest, "quantity": 100, "stem_length": "62cm"}))
		print("3 no length        :", call(agri.createHarvestStockEntry, {**harvest, "quantity": 10, "stem_length": ""}))
		print("4 201st stem        :", call(agri.createHarvestStockEntry, {**harvest, "quantity": 1, "stem_length": "72cm"}))
	frappe.db.commit()
	print("5 receive           :", call(q.createReceivingStockEntry, {"bucket_id": BUCKET, "confirm_receive": 1}))
	frappe.db.commit()
	print("6 shelve            :", call(q.createShelvingEntry, {"bucket_id": BUCKET, "shelf_id": "TRG-A10B", "farm": FARM}))
	frappe.db.commit()
	print("\nSTOCK ENTRIES")
	for r in frappe.db.sql(
		"""SELECT se.name, se.stock_entry_type t, sed.item_code, sed.qty, IFNULL(sed.custom_stem_length, se.custom_stem_length) len,
		          sed.t_warehouse FROM `tabStock Entry` se JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		   WHERE UPPER(se.custom_bucket_id) = %s AND se.docstatus = 1 ORDER BY se.creation, sed.idx""",
		BUCKET, as_dict=True):
		print("  ", r.t, r.item_code, int(r.qty), r.len, r.t_warehouse, r.name)
	print("SHELF ROWS")
	for r in frappe.get_all("Shelf Item", filters={"bucket_id": ["in", [BUCKET, BUCKET.lower()]]}, fields=["parent", "variety", "stem_length", "stem_qty"]):
		print("  ", r.parent, r.variety, r.stem_length, r.stem_qty)
	print("BUCKET", frappe.db.get_value("Bucket QR Code", BUCKET, ["status", "current_journey_start", "last_stock_entry"]))

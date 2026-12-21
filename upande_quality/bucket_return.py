"""Bucket Return dispatch: only empty buckets go back to the farms.

A bucket scanned for dispatch that is still on a shelf, or on its way to a sales farm, holds a live lot: the bucket
in hand is a duplicate of that code (or the lot left it off the system). It is refused, so its lot on the shelf or on
the truck is left as it is. A bucket dispatched is empty: free to be harvested into again.
"""

import re

import frappe
from frappe import _
from frappe.utils import flt

_QR = re.compile(r'"([A-Za-z0-9]+)"\s*:\s*"bucket"', re.I)


def _code(raw):
	"""A bucket id as scanned: a bare id, or the bucket QR's {"<id>": "bucket"} text."""
	raw = (raw or "").strip()
	m = _QR.search(raw)
	return m.group(1) if m else raw


def holding(bucket_id):
	"""Where `bucket_id`'s live lot is, as a sentence, or None when it holds nothing on a shelf or in transfer."""
	bucket_id = _code(bucket_id)
	if not bucket_id:
		return None
	shelf = frappe.db.sql(
		"""SELECT si.parent AS shelf, s.farm, GROUP_CONCAT(DISTINCT si.variety) AS variety, SUM(si.stem_qty) AS stems
		FROM `tabShelf Item` si LEFT JOIN `tabShelf` s ON s.name = si.parent
		WHERE si.parenttype = 'Shelf' AND si.bucket_id = %s AND IFNULL(si.stem_qty, 0) > 0
		GROUP BY si.parent, s.farm LIMIT 1""",
		bucket_id,
		as_dict=True,
	)
	if shelf:
		s = shelf[0]
		return _("{0} is on shelf {1}{2} with {3} stems of {4}.").format(
			bucket_id, s.shelf, f" ({s.farm})" if s.farm else "", f"{flt(s.stems):g}", s.variety
		)
	moving = frappe.db.sql(
		"""SELECT pli.parent AS opl, pli.item_code, SUM(pli.stock_qty) AS stems
		FROM `tabPick List Item` pli INNER JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
		WHERE pli.bucket = %s AND opl.docstatus < 2
		  AND IFNULL(pli.issued, 0) = 0 AND IFNULL(pli.not_found, 0) = 0 AND IFNULL(pli.shelved, 0) = 0
		  AND (IFNULL(pli.in_transit, 0) = 1 OR IFNULL(pli.loaded_in_trolley, 0) = 1)
		GROUP BY pli.parent, pli.item_code LIMIT 1""",
		bucket_id,
		as_dict=True,
	)
	if moving:
		m = moving[0]
		return _("{0} is on its way to the sales farm for {1} with {2} stems of {3}.").format(
			bucket_id, m.opl, f"{flt(m.stems):g}", m.item_code
		)
	return None


@frappe.whitelist()
def check_bucket_return(bucket_id):
	"""The Bucket Return Dispatch scan: {"ok": True} for an empty bucket, else {"ok": False, "message"}."""
	where = holding(bucket_id)
	if where:
		return {"ok": False, "message": _("{0} Not dispatched: scan an empty bucket.").format(where)}
	return {"ok": True}


def validate(doc, method=None):
	"""Bucket Return validate: a bucket added to the dispatch that still holds a live lot is refused."""
	before = doc.get_doc_before_save() if not doc.is_new() else None
	had = {(r.bucket_id or "").upper() for r in (before.get("buckets") if before else [])}
	held = [
		w
		for w in (
			holding(r.bucket_id) for r in doc.get("buckets") or [] if (r.bucket_id or "").upper() not in had
		)
		if w
	]
	if held:
		frappe.throw("<br>".join(held), title=_("Not empty buckets"))


def after_insert(doc, method=None):
	"""Bucket Return after_insert: every bucket dispatched is empty, free to be harvested into again."""
	ids = list({_code(r.bucket_id) for r in doc.get("buckets") or [] if r.bucket_id})
	if not ids:
		return
	frappe.db.set_value(
		"Bucket QR Code",
		{"name": ["in", ids]},
		{"status": "Available", "last_stock_entry": None, "current_journey_start": None},
		update_modified=False,
	)

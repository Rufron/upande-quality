"""Bucket Return dispatch: only empty buckets go back to the farms.

A bucket scanned for dispatch that is still on a shelf, or on its way to a sales farm, holds a live lot: the bucket
in hand is a duplicate of that code (or the lot left it off the system). It is refused, so its lot on the shelf or on
the truck is left as it is.

A bucket whose received lot is still in a cold store on record (never issued, discarded or rejected) is held for a
decision: Clear (the record is stale, the bucket is empty: the lot is closed and the bucket dispatched) or Duplicate
(the bucket in hand carries a copy of the code: it is not dispatched and its QR label comes off; the lot keeps the
code). Both are kept as Bucket Return Checks. A bucket dispatched is empty: free to be harvested into again.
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


RECEIVING_TYPES = ("Receiving", "Late Receipt")


def cold_store_lot(bucket_id):
	"""The bucket's current received lot still on record (received since its latest harvest, stems left after what
	was issued, discarded or rejected), not yet cleared at a dispatch: {receiving_entry, received_on, variety,
	stems, warehouse}, else None."""
	bucket_id = _code(bucket_id)
	if not bucket_id:
		return None
	harvested = frappe.db.sql(
		"""SELECT MAX(creation) FROM `tabStock Entry`
		WHERE docstatus = 1 AND custom_bucket_id = %s AND stock_entry_type = 'Harvesting'""",
		bucket_id,
	)[0][0]
	receipt = frappe.db.sql(
		"""SELECT name, creation FROM `tabStock Entry`
		WHERE docstatus = 1 AND custom_bucket_id = %(b)s AND stock_entry_type IN %(t)s
		  AND (%(h)s IS NULL OR creation > %(h)s)
		ORDER BY creation DESC LIMIT 1""",
		{"b": bucket_id, "t": RECEIVING_TYPES, "h": harvested},
		as_dict=True,
	)
	if not receipt:
		return None
	receipt = receipt[0]
	if frappe.db.exists("Bucket Return Check", {"receiving_entry": receipt.name, "action": "Cleared"}):
		return None
	from upande_packhouse.shelving_fill import fill_rows

	rows = fill_rows(bucket_id, frappe.get_doc("Stock Entry", receipt.name))
	left = [r for r in rows if flt(r["qty"]) > 0]
	if not left:
		return None
	last = frappe.db.sql(
		"""SELECT sed.t_warehouse FROM `tabStock Entry` se JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.custom_bucket_id = %s AND sed.t_warehouse IS NOT NULL
		ORDER BY se.creation DESC LIMIT 1""",
		bucket_id,
	)
	return {
		"receiving_entry": receipt.name,
		"received_on": receipt.creation,
		"variety": ", ".join(sorted({r["item_code"] for r in left})),
		"stems": sum(flt(r["qty"]) for r in left),
		"warehouse": last[0][0] if last else None,
	}


def _lot_message(bucket_id, lot):
	return _("{0} still holds {1} stems of {2} received on {3}, in {4}.").format(
		bucket_id,
		f"{flt(lot['stems']):g}",
		lot["variety"],
		frappe.utils.format_datetime(lot["received_on"], "dd-MM-yyyy HH:mm"),
		lot["warehouse"] or _("a cold store"),
	)


@frappe.whitelist()
def check_bucket_return(bucket_id):
	"""The Bucket Return Dispatch scan: {"ok": True} for an empty bucket; {"ok": False, "message"} for one on a shelf
	or in transfer; {"ok": False, "decide": True, "message"} for one whose lot is still in a cold store on record."""
	where = holding(bucket_id)
	if where:
		return {"ok": False, "message": _("{0} Not dispatched: scan an empty bucket.").format(where)}
	lot = cold_store_lot(bucket_id)
	if lot:
		return {"ok": False, "decide": True, "message": _lot_message(_code(bucket_id), lot)}
	return {"ok": True}


@frappe.whitelist()
def resolve_bucket_return(bucket_id, action, target_farm=None):
	"""The dispatcher's decision on a bucket whose lot is still in a cold store on record. `action` "clear": the
	record is stale, the lot is closed and the bucket can be dispatched. "duplicate": the bucket in hand carries a
	copy of the code -- not dispatched, its QR label comes off. {"ok", "message"}."""
	bucket_id = _code(bucket_id)
	if action not in ("clear", "duplicate"):
		frappe.throw(_("Unknown action {0}").format(action))
	where = holding(bucket_id)
	if where:
		return {"ok": False, "message": _("{0} Not dispatched: scan an empty bucket.").format(where)}
	lot = cold_store_lot(bucket_id)
	if not lot:
		return {"ok": True, "message": _("{0} added.").format(bucket_id)}
	frappe.get_doc(
		{
			"doctype": "Bucket Return Check",
			"bucket_id": bucket_id,
			"action": "Cleared" if action == "clear" else "Duplicate",
			"checked_by": frappe.session.user,
			"checked_on": frappe.utils.now_datetime(),
			"receiving_entry": lot["receiving_entry"],
			"received_on": lot["received_on"],
			"warehouse": lot["warehouse"],
			"variety": lot["variety"],
			"stems": lot["stems"],
			"target_farm": target_farm,
		}
	).insert(ignore_permissions=True)
	if action == "clear":
		return {"ok": True, "message": _("{0} cleared and added.").format(bucket_id)}
	return {
		"ok": False,
		"duplicate": True,
		"message": _("{0} recorded as a duplicate: remove its QR label. Not dispatched.").format(bucket_id),
	}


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

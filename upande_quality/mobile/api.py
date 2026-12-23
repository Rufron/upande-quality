# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Mobile API — server scripts called by the Upande mobile apps, ported
# verbatim from DB Server Scripts (bench + kaitet-group v15 live) into
# version-controlled whitelisted methods. Bodies keep frappe.form_dict /
# frappe.response exactly as the live scripts used them.

import json
import re
import time

import frappe
from frappe import _

from upande_quality import grade_b
from upande_quality.discard import open_requests, shelf_buckets
from upande_quality.upande_quality.doctype.production_settings.production_settings import (
	discard_age_for,
	discard_age_resolver,
)

# Who a CAR is assigned to, per farm, as Karen Roses asked on 2026-11-11 (Intake CARs also email
# the assignee). Packhouse/Grading CARs go to Post Harvest, with no email. Farms not listed fall back to the farm's
# "Farm Manager <farm>" role profile. Farm mailboxes are left out except Kaptumbo's,
# the only address given for that farm.
CAR_ASSIGNEES = {
	"Chepsito": "rbundotich@karenroses.com",
	"Kapkolia": "amutai@karenroses.com",
	"Kaptumbo": "kaptumbo@karenroses.com",
	"Torongo": "lwadeya@karenroses.com",
	"Post Harvest": "nouma@karenroses.com",
}

# Only these concerns raise a CAR (Karen Roses, 2026-11-11): pests and diseases, not handling issues.
CAR_PEST_DISEASE = {
	"Helicoverpa Egg",
	"Helicoverpa Damage",
	"Helicoverpa Larvae",
	"FCM Egg",
	"FCM Damages",
	"FCM Larvae",
	"Spodoptera Egg",
	"Spodoptera Damage",
	"Spodoptera Larvae",
	"Aphids",
	"Live Aphids",
	"Mites",
	"Mite Damage",
	"Thrips",
	"Thrips Damage",
	"Mealy Bugs",
	"White Flies",
	"Leaf Miner",
	"Slugs",
	"Poor Defoliation",
	"Poor Sizing",
	"Botrytis",
	"Fresh Powdery Mildew",
	"Dry Powdery Mildew",
	"Fresh Downy Mildew",
	"Dry Downy Mildew",
	"Black Spot",
	"Rust",
	"Rotting",
}


def is_pest_or_disease(concern):
	return (concern or "").strip().lower() in {c.lower() for c in CAR_PEST_DISEASE}


# CAR issue text: intake writes "Thrips Damage (6), Bruises (5)", packhouse "Thrips Damage x6; Bruises x5"
_CAR_CONCERN = re.compile(r"\s*([^,;(]+?)\s*(?:\((\d+)\)|\bx(\d+))\s*(?=[,;]|$)")


def car_concerns(issue):
	"""[(concern, stems)] from a CAR's issue text; free text with no counts stays one row."""
	found = [(c.strip(), int(a or b)) for c, a, b in _CAR_CONCERN.findall(issue or "")]
	return found or [((issue or "").strip(), None)]


def open_car_for_concerns(greenhouse, concerns, variety=None):
	"""Name of an open CAR (Pending / In Progress, target date not passed) in this greenhouse that
	already covers any of `concerns`, whatever its variety; None when a new CAR is needed. With no
	concerns to compare, an open CAR for the same variety in the greenhouse counts instead."""
	if not greenhouse:
		return None
	wanted = {c.strip().lower() for c in concerns if c and c.strip()}
	for car in frappe.get_all(
		"Corrective Action Report",
		filters={
			"custom_greenhouse": greenhouse,
			"status": ["in", ["Pending", "In Progress"]],
		},
		fields=["name", "variety", "issue", "target_date"],
		order_by="creation desc",
	):
		if car.target_date and str(car.target_date) < frappe.utils.nowdate():
			continue
		if wanted:
			if wanted & {c.lower() for c, _n in car_concerns(car.issue) if c}:
				return car.name
		elif variety and car.variety == variety:
			return car.name
	return None


@frappe.whitelist()
def clearOplAllocations():
	# Frappe Server Script (Type: API), api_method = clearOplAllocations
	# Cleanup for orders damaged by the mixed-box bug.
	#   - Reverses the Sales Order lines linked to the OPL (clears alloc flags + OPL link)
	#   - Deletes the Bucket Allocation Status allocated to those SO(s) for those varieties
	#   - Force-deletes the OPL itself (bypass submit guard / link checks / permissions / hooks)
	# Works even if the OPL has ALREADY been deleted: it then derives the sales order(s)
	# and varieties from the Sales Order lines that still carry the (now dangling) custom_opl.
	# Payload: { opl: "<Order Pick List name>" }
	# Constraints: no import / def / += — keep it flat.

	frappe.response["message"] = {"success": False, "error": "Script failed"}

	try:
		opl_name = frappe.form_dict.get("opl")
		if not opl_name:
			frappe.response["message"] = {"success": False, "error": "No OPL provided"}
		else:
			opl_exists = frappe.db.exists("Order Pick List", opl_name)
			so_list = []
			varieties = []

			# 1) Reverse + collect the Sales Order lines linked to this OPL.
			reset_items = frappe.get_all(
				"Sales Order Item", filters={"custom_opl": opl_name}, fields=["name", "parent", "item_code"]
			)
			reset_count = 0
			i = 0
			while i < len(reset_items):
				r = reset_items[i]
				frappe.db.set_value(
					"Sales Order Item",
					r.name,
					{"custom_fully_allocated": 0, "custom_stock_available": 0, "custom_opl": ""},
				)
				if r.parent and r.parent not in so_list:
					so_list = so_list + [r.parent]
				if r.item_code and r.item_code not in varieties:
					varieties = varieties + [r.item_code]
				reset_count = reset_count + 1
				i = i + 1

			# 2) If the OPL still exists, fold in its own SO + pick-list varieties.
			if opl_exists:
				opl = frappe.get_doc("Order Pick List", opl_name)
				if opl.sales_order and opl.sales_order not in so_list:
					so_list = so_list + [opl.sales_order]
				locs = opl.locations or []
				j = 0
				while j < len(locs):
					ic = locs[j].item_code
					if ic and ic not in varieties:
						varieties = varieties + [ic]
					j = j + 1

			# 3) Delete Bucket Allocation Status allocated to those SO(s) for those varieties.
			bas_names = []
			s = 0
			while s < len(so_list):
				rows = frappe.get_all(
					"Bucket Allocations",
					filters={"parenttype": "Bucket Allocation Status", "sales_order": so_list[s]},
					fields=["parent"],
				)
				t = 0
				while t < len(rows):
					p = rows[t].parent
					if p and p not in bas_names:
						bas_names = bas_names + [p]
					t = t + 1
				s = s + 1

			deleted_bas = 0
			k = 0
			while k < len(bas_names):
				p = bas_names[k]
				if frappe.db.exists("Bucket Allocation Status", p):
					ic = frappe.db.get_value("Bucket Allocation Status", p, "item_code")
					if (not varieties) or (ic in varieties):
						frappe.delete_doc(
							"Bucket Allocation Status",
							p,
							force=1,
							ignore_permissions=True,
							ignore_on_trash=True,
						)
						deleted_bas = deleted_bas + 1
				k = k + 1

			# 4) Force-delete the pick list if it still exists.
			if opl_exists:
				if opl.docstatus == 1:
					frappe.db.set_value("Order Pick List", opl_name, "docstatus", 2)
				frappe.delete_doc(
					"Order Pick List", opl_name, force=1, ignore_permissions=True, ignore_on_trash=True
				)

			frappe.db.commit()
			frappe.response["message"] = {
				"success": True,
				"opl": opl_name,
				"opl_existed": 1 if opl_exists else 0,
				"sales_orders": so_list,
				"varieties": varieties,
				"deleted_bas": deleted_bas,
				"reset_so_items": reset_count,
			}

	except Exception as e:
		frappe.db.rollback()
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def getVarietyAndStemLengthOptions():
	# Edit Details / Replacement pickers: every enabled variety of every crop (Cut
	# Flowers: roses, Chrysanthemums, Fillers, Gypsophilla, Lepidium ..., sub-groups
	# included; not Cut Flowers - Legacy) and every stem length. A site without Cut
	# Flowers lists the Spray and Standard Roses trees. Read here rather than through
	# /api/resource so a user without read rights on Item / Stem Length still gets the
	# full lists.
	frappe.response["data"] = {
		"varieties": _correction_varieties(),
		"stem_lengths": _stem_lengths(),
	}


#: crop roots for the correction pickers, and the old ones a site without them falls back to
CROP_ROOTS = ("Cut Flowers",)
ROSE_ROOTS = ("Spray Roses", "Standard Roses")
LEGACY_GROUPS = ("Cut Flowers - Legacy",)


def _groups_under(roots):
	"""Every Item Group in the trees of `roots` (the roots included)."""
	groups = set()
	for root in roots:
		bounds = frappe.db.get_value("Item Group", root, ["lft", "rgt"])
		if bounds:
			groups.update(
				frappe.get_all(
					"Item Group",
					filters={"lft": [">=", bounds[0]], "rgt": ["<=", bounds[1]]},
					pluck="name",
				)
			)
	return groups


def _correction_varieties():
	groups = _groups_under(CROP_ROOTS) - _groups_under(LEGACY_GROUPS)
	if not groups:
		groups = _groups_under(ROSE_ROOTS)
	if not groups:
		return []
	return frappe.get_all(
		"Item",
		filters={"item_group": ["in", sorted(groups)], "disabled": 0},
		pluck="item_code",
		order_by="item_code asc",
	)


def _stem_lengths():
	lengths = frappe.get_all("Stem Length", fields=["name", "length"], order_by="length asc")
	return [r.length or r.name for r in lengths if (r.length or r.name)]


@frappe.whitelist()
def getBucketOriginOptions():
	# Edit Details: a bucket's current greenhouse + cut stage (to prefill) and the
	# pickers for them — the greenhouses of the bucket's farm and every cut stage.
	data = frappe.request.get_json(silent=True) or {}
	bucket_id = (data.get("bucket_id") or frappe.form_dict.get("bucket_id") or "").strip()
	rank = {"Harvesting": 0, "Receiving": 1, "Late Receipt": 1, "Grading": 2}
	session = sorted(
		_bucket_session_entries(bucket_id) if bucket_id else [],
		key=lambda r: rank.get(r.stock_entry_type, 3),
	)
	greenhouse = next((r.custom_greenhouse for r in session if r.custom_greenhouse), "")
	cut_stage = next((r.custom_cut_stage for r in session if r.custom_cut_stage), "")
	farm = next((r.farm for r in session if r.farm), "")
	if bucket_id and not (greenhouse and cut_stage and farm):
		shelf = frappe.get_all(
			"Shelf Item",
			filters={"bucket_id": bucket_id},
			fields=["greenhouse", "cut_stage", "farm"],
			order_by="creation desc",
			limit=1,
		)
		if shelf:
			greenhouse = greenhouse or shelf[0].greenhouse or ""
			cut_stage = cut_stage or shelf[0].cut_stage or ""
			farm = farm or shelf[0].farm or ""

	greenhouses = [
		g
		for g in frappe.get_all(
			"Greenhouse",
			filters={"farm": farm} if farm else {},
			pluck="greenhouse",
			order_by="greenhouse asc",
		)
		if g
	]
	if greenhouse and greenhouse not in greenhouses:
		greenhouses.insert(0, greenhouse)
	cut_stages = frappe.get_all("Cut Stage", pluck="name", order_by="name asc")
	if cut_stage and cut_stage not in cut_stages:
		cut_stages.insert(0, cut_stage)

	frappe.response["data"] = {
		"bucket_id": bucket_id,
		"farm": farm,
		"greenhouse": greenhouse,
		"cut_stage": cut_stage,
		"greenhouses": greenhouses,
		"cut_stages": cut_stages,
	}


def _bucket_session_entries(bucket_id, window_days=5):
	"""The stock entries of a bucket's current round (a bucket is reused round after
	round): anchored on its latest Grading / Receiving, same variety, within
	`window_days`. Stock Entry has no harvest batch number on this schema, so this is
	how a round is told apart — the same way getTraceability scopes a scan."""
	rows = frappe.get_all(
		"Stock Entry",
		filters={"custom_bucket_id": bucket_id, "docstatus": ["<", 2]},
		fields=[
			"name",
			"stock_entry_type",
			"posting_date",
			"posting_time",
			"creation",
			"custom_stem_length",
			"custom_bunch_id",
			"farm",
			"custom_pending_reshelving",
			"custom_greenhouse",
			"custom_cut_stage",
		],
		order_by="posting_date desc, posting_time desc, creation desc",
		limit=200,
	)
	if not rows:
		return []
	variety_of = {}
	for r in frappe.get_all(
		"Stock Entry Detail",
		filters={"parent": ["in", [x.name for x in rows]]},
		fields=["parent", "item_code"],
	):
		variety_of.setdefault(r.parent, (r.item_code or "").lower())
	anchor = next(
		(r for r in rows if r.stock_entry_type in ("Grading", "Receiving", "Late Receipt")), rows[0]
	)
	variety = variety_of.get(anchor.name, "")
	# The round starts after the receiving before this round's own: a bucket refilled with the same variety
	# within the window would otherwise pull the previous round's harvests in (and a correction rewrite them).
	receivings = [r for r in rows if r.stock_entry_type in ("Receiving", "Late Receipt")]
	if receivings and receivings[0].creation < anchor.creation:
		# the anchor (a grading) is of a round not received yet: the latest receiving is the previous round's
		previous = receivings[0].creation
	else:
		previous = receivings[1].creation if len(receivings) > 1 else None
	out = []
	for r in rows:
		if previous and r.creation <= previous:
			continue
		if abs(frappe.utils.date_diff(anchor.posting_date, r.posting_date)) > window_days:
			continue
		v = variety_of.get(r.name, "")
		if variety and v and v != variety:
			continue
		out.append(r)
	return out


@frappe.whitelist()
def correctDetails():
	data = frappe.request.get_json()
	kind = (data.get("kind") or "").strip().lower()
	target_id = (data.get("id") or "").strip()
	bucket_id = (data.get("bucket_id") or "").strip()
	new_variety = (data.get("variety") or "").strip()
	new_stem_length = (data.get("stem_length") or "").strip()
	# Greenhouse and cut stage are bucket-level: a bunch carries neither. Older
	# builds never send them, so an absent key leaves both untouched.
	new_greenhouse = (data.get("greenhouse") or "").strip() if kind == "bucket" else ""
	new_cut_stage = (data.get("cut_stage") or "").strip() if kind == "bucket" else ""
	has_change = bool(new_variety or new_stem_length or new_greenhouse or new_cut_stage)
	invalid = ""
	if new_greenhouse and not frappe.db.exists("Warehouse", {"name": new_greenhouse, "is_group": 0}):
		invalid = "Unknown greenhouse: " + new_greenhouse
	if new_cut_stage and not frappe.db.exists("Cut Stage", new_cut_stage):
		invalid = "Unknown cut stage: " + new_cut_stage

	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if kind not in ("bunch", "bucket"):
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {"error": "kind must be 'bunch' or 'bucket'."}

		if kind in ("bunch", "bucket"):
			if not target_id:
				frappe.response["http_status_code"] = 400
				frappe.response["data"] = {"error": "id is required."}

			if target_id and not has_change:
				frappe.response["http_status_code"] = 400
				frappe.response["data"] = {"error": "Provide variety, stem_length, greenhouse or cut_stage."}

			if target_id and has_change and invalid:
				frappe.response["http_status_code"] = 400
				frappe.response["data"] = {"error": invalid}

			if target_id and has_change and not invalid:
				try:
					log = []

					if kind == "bunch":
						bunch_id = target_id
						if not bucket_id:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {"error": "bucket_id required for bunch corrections."}

						if bucket_id:
							session = _bucket_session_entries(bucket_id)
							gradings = [
								g
								for g in session
								if g.stock_entry_type == "Grading" and g.custom_bunch_id == bunch_id
							][:1]

							if not gradings:
								frappe.response["http_status_code"] = 404
								frappe.response["data"] = {
									"error": "No grading record for bunch "
									+ bunch_id
									+ " in bucket "
									+ bucket_id,
								}

							if gradings:
								grading_name = gradings[0]["name"]
								harvest_name = next(
									(h.name for h in session if h.stock_entry_type == "Harvesting"), ""
								)

								if frappe.db.exists("Bunch QR Code", bunch_id):
									bunch_doc = frappe.get_doc("Bunch QR Code", bunch_id)
									changed = False
									if new_variety and bunch_doc.item_code != new_variety:
										bunch_doc.item_code = new_variety
										changed = True
									if new_stem_length and bunch_doc.stem_length != new_stem_length:
										bunch_doc.stem_length = new_stem_length
										changed = True
									if changed:
										bunch_doc.save(ignore_permissions=True)
										log.append("Bunch QR Code " + bunch_id + " updated")

								if (
									new_stem_length
									and gradings[0].get("custom_stem_length") != new_stem_length
								):
									frappe.db.set_value(
										"Stock Entry", grading_name, "custom_stem_length", new_stem_length
									)
									log.append("Grading SE " + grading_name + " stem length updated")
									if harvest_name:
										frappe.db.set_value(
											"Stock Entry", harvest_name, "custom_stem_length", new_stem_length
										)
										log.append("Harvest SE " + harvest_name + " stem length updated")

								frappe.db.commit()
								frappe.response["data"] = {
									"status": "success",
									"message": "Corrections applied to bunch " + bunch_id + ".",
									"kind": "bunch",
									"id": bunch_id,
									"bucket_id": bucket_id,
									"new_variety": new_variety or None,
									"new_stem_length": new_stem_length or None,
									"updates": log,
								}

					if kind == "bucket":
						bid = target_id
						# The bucket's current round: its gradings and harvests.
						canonical_bucket = bid
						session = _bucket_session_entries(bid)
						target_session = "current" if session else ""
						if not target_session:
							frappe.response["http_status_code"] = 404
							frappe.response["data"] = {
								"error": "Couldn't resolve a current session for bucket " + bid + ".",
							}

						if target_session:
							# Earliest day of the round: the window for its receiving entry.
							narrow_date = str(min(x.posting_date for x in session))
							grading_ses = [x for x in session if x.stock_entry_type == "Grading"]
							harvest_ses = [x for x in session if x.stock_entry_type == "Harvesting"]

							# Helper: rewrite items[].item_code on a parent SE
							def rewrite_se_items(parent_name, new_item):
								rows = frappe.get_all(
									"Stock Entry Detail",
									filters={"parent": parent_name},
									fields=["name", "item_code"],
								)
								changed_any = False
								for r in rows:
									if r.get("item_code") != new_item:
										frappe.db.set_value(
											"Stock Entry Detail",
											r["name"],
											{
												"item_code": new_item,
												"item_name": new_item,
												"description": new_item,
											},
										)
										changed_any = True
								return changed_any

							# Helper: greenhouse / cut stage on a SE header. The ledger
							# (Stock Entry Detail warehouses, quantities) is left as posted.
							origin_done = set()

							def set_origin(se_row, label):
								se_name = se_row["name"]
								if se_name in origin_done:
									return
								origin_done.add(se_name)
								updates = {}
								if new_greenhouse and se_row.get("custom_greenhouse") != new_greenhouse:
									updates["custom_greenhouse"] = new_greenhouse
								if new_cut_stage and se_row.get("custom_cut_stage") != new_cut_stage:
									updates["custom_cut_stage"] = new_cut_stage
								if updates:
									# Labels first: set_value adds modified/modified_by to the dict.
									what = " & ".join(
										"greenhouse" if k == "custom_greenhouse" else "cut stage"
										for k in updates
									)
									frappe.db.set_value("Stock Entry", se_name, updates)
									log.append(label + " SE " + se_name + " " + what + " updated")

							# Apply corrections to every Grading SE + its Bunch QR
							for g in grading_ses:
								g_name = g["name"]
								if new_stem_length and g.get("custom_stem_length") != new_stem_length:
									frappe.db.set_value(
										"Stock Entry", g_name, "custom_stem_length", new_stem_length
									)
									log.append("Grading SE " + g_name + " stem length updated")
								if new_variety and rewrite_se_items(g_name, new_variety):
									log.append("Grading SE " + g_name + " items[].item_code → " + new_variety)
								set_origin(g, "Grading")

								bunch_id = g.get("custom_bunch_id") or ""
								if bunch_id and frappe.db.exists("Bunch QR Code", bunch_id):
									bdoc = frappe.get_doc("Bunch QR Code", bunch_id)
									touched = False
									if new_variety and bdoc.item_code != new_variety:
										bdoc.item_code = new_variety
										touched = True
									if new_stem_length and bdoc.stem_length != new_stem_length:
										bdoc.stem_length = new_stem_length
										touched = True
									if touched:
										bdoc.save(ignore_permissions=True)
										log.append("Bunch QR Code " + bunch_id + " updated")

							# Apply to paired Harvest SEs
							for h in harvest_ses:
								h_name = h["name"]
								if new_stem_length and h.get("custom_stem_length") != new_stem_length:
									frappe.db.set_value(
										"Stock Entry", h_name, "custom_stem_length", new_stem_length
									)
									log.append("Harvest SE " + h_name + " stem length updated")
								if new_variety and rewrite_se_items(h_name, new_variety):
									log.append("Harvest SE " + h_name + " items[].item_code → " + new_variety)
								set_origin(h, "Harvest")

							# Receiving / Late Receipt — single SE for the whole bucket
							upper = ""
							if narrow_date:
								upper = frappe.utils.add_days(narrow_date, 14)
							receive_filters = {
								"stock_entry_type": ["in", ["Receiving", "Late Receipt"]],
								"custom_bucket_id": canonical_bucket,
							}
							if narrow_date and upper:
								receive_filters["posting_date"] = ["between", [narrow_date, upper]]
							receive_ses = frappe.get_all(
								"Stock Entry",
								filters=receive_filters,
								fields=[
									"name",
									"custom_stem_length",
									"custom_greenhouse",
									"custom_cut_stage",
								],
							)
							for r in receive_ses:
								set_origin(r, "Receiving")
								if new_stem_length and r.get("custom_stem_length") != new_stem_length:
									frappe.db.set_value(
										"Stock Entry", r["name"], "custom_stem_length", new_stem_length
									)
									log.append("Receiving SE " + r["name"] + " stem length updated")
								if new_variety and rewrite_se_items(r["name"], new_variety):
									log.append(
										"Receiving SE " + r["name"] + " items[].item_code → " + new_variety
									)

							# The round's quarantine entries carry the bucket's greenhouse too.
							for q in session:
								if q.stock_entry_type in (
									"Receiving Quarantined",
									"Quarantine Accept",
									"Quarantine Rejects",
								):
									set_origin(q, q.stock_entry_type)

							# Shelf Item update (bucket may be on a shelf)
							shelf_items = frappe.get_all(
								"Shelf Item",
								filters={"bucket_id": canonical_bucket},
								fields=["name", "variety", "stem_length", "greenhouse", "cut_stage"],
								limit=5,
							)
							for si in shelf_items:
								updates = {}
								if new_variety and si.get("variety") != new_variety:
									updates["variety"] = new_variety
								if new_stem_length and si.get("stem_length") != new_stem_length:
									updates["stem_length"] = new_stem_length
									if frappe.db.has_column("Shelf Item", "custom_stem_length"):
										updates["custom_stem_length"] = new_stem_length
								if new_greenhouse and si.get("greenhouse") != new_greenhouse:
									updates["greenhouse"] = new_greenhouse
								if new_cut_stage and si.get("cut_stage") != new_cut_stage:
									updates["cut_stage"] = new_cut_stage
								if updates:
									frappe.db.set_value("Shelf Item", si["name"], updates)
									log.append("Shelf Item " + si["name"] + " updated")

							# Allocation record of this round (Bucket Allocation Status, harvested in the round): its
							# variety and length follow the correction, as the shelf row does.
							bas_updates = {}
							if new_variety:
								bas_updates["item_code"] = new_variety
							if new_stem_length:
								bas_updates["stem_length"] = new_stem_length
							if bas_updates:
								for bas in frappe.get_all(
									"Bucket Allocation Status",
									filters={
										"bucket_id": canonical_bucket,
										"harvest_date": [">=", narrow_date],
									},
									pluck="name",
								):
									frappe.db.set_value("Bucket Allocation Status", bas, bas_updates)
									log.append("Bucket Allocation Status " + bas + " updated")

							# Shelving Log: the bucket's shelvings since this fill was received. The journey's
							# "Shelved" step reads them, so a rescan showed the details from before the correction.
							since = (
								frappe.db.get_value("Stock Entry", receive_ses[0]["name"], "creation")
								if receive_ses
								else None
							)
							if since:
								log_updates = {}
								if new_variety:
									log_updates["variety"] = new_variety
								if new_stem_length:
									log_updates["stem_length"] = new_stem_length
								if new_greenhouse:
									log_updates["greenhouse"] = new_greenhouse
								if new_cut_stage:
									log_updates["cut_stage"] = new_cut_stage
								for lg in frappe.get_all(
									"Shelving Log",
									filters={"bucket_id": canonical_bucket, "creation": [">=", since]},
									pluck="name",
								):
									if log_updates:
										frappe.db.set_value(
											"Shelving Log", lg, log_updates, update_modified=False
										)
										log.append("Shelving Log " + lg + " updated")

							frappe.db.commit()
							frappe.response["data"] = {
								"status": "success",
								"message": "Corrections applied to bucket "
								+ canonical_bucket
								+ " ("
								+ str(len(grading_ses))
								+ " bunch"
								+ ("" if len(grading_ses) == 1 else "es")
								+ ").",
								"kind": "bucket",
								"id": canonical_bucket,
								"new_variety": new_variety or None,
								"new_stem_length": new_stem_length or None,
								"new_greenhouse": new_greenhouse or None,
								"new_cut_stage": new_cut_stage or None,
								"bunches_affected": len(grading_ses),
								"updates": log,
							}

				except Exception as e:
					frappe.db.rollback()
					frappe.log_error("correctDetails error: " + str(e))
					frappe.response["http_status_code"] = 500
					frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def createDiscardEntry():
	# ---------------------------------------------------------
	# DISCARD BUCKET SERVER SCRIPT
	# Discards buckets that are 5 days old or more.
	#
	# Discard-list path: when called with from_discard_request=1, the bucket is
	# verified to be on an APPROVED Discard Request for the farm, then the age and
	# allocation checks (which approval overrides) are BYPASSED. not_received and
	# already_discarded are kept — the first is structural (the discard Stock Entry
	# is built from the receiving entry), the second prevents duplicate discards.
	# ---------------------------------------------------------

	# ---------------------------------------------------------
	# FETCH LATEST RECEIVING OR LATE RECEIPT
	# ---------------------------------------------------------
	def fetch_latest_receiving(bucket_id, result):
		result["receiving_doc"] = None

		entries = frappe.get_all(
			"Stock Entry",
			filters={
				"stock_entry_type": ["in", ["Receiving", "Late Receipt"]],
				"custom_bucket_id": bucket_id,
				"docstatus": 1,
			},
			fields=["name"],
			order_by="creation desc",
			limit=1,
		)

		if entries:
			try:
				doc = frappe.get_doc("Stock Entry", entries[0].name)
				result["receiving_doc"] = doc
			except:
				pass

	# ---------------------------------------------------------
	# CALCULATE BUCKET AGE IN DAYS
	# ---------------------------------------------------------
	def calculate_bucket_age(receiving_doc):
		"""Calculate age of bucket in days from posting date"""
		if not receiving_doc:
			return 0

		posting_datetime = frappe.utils.get_datetime(
			f"{receiving_doc.posting_date} {receiving_doc.posting_time}"
		)
		current_datetime = frappe.utils.now_datetime()

		age_days = frappe.utils.date_diff(current_datetime, posting_datetime)
		return age_days

	# ---------------------------------------------------------
	# CHECK IF BUCKET IS ALREADY DISCARDED
	# ---------------------------------------------------------
	def is_bucket_discarded(bucket_id, receiving_doc):
		"""Bucket IDs are reused, so only count discards made after its latest receiving."""
		return bool(
			frappe.db.sql(
				"""SELECT name FROM `tabStock Entry`
				WHERE stock_entry_type = 'Discard' AND custom_bucket_id = %s AND docstatus = 1 AND creation > %s
				LIMIT 1""",
				(bucket_id, receiving_doc.creation),
			)
		)

	# ---------------------------------------------------------
	# CHECK IF BUCKET IS ALLOCATED TO AN OPL CREATED TODAY
	# ---------------------------------------------------------
	def is_bucket_in_todays_opl(bucket_id):
		"""Check if bucket is allocated to an Order Pick List created today"""
		today = frappe.utils.today()
		opl_items = frappe.get_all(
			"Pick List Item",
			filters={"bucket": bucket_id, "parenttype": "Order Pick List", "docstatus": 1},
			fields=["parent"],
			limit=1,
			order_by="creation desc",
		)

		if not opl_items:
			return False

		# Check if the parent OPL was created today
		opl = frappe.get_all(
			"Order Pick List",
			filters={"name": opl_items[0].parent, "date_created": today},
			fields=["name"],
			limit=1,
		)

		return len(opl) > 0

	# ---------------------------------------------------------
	# CHECK IF BUCKET IS ON AN APPROVED DISCARD REQUEST
	# ---------------------------------------------------------
	def is_in_approved_discard_request(bucket_id, farm):
		"""True if the bucket is a row on an Approved Discard Request (for the farm,
		when farm is supplied). Gates the validation bypass so only list-authorised
		buckets skip the age/allocation checks."""
		# Farm lives on the CHILD row, not the parent request — filter the bucket
		# rows by farm, then confirm the parent request is Approved.
		child_filters = {"bucket_id": bucket_id, "parenttype": "Discard Request"}
		if farm:
			child_filters["farm"] = farm
		rows = frappe.get_all("Discard Request Bucket", filters=child_filters, fields=["parent"], limit=50)
		i = 0
		while i < len(rows):
			if _approved_discard_requests([rows[i].parent]):
				return True
			i = i + 1
		return False

	# ---------------------------------------------------------
	# CHECK IF BUCKET IS ON A FINAL DISCARD REQUEST (farm-agnostic)
	# ---------------------------------------------------------
	def is_on_final_discard_request(bucket_id):
		"""True if the bucket is a row on a FINAL Discard Request — one that has been
		submitted (docstatus 1; see _approved_discard_requests). Once a
		request is final the manager has authorised the discard, so the age check
		must NOT block it (a listed bucket is discarded regardless of age). This is
		intentionally farm-agnostic and independent of the from_discard_request flag,
		so the age bypass holds even for an older app build or a re-shelved bucket
		whose row farm no longer matches the station."""
		rows = frappe.get_all(
			"Discard Request Bucket",
			filters={"bucket_id": bucket_id, "parenttype": "Discard Request"},
			fields=["parent"],
			limit=50,
		)
		i = 0
		while i < len(rows):
			if _approved_discard_requests([rows[i].parent]):
				return True
			i = i + 1
		return False

	# ---------------------------------------------------------
	# SET FIELD ONLY IF IT EXISTS ON THE DOCTYPE
	# ---------------------------------------------------------
	def set_if_exists(doc, fieldname, value):
		"""Set field only if it exists on the doctype meta. Skips silently otherwise."""
		if value is not None and doc.meta.has_field(fieldname):
			doc.set(fieldname, value)

	# ---------------------------------------------------------
	# CREATE DISCARD STOCK ENTRY
	# ---------------------------------------------------------
	def create_discard_entry(receiving_doc, result):
		"""Create Discard stock entry for discard"""

		try:
			# Get item details from receiving entry
			recv_item = receiving_doc.items[0]
			# Grade B stems go out as the variety that went into Grade B: a reused bucket's latest receiving can
			# be another variety's
			gb = result.get("grade_b")
			if gb and gb.get("variety"):
				recv_item = next(
					(i for i in receiving_doc.items if i.item_code == gb.variety), None
				) or frappe._dict(
					item_code=gb.variety,
					**frappe.db.get_value(
						"Item",
						gb.variety,
						["item_name", "description", "item_group", "stock_uom"],
						as_dict=True,
					),
					uom=frappe.db.get_value("Item", gb.variety, "stock_uom"),
					conversion_factor=1,
				)

			# Create new Stock Entry for discard
			discard_entry = frappe.new_doc("Stock Entry")
			discard_entry.stock_entry_type = "Discard"
			discard_entry.purpose = "Discard"
			discard_entry.company = receiving_doc.company
			discard_entry.posting_date = frappe.utils.now_datetime().date()
			discard_entry.posting_time = frappe.utils.now_datetime().time()
			discard_entry.set_posting_time = 1

			# Copy custom fields from receiving entry. Guarded: a field missing on this
			# site's Stock Entry is skipped instead of failing the whole discard.
			set_if_exists(discard_entry, "farm", receiving_doc.get("farm"))
			set_if_exists(discard_entry, "business_unit", receiving_doc.get("business_unit"))
			set_if_exists(discard_entry, "custom_business_unit", receiving_doc.get("custom_business_unit"))
			set_if_exists(discard_entry, "custom_greenhouse", receiving_doc.get("custom_greenhouse"))
			set_if_exists(discard_entry, "custom_harvester", receiving_doc.get("custom_harvester"))
			set_if_exists(
				discard_entry,
				"custom_harvester_payroll_number",
				receiving_doc.get("custom_harvester_payroll_number"),
			)
			set_if_exists(
				discard_entry, "custom_harvest_batch_no", receiving_doc.get("custom_harvest_batch_no")
			)
			set_if_exists(discard_entry, "custom_harvest_date", receiving_doc.get("custom_harvest_date"))
			set_if_exists(discard_entry, "custom_bucket_id", receiving_doc.get("custom_bucket_id"))
			set_if_exists(discard_entry, "custom_stem_length", receiving_doc.get("custom_stem_length"))
			set_if_exists(discard_entry, "custom_graded_by", receiving_doc.get("custom_graded_by"))
			set_if_exists(
				discard_entry,
				"custom_grader_payroll_number",
				receiving_doc.get("custom_grader_payroll_number"),
			)

			# Set warehouses
			# Stems moved to Grade B on approval are discarded out of the Grade B warehouse.
			gb = result.get("grade_b")
			source_wh = gb.grade_b_warehouse if gb else recv_item.t_warehouse
			discard_qty = gb.grade_b_qty if gb else recv_item.qty
			discard_entry.from_warehouse = source_wh  # Taking from receiving (or Grade B) warehouse
			discard_entry.to_warehouse = "Rejects - KR"

			# Add item to discard entry
			discard_item = discard_entry.append("items", {})
			discard_item.item_code = recv_item.item_code
			discard_item.item_name = recv_item.item_name
			discard_item.description = recv_item.description
			discard_item.item_group = recv_item.item_group
			discard_item.qty = discard_qty
			discard_item.uom = recv_item.uom
			discard_item.stock_uom = recv_item.stock_uom
			discard_item.conversion_factor = recv_item.conversion_factor
			discard_item.s_warehouse = source_wh  # From receiving (or Grade B) warehouse
			discard_item.expense_account = recv_item.expense_account
			discard_item.cost_center = recv_item.cost_center
			discard_item.allow_zero_valuation_rate = 1

			# Copy custom fields from receiving item (guarded, as above)
			set_if_exists(discard_item, "custom_grower", recv_item.get("custom_grower"))
			set_if_exists(discard_item, "custom_harvester", recv_item.get("custom_harvester"))
			set_if_exists(discard_item, "custom_bunched_by", recv_item.get("custom_bunched_by"))
			set_if_exists(discard_item, "custom_number_of_stems", recv_item.get("custom_number_of_stems"))

			# Insert and submit
			discard_entry.insert(ignore_permissions=True)
			discard_entry.submit()

			result["discard_entry"] = discard_entry.name

		except Exception as e:
			frappe.log_error(f"Error creating discard entry: {e!s}", "Discard Entry Creation Error")
			raise

	# ---------------------------------------------------------
	# REMOVE BUCKET FROM SHELF
	# ---------------------------------------------------------
	def remove_bucket_from_shelf(bucket_id, result):
		"""Remove bucket from all shelves"""
		result["removed_from_shelf"] = []

		try:
			# Find all shelf items with this bucket
			shelf_items = frappe.db.get_all(
				"Shelf Item", filters={"bucket_id": bucket_id}, fields=["name", "parent"]
			)

			removed_shelves = []

			for item in shelf_items:
				# Farm users (Coldstore Attendant) can't delete on Shelf: without
				# ignore_permissions this failed and the bucket stayed on the shelf.
				frappe.delete_doc("Shelf Item", item.name, force=1, ignore_permissions=True)
				removed_shelves.append(item.parent)

				# Touch parent Shelf (keeps UI + modified in sync)
				frappe.db.set_value("Shelf", item.parent, "modified", frappe.utils.now())

			result["removed_from_shelf"] = list(set(removed_shelves))

		except Exception as e:
			frappe.log_error(f"Error removing bucket from shelf: {e!s}", "Remove From Shelf Error")
			# Don't raise - shelf removal is not critical for discard

	# ---------------------------------------------------------
	# MARK BUCKET DISCARDED ON EVERY DISCARD REQUEST
	# ---------------------------------------------------------
	def mark_discarded_on_requests(bucket_id):
		"""Set discarded=1 on ALL Discard Request Bucket rows for this bucket, across
		every request (a bucket is often listed on several requests — nightly re-lists
		plus manual ones). Keeps the requests' checkbox in sync so a discarded bucket
		never shows as pending. Filter is case-insensitive at the DB layer."""
		try:
			rows = frappe.get_all(
				"Discard Request Bucket",
				filters={"bucket_id": bucket_id, "parenttype": "Discard Request"},
				fields=["name"],
			)
			for row in rows:
				frappe.db.set_value(
					"Discard Request Bucket",
					row["name"],
					{"discarded": 1, "in_grade_b": 0, "ready_for_discard": 0},
					update_modified=False,
				)
		except Exception as e:
			frappe.log_error(f"Error marking discarded on requests: {e!s}", "Discard Flag Error")
			# Don't raise - flagging is not critical to the discard itself

	def _grade_b_hold(bucket_id, result):
		"""Record the bucket's Grade B move in result; True while it is not yet due."""
		result["grade_b"] = grade_b.grade_b_row(bucket_id)
		gb = result["grade_b"]
		return bool(gb and not grade_b.is_due(gb.grade_b_moved_on))

	# ---------------------------------------------------------
	# MAIN EXECUTION BLOCK
	# ---------------------------------------------------------
	try:
		data = frappe.request.get_json()
		bucket_id = data.get("bucket_id")
		override_age = False  # Allow discarding young buckets if True
		# Discard-list context: bypass the age + allocation checks once the bucket is
		# verified to be on an Approved Discard Request for the farm.
		from_discard_request = data.get("from_discard_request")
		farm = data.get("farm")

		if not bucket_id:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "bucket_id_missing",
				"message": "Bucket ID is required.",
				"payload": {},
			}
		else:
			# One discard of a bucket at a time: a double tap sent two scans that both passed the already-
			# discarded check and discarded it twice (563 extra Discard entries, 1-21 Dec), and the stems they
			# took from the store were other buckets' -- whose own discards then failed on negative stock
			# (77908D, 19 Dec). The second scan waits here and then finds the first one's discard.
			# Nothing is written yet: a fresh transaction, so what it reads after the wait is read then.
			frappe.db.commit()
			frappe.db.sql("SELECT name FROM `tabBucket QR Code` WHERE name = %s FOR UPDATE", bucket_id)
			result = {}
			bypass = False
			done = False

			# Discard-list scan: a bucket on an approved Discard Request is discarded, whatever its age,
			# allocation or shelf.
			if from_discard_request:
				if is_in_approved_discard_request(bucket_id, farm):
					bypass = True
				else:
					frappe.response["data"] = {
						"status": "failed",
						"reason": "not_in_discard_list",
						"message": "This bucket is not on an approved discard list.",
						"payload": {"bucket_id": bucket_id},
					}
					done = True

			if not done:
				# Fetch receiving entry
				fetch_latest_receiving(bucket_id, result)
				receiving_doc = result.get("receiving_doc")

				if not receiving_doc:
					frappe.response["data"] = {
						"status": "failed",
						"reason": "not_received",
						"message": "This bucket has no Receiving or Late Receipt entry.",
						"payload": {"bucket_id": bucket_id},
					}
				else:
					# Already-discarded guard is kept even on the bypass path to avoid
					# creating a duplicate Discard stock entry.
					if is_bucket_discarded(bucket_id, receiving_doc):
						frappe.response["data"] = {
							"status": "failed",
							"reason": "already_discarded",
							"message": "This bucket has already been discarded.",
							"payload": {"bucket_id": bucket_id},
						}
					# Allocation check — bypassed for approved discard-list buckets.
					# Grade B hold: stems sit in Grade B until the Grade B Discard Age has passed.
					elif _grade_b_hold(bucket_id, result):
						gb = result["grade_b"]
						frappe.response["data"] = {
							"status": "failed",
							"reason": "grade_b_not_due",
							"message": f"Bucket {bucket_id} is in Grade B until {grade_b.due_on(gb.grade_b_moved_on)}.",
							"payload": {"bucket_id": bucket_id},
						}
					elif (not bypass) and is_bucket_in_todays_opl(bucket_id):
						frappe.response["data"] = {
							"status": "failed",
							"reason": "bucket_allocated",
							"message": "Cannot discard,this bucket has been allocated to an order.",
							"payload": {"bucket_id": bucket_id},
						}
					else:
						# Calculate bucket age
						age_days = calculate_bucket_age(receiving_doc)

						# Get variety from receiving entry
						variety = receiving_doc.items[0].item_code
						qty = receiving_doc.items[0].qty

						# Age check — bypassed for discard-list buckets AND for any
						# bucket already on a FINAL (approved + submitted) discard
						# request, since the manager has authorised that discard.
						on_final_dr = is_on_final_discard_request(bucket_id)
						if age_days < 5 and not override_age and not bypass and not on_final_dr:
							frappe.response["data"] = {
								"status": "failed",
								"reason": "bucket_too_young",
								"message": f"Bucket is only {age_days} days old. Discards are only allowed for buckets 5 days or older.",
								"payload": {
									"bucket_id": bucket_id,
									"age_days": age_days,
									"variety": variety,
									"stems": qty,
								},
							}
						else:
							# Create discard entry. Nothing is written before it, so a deadlock or lock wait
							# (busy cold-room hours) is rolled back and tried again rather than failing the scan.
							for attempt in range(3):
								try:
									create_discard_entry(receiving_doc, result)
									break
								except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
									frappe.db.rollback()
									if attempt == 2:
										raise
									time.sleep(0.5 * (attempt + 1))

							# Remove bucket from shelf
							remove_bucket_from_shelf(bucket_id, result)

							# Flag the bucket discarded on every Discard Request that lists it
							mark_discarded_on_requests(bucket_id)

							# A bucket reported missing and discarded since: its replacement records are closed
							try:
								from upande_packhouse.api.bucket_replacement import mark_found

								mark_found(
									bucket_id,
									resolution=f"Discarded ({result.get('discard_entry')})",
									since=receiving_doc.creation,
									status="Discarded",
								)
							except Exception:
								frappe.log_error(
									"Close replacement on discard failed", frappe.get_traceback()
								)

							success_message = f"Bucket {bucket_id} discarded successfully. Age: {age_days} days, Variety: {variety}, Stems: {qty}."
							if (bypass or on_final_dr) and age_days < 5:
								success_message += " (Discard-request age override applied)"

							if result.get("removed_from_shelf"):
								success_message += (
									f" Removed from shelf(s): {', '.join(result['removed_from_shelf'])}."
								)

							frappe.response["data"] = {
								"status": "success",
								"message": success_message,
								"payload": {
									"bucket_id": bucket_id,
									"age_days": age_days,
									"variety": variety,
									"stems": qty,
									"discard_entry": result.get("discard_entry"),
									"override_age": override_age,
									"from_discard_request": bool(from_discard_request),
									"removed_from_shelves": result.get("removed_from_shelf", []),
								},
							}

		frappe.db.commit()

	except Exception as e:
		# Undo any partial work (e.g. a submitted discard whose follow-up step failed)
		frappe.db.rollback()
		frappe.log_error("Unexpected error in discard script", e)
		frappe.response["data"] = {
			"status": "error",
			"reason": "unknown_error",
			"message": f"An unexpected error occurred: {e!s}",
		}


@frappe.whitelist()
def createReceivingStockEntry():
	try:
		data = frappe.request.get_json()
		# Real-world scans/typed entries can carry stray leading/trailing
		# whitespace (a hand-typed QR payload, a scanner quirk) that never
		# matches Bucket QR Code's exact id -- trim before the exists check
		# below, same as other input fields elsewhere in this file already do.
		bucket_id = (data.get("bucket_id") or "").strip() or None
		custom_receiving_batch_id = data.get("custom_receiving_batch_id")

		def blank_geo():
			frappe.response["farm"] = ""
			frappe.response["greenhouse"] = ""
			frappe.response["stem_length"] = ""
			frappe.response["number_of_stems"] = ""

		if not bucket_id:
			frappe.response["http_status_code"] = 422
			frappe.response["message"] = "Missing required field: bucket_id"
			frappe.response["status"] = "error"
			blank_geo()
			raise Exception("bucket_id is required")

		if not frappe.db.exists("Bucket QR Code", bucket_id):
			frappe.response["http_status_code"] = 404
			frappe.response["message"] = (
				"This bucket " + str(bucket_id) + " does not exist and has never been used in the system"
			)
			frappe.response["status"] = "not_exist"
			blank_geo()
			return

		# ======================================
		# BUCKET STATUS IS THE GUARD (with row lock)
		# ======================================
		# Mirrors the exact pattern createHarvestStockEntry uses on the other
		# side of this same bucket lifecycle: In Use <-> Available, guarded by
		# for_update=True so a second near-simultaneous receive of the SAME
		# bucket (double-tap, retry after a slow response) blocks on this row
		# lock instead of racing past the status check, then correctly sees
		# "Available" once it unblocks and short-circuits to already_received.
		#
		# Previously this checked a per-Stock-Entry custom_receiving_entry
		# link field that was never actually getting set, so every scan
		# re-aggregated the bucket's ENTIRE harvest history instead of just
		# the current cycle -- that's what "received more than the harvest"
		# was: not a duplicate bug alone, but unscoped accumulation across
		# every harvest this bucket has ever had. Scoping to last_stock_entry
		# (set to "In Use" only by the current harvest, per the harvest-side
		# guard that blocks re-harvesting an In Use bucket) fixes both.
		try:
			bucket_qr_doc = frappe.get_doc("Bucket QR Code", bucket_id, for_update=True)
		except Exception as lock_err:
			# Under real concurrent load (two near-simultaneous scans of the
			# same bucket) the loser can hit a row-version conflict acquiring
			# this very lock, before the winner's own commit is even visible
			# yet to this transaction. That's the DB protecting us, not a
			# real failure -- re-fetch fresh (no lock needed; the winner has
			# already committed by the time this driver-level error surfaces)
			# and report it the same way a sequential repeat scan would.
			if "changed since last read" not in str(lock_err):
				raise
			frappe.db.rollback()
			bucket_qr_doc = frappe.get_doc("Bucket QR Code", bucket_id)
			last_se = bucket_qr_doc.last_stock_entry
			total = 0
			variety = ""
			last_se_doc = None
			if last_se:
				last_se_doc = frappe.get_doc("Stock Entry", last_se)
				last_se_items = frappe.db.get_all(
					"Stock Entry Detail", filters={"parent": last_se}, fields=["item_code", "qty"]
				)
				total = sum(float(r["qty"] or 0) for r in last_se_items)
				varieties = sorted({r["item_code"] for r in last_se_items if r.get("item_code")})
				variety = varieties[0] if len(varieties) == 1 else ", ".join(varieties)
			frappe.response["http_status_code"] = 200
			frappe.response["message"] = "Bucket already received " + str(bucket_id)
			frappe.response["status"] = "already_received"
			frappe.response["farm"] = last_se_doc.farm if last_se_doc else ""
			frappe.response["greenhouse"] = last_se_doc.custom_greenhouse if last_se_doc else ""
			frappe.response["stem_length"] = last_se_doc.custom_stem_length if last_se_doc else ""
			frappe.response["number_of_stems"] = str(total)
			frappe.response["variety"] = variety
			return

		if bucket_qr_doc.status != "In Use":
			freed = _harvest_freed_unreceived(bucket_id)
			if freed and freed["days"] <= FREED_HARVEST_DAYS:
				# harvested, then freed overnight before it was received: receive that harvest
				bucket_qr_doc.status = "In Use"
				bucket_qr_doc.last_stock_entry = freed["latest"]
				bucket_qr_doc.current_journey_start = freed["start"]
			elif freed:
				frappe.response["http_status_code"] = 404
				frappe.response["message"] = _(
					"Bucket {0} was last harvested on {1} ({2}, {3}) and never received. Harvest it again."
				).format(
					bucket_id, freed["date"], freed["variety"], freed["greenhouse"] or freed["farm"] or ""
				)
				frappe.response["status"] = "not_harvested"
				blank_geo()
				return
		if bucket_qr_doc.status != "In Use":
			last_se = bucket_qr_doc.last_stock_entry
			if not last_se:
				frappe.response["http_status_code"] = 404
				frappe.response["message"] = "No stock entry found for bucket " + str(bucket_id)
				frappe.response["status"] = "not_harvested"
				blank_geo()
				return
			last_se_doc = frappe.get_doc("Stock Entry", last_se)
			last_se_items = frappe.db.get_all(
				"Stock Entry Detail", filters={"parent": last_se}, fields=["item_code", "qty"]
			)
			total = sum(float(r["qty"] or 0) for r in last_se_items)
			varieties = sorted({r["item_code"] for r in last_se_items if r.get("item_code")})
			variety = varieties[0] if len(varieties) == 1 else ", ".join(varieties)
			frappe.response["http_status_code"] = 200
			frappe.response["message"] = "Bucket already received " + str(bucket_id)
			frappe.response["status"] = "already_received"
			frappe.response["farm"] = last_se_doc.farm
			frappe.response["greenhouse"] = last_se_doc.custom_greenhouse
			frappe.response["stem_length"] = last_se_doc.custom_stem_length
			frappe.response["number_of_stems"] = str(total)
			frappe.response["variety"] = variety
			return

		# Latest only -- never guess a journey boundary by aggregating
		# historical "unclaimed" entries. That invented aggregation (not
		# something asked for) is what actually caused a real 2026-09-09
		# incident: bucket "e36be6" had unclaimed Harvesting entries at FOUR
		# different farms spanning six weeks (a bucket_id collision seeded
		# by a migration/backfill run), and aggregating "every unclaimed
		# entry" merged all of it into one Receiving entry.
		#
		# Standard roses harvest once per cycle (the "already in use" guard
		# on the harvest side prevents a second one), so there's only ever
		# one live entry to receive. Spray Roses grade straight in the
		# field: several grading scans can legitimately pile up in ONE real
		# session before the bucket is received, and current_journey_start
		# (set on the harvest that started that session) is what bounds
		# that -- but only when it's actually there. When it's not (a
		# bucket whose journey started before this field existed, or any
		# other gap), don't fall back to scanning history at all: take just
		# the single latest Harvesting entry, exactly like the standards
		# case, rather than merging whatever else happens to share this
		# bucket_id text.
		all_harvests = frappe.get_all(
			"Stock Entry",
			filters={"custom_bucket_id": bucket_id, "stock_entry_type": "Harvesting", "docstatus": 1},
			fields=[
				"name",
				"farm",
				"custom_greenhouse",
				"custom_harvester",
				"custom_stem_length",
				"custom_cut_stage",
				"posting_date",
				"custom_receiving_entry",
				"creation",
			],
			order_by="creation desc",
		)
		if not all_harvests:
			frappe.response["http_status_code"] = 404
			frappe.response["message"] = "No stock entry found for bucket " + str(bucket_id)
			frappe.response["status"] = "not_harvested"
			blank_geo()
			return

		latest = all_harvests[0]
		if latest.get("custom_receiving_entry"):
			# The most recent harvest is already claimed -- nothing new to
			# receive (a data-integrity gap if the bucket is still "In Use").
			frappe.response["http_status_code"] = 404
			frappe.response["message"] = (
				"Bucket " + str(bucket_id) + " is marked In Use but has no unreceived harvest entries"
			)
			frappe.response["status"] = "not_harvested"
			blank_geo()
			return

		journey_start = bucket_qr_doc.current_journey_start
		start_creation = (
			frappe.db.get_value("Stock Entry", journey_start, "creation") if journey_start else None
		)
		if start_creation:
			unclaimed = [
				h
				for h in all_harvests
				if not h.get("custom_receiving_entry") and h.get("creation") >= start_creation
			]
			unclaimed.reverse()  # oldest first, matching the rest of this function's expectations
		else:
			unclaimed = [latest]

		if not unclaimed:
			# Data-integrity gap (In Use with nothing unclaimed) -- surface it
			# rather than guessing at a harvest to receive.
			frappe.response["http_status_code"] = 404
			frappe.response["message"] = (
				"Bucket " + str(bucket_id) + " is marked In Use but has no unreceived harvest entries"
			)
			frappe.response["status"] = "not_harvested"
			blank_geo()
			return

		# Header-level fields: a bucket doesn't change farm/greenhouse mid-cycle,
		# so the earliest unclaimed harvest is as good a representative as any.
		first = unclaimed[0]
		farm = first["farm"]
		greenhouse = first["custom_greenhouse"]
		harvester_id = first["custom_harvester"]
		stem_length = first["custom_stem_length"] or ""
		cut_stage = first["custom_cut_stage"] or ""
		harvest_date = first["posting_date"]

		# Grading details (grader + grading date) for this bucket. There's no
		# real persisted batch-number field to scope this more tightly by
		# (custom_harvest_batch_no is set in memory by createHarvestStockEntry
		# but was never actually a Custom Field on this site, so it never
		# survives a reload), and with several harvest entries now in play
		# there's no reliable one-to-one match to a specific Grading entry
		# either -- "most recent Grading entry for this bucket" is a known
		# simplification, informational only (header-level, not per row).
		grading_row = frappe.db.get_value(
			"Stock Entry",
			{"stock_entry_type": "Grading", "custom_bucket_id": bucket_id, "docstatus": 1},
			["custom_graded_by", "custom_grading_date"],
			as_dict=True,
			order_by="creation desc",
		)
		graded_by = grading_row.custom_graded_by if grading_row else None
		grading_date = grading_row.custom_grading_date if grading_row else None

		# Group by (variety, stem length) across every unclaimed harvest --
		# stem length lives on the harvest's OWN parent record (never on its
		# child row; nothing populates it there), so it's carried down from
		# each contributing harvest entry rather than read off its item rows.
		# This is what actually answers "multiple varieties / multiple
		# lengths of the same variety": each distinct (item, length) pair
		# becomes its own row on the Receiving entry, with the length set on
		# the CHILD row (custom_stem_length exists there and was simply never
		# used) rather than collapsed into a single parent-level value.
		variety_length_qty = {}
		variety_length_src = {}
		total_stems = 0
		for h in unclaimed:
			h_length = h.get("custom_stem_length") or ""
			for r in frappe.db.get_all(
				"Stock Entry Detail",
				filters={"parent": h["name"]},
				fields=["item_code", "qty", "t_warehouse"],
			):
				v = r.get("item_code")
				key = (v, h_length)
				q = float(r.get("qty") or 0)
				variety_length_qty[key] = variety_length_qty.get(key, 0) + q
				if key not in variety_length_src:
					variety_length_src[key] = r.get("t_warehouse") or h.get("custom_greenhouse") or greenhouse
				total_stems += q

		# A bucket can sit unreceived for days (a Spray Roses bucket that's
		# never been re-scanned since its last grading pass, or a Standard
		# Roses bucket nobody's got round to receiving) -- receiving it is
		# still valid (posting backdates to the harvest date below), but the
		# operator scanning it TODAY may not realize it's stale: they may
		# have the wrong bucket, or expect today's harvest to be in there.
		# Surface that explicitly and require an explicit confirm_receive
		# before actually creating the Receiving entry, rather than silently
		# backdating. "No harvest today" = the most recent unclaimed entry
		# in this journey isn't dated today; a bucket topped up today (even
		# if it also carries older entries from the same still-open journey)
		# does not trigger this.
		latest_harvest_date = max(h["posting_date"] for h in unclaimed)
		if frappe.utils.getdate(latest_harvest_date) != frappe.utils.getdate(
			frappe.utils.nowdate()
		) and not data.get("confirm_receive"):
			varieties_seen = sorted({v for (v, _length) in variety_length_qty})
			variety_display = varieties_seen[0] if len(varieties_seen) == 1 else ", ".join(varieties_seen)
			frappe.response["http_status_code"] = 200
			frappe.response["status"] = "no_harvest_on_date"
			frappe.response["message"] = (
				"Bucket "
				+ str(bucket_id)
				+ " was not harvested today. Last harvest was on "
				+ frappe.utils.formatdate(latest_harvest_date)
				+ " -- "
				+ (variety_display or "Unspecified")
				+ " from "
				+ str(greenhouse)
				+ " ("
				+ str(farm)
				+ "). It has not been received yet -- "
				"receive it now?"
			)
			frappe.response["farm"] = farm
			frappe.response["greenhouse"] = greenhouse
			frappe.response["stem_length"] = stem_length
			frappe.response["number_of_stems"] = str(total_stems)
			frappe.response["variety"] = variety_display
			frappe.response["harvest_date"] = str(latest_harvest_date)
			return

		farm_doc = frappe.get_doc("Farm", farm)
		company = farm_doc.company
		abbr = frappe.db.get_value("Company", company, "abbr")
		cost_center = frappe.db.get_value("Company", company, "cost_center") or ("Main - " + str(abbr))
		# Per-farm receiving cold store (created once as setup; not auto-made here) -- or the cold room
		# Production Settings > Receiving Control Points names for this greenhouse (and its variety's item group):
		# QC'd here, kept there
		from upande_quality.receiving_points import receiving_farm

		first_variety = next(iter(sorted(v for (v, _length) in variety_length_qty)), None)
		to_warehouse = (
			str(receiving_farm(greenhouse, first_variety) or farm) + " Receiving Cold Store - " + str(abbr)
		)

		posting_date2 = frappe.utils.getdate(harvest_date)
		curr_date = frappe.utils.getdate(frappe.utils.nowdate())
		days_difference = (curr_date - posting_date2).days
		# Old harvests post on the harvest date; same-day post today.
		valid_posting_date = harvest_date if days_difference >= 1 else frappe.utils.nowdate()

		items = []
		for v, length in sorted(variety_length_qty):
			items.append(
				{
					"item_code": v,
					"qty": variety_length_qty[(v, length)],
					"uom": "Stems",
					"stock_uom": "Stems",
					"conversion_factor": 1,
					"t_warehouse": to_warehouse,
					"s_warehouse": variety_length_src[(v, length)],
					"cost_center": cost_center,
					"custom_stem_length": length,
					"allow_zero_valuation_rate": 1,
				}
			)

		# a sea freight harvest's order and line go on with the bucket
		sea_freight = {}
		if frappe.db.has_column("Stock Entry", "custom_sea_freight_order"):
			for h in unclaimed:
				tag = frappe.db.get_value(
					"Stock Entry",
					h["name"],
					["custom_sea_freight_order", "custom_sea_freight_item"],
					as_dict=True,
				)
				if tag and tag.custom_sea_freight_order:
					sea_freight = dict(tag)
					break

		try:
			stock_entry = frappe.get_doc(
				{
					**sea_freight,
					"doctype": "Stock Entry",
					"stock_entry_type": "Receiving",
					"custom_bucket_id": bucket_id,
					"company": company,
					"set_posting_time": 1,
					"posting_date": valid_posting_date,
					"to_warehouse": to_warehouse,
					"cost_center": cost_center,
					"farm": farm,
					"custom_greenhouse": greenhouse,
					"custom_harvester": harvester_id,
					"custom_cut_stage": cut_stage,
					"custom_harvest_date": harvest_date,
					"custom_grading_date": grading_date,
					"custom_graded_by": graded_by,
					"business_unit": "Roses",
					"custom_stem_length": stem_length,
					"custom_receiving_batch_id": custom_receiving_batch_id,
					"items": items,
				}
			)
			stock_entry.insert(ignore_permissions=True)
			stock_entry.flags.ignore_validate = True
			stock_entry.submit()

			# Kept for audit/traceability lookups that already read this field --
			# link EVERY harvest entry this receive actually claimed, not just
			# one, so the Connections tab shows the full set (and so none of
			# them get picked up again by a later receive on this bucket).
			for h in unclaimed:
				frappe.db.set_value("Stock Entry", h["name"], "custom_receiving_entry", stock_entry.name)

			# THE fix: release the bucket back to Available so it can be
			# harvested into again, and so a repeat/retry scan of the SAME
			# bucket sees "already received" instead of creating another
			# Receiving entry. Still under the for_update lock taken above.
			bucket_qr_doc.status = "Available"
			bucket_qr_doc.last_stock_entry = stock_entry.name
			bucket_qr_doc.current_journey_start = None
			bucket_qr_doc.save(ignore_permissions=True)
			frappe.db.commit()

			varieties_received = sorted({v for (v, _length) in variety_length_qty})
			variety_display = (
				varieties_received[0] if len(varieties_received) == 1 else ", ".join(varieties_received)
			)
			frappe.response["http_status_code"] = 200
			frappe.response["message"] = "Receiving Stock Entry created successfully"
			frappe.response["stock_entry_name"] = stock_entry.name
			frappe.response["status"] = "received"
			frappe.response["farm"] = farm
			frappe.response["greenhouse"] = greenhouse
			frappe.response["stem_length"] = stem_length
			frappe.response["number_of_stems"] = str(total_stems)
			frappe.response["variety"] = variety_display
		except Exception as inner_e:
			frappe.db.rollback()
			# The for_update lock narrows the window a lot, but under real
			# concurrent load (two near-simultaneous scans of the same
			# bucket) the loser can still reach this point after the winner
			# has already committed -- the DB's own row-version check on the
			# bucket save is what actually catches it here (driver-specific
			# exception class, hence matching on the message rather than
			# importing a particular driver's error type). Report it the same
			# way a sequential repeat scan would read, not as a scary error:
			# nothing was left half-done -- the rollback above undoes this
			# attempt's own Stock Entry too, not just the bucket update.
			if "changed since last read" in str(inner_e) or "TimestampMismatchError" in str(type(inner_e)):
				fresh_bucket = frappe.get_doc("Bucket QR Code", bucket_id)
				last_se = fresh_bucket.last_stock_entry
				total = 0
				already_received_variety = ""
				if last_se:
					last_se_items = frappe.db.get_all(
						"Stock Entry Detail", filters={"parent": last_se}, fields=["item_code", "qty"]
					)
					total = sum(float(r["qty"] or 0) for r in last_se_items)
					already_varieties = sorted({r["item_code"] for r in last_se_items if r.get("item_code")})
					already_received_variety = (
						already_varieties[0] if len(already_varieties) == 1 else ", ".join(already_varieties)
					)
				frappe.response["http_status_code"] = 200
				frappe.response["message"] = "Bucket already received " + str(bucket_id)
				frappe.response["status"] = "already_received"
				frappe.response["farm"] = farm
				frappe.response["greenhouse"] = greenhouse
				frappe.response["stem_length"] = stem_length
				frappe.response["number_of_stems"] = str(total)
				frappe.response["variety"] = already_received_variety
			else:
				frappe.response["http_status_code"] = 500
				frappe.response["message"] = "Error creating stock entry: " + str(inner_e)
				frappe.log_error("Receiving Error", str(inner_e))
				frappe.response["status"] = "error"
				frappe.response["farm"] = farm
				frappe.response["greenhouse"] = greenhouse
				frappe.response["stem_length"] = stem_length
				frappe.response["number_of_stems"] = str(total_stems)
	except Exception as e:
		if not frappe.response.get("http_status_code"):
			frappe.response["http_status_code"] = 500
			frappe.response["message"] = "An error occurred while creating the receiving stock entry"
			frappe.response["error"] = str(e)
			frappe.response["status"] = "error"
			frappe.response["farm"] = ""
			frappe.response["greenhouse"] = ""
			frappe.response["stem_length"] = ""
			frappe.response["number_of_stems"] = ""


# upande_packhouse names this app reads, with fallbacks for a site whose upande_packhouse
# is older than this app (one sales farm, Production Settings > transfer_hub_farm).
def _transfer_hub():
	try:
		from upande_packhouse.api.transfer_control import transfer_hub
	except ImportError:
		farm = frappe.db.sql(
			"SELECT value FROM `tabSingles` WHERE doctype = 'Production Settings' AND field = 'transfer_hub_farm'"
		)
		return (farm[0][0] if farm else None) or None
	return transfer_hub(required=False)


def _opl_hubs(opls):
	try:
		from upande_packhouse.api.transfer_control import opl_hubs
	except ImportError:
		hub = _transfer_hub()
		return {o: hub for o in set(opls or []) if o}
	return opl_hubs(opls)


def _opl_hub(opl):
	return _opl_hubs([opl]).get(opl) or _transfer_hub()


def _trip_hub_of(trip):
	try:
		from upande_packhouse.api.transfer_control import trip_hub_of
	except ImportError:
		return _transfer_hub()
	return trip_hub_of(trip)


def _trip_lookback_days():
	try:
		from upande_packhouse.api.transfer_control import TRIP_LOOKBACK_DAYS
	except ImportError:
		return 7
	return int(TRIP_LOOKBACK_DAYS)


def _trip_from_date():
	"""Oldest trip_date a farm still sees an open trip from."""
	return frappe.utils.add_days(frappe.utils.today(), -_trip_lookback_days())


def _carried_off_farm(bucket_id, from_farm, shelf_farm):
	"""True when shelving this bucket on a `shelf_farm` shelf is its arrival though the app is
	still set to `from_farm`: the trip that carries THIS bucket (its Bucket Request Trip Bucket
	row, still on the truck that has its pick rows) is dispatched / received, or has `from_farm`
	among its departed stops, and the order it moves for goes to `shelf_farm`."""
	if not bucket_id or not shelf_farm or (from_farm or "").lower() == shelf_farm.lower():
		return False
	rows = frappe.db.sql(
		"""SELECT DISTINCT tb.order_pick_list AS opl, t.status, t.departed_stops
		FROM `tabBucket Request Trip Bucket` tb
		JOIN `tabBucket Request Trip` t ON t.name = tb.parent
		JOIN `tabPick List Item` pli ON pli.parent = tb.order_pick_list
		  AND pli.parenttype = 'Order Pick List' AND pli.bucket = tb.bucket
		JOIN `tabOrder Pick List` opl ON opl.name = pli.parent AND opl.docstatus < 2
		WHERE tb.parenttype = 'Bucket Request Trip' AND tb.bucket = %(b)s
		  AND IFNULL(tb.off_truck, 0) = 0
		  AND (t.status IN ('Draft', 'Requested', 'Scheduled', 'Dispatched')
		       OR (t.status = 'Received' AND IFNULL(tb.shelved, 0) = 0))
		  AND (pli.loaded_in_trolley = 1 OR pli.in_transit = 1)
		  AND IFNULL(pli.shelved, 0) = 0 AND IFNULL(pli.issued, 0) = 0
		  AND pli.transit_truck = t.vehicle""",
		{"b": bucket_id},
		as_dict=True,
	)
	hubs = _opl_hubs([r.opl for r in rows])
	frm = (from_farm or "").strip().lower()
	for r in rows:
		if (hubs.get(r.opl) or "").lower() != shelf_farm.lower():
			continue
		if r.status in ("Dispatched", "Received"):
			return True
		if frm and frm in {f.strip().lower() for f in (r.departed_stops or "").split(",") if f.strip()}:
			return True
	return False


def _write_shelved_log(shelf_item_row, shelf_id, farm):
	"""Write a Shelving Log "Shelved" row for one just-created Shelf Item row.
	Called once per Shelf Item row a bucket produces (a bucket can carry
	several varieties/lengths). shelf_item_row must already have its `name`
	populated (i.e. called after the parent Shelf has been saved)."""
	frappe.get_doc(
		{
			"doctype": "Shelving Log",
			"bucket_id": shelf_item_row.bucket_id,
			"shelf": shelf_id,
			"farm": farm,
			"variety": shelf_item_row.variety,
			"stem_length": shelf_item_row.stem_length,
			"stem_qty": shelf_item_row.stem_qty,
			"greenhouse": shelf_item_row.greenhouse,
			"warehouse": shelf_item_row.warehouse,
			"cut_stage": shelf_item_row.cut_stage,
			"harvest_date": shelf_item_row.harvest_date,
			"receiving_date": shelf_item_row.receiving_date,
			"harvester": shelf_item_row.harvester,
			"graded_by": shelf_item_row.graded_by,
			"grading_date": shelf_item_row.grading_date,
			"reason": "Shelved",
			"shelved_on": frappe.utils.now(),
			"shelved_by": frappe.session.user,
			"shelf_item": shelf_item_row.name,
		}
	).insert(ignore_permissions=True)


def _latest_fill_is(bucket_id, latest, items, expect):
	"""True when the bucket's latest receiving is the fill a transfer carries: the same variety, and
	nothing has issued, discarded or harvested the bucket again since it was received."""
	if expect["item_code"] not in items.get(latest.name, []):
		return False
	return not frappe.db.exists(
		"Stock Entry",
		{
			"custom_bucket_id": bucket_id,
			"stock_entry_type": ["in", ["Issuing From Cold Store", "Discard", "Harvesting"]],
			"docstatus": 1,
			"creation": [">", latest.creation],
		},
	)


#: A harvest this many days old or younger, freed overnight before it was received, is still received.
FREED_HARVEST_DAYS = 2


def _harvest_freed_unreceived(bucket_id):
	"""The bucket's harvest scans since its last receipt, when there are any: upande_production's nightly
	release_stale_buckets sets a bucket harvested on an earlier day and not yet received back to Available, so
	receiving found nothing to receive. {"start", "latest", "days", "date", "variety", "greenhouse", "farm"} or
	None."""
	last_receipt = frappe.db.sql(
		"""SELECT MAX(creation) FROM `tabStock Entry` WHERE docstatus = 1 AND custom_bucket_id = %s
		AND stock_entry_type IN ('Receiving', 'Late Receipt')""",
		bucket_id,
	)[0][0]
	harvests = frappe.db.sql(
		"""SELECT name, posting_date, farm, custom_greenhouse, custom_receiving_entry FROM `tabStock Entry`
		WHERE docstatus = 1 AND custom_bucket_id = %(b)s AND stock_entry_type = 'Harvesting'
		  AND (%(r)s IS NULL OR creation > %(r)s)
		ORDER BY creation""",
		{"b": bucket_id, "r": last_receipt},
		as_dict=True,
	)
	if not harvests or harvests[-1].custom_receiving_entry:
		return None
	latest = harvests[-1]
	# one harvest session: the latest day's scans (a spray bucket graded in the field has several), never an older
	# harvest of the bucket left unreceived -- merging those is the 2026-09-09 "e36be6" over-receipt
	session = [h for h in harvests if h.posting_date == latest.posting_date and not h.custom_receiving_entry]
	varieties = frappe.get_all(
		"Stock Entry Detail", filters={"parent": latest.name}, pluck="item_code", distinct=True
	)
	return {
		"start": session[0].name,
		"latest": latest.name,
		"days": frappe.utils.date_diff(frappe.utils.nowdate(), latest.posting_date),
		"date": frappe.utils.formatdate(latest.posting_date),
		"variety": ", ".join(sorted(v for v in varieties if v)),
		"greenhouse": latest.custom_greenhouse,
		"farm": latest.farm,
	}


def _harvested_since(bucket_id, receiving):
	"""True when the bucket was harvested again after `receiving`: that receiving is the previous fill's (ids are
	reused), not what the bucket holds now."""
	return bool(
		receiving
		and frappe.db.exists(
			"Stock Entry",
			{
				"custom_bucket_id": bucket_id,
				"stock_entry_type": "Harvesting",
				"docstatus": 1,
				"creation": [">", receiving.creation],
			},
		)
	)


def _transfer_outlived(bucket_id, row):
	"""True when an order's waiting transfer of this bucket can no longer be what is scanned: the
	label was harvested again after the order took the bucket (it went back to the greenhouse), or
	the order is submitted and its delivery day has passed."""
	taken = frappe.utils.getdate(row.creation) if row.get("creation") else None
	if taken and frappe.db.exists(
		"Stock Entry",
		{
			"custom_bucket_id": bucket_id,
			"stock_entry_type": "Harvesting",
			"docstatus": 1,
			"posting_date": [">", taken],
		},
	):
		return True
	opl = frappe.db.get_value("Order Pick List", row.parent, ["docstatus", "delivery_date"], as_dict=True)
	return bool(
		opl
		and opl.docstatus == 1
		and opl.delivery_date
		and frappe.utils.getdate(opl.delivery_date) < frappe.utils.getdate(frappe.utils.today())
	)


def _receive_from_harvest(bucket_id):
	"""A harvested bucket nobody received: receive it the way the Receiving scan does (same rules, into its harvest
	farm's receiving cold store, an older harvest confirmed). True when a Receiving entry was made."""
	keep_request, keep_response = getattr(frappe.local, "request", None), dict(frappe.response)

	class _Request:
		def get_json(self):
			return {"bucket_id": bucket_id, "confirm_receive": 1}

	try:
		frappe.local.request = _Request()
		createReceivingStockEntry()
		return frappe.response.get("status") == "received"
	finally:
		frappe.local.request = keep_request
		frappe.response.clear()
		frappe.response.update(keep_response)


class _ShelvingDeadlock(Exception):
	"""A shelving scan hit a deadlock or lock wait before anything was committed: safe to run again."""


@frappe.whitelist()
def createShelvingEntry():
	"""Shelve a scanned bucket. Stock postings at the farms (harvest, grading, issuing) lock the same rows, so a
	scan can lose a deadlock: it is rolled back and run again, up to 3 times, while none of it was committed."""
	for attempt in range(3):
		frappe.flags.shelving_committed = False
		try:
			out = _create_shelving_entry_once(last_try=attempt == 2)
			_log_refused_shelving()
			return out
		except _ShelvingDeadlock:
			time.sleep(0.3 * (attempt + 1))


def _log_refused_shelving():
	"""A refused shelving scan, whatever refused it (full shelf, duplicate, no receiving, harvest gap…), on the
	bucket's journey: when, which shelf, why -- so the shortages can show a bucket someone tried to shelve."""
	reply = frappe.response.get("data")
	if not isinstance(reply, dict) or reply.get("status") != "failed":
		return
	try:
		data = frappe.request.get_json() or {}
	except Exception:
		data = {}
	bucket = (reply.get("payload") or {}).get("bucket_id") or data.get("bucket_id")
	if not bucket:
		return
	try:
		from upande_packhouse.api import transfer_control as tc

		opls = tc.open_transfer_opls(bucket)
		tc.log_transfer_event(
			bucket,
			"Shelving refused",
			outcome="Refused",
			opl=opls[0] if opls else None,
			farm=data.get("farm"),
			shelf=data.get("shelf_id"),
			details=reply.get("message") or reply.get("reason"),
		)
	except Exception:
		frappe.log_error("Shelving: refusal not logged", frappe.get_traceback())


def _create_shelving_entry_once(last_try=True):
	# ---------------------------------------------------------
	# VALIDATION (NO RETURNS)
	# ---------------------------------------------------------
	def validation(data, result):
		validation_rule = [
			("shelf_id_not_null", "Shelf ID is missing."),
			("bucket_id_not_null", "Bucket ID is missing."),
			("two_buckets_per_shelf", "The shelf is full."),
			("duplicate_entry", "The bucket has already been shelved."),
			("farm_not_null", "Farm is missing."),
		]

		result["passed"] = True
		result["reason"] = "validation_successful"
		result["message"] = "Validation successful."
		result["shelf_doc"] = None

		# shelf_id_not_null
		if not data.get("shelf_id"):
			result["passed"] = False
			result["reason"] = validation_rule[0][0]
			result["message"] = validation_rule[0][1]
			frappe.log_error("Shelf ID Validation Failed", f"Shelf ID is missing. Data: {data}")

		# bucket_id_not_null
		elif not data.get("bucket_id"):
			result["passed"] = False
			result["reason"] = validation_rule[1][0]
			result["message"] = validation_rule[1][1]
			frappe.log_error("Bucket ID Validation Failed", f"Bucket ID is missing. Data: {data}")

		# farm_not_null
		elif not data.get("farm"):
			result["passed"] = False
			result["reason"] = validation_rule[4][0]
			result["message"] = validation_rule[4][1]
			frappe.log_error("Farm Validation Failed", f"Farm is missing. Data: {data}")

		# sea freight buckets are received and issued, never shelved
		if result["passed"]:
			try:
				from upande_packhouse.api.sea_freight import shelving_block
			except ImportError:  # an upande_packhouse without sea freight
				shelving_block = None
			sea_freight = shelving_block(data.get("bucket_id")) if shelving_block else None
			if sea_freight:
				result["passed"] = False
				result["reason"] = "sea_freight"
				result["message"] = sea_freight

		# a Quality B bucket coming to its sales farm is marked arrived there, never shelved
		if result["passed"]:
			try:
				from upande_packhouse.quality_b import shelving_block as quality_b_block
			except ImportError:  # an upande_packhouse without it
				quality_b_block = None
			at = frappe.db.get_value("Shelf", data.get("shelf_id"), "farm") or data.get("farm")
			quality_b = quality_b_block(data.get("bucket_id"), at) if quality_b_block else None
			if quality_b:
				result["passed"] = False
				result["reason"] = "quality_b"
				result["message"] = quality_b

		# If prelim validation passed → load/create shelf
		if result["passed"]:
			shelf_id = data.get("shelf_id")
			try:
				shelf_doc = frappe.get_doc("Shelf", shelf_id)
			except frappe.DoesNotExistError:
				new_shelf_doc = frappe.new_doc("Shelf")
				new_shelf_doc.name = shelf_id
				new_shelf_doc.shelf_id = shelf_id
				new_shelf_doc.insert()
				shelf_doc = new_shelf_doc

			result["shelf_doc"] = shelf_doc
			bucket_id = data.get("bucket_id")

			# A shelf belongs to its farm: shelving onto it counts at THAT farm, whatever
			# the app is set to (the app on Simotwo at a Kapkolia shelf is a Kapkolia
			# shelving — the arrival). Never refused; the correction is recorded.
			req_farm = (data.get("farm") or "").strip()
			# Except a bucket already on its way from the app's own (remote) farm: the
			# person is still at that farm, so a sales-farm shelf there is a mis-scan,
			# not the arrival — refused, or it would mark the whole truck arrived.
			from upande_packhouse.api.transfer_control import remote_shelving_block

			try:
				from upande_packhouse.api.transfer_control import hub_shelving_block
			except ImportError:  # an upande_packhouse without it: no hub check
				hub_shelving_block = None
			# ...unless the trip carrying THIS bucket has left that farm for this shelf's farm, the
			# sales farm the order is for: then this is the arrival (a phone still set to the remote
			# farm, carried to the sales farm). Another trip of the same truck leaving is not.
			arrival = bool(shelf_doc.farm and _carried_off_farm(bucket_id, req_farm, shelf_doc.farm))
			left_here = remote_shelving_block(bucket_id, req_farm) if req_farm and not arrival else None
			if left_here:
				result["passed"] = False
				result["reason"] = "already_transferred"
				result["message"] = left_here + " Shelve it at the sales farm."
			elif shelf_doc.farm and req_farm and shelf_doc.farm.lower() != req_farm.lower():
				data["farm"] = shelf_doc.farm
				result["farm_corrected"] = {"app": req_farm, "shelf": shelf_doc.farm}
				from upande_packhouse.api import transfer_control as tc

				opls = tc.open_transfer_opls(bucket_id)
				tc.log_transfer_event(
					bucket_id,
					"Shelving farm corrected",
					opl=opls[0] if opls else None,
					farm=req_farm,
					shelf=shelf_id,
					details="App set to {0}; shelf {1} belongs to {2} — shelved at {2}".format(
						req_farm, shelf_id, shelf_doc.farm
					),
				)

			# Not transferred yet: shelved at its own farm as usual. Already transferred
			# (on a trolley / truck, in transit, or its stock left the farm): only the
			# sales farm can shelve it — a remote shelf is refused, and recorded.
			if result["passed"]:
				from upande_packhouse.api.transfer_control import remote_shelving_block

				blocked = remote_shelving_block(bucket_id, data.get("farm") or shelf_doc.farm)
				if blocked:
					result["passed"] = False
					result["reason"] = "already_transferred"
					result["message"] = blocked + " Shelve it at the sales farm."

			# duplicate_entry - CHECK CURRENT SHELF
			if shelf_doc and shelf_doc.items:
				for item in shelf_doc.items:
					if item.bucket_id.lower() == bucket_id.lower():
						# already on THIS shelf: refused, saying so (a bucket on ANOTHER shelf moves, below)
						result["passed"] = False
						result["reason"] = validation_rule[3][0]
						result["message"] = "The bucket is already shelved on this shelf ({0}).".format(
							shelf_id
						)

			# duplicate_entry - CHECK ALL OTHER SHELVES
			#
			# A bucket sitting on ANOTHER shelf is normally a true duplicate and is
			# blocked. BUT a transfer bucket whose load-to-truck sync failed (no
			# internet) is still physically on its REMOTE origin shelf even though it
			# has been carried to the sales farm. Blocking it here strands the order.
			# So: if the bucket is a transfer bucket (a Pick List Item on a draft OPL
			# carrying any transfer flag), do NOT block — record the stale remote
			# shelves so the main flow can remove them (self-heal the skipped
			# transfer) and log a Skipped Transfer anomaly. Non-transfer duplicates
			# are still blocked as before.
			result["stale_transfer_shelves"] = []
			if result["passed"]:
				other_shelves = frappe.get_all(
					"Shelf Item",
					filters=[
						["bucket_id", "=", bucket_id],
						["parent", "!=", shelf_id],  # Exclude current shelf
						# a row released from Stock Visibility (parent "<shelf>~released") is on no shelf
						["parent", "not like", "%~released"],
					],
					fields=["name", "parent"],
				)

				if other_shelves:
					# on a shelf at this farm: already shelved here, refused; at another farm it has physically
					# come here from there (transfer or not), so it moves off the old shelf
					here = shelf_doc.get("farm") or req_farm
					farm_of = dict(
						frappe.get_all(
							"Shelf",
							filters={"name": ("in", list({r.parent for r in other_shelves}))},
							fields=["name", "farm"],
							as_list=True,
						)
					)
					same_farm = [r.parent for r in other_shelves if here and farm_of.get(r.parent) == here]
					if same_farm:
						result["passed"] = False
						result["reason"] = validation_rule[3][0]
						result["message"] = "The bucket is already shelved on {0}.".format(same_farm[0])
					else:
						result["stale_transfer_shelves"] = other_shelves

			# two_buckets_per_shelf (2 max) - one bucket may now span several rows
			# (one Shelf Item per variety), so count DISTINCT buckets, not rows.
			existing_buckets = set()
			if shelf_doc.items:
				for it in shelf_doc.items:
					existing_buckets.add((it.bucket_id or "").lower())
			existing_buckets.discard(bucket_id.lower())
			if result["passed"] and len(existing_buckets) >= 2:
				result["passed"] = False
				result["reason"] = validation_rule[2][0]
				result["message"] = validation_rule[2][1]
				# what the shelf holds on the system: shown to the shelver, who can clear what is not there
				result["shelf_items"] = [
					{
						"shelf_item": it.name,
						"bucket_id": (it.bucket_id or "").upper(),
						"variety": it.variety or "",
						"stem_length": it.stem_length or "",
						"stems": frappe.utils.cint(it.stem_qty),
						"shelved_on": str(it.date_added or ""),
					}
					for it in shelf_doc.items
					if (it.bucket_id or "").lower() != bucket_id.lower()
				]
				frappe.log_error(
					"Shelf Capacity Validation Failed",
					f"Shelf {shelf_id} is full (2 buckets max). Data: {data}",
				)

	# ---------------------------------------------------------
	# FETCH LATEST RECEIVING OR LATE RECEIPT (NO RETURNS)
	# ---------------------------------------------------------
	def fetch_latest_receiving(bucket_id, result):
		result["receiving_doc"] = None
		result["transfer_mismatch"] = None

		# A bucket arriving on a transfer is what the transfer carries (its source
		# farm and variety), not whatever this bucket id last held: ids are reused,
		# and the latest receiving can be another farm's, another variety's.
		transfer = frappe.get_all(
			"Pick List Item",
			filters={
				"bucket": bucket_id,
				"parenttype": "Order Pick List",
				"issued": 0,
				"parent": ["not like", "%~released"],
			},
			or_filters={"awaiting_transfer": 1, "loaded_in_trolley": 1, "in_transit": 1},
			fields=["parent", "item_code", "stem_length", "source_warehouse", "warehouse", "creation"],
			order_by="creation desc",
			limit=1,
		)
		# A transfer the bucket's label outlived is no transfer: the label was harvested again after
		# the order took it, or the order went out already. Shelving it as that transfer would read
		# the previous fill's receiving (its variety, its harvest date).
		if transfer and _transfer_outlived(bucket_id, transfer[0]):
			transfer = []
		expect = None
		if transfer:
			t = transfer[0]
			wh = t.source_warehouse or t.warehouse or ""
			expect = {
				"farm": wh.split(" ", 1)[0] if wh else "",
				"item_code": t.item_code,
				"stem_length": t.stem_length or "",
				"opl": t.parent,
			}

		entries = frappe.get_all(
			"Stock Entry",
			filters={
				"stock_entry_type": ["in", ["Receiving", "Late Receipt"]],
				"custom_bucket_id": bucket_id,
				"docstatus": 1,
			},
			fields=["name", "farm", "creation"],
			order_by="creation desc",
			limit=20 if expect else 1,
		)
		if expect and entries:
			items, wh_farm = {}, {}
			for r in frappe.get_all(
				"Stock Entry Detail",
				filters={"parent": ["in", [e.name for e in entries]]},
				fields=["parent", "item_code", "t_warehouse"],
				order_by="idx asc",
			):
				# a mixed bucket is one receiving with a row per variety
				items.setdefault(r.parent, []).append(r.item_code)
				if r.t_warehouse:
					wh_farm.setdefault(r.parent, r.t_warehouse.split(" ", 1)[0])
			# an entry with no farm of its own: the farm of the store it received into
			for e in entries:
				e.farm = e.farm or wh_farm.get(e.name) or ""
			match = [
				e
				for e in entries
				if (not expect["farm"] or e.farm == expect["farm"])
				and expect["item_code"] in items.get(e.name, [])
			]
			if not match and _latest_fill_is(bucket_id, entries[0], items, expect):
				# this fill was received at another farm than the one it left from (taken there
				# without a transfer): it is still these flowers, and its stock is where it was received
				match = [entries[0]]
			if not match:
				latest = entries[0]
				result["transfer_mismatch"] = dict(
					expect,
					latest_farm=latest.farm or "",
					latest_item=", ".join(dict.fromkeys(items.get(latest.name, []))),
				)
			entries = match

		# harvested again since: the new fill is not received yet, and the previous fill's receiving would shelve
		# its variety, farm and harvest date
		if entries and _harvested_since(bucket_id, entries[0]):
			entries = []

		if entries:
			try:
				doc = frappe.get_doc("Stock Entry", entries[0].name)
				result["receiving_doc"] = doc
			except:
				pass

	# ---------------------------------------------------------
	# MARK BUCKET SHELVED (NO RETURNS)
	# ---------------------------------------------------------
	def mark_bucket_as_shelved(bucket_id, receiving_doc, result):
		result["shelved_info"] = None

		if receiving_doc:
			try:
				# custom_shelved_at_kapkolia was removed from Stock Entry Detail in the
				# new Stock Entry build; only set it if the column still exists so this
				# never fails on the submitted receiving entry.
				if (
					frappe.db.exists(
						"Custom Field",
						{"dt": "Stock Entry Detail", "fieldname": "custom_shelved_at_kapkolia"},
					)
					and receiving_doc.items
				):
					item = receiving_doc.items[0]
					item.custom_shelved_at_kapkolia = 1
					receiving_doc.save(ignore_permissions=True)
					result["shelved_info"] = {"stock_entry": receiving_doc.name, "shelved": True}
			except:
				result["shelved_info"] = None

	# ---------------------------------------------------------
	# UPDATE OPL TRANSIT STATUS (NO RETURNS)
	# ---------------------------------------------------------
	def update_transit_status(bucket_id, shelf_id, result, farm=None):
		# Once a transfer bucket is shelved it has left the transfer pipeline, so
		# clear EVERY transfer flag (in_transit / awaiting_transfer / loaded_in_trolley)
		# and mark it shelved. Leaving any of these set keeps the bucket "awaiting
		# transfer" and blocks the OPL from ever submitting. Handles all transfer
		# entry paths (in-transit AND offline load-to-trolley), not just in_transit.
		# Local (non-transfer) rows carry no flag, so they're left untouched.
		result["transit_updated"] = False

		if not frappe.get_meta("Pick List Item").get_field("bucket"):
			return
		# only rows still in the transfer pipeline change; the bucket id's older rows (ids are reused) are not loaded
		rows = frappe.db.sql(
			"""SELECT name, parent FROM `tabPick List Item`
			WHERE bucket = %s AND parenttype = 'Order Pick List' AND docstatus < 2
			  AND parent NOT LIKE %s
			  AND (IFNULL(in_transit, 0) = 1 OR IFNULL(awaiting_transfer, 0) = 1 OR IFNULL(loaded_in_trolley, 0) = 1)""",
			(bucket_id, "%~released"),
			as_dict=True,
		)
		from upande_packhouse.roses_warehouse_map import source_warehouse_for_farm

		hub = _transfer_hub()
		# Older sites may not have the field yet (it ships with upande_packhouse).
		tracks_origin = bool(frappe.get_meta("Pick List Item").get_field("origin_warehouse"))
		updated_opls = []
		for r in rows:
			opl_doc = frappe.get_doc("Order Pick List", r.parent)
			if opl_doc.docstatus == 2:
				continue
			# Only shelving at the sales farm ends a transfer. Re-shelving at the remote
			# farm keeps the row awaiting transfer, on its remote shelf.
			# The order's sales farm (Remote Transfer Sales Farms): where its buckets go.
			sales_farm = _opl_hub(opl_doc.name) or opl_doc.get("farm") or hub
			if farm and sales_farm and farm.lower() != sales_farm.lower():
				result["transfer_pending"] = sales_farm
				continue
			changed = False
			for row in opl_doc.table_ytkc:
				if row.name == r.name:
					is_transfer = (
						(row.in_transit or 0) == 1
						or (row.awaiting_transfer or 0) == 1
						or (row.loaded_in_trolley or 0) == 1
					)
					if is_transfer:
						flags = {
							"in_transit": 0,
							"awaiting_transfer": 0,
							"loaded_in_trolley": 0,
							"shelved": 1,
							"shelf": shelf_id,
						}
						# Arrived: issuing now draws the stems from the sales farm's own
						# store, so that becomes the source -- and only now. Until here it
						# stayed on the bucket's farm. The origin is kept for good.
						arrived_wh = source_warehouse_for_farm(sales_farm) if sales_farm else None
						if tracks_origin:
							flags["origin_warehouse"] = row.get("origin_warehouse") or row.source_warehouse
						if arrived_wh:
							flags["source_warehouse"] = arrived_wh
						if opl_doc.docstatus == 1:
							# A submitted OPL can't be saved: set the row directly.
							frappe.db.set_value("Pick List Item", row.name, flags)
							updated_opls.append(r.parent)
						else:
							row.update(flags)
							changed = True
					break
			if changed:
				opl_doc.save(ignore_permissions=True)
				updated_opls.append(r.parent)

		if updated_opls:
			result["transit_updated"] = True
			result["transit_opl"] = updated_opls[0]

	# ─────────────────────────────────────────────────────
	# NEW: UPDATE BUCKET ALLOCATION STATUS TRANSIT FLAGS
	# ─────────────────────────────────────────────────────
	def update_bas_transit_status(bucket_id, variety, farm, shelf_id, result):
		"""
		Clear in_transit flag and update farm/shelf location in Bucket Allocation Status.
		Recalculate available_quantity to make balance available for allocation.
		"""
		result["bas_updated"] = False
		result["bas_available_qty"] = 0

		try:
			bas_name = frappe.db.get_value(
				"Bucket Allocation Status", {"bucket_id": bucket_id, "item_code": variety}, "name"
			)

			if bas_name:
				bas_doc = frappe.get_doc("Bucket Allocation Status", bas_name)

				# Only update if it was marked in_transit
				if bas_doc.in_transit == 1:
					bas_doc.in_transit = 0
					bas_doc.shelf_farm = farm
					bas_doc.shelf_location = shelf_id

					# Recalculate available quantity
					bas_doc.available_quantity = bas_doc.total_quantity - bas_doc.allocated_quantity

					bas_doc.save(ignore_permissions=True)
					frappe.db.commit()
					frappe.flags.shelving_committed = True

					result["bas_updated"] = True
					result["bas_available_qty"] = bas_doc.available_quantity
		except Exception as e:
			frappe.log_error("BAS Transit Update Failed", str(e))

	# ─────────────────────────────────────────────────────
	# NEW: CHECK IF OPL CAN BE AUTO-SUBMITTED
	# ─────────────────────────────────────────────────────
	def check_and_submit_opl(bucket_id, result):
		"""
		Check if OPL(s) referencing this bucket can now be submitted.

		Delegates entirely to upande_packhouse's single central readiness
		check (sales_allocation._try_submit_opl_if_complete /
		opl_submit_blockers) instead of a separate, weaker "are the transfer
		rows shelved" loop that used to live here. That loop started
		`all_ready = True` and only ever flipped it to False for rows already
		flagged as a transfer -- an OPL with no transfer rows at all (or one
		whose transfer rows just got shelved) would submit the instant this
		ran, regardless of whether its required stems were actually fully
		allocated yet, or whether a mixed-box/bunch OPL's sibling colour-lines
		were still unallocated. The central helper checks stem coverage
		(against the GLOBAL confirmed-stems total, not scoped to one farm)
		and mix/bunch-group completeness in addition to transfer status, and
		Order Pick List's own before_submit re-enforces the same rules as a
		doctype-level backstop even if this call site were ever bypassed.
		"""
		result["opl_submitted"] = []

		try:
			if not frappe.get_meta("Pick List Item").get_field("bucket"):
				return

			from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
				_try_submit_opl_if_complete,
			)

			# Find OPL(s) that reference this bucket
			opl_rows = frappe.db.sql(
				"""
                SELECT DISTINCT parent
                FROM `tabPick List Item`
                WHERE bucket = %s AND parent NOT LIKE '%%~released'
            """,
				bucket_id,
				as_dict=True,
			)

			for row in opl_rows:
				opl_name = row.parent
				# Skip (don't re-report) an OPL that was already submitted
				# before this bucket-shelve event -- _try_submit_opl_if_complete
				# would still return True for it (idempotent), but only a
				# freshly-submitted-just-now OPL belongs in this response.
				if frappe.db.get_value("Order Pick List", opl_name, "docstatus") == 1:
					continue
				if not _try_submit_opl_if_complete(opl_name):
					continue

				frappe.db.commit()
				frappe.flags.shelving_committed = True
				result["opl_submitted"].append(opl_name)
				frappe.log_error(
					title="OPL Auto-Submitted",
					message=f"OPL {opl_name} auto-submitted after bucket {bucket_id} shelved. "
					f"All items now ready for packing.",
				)

		except Exception as e:
			frappe.log_error("OPL Auto-Submit Check Failed", str(e))

	# ---------------------------------------------------------
	# MAIN EXECUTION BLOCK
	# ---------------------------------------------------------
	try:
		data = frappe.request.get_json()
		result = {}

		validation(data, result)

		# VALIDATION FAILED → respond
		if not result.get("passed"):
			frappe.response["data"] = {
				"status": "failed",
				"reason": result.get("reason"),
				"message": result.get("message"),
				"payload": {
					"shelf_id": data.get("shelf_id"),
					"bucket_id": data.get("bucket_id"),
					"shelf_items": result.get("shelf_items") or [],
				},
			}
		else:
			bucket_id = data.get("bucket_id")
			shelf_id = data.get("shelf_id")
			farm = data.get("farm")

			# FETCH RECEIVING
			fetch_latest_receiving(bucket_id, result)
			receiving_doc = result.get("receiving_doc")
			if not receiving_doc and _receive_from_harvest(bucket_id):
				# harvested but never received: received now (into its harvest farm's cold store), then shelved
				frappe.flags.shelving_committed = True
				result["received_on_shelving"] = True
				fetch_latest_receiving(bucket_id, result)
				receiving_doc = result.get("receiving_doc")

			mismatch = result.get("transfer_mismatch")
			if not receiving_doc and mismatch:
				# On a transfer, but no receiving of what the transfer carries:
				# shelving it would record (and move the stock of) the wrong flowers.
				frappe.response["data"] = {
					"status": "failed",
					"reason": "transfer_mismatch",
					"message": (
						f"{bucket_id} is on its way as {mismatch['item_code']} {mismatch['stem_length']} "
						f"from {mismatch['farm']} ({mismatch['opl']}), but it has no receiving for that — "
						f"its latest receiving is {mismatch['latest_item']} at {mismatch['latest_farm']}. "
						f"Receive it at {mismatch['farm']} first, or replace it on the order."
					),
					"payload": {"bucket_id": bucket_id, "transfer": mismatch},
				}
			elif not receiving_doc:
				frappe.log_error(
					"Receiving Entry Not Found",
					f"No Receiving or Late Receipt entry found for bucket {bucket_id}. Data: {data}",
				)
				frappe.response["data"] = {
					"status": "failed",
					"reason": "not_received",
					"message": "This bucket has no Receiving or Late Receipt entry.",
					"payload": {"bucket_id": bucket_id},
				}
			else:
				# ─────────────────────────────────────────────────────────────
				# VALIDATIONS: prevent stale / old-cycle receiving data
				# ─────────────────────────────────────────────────────────────
				today_date = frappe.utils.getdate(frappe.utils.today())
				recv_date = frappe.utils.getdate(receiving_doc.posting_date)

				# 1. Harvest-to-Receiving gap must be ≤ 1 day
				harvest_entry = frappe.get_all(
					"Stock Entry",
					filters={
						"stock_entry_type": "Harvesting",
						"custom_bucket_id": bucket_id,
						"posting_date": recv_date,
						"docstatus": 1,
					},
					fields=["name", "posting_date"],
					order_by="creation desc",
					limit=1,
				)

				if not harvest_entry:
					harvest_entry = frappe.get_all(
						"Stock Entry",
						filters={
							"stock_entry_type": "Harvesting",
							"custom_bucket_id": bucket_id,
							"posting_date": frappe.utils.add_days(recv_date, -1),
							"docstatus": 1,
						},
						fields=["name", "posting_date"],
						order_by="creation desc",
						limit=1,
					)

				if not harvest_entry:
					frappe.log_error(
						"Harvesting Entry Not Found Validation Failed",
						f"No harvesting entry found for bucket {bucket_id} "
						f"on or before receiving date {recv_date}. Data: {data}",
					)
					frappe.response["data"] = {
						"status": "failed",
						"reason": "no_matching_harvest",
						"message": f"No harvesting entry found for bucket {bucket_id} "
						f"within 1 day of receiving date ({recv_date}).",
						"payload": {"bucket_id": bucket_id, "received_on": str(recv_date)},
					}
				else:
					harvest_date = frappe.utils.getdate(harvest_entry[0].posting_date)
					harvest_to_recv_days = (recv_date - harvest_date).days

					if harvest_to_recv_days > 1:
						frappe.log_error(
							"Harvest-to-Receiving Gap Validation Failed",
							f"Bucket {bucket_id} harvested on {harvest_date}, "
							f"received on {recv_date} ({harvest_to_recv_days} days gap). Data: {data}",
						)
						frappe.response["data"] = {
							"status": "failed",
							"reason": "harvest_receiving_gap_too_large",
							"message": f"Bucket harvested on {harvest_date} but received on {recv_date} "
							f"({harvest_to_recv_days} days apart). Maximum allowed gap is 1 day.",
							"payload": {
								"bucket_id": bucket_id,
								"harvested_on": str(harvest_date),
								"received_on": str(recv_date),
								"gap_days": harvest_to_recv_days,
							},
						}
					else:
						# 2. Staleness check
						days_since_receiving = (today_date - recv_date).days
						origin_farm = receiving_doc.farm or farm
						max_allowed_days = 50 if origin_farm and origin_farm.lower() == "kapkolia" else 40

						if days_since_receiving > max_allowed_days:
							frappe.log_error(
								"Stale Receiving Date Validation Failed",
								f"Bucket {bucket_id} received on {recv_date} "
								f"({days_since_receiving} days ago). "
								f"Origin farm: {origin_farm}, max allowed: {max_allowed_days} days. Data: {data}",
							)
							frappe.response["data"] = {
								"status": "failed",
								"reason": "stale_receiving_date",
								"message": f"Cannot shelf bucket — received on {recv_date} "
								f"({days_since_receiving} days ago). "
								f"Maximum allowed for {origin_farm} is {max_allowed_days} day(s).",
								"payload": {
									"bucket_id": bucket_id,
									"origin_farm": origin_farm,
									"received_on": str(recv_date),
									"days_since_receiving": days_since_receiving,
									"max_allowed_days": max_allowed_days,
								},
							}
						else:
							# 3. Max shelving age (Production Settings) -- distinct
							# from the staleness check above: that one bounds days
							# since RECEIVING (fixed 40/50-day cap, meant for normal
							# operation); this one bounds days since HARVEST via a
							# configurable cap, introduced 2026-09-10 specifically to
							# keep pre-fix (contaminated) buckets off the shelf while
							# the 2026-09-09 journey/receiving fixes bed in. Blank or
							# 0 means no cap -- distinct reason/message so the two
							# checks are never confused with each other in the field.
							max_shelving_age = frappe.db.get_single_value(
								"Production Settings", "max_shelving_age"
							)
							harvest_age_days = (today_date - harvest_date).days

							if max_shelving_age and harvest_age_days > max_shelving_age:
								frappe.log_error(
									"Max Shelving Age Validation Failed",
									f"Bucket {bucket_id} harvested on {harvest_date} "
									f"({harvest_age_days} days ago). "
									f"Max shelving age: {max_shelving_age} day(s). Data: {data}",
								)
								frappe.response["data"] = {
									"status": "failed",
									"reason": "harvest_too_old",
									"message": f"Cannot shelf bucket — harvested on {harvest_date} "
									f"({harvest_age_days} days ago), over the maximum shelving "
									f"age of {max_shelving_age} day(s).",
									"payload": {
										"bucket_id": bucket_id,
										"harvested_on": str(harvest_date),
										"harvest_age_days": harvest_age_days,
										"max_shelving_age": max_shelving_age,
									},
								}
								return

							# What is still in the bucket: each variety at each length it was
							# received at, less what left it since (issued, discarded, rejected)
							from upande_packhouse import shelving_fill

							fill = [
								r
								for r in shelving_fill.fill_rows(bucket_id, receiving_doc)
								if r["qty"] > shelving_fill.TOLERANCE
							]
							if not fill:
								frappe.response["data"] = {
									"status": "failed",
									"reason": "nothing_left",
									"message": shelving_fill.nothing_left_message(bucket_id, receiving_doc),
									"payload": {"bucket_id": bucket_id, "shelf_id": shelf_id},
								}
								return

							# ─────────────────────────────────────────────────────
							# ALL CHECKS PASSED → proceed with shelving
							# ─────────────────────────────────────────────────────

							# ---------------------------------------------------------
							# CHECK IF BUCKET WAS IN TRANSIT → update OPL
							# ---------------------------------------------------------
							# At the hub, a bucket whose truck load never reached the server
							# goes on the trip that planned it first (same as shelveBucket).
							try:
								from upande_packhouse.api import transfer_control as tc

								result["load_recorded_on_arrival"] = tc.record_planned_load_on_arrival(
									bucket_id, farm
								)
							except Exception:
								frappe.log_error(
									"Record planned load on arrival failed", frappe.get_traceback()
								)
							update_transit_status(bucket_id, shelf_id, result, farm)
							# Shelved at a third farm on its way to the sales farm (the truck dropped it
							# there): it waits there now, off the truck, for a trip on.
							if result.get("transfer_pending"):
								from upande_packhouse.api.remote_transfer.third_farm import (
									wait_at_third_farm,
								)

								result["waiting_at"] = wait_at_third_farm(bucket_id, farm, shelf_id)

							# ---------------------------------------------------------
							# SHELVING LOGIC
							# ---------------------------------------------------------
							recv_item = receiving_doc.items[0]
							qty = recv_item.qty
							variety = recv_item.item_code
							origin_greenhouse = recv_item.s_warehouse
							warehouse = recv_item.t_warehouse

							# ---------------------------------------------------------
							# STEM LENGTH FALLBACK LOGIC
							# ---------------------------------------------------------
							stem_length = None

							# A — Grading
							grading = frappe.get_all(
								"Stock Entry",
								filters={
									"stock_entry_type": "Grading",
									"custom_bucket_id": bucket_id,
									"docstatus": 1,
								},
								fields=["name", "custom_stem_length"],
								order_by="creation desc",
								limit=1,
							)

							if grading and grading[0].custom_stem_length:
								stem_length = grading[0].custom_stem_length

							# B — Harvesting
							if not stem_length:
								harvesting = frappe.get_all(
									"Stock Entry",
									filters={
										"stock_entry_type": "Harvesting",
										"custom_bucket_id": bucket_id,
										"docstatus": 1,
									},
									fields=["name", "custom_stem_length"],
									order_by="creation desc",
									limit=1,
								)

								if harvesting and harvesting[0].custom_stem_length:
									stem_length = harvesting[0].custom_stem_length

							# C — Receiving fallback
							if not stem_length:
								stem_length = receiving_doc.custom_stem_length

							# ---------------------------------------------------------
							shelf_doc = result.get("shelf_doc")
							# Only a new shelf takes the farm; an existing one keeps its own.
							if not shelf_doc.farm:
								shelf_doc.farm = farm

							# A bucket can be RECEIVED at one farm's coldstore but
							# SHELVED at a different one (physically carried there --
							# e.g. a satellite farm's harvest consolidated onto
							# Kapkolia's sales shelf). The Shelf Item's warehouse must
							# reflect where the stock actually is NOW (this shelf's own
							# farm), or allocation keeps reading a warehouse the stems
							# have already left.
							#
							# Posts the ARRIVAL hop(s) of the real `SO Warehouse Mapping`
							# route (upande_packhouse.stock_movement) -- the same
							# ledger-aware, multi-hop engine allocation's
							# move_allocation_to_sold already uses for the terminal
							# (sale) hop. stock_movement.post_arrival stops BEFORE that
							# terminal hop (shelving is an arrival, not a sale) and is
							# safe to call every time: each leg is skipped once this
							# bucket's own ledger balance in that warehouse is zero, so
							# re-shelving-adjacent calls never double-move stock. This
							# replaces an earlier, simpler farm-keyed "Farm Transfer"
							# mechanism (roses_warehouse_map.transfer_to_farm_warehouse)
							# that overlapped with this engine instead of using it.
							from upande_packhouse import stock_movement

							business_unit = data.get("business_unit") or "Roses"
							at_arrival = False
							from upande_quality import grade_b

							for fr in fill:
								fr["stem_length"] = fr["stem_length"] or stem_length
								arrival = stock_movement.post_arrival(
									bucket_id=bucket_id,
									item_code=fr["item_code"],
									qty=fr["qty"],
									# a Grade B bucket's stems are in its farm's Grade B warehouse, an accepted one's in
									# the cold store it was accepted into
									source_warehouse=grade_b.current_warehouse(bucket_id, fr["item_code"])
									or _accepted_into(bucket_id, fr["item_code"], receiving_doc.creation)
									or fr["t_warehouse"],
									business_unit=business_unit,
									farm=farm,
									stem_length=fr["stem_length"],
								)
								fr["warehouse"] = arrival["warehouse"]
								at_arrival = at_arrival or arrival.get("at_arrival", False)

							# Arrived at the sales farm: allocation left this remote bucket's
							# sale for now (its stems were still at the farm) — post it. Every
							# time it lands here, not only when a draft OPL row flipped: a
							# submitted OPL, a retry after a failed post or a row without
							# transfer flags must still get its sale (it is idempotent).
							if at_arrival:
								# Shelving at the hub has started: its truck has arrived.
								from upande_packhouse.api.remote_transfer.transfer_scheduling import (
									auto_arrive_for_bucket,
								)

								auto_arrive_for_bucket(bucket_id)
								try:
									result["sale_on_arrival"] = stock_movement.post_sale_on_arrival(
										bucket_id, business_unit
									)
								except Exception:
									frappe.log_error(
										"Shelving: sale on arrival failed for " + str(bucket_id),
										frappe.get_traceback(),
									)

							# Add bucket to shelf: one row per variety and length still in it
							total_qty = 0
							new_items = []
							for fr in fill:
								new_item = shelf_doc.append("items", {})
								new_item.bucket_id = bucket_id
								new_item.variety = fr["item_code"]
								new_item.date_added = frappe.utils.now_datetime()
								new_item.stem_length = fr["stem_length"]
								new_item.stem_qty = fr["qty"]
								new_item.greenhouse = fr["s_warehouse"]
								new_item.warehouse = fr["warehouse"]
								new_item.cut_stage = receiving_doc.custom_cut_stage
								new_item.harvest_date = harvest_date
								new_item.receiving_date = recv_date
								new_item.farm = farm
								new_item.harvester = receiving_doc.custom_harvester
								new_item.graded_by = receiving_doc.custom_graded_by
								new_item.grading_date = receiving_doc.custom_grading_date
								total_qty += fr["qty"]
								new_items.append(new_item)
							qty = total_qty

							shelf_doc.save()

							# Shelving Log: one "Shelved" row per Shelf Item row just created.
							for new_item in new_items:
								_write_shelved_log(new_item, shelf_id, farm)

							# Mark bucket as shelved in receiving entry
							mark_bucket_as_shelved(bucket_id, receiving_doc, result)

							# ─────────────────────────────────────────────────────
							# SKIPPED TRANSFER SELF-HEAL
							# The load-to-truck sync failed, so the bucket is still on
							# its remote origin shelf. It has now physically arrived and
							# been shelved here, so remove the stale remote Shelf Item(s)
							# and record a Skipped Transfer anomaly. update_transit_status()
							# above already moved the OPL row to this shelf + cleared the
							# transfer flags, so the order no longer fails on a skipped step.
							# ─────────────────────────────────────────────────────
							stale_shelves = result.get("stale_transfer_shelves") or []
							if stale_shelves:
								removed_from = []
								for shi in stale_shelves:
									try:
										old_shelf = shi.get("parent")
										frappe.delete_doc(
											"Shelf Item", shi.get("name"), force=1, ignore_permissions=True
										)
										removed_from.append(old_shelf)
										frappe.db.set_value(
											"Shelf", old_shelf, "modified", frappe.utils.now()
										)
									except Exception:
										pass
								try:
									prev_shelf = removed_from[0] if removed_from else None
									opl_ref = result.get("transit_opl")
									frappe.get_doc(
										{
											"doctype": "Bucket Reuse Anomaly",
											"bucket_id": bucket_id,
											"skipped_step": "Skipped Transfer",
											"detected_on": frappe.utils.now(),
											"farm": farm,
											"greenhouse": origin_greenhouse,
											"variety": variety,
											"stems": qty,
											"previous_shelf": prev_shelf,
											"discard_request": None,
										}
									).insert(ignore_permissions=True)
								except Exception:
									frappe.log_error("Skipped Transfer anomaly log failed", "anomaly")
								result["skipped_transfer"] = {"removed_from": removed_from}
								from upande_packhouse.api import transfer_control as tc

								for old in removed_from:
									tc.log_transfer_event(
										bucket_id,
										"Removed from wrong shelf",
										opl=result.get("transit_opl"),
										farm=farm,
										shelf=old,
										details="Taken off {0} when shelved at {1} on {2}".format(
											old, farm, shelf_id
										),
									)

							# ─────────────────────────────────────────────────────
							# NEW: UPDATE BUCKET ALLOCATION STATUS
							# ─────────────────────────────────────────────────────
							update_bas_transit_status(bucket_id, variety, farm, shelf_id, result)

							# ─────────────────────────────────────────────────────
							# NEW: CHECK IF OPL CAN BE AUTO-SUBMITTED
							# ─────────────────────────────────────────────────────
							check_and_submit_opl(bucket_id, result)

							# The truck's trip ticks the bucket off and ends once all it carried
							# is shelved -- now, not at the next scheduler pass (as shelveBucket).
							try:
								from upande_packhouse.api.transfer_control import (
									auto_receive_trucks_for_bucket,
								)

								result["trips_received"] = auto_receive_trucks_for_bucket(bucket_id)
							except Exception:
								frappe.log_error(
									"Auto-receive trip on shelving failed", frappe.get_traceback()
								)

							# Traceability: where this shelving left the transfer.
							try:
								from upande_packhouse.api import transfer_control as tc

								opls = tc.open_transfer_opls(bucket_id)
								if result.get("transit_updated"):
									tc.log_transfer_event(
										bucket_id,
										"Shelved at sales farm",
										opl=result.get("transit_opl"),
										farm=farm,
										shelf=shelf_id,
										details="Arrived — transfer ended",
									)
								elif opls and not at_arrival:
									tc.log_transfer_event(
										bucket_id,
										"Shelved at remote farm",
										opl=opls[0],
										farm=farm,
										shelf=shelf_id,
										details="Shelved at {0} — not an arrival; the transfer continues".format(
											farm
										),
									)
							except Exception:
								frappe.log_error(
									"Shelving: transfer event not logged", frappe.get_traceback()
								)

							# A bucket reported missing has turned up here: close its open replacement records as
							# Found (only reports on these flowers -- made after their receiving)
							try:
								from upande_packhouse.api.bucket_replacement import mark_found

								result["replacements_found"] = mark_found(
									bucket_id, shelf_id, data.get("farm"), since=receiving_doc.creation
								)
							except Exception:
								frappe.log_error("Mark replaced bucket found failed", frappe.get_traceback())

							# Build response message
							msg = f"Bucket {bucket_id} shelved successfully with {qty} stems."
							if result.get("shelved_info"):
								msg += f" Updated receiving entry: {result['shelved_info']['stock_entry']}."
							if result.get("transit_updated"):
								msg += f" Transit status updated on {result['transit_opl']}."
							if result.get("skipped_transfer"):
								removed_list = result["skipped_transfer"].get("removed_from") or []
								msg += (
									f" Skipped transfer recovered — removed from {', '.join(removed_list)}."
								)
							if result.get("bas_updated"):
								msg += f" BAS cleared: {result['bas_available_qty']} stems now available."
							if result.get("opl_submitted"):
								msg += f" Auto-submitted OPLs: {', '.join(result['opl_submitted'])}."

							frappe.response["data"] = {
								"status": "success",
								"message": msg,
								"payload": {
									"shelf_id": shelf_id,
									"bucket_id": bucket_id,
									"stems": qty,
									"stem_length": stem_length,
									"transit_updated": result.get("transit_updated", False),
									"bas_updated": result.get("bas_updated", False),
									"bas_available_qty": result.get("bas_available_qty", 0),
									"opl_submitted": result.get("opl_submitted", []),
									"skipped_transfer": result.get("skipped_transfer", None),
									"received_on_shelving": result.get("received_on_shelving", False),
								},
							}

							frappe.db.commit()

	except Exception as e:
		# Undo the half-done shelving (cleared transfer flags, posted legs) so a rescan
		# starts clean instead of finding the flags gone and never posting the sale.
		frappe.db.rollback()
		lost_lock = isinstance(e, (frappe.QueryDeadlockError, frappe.QueryTimeoutError))
		if lost_lock and not last_try and not frappe.flags.shelving_committed:
			raise _ShelvingDeadlock from e
		frappe.log_error("Unexpected error", e)
		frappe.response["data"] = {
			"status": "error",
			"reason": "unknown_error",
			"message": f"An unexpected error occurred: {e!s}",
		}


@frappe.whitelist()
def deleteSavedTrolleys():
	# v16: Pick List Item / Order Pick List fields are bare (bucket, trolley_id,
	# loaded_in_trolley, in_transit, transit_truck, shelf, …) — the v15 custom_*
	# names don't exist here. The OPL's pick table is `table_ytkc`, not `locations`.
	# Frappe Server Script (Type: API), api_method = deleteSavedTrolleys
	# Undo a SAVED trolley: its buckets go back exactly as before the scan
	# (transfer_scheduling.back_to_farm_shelf) -- off the trolley, back on their
	# farm shelf, and waiting for transfer again unless the order delivers today
	# or earlier (then on the shelf only).
	# Only acts on rows not yet on a truck (not in_transit, no transfer truck);
	# loaded ones are skipped and reported back.
	#
	# Matching is Pick List Item-FIRST (by trolley_id), because saved
	# trolleys live on OPLs of EITHER docstatus (draft AND submitted) — an earlier
	# version scoped to draft OPLs only and matched 0 rows for submitted-OPL
	# trolleys. Farm is used only as a cross-farm safety check via the parent OPL.
	#
	# Payload (form params): trolley_ids = "T1|~|T2", farm = "Karen", dry_run = "1" (optional)
	# safe_exec: no def/import/+=/.append/parse_json/sql.

	frappe.response["message"] = {"status": "error", "message": "Script failed"}

	try:
		ids_raw = frappe.form_dict.get("trolley_ids") or ""
		farm = frappe.form_dict.get("farm") or ""
		dry_run = (frappe.form_dict.get("dry_run") or "") == "1"

		trolley_ids = []
		parts = ids_raw.split("|~|")
		p = 0
		while p < len(parts):
			v = parts[p].strip()
			if v != "":
				trolley_ids = trolley_ids + [v]
			p = p + 1

		if len(trolley_ids) == 0:
			frappe.response["message"] = {"status": "error", "message": "No trolley ids supplied."}
		else:
			rows = frappe.get_all(
				"Pick List Item",
				filters=[["trolley_id", "in", trolley_ids]],
				fields=[
					"name",
					"parent",
					"bucket",
					"farm",
					"source_warehouse",
					"trolley_id",
					"in_transit",
					"transit_truck",
				],
			)
			# Rows already loaded on a transfer truck stay with it (and its trip): a reused
			# trolley id still carries them. transit_truck alone is no proof: allocation
			# pre-fills it with the order's delivery label ("SIM Truck").
			transfer_trucks = set(
				frappe.get_all("Vehicle", filters={"custom_dispatch_truck": ["!=", 1]}, pluck="name")
			)

			# Resolve parent OPL farms once (small set) for the cross-farm safety check.
			parents = {}
			i = 0
			while i < len(rows):
				parents[rows[i].parent] = 1
				i = i + 1
			pnames = []
			for k in parents:
				pnames = pnames + [k]
			farm_by_parent = {}
			if len(pnames) > 0:
				opls = frappe.get_all(
					"Order Pick List", filters=[["name", "in", pnames]], fields=["name", "farm"]
				)
				j = 0
				while j < len(opls):
					farm_by_parent[opls[j].name] = opls[j].farm
					j = j + 1

			cleared_count = 0
			skipped = {}
			skipped_farm = {}
			undo = {}  # (opl, UPPER(bucket)) -> its rows on the deleted trolleys
			m = 0
			while m < len(rows):
				r = rows[m]
				row_farm = farm_by_parent.get(r.parent, "")
				if farm != "" and row_farm != farm:
					skipped_farm[r.trolley_id] = 1
				elif r.in_transit == 1 or (r.transit_truck and r.transit_truck in transfer_trucks):
					skipped[r.trolley_id] = 1
				else:
					undo.setdefault((r.parent, (r.bucket or r.name).upper()), []).append(r)
					cleared_count = cleared_count + 1
				m = m + 1

			reshelved = []
			if not dry_run:
				reshelved = _undo_trolley_rows(undo)

			skipped_loaded = []
			for k2 in skipped:
				skipped_loaded = skipped_loaded + [k2]
			skipped_other_farm = []
			for k3 in skipped_farm:
				skipped_other_farm = skipped_other_farm + [k3]

			frappe.response["message"] = {
				"status": "success",
				"dry_run": dry_run,
				"cleared_count": cleared_count,
				"matched_rows": len(rows),
				"skipped_loaded": skipped_loaded,
				"skipped_other_farm": skipped_other_farm,
				"reshelved": reshelved,
			}

	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e)}


def _undo_trolley_rows(undo):
	"""deleteSavedTrolleys: put each bucket of the deleted trolleys back as it was before
	its scan (transfer_scheduling.back_to_farm_shelf, due rule of today). `undo`:
	{(opl, UPPER(bucket)): pick rows on the trolley}. A row it does not reach (shelved
	since, no bucket) only loses its trolley id. One bucket at a time: a failure leaves
	that bucket as it was and the rest go on. Returns [{bucket, opl, shelf, awaiting}]."""
	from upande_packhouse.api import transfer_control as tc

	out = []
	for (opl, _bkt), rows in undo.items():
		r = rows[0]
		frappe.db.savepoint("undo_trolley")
		try:
			back = (
				tc.back_to_farm_shelf(r.bucket, opl, _row_farm(r))
				if r.bucket
				else {"shelf": None, "carried": False, "due": ""}
			)
			for x in rows:
				if frappe.db.get_value("Pick List Item", x.name, "trolley_id"):
					frappe.db.set_value(
						"Pick List Item",
						x.name,
						{"trolley_id": "", "loaded_in_trolley": 0},
						update_modified=True,
					)
			if r.bucket:
				tc.log_transfer_event(
					r.bucket,
					"Back to awaiting transfer" if back.get("carried") else "Back on farm shelf",
					opl=opl,
					farm=_row_farm(r),
					shelf=back.get("shelf"),
					details="Trolley {0} deleted{1}{2}".format(
						r.trolley_id,
						"; back on shelf {0}".format(back["shelf"]) if back.get("shelf") else "",
						""
						if back.get("carried")
						else "; not carried over: order due {0}".format(back.get("due")),
					),
				)
			out.append(
				{
					"bucket": r.bucket,
					"opl": opl,
					"shelf": back.get("shelf"),
					"awaiting": 1 if back.get("carried") else 0,
				}
			)
		except Exception:
			frappe.db.rollback(save_point="undo_trolley")
			frappe.log_error(
				"deleteSavedTrolleys: undo failed for " + str(r.bucket or r.name), frappe.get_traceback()
			)
	return out


def _farm_pick_rows(farm, filters, starts_with=False, **kwargs):
	"""Pick List Items from `farm`: the row's own `farm` (the bucket's shelf farm, set at
	allocation) decides. The warehouse name is only a fallback for rows without one —
	remote farms can receive into the hub's cold store, so "<Farm> Receiving Cold Store"
	does not say where a bucket is."""
	like = (farm + "%") if starts_with else ("%" + farm + "%")
	own = frappe.get_all("Pick List Item", filters=dict(filters, farm=farm), **kwargs)
	legacy = frappe.get_all(
		"Pick List Item",
		filters=dict(filters, farm=["is", "not set"], source_warehouse=["like", like]),
		**kwargs,
	)
	rows = own + legacy
	if kwargs.get("pluck") and kwargs.get("distinct"):
		rows = list(dict.fromkeys(rows))
	return rows


def _shelf_sort_key(shelf):
	"""Shelves in natural order: letter prefix, then the number as a number, then the
	suffix (G2M < G3M < G10M, KPK-A2T < KPK-A12T); no shelf last."""
	s = (shelf or "").strip().upper()
	m = re.match(r"^(\D*)(\d+)(.*)$", s)
	if not m:
		return (0 if s else 1, s, -1, "")
	return (0, m.group(1), int(m.group(2)), m.group(3))


def _bucket_request_grouping():
	from upande_quality.upande_quality.doctype.production_settings.production_settings import (
		bucket_request_grouping,
	)

	return bucket_request_grouping()


def _quality_b_sql(alias="opl"):
	"""SQL true for a Quality B pick list: it is submitted when it is made, yet its remote buckets still wait
	at their farm for whichever truck collects them."""
	if not frappe.db.has_column("Order Pick List", "quality_b"):
		return "0"
	return "IFNULL(" + alias + ".quality_b, 0) = 1"


def _quality_b_opls(opls):
	"""The Quality B pick lists among `opls`."""
	opls = [o for o in (opls or []) if o]
	if not opls or not frappe.db.has_column("Order Pick List", "quality_b"):
		return set()
	return set(
		frappe.get_all("Order Pick List", filters={"name": ["in", opls], "quality_b": 1}, pluck="name")
	)


def _row_farm(r):
	"""The farm a pick row's bucket is at: the row's own farm (the shelf it was
	allocated from), else the first word of its warehouse. Reused bucket ids leave an
	old farm's store on the row, so the warehouse alone sent buckets to the wrong farm."""
	farm = (r.get("farm") or "").strip()
	if farm:
		return farm
	wh = r.get("origin_warehouse") or r.get("source_warehouse") or r.get("warehouse") or ""
	return wh.split(" ")[0]


def _farm_trip_opls(farm_name, opls, on_road=False):
	"""The OPLs among `opls` on an open trip planned to this farm (Draft or Scheduled,
	whatever its date): what the farm app shows. `on_road`: trips on their way to the
	hub (Dispatched) count too. An order whose bucket here is shared with an order on
	such a trip rides that trip with it (transfer_scheduling.shared_buckets)."""
	if not opls:
		return set()
	found = _farm_trip_opls_direct(farm_name, opls, on_road)
	rest = [o for o in opls if o not in found]
	if rest:
		found |= _riding_opls(farm_name, rest, on_road)
	return found


def _riding_opls(farm_name, opls, on_road=False):
	"""The OPLs among `opls` (on no trip themselves) whose bucket at this farm travels
	for another order on a trip planned to this farm: they ride that trip."""
	from upande_packhouse.api.transfer_control import shared_buckets

	groups = shared_buckets(
		frappe.db.sql_list(
			"""SELECT DISTINCT bucket FROM `tabPick List Item`
			WHERE parenttype = 'Order Pick List' AND parent IN %(o)s AND IFNULL(bucket, '') != ''
			AND IFNULL(shelved, 0) = 0
			AND (awaiting_transfer = 1 OR loaded_in_trolley = 1 OR in_transit = 1)""",
			{"o": tuple(opls)},
		)
	)
	mine = set(opls)
	groups = [
		g
		for (_b, f), g in groups.items()
		if f and (f == farm_name or f in farm_name or farm_name in f) and mine & set(g["opls"])
	]
	if not groups:
		return set()
	carried = _farm_trip_opls_direct(farm_name, list({g["lead"] for g in groups}), on_road)
	return {o for g in groups if g["lead"] in carried for o in g["opls"] if o in mine}


def _farm_trip_opls_direct(farm_name, opls, on_road=False):
	if not opls:
		return set()
	return set(
		frappe.db.sql_list(
			"""SELECT DISTINCT o.order_pick_list
			FROM `tabBucket Request Trip Order` o
			INNER JOIN `tabBucket Request Trip` t ON t.name = o.parent
			WHERE ( t.status IN ('Draft', 'Requested', 'Scheduled')
			        OR (%(road)s AND t.status = 'Dispatched') )
			  AND ( o.farm = %(farm)s OR %(farm)s LIKE CONCAT('%%', o.farm, '%%') )
			  AND ( t.trip_date >= %(since)s OR IFNULL(t.loaded_buckets, 0) > 0 )
			  AND o.order_pick_list IN %(opls)s""",
			{
				"farm": farm_name,
				"opls": tuple(opls),
				"road": 1 if on_road else 0,
				"since": _trip_from_date(),
			},
		)
	)


def _on_team_schedule(opls):
	"""The OPLs among `opls` on a team's Packhouse Schedule for their own packing day (the day before
	delivery): scheduled for packing, whether or not a truck is planned for their buckets yet. The farm
	prepares them -- onto a trolley -- before then. A schedule of another day does not count."""
	opls = [o for o in (opls or []) if o]
	if not opls:
		return set()
	return set(
		frappe.db.sql_list(
			"""SELECT DISTINCT pso.order_pick_list FROM `tabPackhouse Schedule Order` pso
			JOIN `tabPackhouse Schedule` ps ON ps.name = pso.parent
			JOIN `tabOrder Pick List` o ON o.name = pso.order_pick_list
			JOIN `tabSales Order` so ON so.name = o.sales_order
			WHERE pso.order_pick_list IN %(o)s
			  AND ps.schedule_date = DATE_SUB(so.delivery_date, INTERVAL 1 DAY)""",
			{"o": tuple(opls)},
		)
	)


def _unscheduled_rows(pli_names):
	"""The Pick List Item rows among `pli_names` that must not go on a trolley: a draft
	order on no truck trip to the row's farm yet (Not Scheduled in the app). An ASAP
	replacement always may."""
	pli_names = [n for n in (pli_names or []) if n]
	if not pli_names:
		return set()
	rows = frappe.db.sql(
		"""SELECT pli.name, pli.parent, pli.farm, pli.source_warehouse, pli.warehouse,
		       IFNULL(pli.transfer_priority, '') AS priority
		FROM `tabPick List Item` pli
		JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
		WHERE pli.name IN %(n)s AND opl.docstatus = 0""",
		{"n": tuple(pli_names)},
		as_dict=True,
	)
	by_farm = {}
	for r in rows:
		if r.priority != "ASAP":
			by_farm.setdefault(_row_farm(r), []).append(r)
	out = set()
	for farm, rs in by_farm.items():
		on_trip = _farm_trip_opls(farm, list({r.parent for r in rs}), on_road=True)
		out |= {r.name for r in rs if r.parent not in on_trip}
	# on a team's schedule, waiting for its truck: the farm may already put it on a trolley
	if out:
		ready = _on_team_schedule(list({r.parent for r in rows if r.name in out}))
		out = {r.name for r in rows if r.name in out and r.parent not in ready}
	return out


def _lead_rows(pli_names):
	"""{row: lead row} for the rows among `pli_names` of a bucket shared by several
	orders that travels for another order (its lead, transfer_scheduling.shared_buckets):
	scanning or loading such a row is checked as its lead's row -- one bucket, one trip."""
	pli_names = [n for n in (pli_names or []) if n]
	if not pli_names:
		return {}
	from upande_packhouse.api.transfer_control import shared_buckets, shared_group

	rows = frappe.db.sql(
		"""SELECT name, parent, bucket, farm, source_warehouse, warehouse
		FROM `tabPick List Item` WHERE name IN %(n)s AND IFNULL(bucket, '') != ''""",
		{"n": tuple(pli_names)},
		as_dict=True,
	)
	groups = shared_buckets({r.bucket for r in rows})
	out = {}
	for r in rows:
		g = shared_group(groups, r.bucket, _row_farm(r))
		if g and g["lead"] != r.parent and g["rows"].get(g["lead"]):
			out[r.name] = g["rows"][g["lead"]][0]
	return out


def _off_trip_rows(pli_names, trip):
	"""Rows among `pli_names` whose order is not on `trip` (the trip the farm app has
	open): {row: "KDG 076V Trip 2"} -- the trip(s) it is on instead, '' when none. An
	ASAP replacement follows whatever truck comes next, so it is never off-trip."""
	pli_names = [n for n in (pli_names or []) if n]
	if not pli_names or not trip or not frappe.db.exists("Bucket Request Trip", trip):
		return {}
	# (order, farm): an order collecting from two farms can ride a different trip from each.
	on_trip = {
		(o.order_pick_list, o.farm or "")
		for o in frappe.get_all(
			"Bucket Request Trip Order", filters={"parent": trip}, fields=["order_pick_list", "farm"]
		)
	}
	rows = frappe.db.sql(
		"""SELECT pli.name, pli.parent, pli.farm, pli.source_warehouse, pli.warehouse,
		       IFNULL(pli.transfer_priority, '') AS priority
		FROM `tabPick List Item` pli WHERE pli.name IN %(n)s""",
		{"n": tuple(pli_names)},
		as_dict=True,
	)
	out = {}
	for r in rows:
		if r.priority == "ASAP" or (r.parent, _row_farm(r)) in on_trip or (r.parent, "") in on_trip:
			continue
		others = frappe.db.sql(
			"""SELECT DISTINCT t.vehicle, t.run FROM `tabBucket Request Trip Order` o
			JOIN `tabBucket Request Trip` t ON t.name = o.parent
			WHERE o.order_pick_list = %(opl)s AND t.name != %(trip)s
			  AND t.status IN ('Draft', 'Requested', 'Scheduled', 'Dispatched')
			  AND (IFNULL(o.farm, '') = '' OR o.farm = %(farm)s)
			ORDER BY t.trip_date, t.run""",
			{"opl": r.parent, "trip": trip, "farm": _row_farm(r)},
			as_dict=True,
		)
		out[r.name] = ", ".join((t.vehicle or "") + (" Trip " + str(t.run) if t.run else "") for t in others)
	return out


def _earlier_run_first(pli_name, trip, cache):
	"""'KDG 076V Trip 1' when the order of this pick row (at its farm) rides an earlier run
	than `trip` that still has buckets waiting: the farm fills that run's share first
	(trip_bucket_shares). None when `trip` is the run to fill, or the row is already on a
	trolley (a re-scan)."""
	r = frappe.db.get_value(
		"Pick List Item",
		pli_name,
		["parent", "farm", "source_warehouse", "warehouse", "loaded_in_trolley", "transfer_priority"],
		as_dict=True,
	)
	if not r or int(r.loaded_in_trolley or 0) or (r.transfer_priority or "") == "ASAP":
		return None
	key = (r.parent, _row_farm(r))
	if key not in cache:
		from upande_packhouse.api.transfer_control import earlier_trip_with_room

		t = earlier_trip_with_room(key[0], key[1], trip)
		cache[key] = (((t.vehicle or "") + (" Trip " + str(t.run) if t.run else "")) or t.name) if t else None
	return cache[key]


@frappe.whitelist()
def fetchAllocatedBuckets():
	# Frappe Server Script (Type: API), api_method = fetchAllocatedBuckets
	# Buckets awaiting transfer for a farm, for the bucket-requests app.
	# Visibility is gated by STATE (awaiting_transfer=1, in_transit=0),
	# NOT by OPL creation date — a bucket allocated on a previous day is still
	# awaiting transfer until it is loaded/shelved, so it must remain downloadable.
	# Payload: { "farm": "<farm>", "opl_name": "<optional OPL>" }
	payload = frappe.request.get_json()
	if not payload or "farm" not in payload:
		frappe.response["error"] = "Farm is required in JSON payload"
		frappe.response["http_status_code"] = 400
	else:
		farm_name = payload["farm"]
		opl_name = payload.get("opl_name")  # Optional: filter by specific OPL

		# Delivery-date window: [tomorrow, the day after] -- the days trucks are planned
		# for. Overridable via payload from_date/to_date. A specific opl_name request
		# ignores the window.
		from_date = payload.get("from_date")
		to_date = payload.get("to_date")
		if not from_date:
			from_date = str(frappe.utils.add_days(frappe.utils.today(), 1))
		if not to_date:
			to_date = str(frappe.utils.add_days(frappe.utils.today(), 2))

		vehicles = frappe.get_all(
			"Vehicle",
			filters={"custom_dispatch_truck": ["!=", 1]},
			fields=["name"],
			pluck="name",
		)

		# ── Step 1: Pick List Item buckets awaiting transfer for this farm ─────────
		#    State (awaiting_transfer=1, not yet in transit) is the gate; buckets
		#    drop off automatically once transferred/shelved. No date filter.
		pli_filters = {
			"awaiting_transfer": 1,
			"in_transit": 0,
			# Issued already (e.g. issued offline at the packhouse): nothing left to send.
			"issued": 0,
			"bucket": ["!=", ""],
			"parenttype": "Order Pick List",
		}
		if opl_name:
			pli_filters["parent"] = opl_name

		# This farm's rows: its own farm on the row, or (no farm recorded) a warehouse
		# named for it -- the prefix, never a substring. Narrowed by _row_farm below.
		pick_list_items = frappe.get_all(
			"Pick List Item",
			filters=pli_filters,
			or_filters=[["farm", "=", farm_name], ["source_warehouse", "like", farm_name + " %"]],
			fields=[
				"name",
				"parent",
				"item_code",
				"item_name",
				"bucket",
				"shelf",
				"warehouse",
				"source_warehouse",
				"farm",
				"qty",
				"uom",
				"stem_length",
				"sales_order",
				"sales_order_item",
				# 'ASAP': a quality-issue replacement the packhouse is waiting on
				# (upande_packhouse.api.packing_quality) -- the app lists it first.
				"transfer_priority",
				# On a trolley already (any phone): the app counts it as added, not requested.
				"loaded_in_trolley",
				"creation",
			]
			+ (["loaded_on_truck"] if frappe.db.has_column("Pick List Item", "loaded_on_truck") else []),
		)
		pick_list_items = [it for it in pick_list_items if _row_farm(it) == farm_name]
		# Loaded on a truck is past the trolley: added, as Bucket Logistics counts it.
		for it in pick_list_items:
			if frappe.utils.cint(it.get("loaded_on_truck")):
				it["loaded_in_trolley"] = 1
		# A bucket harvested again since its stems were allocated no longer holds them.
		from upande_packhouse.api.transfer_control import stale_waiting_buckets

		stale = stale_waiting_buckets(
			[(it["bucket"], it["creation"]) for it in pick_list_items if not it.get("loaded_in_trolley")]
		)
		pick_list_items = [
			it
			for it in pick_list_items
			if it.get("loaded_in_trolley") or (it["bucket"], it["creation"]) not in stale
		]

		if not pick_list_items:
			frappe.response["message"] = "No remote buckets awaiting transfer found for farm: " + farm_name
			frappe.response["data"] = []
			frappe.response["vehicles"] = vehicles
			frappe.response["http_status_code"] = 200
		else:
			# ── Step 2: Parent OPL info for the matched buckets (docstatus 0/1) ────
			opl_names = list(set(item["parent"] for item in pick_list_items))
			opl_docs = frappe.get_all(
				"Order Pick List",
				filters={"name": ["in", opl_names], "docstatus": ["in", [0, 1]]},
				fields=[
					"name",
					"creation",
					"customer",
					"order_name",
					"sales_order",
					"docstatus",
				],
			)
			opl_map = {o["name"]: o for o in opl_docs}
			on_trip = None
			# v16 Order Pick List has no consignee/status columns: consignee comes from
			# the Sales Order, status from docstatus.
			opl_so_names = list(set(o["sales_order"] for o in opl_docs if o.get("sales_order")))
			so_consignee = {}
			if opl_so_names:
				for so_row in frappe.get_all(
					"Sales Order",
					filters={"name": ["in", opl_so_names]},
					fields=["name", "custom_consignee"],
				):
					so_consignee[so_row["name"]] = so_row.get("custom_consignee")

			# ── Delivery-date window: keep only OPLs whose Sales Order delivers in
			#    [from_date, to_date]. Skipped for a specific opl_name request. ──────
			if not opl_name:
				so_names = list(
					set((opl_map[n].get("sales_order")) for n in opl_map if opl_map[n].get("sales_order"))
				)
				in_window_so = {}
				if so_names:
					so_rows = frappe.get_all(
						"Sales Order",
						filters={
							"name": ["in", so_names],
							"delivery_date": ["between", [from_date, to_date]],
						},
						fields=["name"],
					)
					for sr in so_rows:
						in_window_so[sr["name"]] = 1
				# An OPL on a trip planned to this farm is sent whatever its delivery date:
				# the planner tops trucks up with later days' orders.
				on_trip = _farm_trip_opls(farm_name, list(opl_map))
				# Rebuild opl_map to only OPLs whose SO is in the delivery window, or on a trip.
				# An order delivering today or earlier is sent only while a trip still carries it.
				past_so = (
					set(
						frappe.get_all(
							"Sales Order",
							filters={"name": ["in", so_names], "delivery_date": ["<=", frappe.utils.today()]},
							pluck="name",
						)
					)
					if so_names
					else set()
				)
				# Past its delivery date (before today), a trip still at the farm takes no more
				# of an order (trip_numbers counts it 0, record_truck_load records no load of
				# it): sent only while some of its buckets here have moved (trolley / truck /
				# transit), so the farm finishes those and doesn't start the rest.
				overdue = (
					set(
						frappe.get_all(
							"Sales Order",
							filters={
								"name": ["in", list(past_so)],
								"delivery_date": ["<", frappe.utils.today()],
							},
							pluck="name",
						)
					)
					if past_so
					else set()
				)
				overdue_opls = [
					n for n in opl_map if n in on_trip and opl_map[n].get("sales_order") in overdue
				]
				moved_opls = set()
				if overdue_opls:
					lot = (
						" OR IFNULL(loaded_on_truck, 0) = 1"
						if frappe.db.has_column("Pick List Item", "loaded_on_truck")
						else ""
					)
					for r in frappe.db.sql(
						"""SELECT parent, farm, source_warehouse, warehouse FROM `tabPick List Item`
						WHERE parenttype = 'Order Pick List' AND parent IN %(o)s
						  AND IFNULL(not_found, 0) = 0
						  AND (IFNULL(loaded_in_trolley, 0) = 1 OR IFNULL(in_transit, 0) = 1"""
						+ lot
						+ ")",
						{"o": tuple(overdue_opls)},
						as_dict=True,
					):
						if _row_farm(r) == farm_name:
							moved_opls.add(r.parent)
				# Quality B: no truck is planned for it, so the trip rule above never brings it in. Its
				# remote buckets are sent whatever its delivery date (webstore orders are placed days
				# ahead), until it is due -- the farm loads them onto the truck that collects there.
				qb_open = set(_quality_b_opls(list(opl_map)))
				kept = {}
				for n in opl_map:
					so = opl_map[n].get("sales_order")
					if n in qb_open and so not in past_so:
						kept[n] = opl_map[n]
						continue
					if so in past_so and n not in on_trip:
						continue
					if so in overdue and n not in moved_opls:
						continue
					if (so and so in in_window_so) or n in on_trip:
						kept[n] = opl_map[n]
				opl_map = kept

			# Drop items whose parent OPL is out-of-window / cancelled / missing. A remote
			# farm works draft OPLs (waiting on its transfer); a submitted one is the sales
			# farm's to issue -- except a replacement it asked this farm for (ASAP).
			# Only orders on a trip planned to this farm are sent (an ASAP replacement
			# always): the farm sees an order once it is scheduled onto a truck, not before.
			# Production Settings > Show Not Scheduled Orders in the App Bucket Requests: the
			# draft orders not on a truck yet are sent too, marked scheduled 0 -- the app
			# shows them greyed out and won't load them until they are on a trip.
			# The window check above already asked for every one of them (a subset gets the
			# same answer per order): not asked twice.
			on_farm_trip = (
				on_trip & set(opl_map) if on_trip is not None else _farm_trip_opls(farm_name, list(opl_map))
			)
			# scheduled for packing but no truck yet: sent so the farm can prepare them on a trolley
			awaiting_truck = _on_team_schedule([o for o in opl_map if o not in on_farm_trip])
			show_unscheduled = frappe.utils.cint(
				frappe.get_cached_doc("Production Settings").get("show_unscheduled_in_bucket_requests")
			)
			# Quality B: no truck is planned for it; the farm loads it onto the truck that collects it.
			quality_b = _quality_b_opls(list(opl_map))
			pick_list_items = [
				it
				for it in pick_list_items
				if it["parent"] in opl_map
				and (
					(it.get("transfer_priority") or "") == "ASAP"
					or it["parent"] in quality_b
					or (
						not int(opl_map[it["parent"]].get("docstatus") or 0)
						and (
							it["parent"] in on_farm_trip or it["parent"] in awaiting_truck or show_unscheduled
						)
					)
				)
			]

			if not pick_list_items:
				frappe.response["message"] = (
					"No remote buckets awaiting transfer found for farm: " + farm_name
				)
				frappe.response["data"] = []
				frappe.response["vehicles"] = vehicles
				frappe.response["http_status_code"] = 200
			else:
				# ── Step 3: Bulk fetch latest harvest date per bucket ──────────────
				bucket_ids = list(set(item["bucket"] for item in pick_list_items))
				# Only each bucket id's latest harvest (per exact spelling, as the lookup below):
				# a reused bucket id has years of them.
				# The last 30 days first (the posting-date index; a bucket harvested in them
				# has its latest harvest there), then all time for the ids not found in them.
				bucket_harvest_map = {}
				for since in (frappe.utils.add_days(frappe.utils.today(), -30), None):
					missing = tuple(b for b in bucket_ids if b not in bucket_harvest_map)
					if not missing:
						break
					for entry in frappe.db.sql(
						"""SELECT h.custom_bucket_id, DATE(h.at) AS posting_date, TIME(h.at) AS posting_time
						FROM (SELECT custom_bucket_id, MAX(TIMESTAMP(posting_date, posting_time)) AS at
							FROM `tabStock Entry`
							WHERE stock_entry_type = 'Harvesting' AND custom_bucket_id IN %(b)s AND docstatus = 1
							  AND (%(since)s IS NULL OR posting_date >= %(since)s)
							GROUP BY BINARY custom_bucket_id) h""",
						{"b": missing, "since": since},
						as_dict=True,
					):
						bucket_harvest_map.setdefault(
							entry["custom_bucket_id"],
							{"harvest_date": entry["posting_date"], "harvest_time": entry["posting_time"]},
						)

				# ── Step 4: Assemble result ───────────────────────────────────────
				# A bucket can appear on MULTIPLE Pick List Item rows of the same OPL
				# (mixed-box / split allocations). The app treats a physical bucket as
				# one, so collapse duplicates to a single row per (OPL, bucket) — the
				# transfer sync (setOfflineTrolleyFlags) flags all sibling rows anyway.
				# One row per (OPL, bucket, variety, stem length): a bucket's box rows
				# are combined with their qty ADDED (keeping only the first box row sent
				# half a two-box bucket); a second variety / length stays its own row.
				so_delivery = {}
				so_list = list(
					{
						(opl_map.get(it["parent"]) or {}).get("sales_order") or it.get("sales_order")
						for it in pick_list_items
					}
					- {None, ""}
				)
				if so_list:
					for sr in frappe.get_all(
						"Sales Order", filters={"name": ["in", so_list]}, fields=["name", "delivery_date"]
					):
						so_delivery[sr["name"]] = str(sr["delivery_date"] or "")
				# Each variety's colour (Item colour, as on the Variety Tree), for the app's
				# per-variety lists.
				variety_color = {}
				item_codes = list({it["item_code"] for it in pick_list_items if it.get("item_code")})
				if item_codes:
					item_colour = {
						i.name: i.custom_color
						for i in frappe.get_all(
							"Item", filters={"name": ["in", item_codes]}, fields=["name", "custom_color"]
						)
						if i.custom_color
					}
					hexes = (
						{
							c.name: c.color
							for c in frappe.get_all(
								"Color",
								filters={"name": ["in", list(set(item_colour.values()))]},
								fields=["name", "color"],
							)
						}
						if item_colour
						else {}
					)
					variety_color = {k: hexes.get(v) or "" for k, v in item_colour.items()}
				# A remote farm's bucket is requested whole: the stems the whole bucket holds on this
				# farm's shelves, per variety, whatever part of it the order asked for.
				whole = {}
				for bkt, variety, stems in frappe.db.sql(
					"""SELECT LOWER(si.bucket_id), si.variety, SUM(si.stem_qty)
					FROM `tabShelf Item` si JOIN `tabShelf` s ON s.name = si.parent AND si.parenttype = 'Shelf'
					WHERE si.bucket_id IN %(b)s AND s.farm = %(f)s
					GROUP BY LOWER(si.bucket_id), si.variety""",
					{"b": tuple(bucket_ids), "f": farm_name},
				):
					whole[(bkt, variety)] = frappe.utils.flt(stems)
				result = []
				seen_bucket = {}
				for item in pick_list_items:
					bucket_id = item["bucket"]
					dedupe_key = "||".join(
						[
							str(item["parent"]),
							str(bucket_id).lower(),
							str(item.get("item_code") or ""),
							str(item.get("stem_length") or ""),
						]
					)
					if dedupe_key in seen_bucket:
						seen_bucket[dedupe_key]["qty"] = (seen_bucket[dedupe_key]["qty"] or 0) + (
							item["qty"] or 0
						)
						if item.get("transfer_priority") == "ASAP":
							seen_bucket[dedupe_key]["priority"] = "ASAP"
						if frappe.utils.cint(item.get("loaded_in_trolley")):
							seen_bucket[dedupe_key]["loaded_in_trolley"] = 1
						continue
					harvest_info = bucket_harvest_map.get(bucket_id, {})
					opl_info = opl_map.get(item["parent"], {})
					created = opl_info.get("creation")
					allocated_date = str(created)[:10] if created else None
					row_out = {
						# OPL Information
						"opl_name": item["parent"],
						"customer": opl_info.get("customer"),
						"order_name": opl_info.get("order_name"),
						"consignee": so_consignee.get(opl_info.get("sales_order")),
						"sales_order": item["sales_order"],
						"opl_status": "Draft" if opl_info.get("docstatus") == 0 else "Submitted",
						# Item Information
						"pick_list_item_id": item["name"],
						"item_code": item["item_code"],
						"item_name": item["item_name"],
						"qty": item["qty"],
						"uom": item["uom"],
						"stem_length": item["stem_length"],
						"bucket_stems": whole.get((str(bucket_id).lower(), item["item_code"])),
						# Location Information
						"shelf_location": item["shelf"],
						"warehouse": item["source_warehouse"] or item["warehouse"],
						# Remote farm the bucket is transferred from.
						"farm": item.get("farm")
						or ((item["source_warehouse"] or item["warehouse"] or "").split(" ")[0]),
						# Bucket Information
						"bucket_id": bucket_id,
						"harvest_date": harvest_info.get("harvest_date"),
						"harvest_time": harvest_info.get("harvest_time"),
						"allocated_date": allocated_date,
						"delivery_date": so_delivery.get(
							opl_info.get("sales_order") or item.get("sales_order")
						)
						or "",
						"priority": item.get("transfer_priority") or None,
						"loaded_in_trolley": frappe.utils.cint(item.get("loaded_in_trolley")),
						"variety_color": variety_color.get(item["item_code"]) or "",
						# 0: the order is not on a truck to this farm yet (sent only when
						# Production Settings shows not-scheduled orders): look, don't load.
						"scheduled": 1
						if item["parent"] in on_farm_trip
						or item["parent"] in awaiting_truck
						or item["parent"] in quality_b
						or (item.get("transfer_priority") or "") == "ASAP"
						else 0,
						"quality_b": 1 if item["parent"] in quality_b else 0,
						# scheduled for packing, no truck assigned yet: prepare it on a trolley
						"awaiting_truck": 1 if item["parent"] in awaiting_truck else 0,
					}
					seen_bucket[dedupe_key] = row_out
					result.append(row_out)

				# The sales farm each order's buckets go to (Remote Transfer Sales Farms).
				hubs = _opl_hubs([r["opl_name"] for r in result])
				for r in result:
					r["sales_farm"] = hubs.get(r["opl_name"]) or ""
				# Each order's buckets in shelf order.
				result.sort(key=lambda r: (r["opl_name"], _shelf_sort_key(r.get("shelf_location"))))
				frappe.response["message"] = (
					"Found " + str(len(result)) + " remote buckets awaiting transfer for " + farm_name
				)
				frappe.response["data"] = result
				frappe.response["vehicles"] = vehicles
				frappe.response["http_status_code"] = 200


@frappe.whitelist()
def fetchColdPostHarvestChemicals():
	try:
		rows = frappe.db.sql(
			"SELECT chemical_name, default_unit FROM `tabPost Harvest Chemicals` "
			"WHERE IFNULL(disabled,0)=0 ORDER BY chemical_name",
			as_dict=1,
		)
		frappe.response["message"] = [
			{"name": r.chemical_name, "item_name": r.chemical_name, "stock_uom": r.default_unit or "g"}
			for r in rows
		]
	except Exception as e:
		frappe.log_error("fetchColdPostHarvestChemicals error", str(e))
		frappe.response["message"] = []


@frappe.whitelist()
def fetchMixingTanks():
	# ── fetchMixingTanks ──────────────────────────────────────────────────
	# Body: { farm }  (or query string) — returns active tanks for a farm.
	try:
		farm = frappe.form_dict.get("farm") or ""
		filters = {"is_active": 1}
		if farm:
			filters["farm"] = farm
		rows = frappe.get_all(
			"Post Harvest Mixing Tank",
			filters=filters,
			fields=["name", "farm", "tank_name", "capacity_l", "location"],
			order_by="farm asc, tank_name asc",
			limit_page_length=0,
		)
		frappe.response["message"] = {"status": "success", "data": rows}
	except Exception as e:
		frappe.log_error("fetchMixingTanks error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


def packing_teams(farm=None):
	"""Packing Teams (upande_packhouse) for the station's farm; every team when the farm has none."""
	if not frappe.db.exists("DocType", "Packing Teams"):
		return []
	# Older upande_packhouse versions have no sales_farm on Packing Teams.
	if farm and frappe.db.has_column("Packing Teams", "sales_farm"):
		teams = frappe.get_all("Packing Teams", filters={"sales_farm": farm}, pluck="name", order_by="name")
		if teams:
			return teams
	return frappe.get_all("Packing Teams", pluck="name", order_by="name")


@frappe.whitelist()
def fetchPackhouseQCFormData():
	try:
		data = frappe.form_dict
		opl_name = (
			data.get("order_pick_list", "") or data.get("order_spec", "") or data.get("order_spec_id", "")
		)
		box_scan = data.get("box_label", "").strip() if data.get("box_label") else ""
		spec_filter = data.get("specification", "").strip() if data.get("specification") else ""
		resolved_box_name = ""

		# Scanning a box resolves the order directly -- no need to search for it.
		if box_scan and not opl_name:
			box_doc = frappe.db.get_value("Box Label", box_scan, ["name", "order_pick_list"], as_dict=1)
			if not box_doc:
				# Fallback: scanned value might be the box_label text field, not
				# the docname, if the printed code encodes that instead.
				alt_name = frappe.db.get_value("Box Label", {"box_label": box_scan}, "name")
				if alt_name:
					box_doc = frappe.db.get_value(
						"Box Label", alt_name, ["name", "order_pick_list"], as_dict=1
					)
			if box_doc:
				opl_name = box_doc.get("order_pick_list", "")
				resolved_box_name = box_doc.get("name", "")

		# Helper: extract greenhouse prefix from warehouse name
		def greenhouse_from_wh(wh):
			if not wh:
				return ""
			# Strip company suffix  " - KR" / " - KF" etc.
			if " - " in wh:
				wh = wh.rsplit(" - ", 1)[0]
			# Warehouses that are not greenhouse locations
			non_gh = ["Packhouse", "Rejects", "WIP", "Transit", "Main Store", "Cold Room", "Finished"]
			for skip in non_gh:
				if skip in wh:
					return ""
			# Clip at receiving/cold-store suffix to keep only the name prefix
			for clip in ["Receiving", "Cold"]:
				if clip in wh:
					wh = wh.split(clip)[0].strip()
					break
			return wh.strip()

		# Helper: full Specification detail (every field + box items +
		# consumables), given just the spec name -- decoupled from any
		# particular order/variety, so it also works for a spec the operator
		# picked/corrected manually (e.g. Final QC's scan-based flow, where the
		# order's own variety may have no Sales Order Item -> Specification
		# link at all).
		def build_spec_detail(spec_name):
			if not spec_name or not frappe.db.exists("Specifications", spec_name):
				return None
			spec_doc = frappe.get_doc("Specifications", spec_name)
			return {
				"spec_name": spec_doc.name,
				"customer": spec_doc.customer,
				"category_code": spec_doc.category_code,
				"ftnft": spec_doc.ftnft,
				"spec_type": spec_doc.spec_type,
				"status": spec_doc.status,
				"valid_from": str(spec_doc.valid_from or ""),
				"expiry_date": str(spec_doc.expiry_date or ""),
				"cut_stage": spec_doc.cut_stage,
				"defoliation_length": spec_doc.defoliation_length,
				"rubber_band_type": spec_doc.rubber_band_type,
				"rubber_band_distance_1": spec_doc.rubber_band_distance_1,
				"rubber_band_distance_2": spec_doc.rubber_band_distance_2,
				"box_assortment": spec_doc.box_assortment,
				"consumables_charge": spec_doc.consumables_charge,
				"documentation_charge": spec_doc.documentation_charge,
				"certificate_of_origin": spec_doc.certificate_of_origin,
				"box_items": [
					{
						"bunch_type": bi.bunch_type,
						"colour": bi.get("colour"),
						"variety": bi.get("variety"),
						"hz_bud_count_range": bi.hz_bud_count_range,
						"stems_per_bunch": bi.stems_per_bunch,
						"length": bi.length,
						"box_type": bi.box_type,
						"bunches_per_box": bi.bunches_per_box,
						"pack_rate": bi.pack_rate,
					}
					for bi in spec_doc.box_items
				],
				"approved_varieties": [
					{
						"variety": av.variety,
						"colour": av.colour,
						"headsize_cm": av.get("headsize_cm"),
						"budcount": av.get("budcount"),
					}
					for av in spec_doc.approved_varieties
				],
				"consumables": [
					{
						"consumable_type": c.consumable_type,
						"description": c.description,
						"qty_per_bunch": c.qty_per_bunch,
						"qty_per_box": c.qty_per_box,
						"price_inclusive": c.price_inclusive,
					}
					for c in spec_doc.consumables
				],
			}

		# ── 1. Control Points with Control Area ──────────────────────────
		cp_rows = frappe.db.sql(
			"SELECT name, control_point, control_area FROM `tabQC Control Point` ORDER BY control_area, name",
			as_dict=1,
		)
		control_points = []
		for cp in cp_rows:
			control_points.append(
				{
					"name": cp.get("name"),
					"control_point": cp.get("control_point") or cp.get("name"),
					"control_area": cp.get("control_area") or cp.get("control_point") or cp.get("name"),
				}
			)

		# ── 1b. Active Specifications, for the "filter orders by spec" picker ──
		spec_rows = frappe.db.sql(
			"SELECT name, spec_name, customer, category_code, box_assortment,"
			" cut_stage, status"
			" FROM `tabSpecifications` WHERE status = 'Active'"
			" ORDER BY spec_name LIMIT 500",
			as_dict=1,
		)
		specifications_list = [dict(r) for r in spec_rows]

		# ── 2. Today's orders per Specification ─────────────────────────
		# OPLs carry no spec FK (custom_line is blank), so an order matches a spec
		# when it is for the spec's customer and its Packing Guide holds one of the
		# spec's approved varieties AT the spec's length (the length lives in the
		# spec name, e.g. "GULF PINK 52CM"). The same match drives the tick, the
		# count and the orders listed when a spec is picked, so they always agree.
		# "Today" = created today, or created earlier for a Sales Order delivering
		# today (OPLs are raised the day before their delivery date).
		def normlen(x):
			if not x:
				return ""
			s = str(x).strip().lower().replace(" ", "")
			if s.isdigit():
				s = s + "cm"
			return s

		def speclen(name):
			if not name:
				return ""
			cleaned = str(name).replace(",", " ").replace("-", " ")
			for tok in cleaned.split(" "):
				t = tok.strip().lower()
				if len(t) > 2 and t.endswith("cm"):
					num = t[:-2]
					if num.isdigit():
						return num + "cm"
			return ""

		today = frappe.utils.today()
		# Grading QC grades ahead of dispatch, so it lists orders delivering tomorrow
		# through 3 days out instead of today's orders.
		grading = data.get("inspection_mode") == "Grading QC"
		date_vals = {
			"today": today,
			"d_from": frappe.utils.add_days(today, 1),
			"d_to": frappe.utils.add_days(today, 3),
		}
		# Older upande_packhouse versions have no delivery_date on the OPL.
		delivery = (
			"COALESCE(opl.delivery_date, so.delivery_date)"
			if frappe.db.has_column("Order Pick List", "delivery_date")
			else "so.delivery_date"
		)
		date_cond = (
			delivery + " BETWEEN %(d_from)s AND %(d_to)s"
			if grading
			else "(opl.date_created = %(today)s OR so.delivery_date = %(today)s)"
		)

		def todays_orders_by_spec(specs):
			"""Spec name -> set of today's OPL names matching it."""
			matches = {}
			for sp in specs:
				matches[sp.get("name")] = set()
			customers = list({sp.get("customer") for sp in specs if sp.get("customer")})
			if not customers:
				return matches
			pg_rows = frappe.db.sql(
				"SELECT opl.name AS opl, opl.customer AS customer, pg.variety AS variety, pg.length AS length"
				" FROM `tabOrder Pick List` opl"
				" INNER JOIN `tabPacking Guide` pg ON pg.parent = opl.name"
				" LEFT JOIN `tabSales Order` so ON so.name = opl.sales_order"
				" WHERE opl.docstatus < 2"
				"   AND " + date_cond + "   AND opl.customer IN %(customers)s"
				"   AND pg.variety IS NOT NULL AND pg.variety != ''",
				{**date_vals, "customers": tuple(customers)},
				as_dict=1,
			)
			if not pg_rows:
				return matches
			approved = {}
			for r in frappe.db.sql(
				"SELECT parent AS spec, variety FROM `tabSpec Approved Variety`"
				" WHERE parent IN %(specs)s AND variety IS NOT NULL AND variety != ''",
				{"specs": tuple(matches)},
				as_dict=1,
			):
				approved.setdefault(r.get("spec"), set()).add((r.get("variety") or "").strip())
			for sp in specs:
				sname = sp.get("name")
				varieties = approved.get(sname)
				if not varieties:
					continue
				slen = speclen(sp.get("spec_name") or sname)
				for r in pg_rows:
					if r.get("customer") != sp.get("customer"):
						continue
					if (r.get("variety") or "").strip() not in varieties:
						continue
					if slen and normlen(r.get("length")) != slen:
						continue
					matches[sname].add(r.get("opl"))
			return matches

		spec_matches = todays_orders_by_spec(specifications_list)
		spec_order_counts = {name: len(opls) for name, opls in spec_matches.items()}
		if spec_filter and spec_filter not in spec_matches:
			# Picked spec isn't in the active list -- match it on its own.
			fspec = frappe.db.get_value(
				"Specifications", spec_filter, ["name", "spec_name", "customer"], as_dict=1
			)
			if fspec:
				spec_matches.update(todays_orders_by_spec([dict(fspec)]))

		def issue_progress(names):
			"""OPL -> (issued lines, total lines): the `issued` tick upande_packhouse sets on each
			Pick List Item as its bucket is issued from the cold store."""
			if not names:
				return {}
			return {
				r[0]: (int(r[1] or 0), int(r[2] or 0))
				for r in frappe.db.sql(
					"SELECT parent, SUM(issued), COUNT(*) FROM `tabPick List Item`"
					" WHERE parenttype = 'Order Pick List' AND parent IN %(n)s GROUP BY parent",
					{"n": tuple(names)},
				)
			}

		# ── 2b. Active OPLs (draft + submitted), optionally filtered by team
		# and/or the selected Specification (only that spec's matching orders).
		team_filter = data.get("team", "").strip() if data.get("team") else ""
		# Drafts are included and can be QC'd like submitted orders; cancelled are excluded.
		opl_conds = ["opl.docstatus < 2"]
		opl_vals = dict(date_vals)
		if grading and team_filter:
			opl_conds.append(date_cond)
		if spec_filter:
			# An empty tuple is invalid SQL, so a spec with no matches gets a
			# name that can never exist.
			opl_conds.append("opl.name IN %(spec_opls)s")
			opl_vals["spec_opls"] = tuple(spec_matches.get(spec_filter) or ("",))
		if team_filter:
			opl_conds.append("opl.team = %(team)s")
			opl_vals["team"] = team_filter
		opl_rows = frappe.db.sql(
			"SELECT opl.name, opl.customer, opl.team, opl.farm,"
			" opl.custom_total_stems, opl.order_name, opl.schedule_number, opl.docstatus"
			" FROM `tabOrder Pick List` opl"
			" LEFT JOIN `tabSales Order` so ON so.name = opl.sales_order"
			" WHERE " + " AND ".join(opl_conds) + " ORDER BY opl.docstatus ASC, opl.modified DESC LIMIT 300",
			opl_vals,
			as_dict=1,
		)
		# Per-OPL varieties + lengths (height) from the Packing Guide -- shown with
		# stems in the OPL list so the operator can identify the order at a glance.
		opl_names = []
		for o in opl_rows:
			if o.get("name"):
				opl_names.append(o.get("name"))
		meta_by_opl = {}
		if opl_names:
			nesc = []
			for n in opl_names:
				nesc.append(frappe.db.escape(n))
			len_rows = frappe.db.sql(
				"SELECT parent AS opl,"
				"  GROUP_CONCAT(DISTINCT length ORDER BY length SEPARATOR ', ') AS lengths,"
				"  GROUP_CONCAT(DISTINCT variety ORDER BY variety SEPARATOR ', ') AS varieties"
				" FROM `tabPacking Guide`"
				" WHERE parent IN (" + ", ".join(nesc) + ")"
				" GROUP BY parent",
				as_dict=1,
			)
			for lr in len_rows:
				meta_by_opl[lr.get("opl")] = {
					"lengths": lr.get("lengths") or "",
					"varieties": lr.get("varieties") or "",
				}
		order_specs = []
		progress = issue_progress(opl_names)
		for o in opl_rows:
			meta = meta_by_opl.get(o.get("name")) or {}
			issued, lines = progress.get(o.get("name"), (0, 0))
			order_specs.append(
				{
					"name": o.get("name"),
					"order_name": o.get("order_name", ""),
					"customer": o.get("customer", ""),
					"team": o.get("team", ""),
					"farm": o.get("farm", ""),
					"total_stems": o.get("custom_total_stems", 0),
					"lengths": meta.get("lengths", ""),
					"varieties": meta.get("varieties", ""),
					"status": o.get("custom_status", ""),
					"schedule_number": o.get("schedule_number", ""),
					"docstatus": o.get("docstatus", 1),
					"issued_lines": issued,
					"total_lines": lines,
				}
			)

		# ── 3. Item locations + varieties + greenhouses for selected OPL ─
		item_locations = []
		variety_options = []
		greenhouse_options = []
		packing_guide = []
		variety_bunches = []
		total_bunches = 0
		pending_quarantine_stems = 0

		if opl_name:
			loc_rows = frappe.db.sql(
				"SELECT idx, item_code, item_name, warehouse,"
				" qty, stock_qty, uom, conversion_factor, custom_sale_order_item,"
				" stem_length"
				" FROM `tabPick List Item`"
				" WHERE parent = %s ORDER BY idx",
				opl_name,
				as_dict=1,
			)
			item_locations = [
				{k: v for k, v in r.items() if k not in ("custom_sale_order_item", "stem_length")}
				for r in loc_rows
			]

			# Extract unique varieties and greenhouses
			seen_v = set()
			seen_gh = set()
			for loc in loc_rows:
				v = loc.get("item_code") or loc.get("item_name")
				gh = greenhouse_from_wh(loc.get("warehouse", ""))
				if v and v not in seen_v:
					seen_v.add(v)
					variety_options.append(v)
				if gh and gh not in seen_gh:
					seen_gh.add(gh)
					greenhouse_options.append(gh)

			# Packing Guide (Order Pick List child) is the authoritative per-variety
			# breakdown: every variety in the order with its colour, length and
			# bunch/stem counts -- richer than the picked Pick List Item rows, which
			# only cover what has been allocated so far. Drive the variety list and
			# total bunches from here so bunch sampling sees the whole order.
			pg_rows = frappe.db.sql(
				"SELECT variety, colour, item_name, length, stems_per_bunch,"
				" bunches, stems, pack_rate, box_type, box_kind, sales_order_item"
				" FROM `tabPacking Guide` WHERE parent = %s ORDER BY idx",
				opl_name,
				as_dict=1,
			)
			packing_guide = [dict(r) for r in pg_rows]
			pg_agg = {}
			pg_order = []
			for r in pg_rows:
				pv = r.get("variety")
				if not pv:
					continue
				total_bunches = total_bunches + (r.get("bunches") or 0)
				if pv not in pg_agg:
					pg_agg[pv] = {
						"variety": pv,
						"colour": r.get("colour") or "",
						"length": r.get("length") or "",
						"stems_per_bunch": r.get("stems_per_bunch") or 0,
						"total_bunches": 0,
						"total_stems": 0,
					}
					pg_order.append(pv)
				pg_agg[pv]["total_bunches"] = pg_agg[pv]["total_bunches"] + (r.get("bunches") or 0)
				pg_agg[pv]["total_stems"] = pg_agg[pv]["total_stems"] + (r.get("stems") or 0)
				if pv not in variety_options:
					variety_options.append(pv)
			for pv in pg_order:
				variety_bunches.append(pg_agg[pv])

			# Packhouse QC doctype removed on this site; no prior-quarantine tracking.
			pending_quarantine_stems = 0

		# Authoritative header for the resolved order -- needed because a scanned
		# box may resolve an OPL outside the "last 300" list the dropdown shows.
		order_pick_list_detail = None
		if opl_name:
			opl_row = frappe.db.get_value(
				"Order Pick List",
				opl_name,
				[
					"name",
					"customer",
					"team",
					"farm",
					"custom_total_stems",
					"order_name",
					"schedule_number",
					"docstatus",
				],
				as_dict=1,
			)
			if opl_row:
				issued, lines = issue_progress([opl_name]).get(opl_name, (0, 0))
				order_pick_list_detail = {
					"name": opl_row.get("name"),
					"order_name": opl_row.get("order_name", ""),
					"customer": opl_row.get("customer", ""),
					"team": opl_row.get("team", ""),
					"farm": opl_row.get("farm", ""),
					"total_stems": opl_row.get("custom_total_stems", 0),
					"status": opl_row.get("custom_status", ""),
					"schedule_number": opl_row.get("schedule_number", ""),
					"docstatus": opl_row.get("docstatus", 1),
					"issued_lines": issued,
					"total_lines": lines,
				}

		# ── 3b. What's actually recorded on the scanned box itself ───────
		# An order can carry more than one variety, so "the order's first
		# variety" isn't necessarily what's in THIS box -- Box Label's own
		# box_item rows are the ground truth for this specific box, letting the
		# operator compare the box's own recorded length/pack rate against the
		# specification below rather than a same-order guess. Computed before
		# the spec matching below so that matching can prefer this box's own
		# recorded length when disambiguating between spec variants.
		scanned_box_detail = None
		scanned_box_variety = ""
		scanned_box_length = ""
		if resolved_box_name:
			box_full = frappe.get_doc("Box Label", resolved_box_name)
			first_item = box_full.box_item[0] if box_full.box_item else None
			scanned_box_variety = first_item.variety if first_item else ""
			scanned_box_length = (first_item.length if first_item else "") or box_full.length or ""
			scanned_box_detail = {
				"box_number": box_full.box_number,
				"box_total_count": box_full.box_total_count,
				"pack_rate": box_full.pack_rate,
				"length": scanned_box_length,
				"customer": box_full.customer,
				"items": [
					{"variety": bi.variety, "qty": bi.qty, "length": bi.length} for bi in box_full.box_item
				],
			}

		# ── 3c. Matching Specification for each variety in this order ────
		# Primary path is a real FK chain, not a guess: each Pick List Item row
		# carries `custom_sale_order_item`, the child docname of the Sales
		# Order Item that variety was allocated against, and that Sales Order
		# Item's `custom_line` field holds the exact Specifications doc name.
		# That link is blank on most orders today, though -- so when it's
		# empty, fall back to matching this customer's Specifications by
		# variety (and length, to disambiguate variants like "52CM"/"62CM")
		# against the Spec Box Item child table. No manual picking either way:
		# if neither path finds anything, there simply is no specification yet.
		def find_spec_by_customer_variety(customer, variety, length):
			# variety lives on the `Spec Approved Variety` child (approved_varieties),
			# NOT on `Spec Box Item` -- the old query referenced the non-existent
			# `bi.variety` column and crashed the whole form load (1054).
			if not customer or not variety:
				return None
			rows = frappe.db.sql(
				"SELECT s.name FROM `tabSpecifications` s"
				" JOIN `tabSpec Approved Variety` av ON av.parent = s.name"
				" WHERE s.customer = %(customer)s AND av.variety = %(variety)s"
				" AND s.status = 'Active' LIMIT 1",
				{"customer": customer, "variety": variety},
				as_dict=1,
			)
			return rows[0]["name"] if rows else None

		specifications = {}
		if opl_name and loc_rows:
			variety_soi = {}
			variety_length = {}
			for loc in loc_rows:
				v = loc.get("item_code") or loc.get("item_name")
				soi = loc.get("custom_sale_order_item")
				if v and soi and v not in variety_soi:
					variety_soi[v] = soi
				if v and v not in variety_length:
					variety_length[v] = loc.get("stem_length") or ""

			order_customer = order_pick_list_detail.get("customer") if order_pick_list_detail else ""
			for variety, soi_name in variety_soi.items():
				spec_name = frappe.db.get_value("Sales Order Item", soi_name, "custom_line")
				if not spec_name:
					# Prefer the scanned box's own recorded length for its own
					# variety (most precise); otherwise fall back to whatever
					# this order line itself recorded.
					length = (
						scanned_box_length
						if variety == scanned_box_variety
						else variety_length.get(variety, "")
					)
					spec_name = find_spec_by_customer_variety(order_customer, variety, length)
				detail = build_spec_detail(spec_name)
				if detail:
					specifications[variety] = detail

		# ── 3d. Full detail for a directly-picked/overridden spec ────────
		# Independent of any order/variety match -- covers Reject Recorder's
		# Customer->Spec picker, used before an order/variety is even chosen.
		specification_detail = build_spec_detail(spec_filter) if spec_filter else None

		# ── 4. QC Parameters (per-issue concern types) ───────────────────
		params = frappe.db.sql(
			"SELECT name, parameter, tolerance_thresholds FROM `tabQC Parameters` ORDER BY parameter",
			as_dict=1,
		)

		# ── 4b. Packhouse Rejection Reasons (top-level overall reason) ────
		reasons = frappe.db.sql(
			"SELECT name, reason FROM `tabPackhouse Rejection Reason` ORDER BY reason", as_dict=1
		)

		# ── 5. Real boxes packed for this order (Box Label doctype) ──────
		boxes = []
		box_total_count = 0
		if opl_name:
			box_rows = frappe.db.sql(
				"SELECT name, box_number, box_total_count, pack_rate"
				" FROM `tabBox Label` WHERE order_pick_list = %s ORDER BY box_number",
				opl_name,
				as_dict=1,
			)
			boxes = [dict(r) for r in box_rows]
			if boxes:
				box_total_count = boxes[0].get("box_total_count") or len(boxes)

		# ── 6. QC Incharge options ────────────────────────────────────────
		qc_roles = [
			"Packhouse Manager",
			"Quality Manager",
			"QUALITY CONTROLLER",
			"System Manager",
			"Administrator",
		]
		role_ph = ",".join(["%s"] * len(qc_roles))
		incharge_rows = frappe.db.sql(
			"SELECT DISTINCT u.name, u.full_name"
			" FROM `tabUser` u"
			" JOIN `tabHas Role` r ON r.parent = u.name"
			" WHERE r.role IN (" + role_ph + ") AND u.enabled = 1"
			" ORDER BY u.full_name LIMIT 50",
			qc_roles,
			as_dict=1,
		)
		if not incharge_rows:
			incharge_rows = frappe.db.sql(
				"SELECT name, full_name FROM `tabUser`"
				" WHERE enabled = 1 AND user_type = 'System User'"
				" ORDER BY full_name LIMIT 50",
				as_dict=1,
			)

		# ── Airport Returns: origin greenhouse + invoice reference ──────────
		# Only in Airport Returns mode (airport_return=1) with a resolved box/OPL.
		# The box records variety + source farm but NOT the greenhouse, and buckets
		# are reused across houses -- so trace it: for each picked bucket, take the
		# greenhouse of its latest Harvesting stock entry (same variety) on/before
		# the Sales Order creation date. Invoice number = the customer/export order
		# reference (Sales Order.custom_order_name), falling back to the SO name.
		airport_return_detail = None
		is_airport = str(data.get("airport_return", "")) in ("1", "true", "True")
		# This enrichment must NEVER break box resolution -- on any failure leave
		# the airport fields blank rather than failing the whole response (which
		# the app shows as "box not linked to an order").
		try:
			if is_airport and opl_name and order_pick_list_detail:
				opl_sales_order = frappe.db.get_value("Order Pick List", opl_name, "sales_order")
				invoice_number = ""
				so_creation_date = None
				so_farm = order_pick_list_detail.get("farm", "")
				if opl_sales_order:
					so_row = frappe.db.get_value(
						"Sales Order",
						opl_sales_order,
						["name", "custom_order_name", "custom_farm", "creation"],
						as_dict=1,
					)
					if so_row:
						invoice_number = so_row.get("custom_order_name") or so_row.get("name") or ""
						so_farm = so_row.get("custom_farm") or so_farm
						if so_row.get("creation"):
							so_creation_date = str(so_row.get("creation"))[:10]
				if not invoice_number:
					invoice_number = order_pick_list_detail.get("order_name") or ""

				# Varieties in THIS box (mixed boxes carry several).
				box_varieties = []
				if scanned_box_detail and scanned_box_detail.get("items"):
					for it in scanned_box_detail.get("items"):
						v = it.get("variety")
						if v and v not in box_varieties:
							box_varieties.append(v)
				if not box_varieties and scanned_box_variety:
					box_varieties.append(scanned_box_variety)

				# Buckets picked for those varieties on the OPL. Read the child
				# rows via raw SQL (permission-safe -- get_doc/get_all can trip
				# the mobile QC user's row-level perms and abort the whole scan).
				buckets = []
				pick_rows = frappe.db.sql(
					"SELECT bucket, item_code FROM `tabPick List Item`"
					" WHERE parent = %(opl)s AND parenttype = 'Order Pick List'"
					"   AND bucket IS NOT NULL AND bucket != ''",
					{"opl": opl_name},
					as_dict=1,
				)
				for pr in pick_rows:
					v = pr.get("item_code")
					if box_varieties and v not in box_varieties:
						continue
					b = pr.get("bucket")
					if b and b not in buckets:
						buckets.append(b)

				greenhouses = []
				harvest_dates = []
				if buckets:
					besc = []
					for b in buckets:
						besc.append(frappe.db.escape(b))
					bucket_in = ", ".join(besc)
					cutoff = so_creation_date or frappe.utils.today()
					cutoff_end = cutoff + " 23:59:59"
					variety_cond = ""
					if box_varieties:
						vesc = []
						for v in box_varieties:
							vesc.append(frappe.db.escape(v))
						variety_cond = " AND variety IN (" + ", ".join(vesc) + ")"
					# Greenhouse + harvest age come from the Shelving Log -- it records
					# the greenhouse (and harvest_date) at shelving time, which is easier
					# and closer to the order than tracing the harvest Stock Entry. Take
					# the shelving that fed THIS order (shelved on/before the order date),
					# latest per bucket; a later reuse of the bucket is excluded.
					slog = frappe.db.sql(
						"SELECT bucket_id AS bucket, greenhouse AS greenhouse,"
						"  harvest_date AS harvest_date, shelved_on AS shelved_on"
						" FROM `tabShelving Log`"
						" WHERE bucket_id IN (" + bucket_in + ")"
						"   AND shelved_on <= %(cut)s" + variety_cond + " ORDER BY shelved_on DESC",
						{"cut": cutoff_end},
						as_dict=1,
					)
					seen_bucket = {}
					for h in slog:
						b = h.get("bucket")
						if b in seen_bucket:
							continue
						seen_bucket[b] = True
						gh = h.get("greenhouse")
						if gh and gh not in greenhouses:
							greenhouses.append(gh)
						hd = h.get("harvest_date")
						if hd:
							harvest_dates.append(str(hd))

				# days_in_stock = age since the freshest source harvest (the
				# shipment was packed from the most recent harvest; buckets are
				# reused so an older variety-matched harvest can overstate age).
				days_in_stock = 0
				newest_harvest = None
				for hd in harvest_dates:
					if newest_harvest is None or hd > newest_harvest:
						newest_harvest = hd
				if newest_harvest:
					days_in_stock = frappe.utils.date_diff(frappe.utils.today(), newest_harvest)
					if days_in_stock < 0:
						days_in_stock = 0

				# stems_returned = the scanned box's total stems (pack_rate).
				stems_returned = 0
				if scanned_box_detail:
					stems_returned = int(scanned_box_detail.get("pack_rate") or 0)

				airport_return_detail = {
					"invoice_number": invoice_number,
					"greenhouse": ", ".join(greenhouses),
					"farm": so_farm or "",
					"packhouse": "",
					"days_in_stock": days_in_stock,
					"stems_returned": stems_returned,
				}
		except Exception:
			airport_return_detail = None

		frappe.response["message"] = {
			"success": True,
			"control_points": control_points,
			"order_specs": order_specs,  # list of active OPLs
			"item_locations": item_locations,
			"varieties": variety_options,
			"variety_bunches": variety_bunches,  # per-variety bunch/stem totals
			"packing_guide": packing_guide,  # raw Packing Guide rows
			"total_bunches": total_bunches,  # order total bunches
			"greenhouses": greenhouse_options,
			"params": [dict(p) for p in params],
			"reasons": [dict(r) for r in reasons],
			"boxes": boxes,
			"box_total_count": box_total_count,
			"order_pick_list_detail": order_pick_list_detail,
			"specifications": specifications,  # keyed by variety
			"specifications_list": specifications_list,
			"spec_order_counts": spec_order_counts,  # spec -> today's OPL count (tick)
			"specification_detail": specification_detail,
			"scanned_box_detail": scanned_box_detail,
			"scanned_box_variety": scanned_box_variety,
			"qc_incharge_options": [dict(u) for u in incharge_rows],
			"pending_quarantine_stems": pending_quarantine_stems,
			"airport_return_detail": airport_return_detail,
			"packing_teams": packing_teams(data.get("farm")),
		}

	except Exception as e:
		frappe.log_error(str(e), "fetchPackhouseQCFormData Error")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def fetchQcParameters():
	try:
		data = frappe.get_all("QC Parameters", fields=["name", "parameter", "tolerance_thresholds"])

		frappe.response["message"] = data

	except Exception as e:
		frappe.throw(str(e))


def _batch_buckets(recv_rows):
	"""One row per bucket of a receiving batch, with the stems of every row of its receipt: a mixed bucket has a row
	per variety and length, and counting only the first left the others out of quality control. The other details
	are the first row's. A bucket with more than one receipt in the batch keeps its first."""
	buckets = {}
	for row in recv_rows:
		key = (row.bucket_id or "").lower()
		if key not in buckets:
			buckets[key] = frappe._dict(row, stems=frappe.utils.flt(row.stems))
		elif row.stock_entry == buckets[key].stock_entry:
			buckets[key].stems += frappe.utils.flt(row.stems)
	return list(buckets.values())


def _split_by_variety(buckets):
	"""The buckets sent for quality control with each bucket of several varieties as one entry per variety, so its
	stems are reported and moved under their own variety. Its stems (and rejected stems) are taken in the order of
	its receipt, never more of a variety than was received. Any other bucket is passed on as it came."""
	entries = {b.get("stock_entry") for b in buckets if b.get("stock_entry")}
	received = {}
	if entries:
		for r in frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": ["in", list(entries)], "parenttype": "Stock Entry"},
			fields=["parent", "item_code", "item_name", "qty", "t_warehouse", "basic_rate", "cost_center"],
			order_by="parent asc, idx asc",
			limit_page_length=0,
		):
			varieties = received.setdefault(r.parent, {})
			if r.item_code in varieties:
				varieties[r.item_code].qty += frappe.utils.flt(r.qty)
			else:
				varieties[r.item_code] = frappe._dict(r, qty=frappe.utils.flt(r.qty))

	out = []
	for bucket in buckets:
		varieties = received.get(bucket.get("stock_entry")) or {}
		left = int(bucket.get("stems") or 0)
		if len(varieties) < 2 or left <= 0:
			out.append(bucket)
			continue
		rejected_left = int(bucket.get("rejected_stems") or 0)
		for item_code, r in varieties.items():
			stems = min(left, int(r.qty))
			if stems <= 0:
				continue
			rejected = min(rejected_left, stems)
			left -= stems
			rejected_left -= rejected
			out.append(
				dict(
					bucket,
					item_code=item_code,
					item_name=r.item_name or "",
					stems=stems,
					rejected_stems=rejected,
					warehouse=r.t_warehouse or bucket.get("warehouse") or "",
					basic_rate=r.basic_rate or 0,
					cost_center=r.cost_center or bucket.get("cost_center") or "",
				)
			)
	return out


@frappe.whitelist()
def getBatchByBucket():
	data = frappe.request.get_json()

	bucket_id = data.get("bucket_id")
	if not bucket_id:
		frappe.throw("bucket_id is required")

	bucket_id = bucket_id.strip()
	bucket_upper = bucket_id.upper()

	# 1. Find the receiving entry + batch_no. custom_bucket_id comparison is
	# case-insensitive by collation, so no LOWER() (keeps the index usable).
	receiving = frappe.db.sql(
		"""
        SELECT name, custom_receiving_batch_id AS batch_no,
               farm AS farm, company
        FROM `tabStock Entry`
        WHERE custom_bucket_id = %s
          AND stock_entry_type IN ('Receiving', 'Late Receipt')
          AND docstatus = 1
        ORDER BY creation DESC
        LIMIT 1
    """,
		(bucket_id,),
		as_dict=1,
	)

	if not receiving:
		frappe.throw("No Receiving Stock Entry found for bucket %s" % bucket_upper)

	batch_no = receiving[0].batch_no or ""
	farm = receiving[0].farm or ""
	company = receiving[0].company or ""

	if not batch_no:
		frappe.throw("No batch number found for bucket %s" % bucket_upper)

	# 2. Base receiving rows for the batch (one per variety and length of a bucket). Simple, no self-joins.
	recv_rows = frappe.db.sql(
		"""
        SELECT se.custom_bucket_id AS bucket_id, sei.qty AS stems,
               sei.item_code, sei.item_name, sei.t_warehouse AS warehouse,
               sei.basic_rate, sei.cost_center,
               se.farm AS farm, se.custom_greenhouse AS greenhouse,
               se.name AS stock_entry, se.creation
        FROM `tabStock Entry` se
        INNER JOIN `tabStock Entry Detail` sei ON sei.parent = se.name
        WHERE se.custom_receiving_batch_id = %s
          AND se.stock_entry_type IN ('Receiving', 'Late Receipt')
          AND se.docstatus = 1
        ORDER BY se.creation ASC, sei.idx ASC
    """,
		(batch_no,),
		as_dict=1,
	)

	# 3. Every movement for the batch, flat. Per-bucket quarantine/accept/reject
	# state is derived in Python -- avoids the previous 5-way self-join that
	# exploded into a cartesian product and timed the request out.
	move_rows = frappe.db.sql(
		"""
        SELECT LOWER(se.custom_bucket_id) AS bid, se.stock_entry_type AS se_type,
               se.creation AS creation, sei.s_warehouse AS s_wh,
               sei.t_warehouse AS t_wh, sei.qty AS qty
        FROM `tabStock Entry` se
        INNER JOIN `tabStock Entry Detail` sei ON sei.parent = se.name
        WHERE se.custom_receiving_batch_id = %s AND se.docstatus = 1
    """,
		(batch_no,),
		as_dict=1,
	)

	q_wh = {}  # bid -> latest quarantine warehouse
	q_wh_time = {}  # bid -> creation of that latest quarantine move
	accept = {}  # bid -> released back (Material Transfer out of quarantine)
	reject = {}  # bid -> rejected out (Quarantine Rejects)
	q_in = {}  # bid -> stems moved into quarantine
	q_out = {}  # bid -> stems moved out of quarantine
	for m in move_rows:
		bid = m.bid or ""
		twl = (m.t_wh or "").lower()
		swl = (m.s_wh or "").lower()
		qty = m.qty or 0
		is_q_move = (m.se_type in ("Receiving Quarantined", "Quarantine Transfer")) or ("quarantin" in twl)
		if is_q_move:
			prev = q_wh_time.get(bid)
			if prev is None or (m.creation and m.creation > prev):
				q_wh_time[bid] = m.creation
				q_wh[bid] = m.t_wh or ""
		if m.se_type == "Material Transfer" and "quarantin" in swl:
			accept[bid] = True
		if m.se_type == "Quarantine Rejects":
			reject[bid] = True
		if "quarantin" in twl:
			q_in[bid] = q_in.get(bid, 0) + qty
		if "quarantin" in swl:
			q_out[bid] = q_out.get(bid, 0) + qty

	# 4. Build the bucket list (Python, in-memory).
	buckets = []
	total_stems = 0
	has_active_quarantine = False

	for row in _batch_buckets(recv_rows):
		bid_lower = (row.bucket_id or "").lower()
		bid_upper = (row.bucket_id or "").upper()

		net_q = int((q_in.get(bid_lower, 0) or 0) - (q_out.get(bid_lower, 0) or 0))
		is_in_quarantine = net_q > 0
		quarantine_stems = net_q if net_q > 0 else 0

		has_release_accept = bool(accept.get(bid_lower))
		has_release_reject = bool(reject.get(bid_lower))

		if is_in_quarantine:
			status = "quarantined"
			has_active_quarantine = True
		elif has_release_reject and has_release_accept:
			status = "processed"
		elif has_release_accept:
			status = "accepted"
		elif has_release_reject:
			status = "rejected"
		else:
			status = "pending"

		buckets.append(
			{
				"bucket_id": bid_upper,
				"stems": (quarantine_stems if is_in_quarantine else int(row.stems or 0)),
				"item_code": row.item_code or "",
				"item_name": row.item_name or "",
				"warehouse": row.warehouse or "",
				"quarantine_warehouse": q_wh.get(bid_lower, "") or "",
				"basic_rate": row.basic_rate or 0,
				"cost_center": row.cost_center or "",
				"farm": row.farm or "",
				"greenhouse": row.greenhouse or "",
				"stock_entry": row.stock_entry or "",
				"status": status,
				"selected": True,
				"quarantine_stems": quarantine_stems,
				"is_in_quarantine": is_in_quarantine,
			}
		)
		total_stems += int(row.stems or 0)

	frappe.response["status"] = "success"
	frappe.response["message"] = "Batch %s loaded" % batch_no
	frappe.response["batch_no"] = batch_no
	frappe.response["farm"] = farm
	frappe.response["company"] = company
	frappe.response["total_buckets"] = len(buckets)
	frappe.response["total_stems"] = total_stems
	frappe.response["buckets"] = buckets
	frappe.response["scanned_bucket"] = bucket_upper
	frappe.response["has_active_quarantine"] = has_active_quarantine


@frappe.whitelist()
def getBucketStatus():
	bucket_id = frappe.form_dict.get("bucket_id")

	try:
		if not bucket_id:
			frappe.response["data"] = {"error": "Missing bucket_id"}
		else:
			stock_entries = frappe.get_all(
				"Stock Entry",
				filters={"custom_bucket_id": bucket_id, "stock_entry_type": "Harvesting"},
				fields=["name", "farm", "custom_greenhouse", "custom_stem_length", "posting_date"],
			)

			if not stock_entries:
				frappe.response["data"] = {"message": "No Stock Entries found for this bucket."}
			else:
				data = []
				for se in stock_entries:
					stock_entry_items = frappe.get_all(
						"Stock Entry Detail", filters={"parent": se.name}, fields=["qty", "item_name"]
					)

					total_stems = sum(item.qty or 0 for item in stock_entry_items)
					variety = stock_entry_items[0].item_name if stock_entry_items else None

					posting_date = None
					if se.posting_date:
						posting_date = str(se.posting_date)

					data.append(
						{
							"stock_entry": se.name,
							"custom_farm": se.farm,
							"custom_greenhouse": se.custom_greenhouse,
							"custom_stem_length": se.custom_stem_length,
							"number_of_stems": total_stems,
							"variety": variety,
							"posting_date": posting_date,
						}
					)

				frappe.response["data"] = data

	except Exception as e:
		frappe.log_error(f"Error in getBucketStatus: {e}")
		frappe.response["data"] = {"error": str(e)}


def _approved_discard_requests(names=None):
	"""Discard Requests that authorise a discard: every submitted one. With the approval
	workflow switched off (2026-10-01) a request is submitted with no workflow_state (or
	the Draft it had), and the nightly ones are stamped Approved; a rejected one is never
	submitted. name -> creation."""
	if names is not None and not names:
		return {}
	cond = " AND name IN %(n)s" if names else ""
	return {
		r[0]: str(r[1] or "")
		for r in frappe.db.sql(
			"""SELECT name, creation FROM `tabDiscard Request`
			WHERE docstatus = 1"""
			+ cond,
			{"n": tuple(names or ())},
		)
	}


@frappe.whitelist(methods=["GET", "POST"])
def getFreeShelves(farm: str | None = None):
	"""Shelves that can still take a bucket, for the farms configured in Production Settings > Shelf
	Locations (enabled rows). A shelf holds 2 buckets, counted as distinct bucket ids (a bucket spans
	several Shelf Item rows when it carries several varieties) -- the rule createShelvingEntry enforces.
	`farm` narrows to one configured farm. In the code from live's Server Script "Get Free Shelves"
	(same api_method), so a site without that script answers too."""
	capacity = 2
	ps = frappe.get_cached_doc("Production Settings")
	farms = []
	for row in ps.get("shelf_locations") or []:
		if row.get("enabled") and row.get("farm") and row.get("farm") not in farms:
			farms.append(row.get("farm"))
	requested = (farm or frappe.form_dict.get("farm") or "").strip()
	if requested:
		farms = [f for f in farms if f == requested]

	groups, free_shelves, free_slots, empty = [], 0, 0, 0
	if farms:
		shelves = frappe.get_all(
			"Shelf",
			filters={"farm": ["in", farms]},
			fields=["name", "shelf_id", "farm"],
			order_by="farm asc, shelf_id asc",
			limit_page_length=0,
		)
		buckets_on = {}
		if shelves:
			for r in frappe.get_all(
				"Shelf Item",
				filters={"parent": ["in", [sh.name for sh in shelves]], "parenttype": "Shelf"},
				fields=["parent", "bucket_id"],
				limit_page_length=0,
			):
				buckets_on.setdefault(r.parent, set()).add((r.bucket_id or "").lower())
		by_farm = {}
		for sh in shelves:
			held = len(buckets_on.get(sh.name, ()))
			free = capacity - held
			if free <= 0:
				continue
			by_farm.setdefault(sh.farm, []).append(
				{"shelf": sh.name, "shelf_id": sh.shelf_id or sh.name, "buckets": held, "free": free}
			)
			free_shelves += 1
			free_slots += free
			if held == 0:
				empty += 1
		for f in farms:
			items = by_farm.get(f, [])
			groups.append({"farm": f, "shelves": items, "free_shelves": len(items)})

	frappe.response["message"] = {
		"status": "success",
		"capacity": capacity,
		"farms": groups,
		"free_shelves": free_shelves,
		"free_slots": free_slots,
		"empty_shelves": empty,
	}


@frappe.whitelist()
def getDiscardRequestBuckets():
	"""The farm's discard list for the app: approved Discard Requests still holding buckets to discard (today's with
	EVERY bucket row, so the app matches the request in the desk; an earlier day's with the rows still to discard),
	newest first. Each row is "to discard", "discarded" (by whom, when) or blocked
	with a reason when the bucket changed after it was listed. Which buckets are discardable is the shared rule in
	upande_quality/discard.py, the same one the nightly job and Fetch Buckets use.
	Payload: { "farm": "<Farm>" } -> { status, farm, buckets: [to discard], count, requests: [...] }"""
	frappe.response["message"] = {"status": "error", "buckets": []}
	try:
		data = frappe.request.get_json() or {}
		farm = data.get("farm")
		if not farm:
			frappe.response["message"] = {"status": "error", "message": "farm is required.", "buckets": []}
			return
		requests = open_requests(farm)
		groups = _discard_request_groups(farm, requests) if requests else []
		# Flat list of what is still to discard, one row per bucket (older app versions read this).
		buckets = {}
		for g in groups:
			for b in g["buckets"]:
				if not b["discarded"] and not b["blocked_reason"]:
					buckets.setdefault(str(b["bucket_id"]).upper(), b)
		frappe.response["message"] = {
			"status": "success",
			"farm": farm,
			"buckets": list(buckets.values()),
			"count": len(buckets),
			"requests": groups,
		}
	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e), "buckets": []}


def _discard_request_groups(farm, requests):
	"""Today's requests (name -> creation) for the farm with every bucket row and its state."""
	rows = frappe.get_all(
		"Discard Request Bucket",
		filters={"farm": farm, "parenttype": "Discard Request", "parent": ["in", list(requests)]},
		fields=[
			"bucket_id",
			"shelf",
			"variety",
			"stem_qty",
			"age_days",
			"is_shelved",
			"greenhouse",
			"stem_length",
			"parent",
			"discarded",
			"grade_b_moved_on",
		],
		order_by="idx asc",
		limit_page_length=0,
	)
	shelf = shelf_buckets([farm])
	today = frappe.utils.nowdate()
	# Discards since the oldest of today's requests; a row is discarded when its bucket was discarded after
	# its request was made.
	discards = {}
	for d in frappe.db.sql(
		"""SELECT UPPER(custom_bucket_id) AS b, creation, owner FROM `tabStock Entry`
		WHERE stock_entry_type = 'Discard' AND docstatus = 1 AND farm = %s
		  AND creation >= %s AND custom_bucket_id > ''
		ORDER BY creation""",
		(farm, min(requests.values())),
		as_dict=True,
	):
		discards.setdefault(d.b, []).append(d)

	meta = {
		m.name: m
		for m in frappe.get_all(
			"Discard Request",
			filters={"name": ["in", list(requests)]},
			fields=["name", "creation", "requested_date", "requested_by", "approved_by", "modified_by"],
		)
	}
	users = {u for m in meta.values() for u in (m.requested_by, m.approved_by or m.modified_by)}
	users |= {d.owner for ds in discards.values() for d in ds}
	names = {
		u.name: u.full_name
		for u in frappe.get_all(
			"User", filters={"name": ["in", [u for u in users if u] or ["-"]]}, fields=["name", "full_name"]
		)
	}

	items = {}
	for r in rows:
		key = str(r.bucket_id or "").upper()
		if not key:
			continue
		item = {
			"bucket_id": r.bucket_id,
			"shelf": r.shelf,
			"variety": r.variety,
			"stem_qty": r.stem_qty,
			"age_days": r.age_days,
			"is_shelved": 1 if r.is_shelved else 0,
			"greenhouse": r.greenhouse,
			"stem_length": r.stem_length,
			"discard_request": r.parent,
			"discarded": 0,
			"blocked_reason": None,
		}
		done = [d for d in discards.get(key, []) if str(d.creation) >= requests[r.parent]]
		b = shelf.get(key)
		if requests[r.parent][:10] < today:
			# a request from an earlier day: only its rows still to discard -- the bucket is on a shelf with the fill
			# it was listed for (not emptied and filled again since) and not discarded yet
			if r.discarded or done or not b or str(b.since) > requests[r.parent][:10]:
				continue
		if done:
			item.update(
				discarded=1,
				discarded_at=str(done[0].creation),
				discarded_by=done[0].owner,
				discarded_by_name=names.get(done[0].owner) or done[0].owner,
			)
		elif b:
			# On an approved request: discarded whatever its age, allocation or shelf, as createDiscardEntry does.
			item["shelf"] = b.shelf  # where it is now, in case it was moved
		items.setdefault(r.parent, []).append(item)

	groups = []
	for req, created in requests.items():
		m = meta.get(req)
		if not m:
			continue
		# Approval workflow is off (2026-10-01), so approved_by is blank on manual requests:
		# whoever submitted the request approved it.
		approver = m.approved_by or m.modified_by
		its = items.get(req, [])
		if not its:
			continue
		groups.append(
			{
				"name": req,
				"creation": created,
				"requested_date": str(m.requested_date or m.creation)[:10],
				"requested_by": m.requested_by,
				"requested_by_name": names.get(m.requested_by) or m.requested_by,
				"approved_by": approver,
				"approved_by_name": names.get(approver) or approver,
				"pending": sum(1 for i in its if not i["discarded"] and not i["blocked_reason"]),
				"discarded": sum(1 for i in its if i["discarded"]),
				"blocked": sum(1 for i in its if i["blocked_reason"]),
				"buckets": its,
			}
		)
	groups.sort(key=lambda g: g["creation"], reverse=True)
	return groups


@frappe.whitelist()
def getDispatchTrucks():
	# Frappe Server Script (Type: API), api_method = getDispatchTrucks
	# Truck list for the offline Bucket Requests "Load to truck" picker:
	# every Vehicle whose "Dispatch Truck?" (custom_dispatch_truck) is UNCHECKED (0).
	# frappe.get_all ignores user permissions, so any logged-in operator can read it.
	# Response: { "status": "success", "trucks": [{"name","license_plate"}], "count" }
	frappe.response["message"] = {"status": "error", "trucks": []}
	try:
		rows = frappe.get_all(
			"Vehicle",
			filters={"custom_dispatch_truck": 0},
			fields=["name", "license_plate"],
			order_by="name asc",
			limit_page_length=0,
		)
		trucks = []
		i = 0
		while i < len(rows):
			r = rows[i]
			trucks = trucks + [{"name": r.get("name"), "license_plate": r.get("license_plate")}]
			i = i + 1
		frappe.response["message"] = {"status": "success", "trucks": trucks, "count": len(trucks)}
	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e), "trucks": []}


@frappe.whitelist()
def getFarmPlannedTrips():
	# v16: Pick List Item / Order Pick List fields are bare (bucket, trolley_id,
	# loaded_in_trolley, in_transit, transit_truck, shelf, …) — the v15 custom_*
	# names don't exist here. The OPL's pick table is `table_ytkc`, not `locations`.
	# Frappe Server Script (Type: API), api_method = getFarmPlannedTrips
	# For the cold-store attendant on the Bucket Requests app: the upcoming planned
	# trips (Bucket Request Trip) that will collect buckets from THIS farm. For each
	# trip it returns the WHOLE collection route with a live loading status per stop,
	# so the attendant can see who is holding up the run — a farm whose trolleys are
	# not yet loaded will delay everyone after it. READ-ONLY and standalone: it does
	# NOT touch the production allocation/trolley scripts.
	# Payload: { "farm": "<farm>" }  (JSON body, like fetchAllocatedBuckets)
	payload = frappe.request.get_json() or {}
	farm_name = payload.get("farm") if payload else None
	if not farm_name:
		farm_name = frappe.form_dict.get("farm")

	if not farm_name:
		frappe.response["message"] = {"status": "error", "message": "farm is required", "data": []}
	else:
		like = farm_name + " %"  # this farm's warehouses only (names start with the farm)
		# Packhouse Schedule entry of every order still waiting at this farm — the
		# same schedule the transfer dashboard shows — so an order that is scheduled
		# but not yet on a trip is not tagged "Unscheduled" in the app.
		from upande_packhouse.api.transfer_control import _schedule_map

		# Draft orders only (waiting on this farm's transfer); a submitted one is the
		# sales farm's to issue -- except a replacement it asked this farm for (ASAP).
		# Deliveries from today on: an older draft left waiting is no order the app works.
		waiting_opls = [
			r.parent
			for r in frappe.db.sql(
				"""SELECT DISTINCT pli.parent FROM `tabPick List Item` pli
				JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
				LEFT JOIN `tabSales Order` so ON so.name = opl.sales_order
				WHERE pli.parenttype = 'Order Pick List' AND pli.awaiting_transfer = 1
				  AND pli.in_transit = 0 AND IFNULL(pli.bucket, '') != ''
				  AND COALESCE(NULLIF(pli.farm, ''), SUBSTRING_INDEX(pli.source_warehouse, ' ', 1)) = %(farm)s
				  AND (opl.docstatus = 0 OR (opl.docstatus = 1 AND (IFNULL(pli.transfer_priority, '') = 'ASAP'
				       OR """
				+ _quality_b_sql()
				+ """)))
				  AND (so.delivery_date IS NULL OR so.delivery_date >= %(today)s)""",
				{"farm": farm_name, "today": frappe.utils.today()},
				as_dict=True,
			)
		]
		# OPLs the app already holds (Requests / Trolley / In Transit) keep their team,
		# schedule number and live state while they move through the tabs.
		device_opls = [o for o in (payload.get("opls") or []) if o] if isinstance(payload, dict) else []

		# Each order's Packhouse Schedule entry, read once per request (the answer for an
		# order does not depend on which others are asked with it).
		schedule_memo = {}

		def schedule_map_for(opl_list):
			ask = [o for o in dict.fromkeys(opl_list) if o and o not in schedule_memo]
			if ask:
				found = _schedule_map(opls=ask)
				for o in ask:
					schedule_memo[o] = found.get(o)
			return {o: schedule_memo[o] for o in opl_list if o and schedule_memo.get(o)}

		def schedules_for(opl_list):
			opl_list = list(dict.fromkeys(opl_list))
			if not opl_list:
				return {}
			all_schedules = schedule_map_for(opl_list)
			# Not yet on a Packhouse Schedule: fall back to the team stamped on the OPL at allocation.
			opl_teams = {}
			for o in frappe.get_all(
				"Order Pick List", filters={"name": ["in", opl_list]}, fields=["name", "team"]
			):
				opl_teams[o.name] = o.get("team") or ""
			quality_b = _quality_b_opls(opl_list)
			out = {}
			for op in opl_list:
				sc = all_schedules.get(op) or {}
				team = sc.get("team") or opl_teams.get(op) or ""
				if op in quality_b:
					# loaded onto whichever truck collects it: never waits for a schedule or a trip
					out[op] = {
						"team": team,
						"schedule": sc.get("schedule") or 0,
						"scheduled": 1,
						"quality_b": 1,
					}
				elif team or sc:
					out[op] = {"team": team, "schedule": sc.get("schedule") or 0, "scheduled": 1 if sc else 0}
			return out

		# Live state of this farm's buckets for every OPL on the device:
		# waiting -> loaded (on the truck) -> transit -> arrived (shelved at the packhouse).
		opl_states = {}
		if device_opls:
			# This farm's rows (_row_farm): the row's own farm, else its warehouse. A bucket
			# shelved at the packhouse has its source moved to the packhouse's store; its
			# origin still names this farm, so an arrived order still shows "arrived".
			has_origin = bool(frappe.get_meta("Pick List Item").get_field("origin_warehouse"))
			transfer_trucks = set(
				frappe.get_all("Vehicle", filters={"custom_dispatch_truck": ["!=", 1]}, pluck="name")
			)
			or_farm = [["farm", "=", farm_name], ["source_warehouse", "like", like]]
			fields = [
				"parent",
				"farm",
				"source_warehouse",
				"loaded_in_trolley",
				"in_transit",
				"shelved",
				"transit_truck",
				"not_found",
			]
			if has_origin:
				or_farm.append(["origin_warehouse", "like", like])
				fields.append("origin_warehouse")
			for r in frappe.get_all(
				"Pick List Item",
				filters={
					"parent": ["in", device_opls],
					"parenttype": "Order Pick List",
					"bucket": ["!=", ""],
				},
				or_filters=or_farm,
				fields=fields,
				limit_page_length=0,
			):
				if _row_farm(r) != farm_name:
					continue
				if int(r.not_found or 0):
					continue  # not in the cold room, no replacement: left out of the transfer
				# On a transfer truck: in transit (dispatched), or loaded on it and waiting
				# for the supervisor's Dispatch.
				truck_row = r.transit_truck if r.transit_truck in transfer_trucks else ""
				on_truck_row = int(r.in_transit or 0) or (int(r.loaded_in_trolley or 0) and truck_row)
				st = opl_states.setdefault(
					r.parent,
					{"total": 0, "loaded": 0, "transit": 0, "shelved": 0, "moved": 0, "trucks": set()},
				)
				# A row can carry several flags at once; "moved" counts it once.
				if int(r.loaded_in_trolley or 0) or int(r.in_transit or 0) or int(r.shelved or 0):
					st["moved"] += 1
				if on_truck_row and r.transit_truck:
					st["trucks"].add(r.transit_truck)
				st["total"] += 1
				st["loaded"] += 1 if int(r.loaded_in_trolley or 0) else 0
				st["transit"] += 1 if on_truck_row else 0
				st["shelved"] += 1 if int(r.shelved or 0) else 0
			# Buckets go in_transit as they are loaded, but the order is only "transit"
			# once its truck's trip is dispatched from the dashboard — until then it is
			# "loaded" (on the truck, waiting), the same status the dashboard shows.
			# The truck "left" this farm once its trip is dispatched, or once this farm's
			# stop is done and the truck has moved on to the next stop.
			from upande_packhouse.api.transfer_control import farm_departed

			gone = {}
			for op, st in opl_states.items():
				left = any(gone.setdefault(t, farm_departed(t, farm_name)) for t in st["trucks"])
				# "loaded" = every bucket is ON THE TRUCK (in transit, or already shelved):
				# a bucket only in a trolley is still at the farm. The app reads "loaded"
				# as on the truck, so counting trolleys here showed In Transit on the app
				# while the dashboard and the pick list said "in trolley".
				on_truck = st["transit"] + st["shelved"] == st["total"]
				if st["shelved"] == st["total"]:
					opl_states[op] = "arrived"
				elif on_truck and left:
					opl_states[op] = "transit"
				elif on_truck:
					opl_states[op] = "loaded"
				else:
					opl_states[op] = "waiting"
			# Only what a trip backs is reported: an order on a trip planned to this farm
			# or on the road from it, or one that arrived (the app then drops it). A
			# "loaded" / "in transit" flag left on pick rows with no such trip (an old
			# run, a copied site) kept the order on the phone for good.
			on_farm_trip = _farm_trip_opls(farm_name, list(opl_states), on_road=True)
			for op in [o for o, v in opl_states.items() if v != "arrived" and o not in on_farm_trip]:
				del opl_states[op]
			# An order delivering today or earlier still waiting here, on no open trip, is not
			# reported: the app drops it, as the download no longer sends it.
			waiting = [o for o, v in opl_states.items() if v == "waiting" and o not in on_farm_trip]
			if waiting:
				for op in frappe.db.sql_list(
					"""SELECT opl.name FROM `tabOrder Pick List` opl
					JOIN `tabSales Order` so ON so.name = opl.sales_order
					WHERE opl.name IN %(o)s AND so.delivery_date <= %(today)s""",
					{"o": tuple(waiting), "today": frappe.utils.today()},
				):
					del opl_states[op]
		# Trips with an order row from this farm, from the moment they are planned: a
		# trip still filling (Draft) shows too, so the farm sees its orders before the
		# truck is full; the app marks it Planned until it is dispatched (Scheduled).
		name_rows = frappe.db.sql(
			"""
            SELECT DISTINCT t.name AS name
            FROM `tabBucket Request Trip` t
            INNER JOIN `tabBucket Request Trip Order` o ON o.parent = t.name
            WHERE t.status IN ('Draft', 'Requested', 'Scheduled')
              AND ( o.farm = %(farm)s OR o.farm LIKE %(like)s OR %(farm)s LIKE CONCAT('%%', o.farm, '%%') )
              AND ( t.trip_date >= %(since)s OR IFNULL(t.loaded_buckets, 0) > 0 )
        """,
			{"farm": farm_name, "like": like, "since": _trip_from_date()},
			as_dict=True,
		)
		trip_names = [r["name"] for r in name_rows]

		if not trip_names:
			frappe.response["message"] = {
				"status": "success",
				"data": [],
				"farm": farm_name,
				"schedules": schedules_for(waiting_opls + device_opls),
				# A farm loads a trip's buckets all at once: no schedule-order check (1
				# also frees app builds that still check it).
				"allow_out_of_sequence": 1,
				# On: Bucket Requests also lists orders not on a truck yet, greyed out.
				"show_unscheduled": frappe.utils.cint(
					frappe.get_cached_doc("Production Settings").get("show_unscheduled_in_bucket_requests")
				),
				# One grouping (Production Settings ticks one): 'team' -- each team's orders in packing
				# sequence; 'order' -- per order; 'variety' -- per variety. The two flags carry the
				# same choice to app builds that read them.
				"group_by": _bucket_request_grouping(),
				"group_by_order": int(_bucket_request_grouping() in ("order", "team")),
				"group_by_team": int(_bucket_request_grouping() == "team"),
				"opl_states": opl_states,
			}
		else:
			headers = frappe.get_all(
				"Bucket Request Trip",
				filters={"name": ["in", trip_names]},
				fields=[
					"name",
					"vehicle",
					"trip_date",
					"status",
					"collection_order",
					"total_buckets",
					"capacity_buckets",
					"departed_stops",
					"heading_to",
					"route",
					"run",
					"loaded_buckets",
					"creation",
					"released_at",
				],
				order_by="trip_date asc, run asc, name asc",
				limit_page_length=0,
			)
			# When each trip was scheduled: the first change of its status to Scheduled
			# (Version log), else its release, else its creation (made Scheduled).
			scheduled_on = {}
			for v in frappe.db.sql(
				"""SELECT docname, MIN(creation) AS at FROM `tabVersion`
				WHERE ref_doctype = 'Bucket Request Trip' AND docname IN %(t)s
				  AND data LIKE %(pat)s
				GROUP BY docname""",
				{"t": tuple(trip_names), "pat": '%["status",%"Scheduled"]%'},
				as_dict=True,
			):
				scheduled_on[v.docname] = v.at
			rows = frappe.get_all(
				"Bucket Request Trip Order",
				filters={"parent": ["in", trip_names]},
				fields=[
					"parent",
					"order_pick_list",
					"order_name",
					"customer",
					"farm",
					"varieties",
					"buckets",
					"stems",
					"loaded_buckets",
				],
				limit_page_length=0,
			)

			# Each trip's numbers -- per stop and per order -- are transfer_scheduling's
			# trip_numbers, the one count the Bucket Logistics dashboard and the packhouse
			# app show too: each bucket counts on ONE trip (an order's farm portion split
			# over two runs fills the earlier run first), a shared bucket once (its other
			# orders ride with it), a deleted pick list nowhere, and an order past its
			# delivery date with nothing on a trolley or truck not on a trip still here.
			# awaiting (on a shelf) -> trolley (at the farm) -> loaded (on the truck) ->
			# transit (dispatched) -> shelved (arrived). The app closes the stop once
			# loaded + transit + shelved covers it: a bucket only on a trolley is not loaded.
			opls = list(dict.fromkeys(r.get("order_pick_list") for r in rows if r.get("order_pick_list")))
			from upande_packhouse.api.transfer_control import trip_numbers, trip_order_numbers

			numbers = trip_numbers(trip_names)

			# Orders the Requests tab lists: on a Packhouse Schedule (the farm works only
			# scheduled orders). A trip row for one that isn't has nothing for the farm to load.
			# (With the device's and waiting orders: schedules_for below reuses the read.)
			schedule_map_for(waiting_opls + device_opls + opls)
			on_schedule = schedule_map_for(opls)

			# Group order rows by trip.
			by_trip = {}
			for r in rows:
				by_trip.setdefault(r.get("parent"), []).append(r)

			def is_mine(f):
				return bool(f) and (f == farm_name or f in farm_name or farm_name in f)

			data = []
			# Orders riding on these trips with another order's buckets: their customers in one read.
			rider_opls = {
				o["opl"]
				for n in numbers.values()
				for o in n.get("orders") or []
				if o["riding"] and not o["total"] and o["opl"]
			}
			rider_customer = {}
			if rider_opls:
				rider_customer = dict(
					frappe.db.sql(
						"""SELECT opl.name, so.customer FROM `tabOrder Pick List` opl
						LEFT JOIN `tabSales Order` so ON so.name = opl.sales_order
						WHERE opl.name IN %(o)s""",
						{"o": tuple(rider_opls)},
					)
				)
			h = 0
			while h < len(headers):
				hd = headers[h]
				tn = hd["name"]
				trip_rows = by_trip.get(tn) or []
				nt = numbers.get(tn) or {}
				by = trip_order_numbers(nt)

				# The stops: every farm the trip plans, with that farm's numbers on it.
				farm_order = []
				row_of = {}
				for r in trip_rows:
					f = r.get("farm") or "?"
					if f not in farm_order:
						farm_order.append(f)
					row_of.setdefault((r.get("order_pick_list"), r.get("farm") or ""), r)
				for f in nt.get("farms") or {}:
					if (f or "?") not in farm_order:
						farm_order.append(f or "?")
				farm_map = {}
				for f in farm_order:
					fn = (nt.get("farms") or {}).get("" if f == "?" else f) or {}
					farm_map[f] = {
						k: int(fn.get(k) or 0)
						for k in (
							"planned",
							"buckets",
							"awaiting",
							"trolley",
							"loaded",
							"transit",
							"shelved",
							"total",
						)
					}

				# This farm's orders on it, each with its own numbers on this trip.
				your_orders = []
				for (opl, f), p in by.items():
					if not p["counts"] or not is_mine(f):
						continue
					moving = p["trolley"] or p["loaded"] or p["transit"] or p["shelved"]
					# Only riding with another order's buckets: listed with it (one bucket, one scan).
					rider = p["riding"] and not p["total"]
					if not rider and not ((p["total"] or p["riding"]) and (opl in on_schedule or moving)):
						continue  # nothing of it to load here (not scheduled / no buckets here)
					r = row_of.get((opl, f)) or {}
					your_orders.append(
						{
							"delivery_date": p["delivery_date"],
							"opl": opl,
							"order_name": r.get("order_name") or p["order_name"] or opl,
							"customer": r.get("customer") or rider_customer.get(opl) or "",
							"varieties": r.get("varieties") or "",
							"buckets": p["planned"],
							# Its buckets on this trip (trip_numbers): counted, else planned.
							"on_trip": p["buckets"],
							# This order's own progress at the farm, so the app can show the
							# stop for the delivery date on screen (a stop holds several dates).
							"total": p["total"],
							# loaded = on a transfer truck; trolley = only on a trolley at the farm.
							"trolley": p["trolley"],
							"loaded": p["loaded"],
							"transit": p["transit"],
							"shelved": p["shelved"],
							# Shared buckets travelling for another order on this trip.
							"riding": p["riding"],
						}
					)

				# Order the farms the way the truck drives this trip's run, then any extras.
				from upande_packhouse.api.transfer_control import (
					_stop_complete,
					_trip_run_info,
					_trip_stops,
				)

				trip_doc = frappe.get_doc("Bucket Request Trip", tn)
				run_info = _trip_run_info(trip_doc)
				seq = _trip_stops(trip_doc)
				ordered = []
				s = 0
				while s < len(seq):
					if seq[s] in farm_map:
						ordered.append(seq[s])
					s = s + 1
				s = 0
				while s < len(farm_order):
					if farm_order[s] not in ordered:
						ordered.append(farm_order[s])
					s = s + 1

				# Build the stops with a live status label; flag the first stop that is
				# not yet ready/moving as the process bottleneck.
				stops = []
				bottleneck_found = 0
				trip_transit = 0
				your_stop = 0
				farm_buckets = 0
				s = 0
				while s < len(ordered):
					f = ordered[s]
					fm = farm_map[f]
					total = fm["total"]
					awaiting = fm["awaiting"]
					trolley = fm["trolley"]
					loaded = fm["loaded"]
					transit = fm["transit"]
					shelved = fm["shelved"]
					# On the truck (or past it): a bucket only in a trolley is still at the farm.
					done_ish = loaded + transit + shelved

					status = "waiting"
					if total > 0 and shelved == total:
						status = "done"
					elif total > 0 and (transit + shelved) == total:
						status = "transit"
					elif awaiting == 0 and trolley == 0 and done_ish > 0 and total > 0:
						status = "ready"
					elif done_ish > 0 or trolley > 0:
						status = "loading"
					else:
						status = "waiting"

					delaying = 0
					if bottleneck_found == 0 and (status == "waiting" or status == "loading"):
						delaying = 1
						bottleneck_found = 1
					# Only buckets actually on the truck put the trip in transit —
					# shelved buckets are already home, not moving.
					if transit > 0:
						trip_transit = 1

					is_you = 0
					# ready: every bucket planned here is on the truck, by the rule the farm's
					# send (closeTripStop) checks -- the app enables its button from this.
					ready = 0
					if (f == farm_name) or (f and f in farm_name) or (f and farm_name in f):
						is_you = 1
						your_stop = s + 1
						farm_buckets = fm["buckets"]
						ready = 1 if _stop_complete(trip_doc, f) else 0

					stops.append(
						{
							"farm": f,
							"stop": s + 1,
							"is_you": is_you,
							"planned": fm["planned"],
							# The stop's buckets on this trip (trip_numbers), as the dashboard shows.
							"buckets": fm["buckets"],
							"total": total,
							"awaiting": awaiting,
							"trolley": trolley,
							"loaded": loaded,
							"transit": transit,
							"shelved": shelved,
							"done_count": done_ish,
							"ready": ready,
							"status": status,
							"delaying": delaying,
						}
					)
					s = s + 1

				if not your_orders:
					# Nothing current from this farm on it (e.g. only past-delivery orders).
					h = h + 1
					continue
				data.append(
					{
						"trip": tn,
						"vehicle": hd.get("vehicle") or "",
						"trip_date": str(hd.get("trip_date") or ""),
						"status": hd.get("status") or "Draft",
						# The trip's numbers (trip_numbers): whole trip, every order on it.
						"capacity": int(nt.get("capacity") or 0),
						"trip_buckets": int(nt.get("buckets") or 0),
						"numbers": {k: v for k, v in nt.items() if k != "orders"},
						"in_transit": trip_transit,
						"farm_buckets": farm_buckets,
						"your_stop": your_stop,
						"total_stops": len(stops),
						"stops": stops,
						"orders": your_orders,
						# Route progress: stops already loaded and left, and where the truck is going.
						"departed_stops": [f for f in (hd.get("departed_stops") or "").split(",") if f],
						"heading_to": hd.get("heading_to") or "",
						# The sales farm the trip delivers to (its orders' -- Remote Transfer Sales Farms).
						"sales_farm": _trip_hub_of(tn) or "",
						# Which run of the truck's route this is: one trip per run
						# (packhouse → farms → packhouse).
						"run": run_info["run"],
						"runs": run_info["runs"],
						"run_chain": run_info["run_chain"],
						"window": run_info["window"],
						# When the trip was planned, and when it was scheduled (full and
						# released to the farms).
						"created_at": str(hd.get("creation") or "")[:19],
						"scheduled_at": str(
							scheduled_on.get(tn) or hd.get("released_at") or hd.get("creation") or ""
						)[:19]
						if hd.get("status") not in ("Draft", "Requested")
						else "",
						"loaded_buckets": int(nt.get("on_truck") or 0),
						"your_stop_closed": 1
						if any(
							(f == farm_name) or (f and (f in farm_name or farm_name in f))
							for f in (hd.get("departed_stops") or "").split(",")
							if f
						)
						else 0,
					}
				)
				h = h + 1

			# A truck drives its runs one after another: only its earliest open trip is being
			# loaded now; a later run waits for the earlier one to come back.
			first_trip = {}
			for t in data:
				first_trip.setdefault(t["vehicle"], t)
			for t in data:
				first = first_trip.get(t["vehicle"])
				t["run_state"] = "current" if first is t else "later"
				t["after_run"] = first["run"] if first is not t else 0
			trip_opls = [o["opl"] for t in data for o in t["orders"] if o.get("opl")]
			frappe.response["message"] = {
				"status": "success",
				"data": data,
				"farm": farm_name,
				"schedules": schedules_for(waiting_opls + device_opls + trip_opls),
				# A farm loads a trip's buckets all at once: no schedule-order check (1
				# also frees app builds that still check it).
				"allow_out_of_sequence": 1,
				# On: Bucket Requests also lists orders not on a truck yet, greyed out.
				"show_unscheduled": frappe.utils.cint(
					frappe.get_cached_doc("Production Settings").get("show_unscheduled_in_bucket_requests")
				),
				# One grouping (Production Settings ticks one): 'team' -- each team's orders in packing
				# sequence; 'order' -- per order; 'variety' -- per variety. The two flags carry the
				# same choice to app builds that read them.
				"group_by": _bucket_request_grouping(),
				"group_by_order": int(_bucket_request_grouping() in ("order", "team")),
				"group_by_team": int(_bucket_request_grouping() == "team"),
				"opl_states": opl_states,
			}


@frappe.whitelist()
def getInTransitBuckets():
	# Frappe Server Script (Type: API), api_method = getInTransitBuckets
	# Bucket Transfers board for the packhouse coldroom/shelving person. Shows every
	# bucket that has been transferred (has a transit truck) and is currently either
	# IN TRANSIT (incoming) or SHELVED (arrived), grouped by order, filtered by the
	# order's Sales Order delivery_date. Each bucket carries its shelved flag so the
	# UI can render a green "Shelved" / grey "Not shelved" pill; each group carries
	# shelved/issued/total counts so the client can bucket it into the tabs:
	#   none shelved -> not shelved ; some -> shelved ; all -> ready ; all issued -> issued.
	# Payload: { "from_date": "YYYY-MM-DD", "to_date": "YYYY-MM-DD" } (default: tomorrow).
	# Response: { status, from_date, to_date, groups: [{ opl_name, order_name, customer,
	#             farm, truck, delivery_date, total, shelved_count, issued_count,
	#             buckets: [{bucket_id, variety, stems, stem_length, shelf, shelved, issued}] }], count }
	frappe.response["message"] = {"status": "error", "groups": []}
	try:
		data = frappe.request.get_json() or {}
		from_date = data.get("from_date")
		to_date = data.get("to_date")
		# Default window = today and tomorrow: the coldroom preps for the next day's
		# dispatch, but a truck can still be bringing in buckets for today's orders.
		if not from_date:
			from_date = str(frappe.utils.today())
		if not to_date:
			to_date = str(frappe.utils.add_days(frappe.utils.today(), 1))

		# Only buckets that came from a remote farm on a truck. The hub (Kapkolia) and
		# the other sales farms (Karen) pack their own stock: those pick rows carry a
		# transit_truck too (the export truck/agent, e.g. "FLS", "DXB") and get issued,
		# but were never shelved as a transfer -- they showed in Issued as "Not shelved".
		ps = frappe.get_cached_doc("Production Settings")
		sales_farms = {
			r.farm for r in (ps.get("shelf_locations") or []) if r.enabled and r.sales_shelf and r.farm
		}
		sales_farms |= {r.farm for r in ps.get("sales_farms") or [] if r.farm}
		# At the hub but not shelved yet: its arrival stamp (a trolley scanned in, or the truck
		# stamped arrived there).
		arrived_sql = (
			"(pli.arrived_at IS NOT NULL)" if frappe.db.has_column("Pick List Item", "arrived_at") else "0"
		)
		rows = frappe.db.sql(
			"""
            SELECT pli.parent AS opl_name, pli.bucket AS bucket_id,
                   pli.item_name AS variety, pli.item_code AS item_code,
                   pli.stem_length AS stem_length, pli.stock_qty AS stems,
                   pli.transit_truck AS truck, pli.shelf AS shelf,
                   pli.shelved AS shelved, pli.issued AS issued, """
			+ arrived_sql
			+ """ AS arrived,
                   opl.order_name AS order_name, opl.customer AS customer,
                   opl.farm AS farm, opl.creation AS created,
                   so.delivery_date AS delivery_date, """
			+ _quality_b_sql()
			+ """ AS quality_b
            -- Driven from the day's Sales Orders (indexed on delivery_date)
            -- down to their pick lists, rather than scanning every pick row.
            FROM `tabSales Order` so
            INNER JOIN `tabOrder Pick List` opl ON opl.sales_order = so.name
            INNER JOIN `tabPick List Item` pli
                ON pli.parent = opl.name AND pli.parenttype = 'Order Pick List'
            WHERE so.delivery_date BETWEEN %(f)s AND %(t)s
              AND ((pli.transit_truck IS NOT NULL AND pli.transit_truck != ''
                    AND (pli.in_transit = 1 OR pli.shelved = 1 OR pli.issued = 1))
                   -- scanned in off its trolley at the hub, whatever truck it came on
                   OR """
			+ arrived_sql
			+ """)
              AND COALESCE(NULLIF(pli.farm, ''),
                           SUBSTRING_INDEX(COALESCE(NULLIF(pli.source_warehouse, ''), pli.warehouse), ' ', 1),
                           '') NOT IN %(sales_farms)s
            ORDER BY so.delivery_date ASC, opl.creation DESC, pli.bucket ASC
            """,
			{"f": from_date, "t": to_date, "sales_farms": tuple(sales_farms) or ("",)},
			as_dict=True,
		)

		order_map = {}
		order_list = []
		i = 0
		while i < len(rows):
			r = rows[i]
			opl = r.get("opl_name")
			if opl not in order_map:
				grp = {
					"opl_name": opl,
					"order_name": r.get("order_name") or opl,
					"customer": r.get("customer"),
					"farm": r.get("farm"),
					"truck": r.get("truck") or "",
					"delivery_date": str(r.get("delivery_date")) if r.get("delivery_date") else "",
					"buckets": [],
					"shelved_count": 0,
					"issued_count": 0,
					# Quality B: received in one go on the app (no shelving), and issued then
					"quality_b": 1 if r.get("quality_b") else 0,
				}
				order_map[opl] = grp
				order_list = order_list + [grp]
			grp = order_map[opl]
			if not grp["truck"] and r.get("truck"):
				grp["truck"] = r.get("truck")
			if r.get("bucket_id"):
				# One entry per bucket: the pick list keeps a row per BOX, so a bucket in
				# two boxes came twice. A bucket holding another variety or stem length
				# still gets its own entry for it; stems add up across its boxes.
				key = (str(r.get("bucket_id")).upper(), r.get("item_code") or "", r.get("stem_length") or "")
				seen = grp.setdefault("_seen", {})
				b = seen.get(key)
				if b is None:
					b = {
						"bucket_id": r.get("bucket_id"),
						"variety": r.get("variety") or r.get("item_code"),
						"stems": 0,
						"stem_length": r.get("stem_length"),
						"shelf": r.get("shelf"),
						"shelved": 0,
						"issued": 0,
						"arrived": 0,
					}
					seen[key] = b
					grp["buckets"] = grp["buckets"] + [b]
				b["stems"] = (b["stems"] or 0) + (r.get("stems") or 0)
				b["shelved"] = 1 if (b["shelved"] or r.get("shelved")) else 0
				b["issued"] = 1 if (b["issued"] or r.get("issued")) else 0
				b["arrived"] = 1 if (b["arrived"] or r.get("arrived") or b["shelved"]) else 0
				b["shelf"] = b["shelf"] or r.get("shelf")
			i = i + 1

		groups = []
		j = 0
		while j < len(order_list):
			g = order_list[j]
			g.pop("_seen", None)
			# Counted per bucket (a bucket split by variety/length is still one bucket).
			ids = {str(b["bucket_id"]).upper() for b in g["buckets"]}
			g["total"] = len(ids)
			g["shelved_count"] = len({str(b["bucket_id"]).upper() for b in g["buckets"] if b["shelved"]})
			g["issued_count"] = len({str(b["bucket_id"]).upper() for b in g["buckets"] if b["issued"]})
			g["arrived_count"] = len({str(b["bucket_id"]).upper() for b in g["buckets"] if b["arrived"]})
			groups = groups + [g]
			j = j + 1

		# Shelved at the hub in the schedule's order, as everything else moves: each
		# order's team and place on its latest Packhouse Schedule, listed in sequence
		# steps (every team's #1, then #2 ...), the unscheduled after; the first order
		# with a bucket still to shelve is "shelve next".
		sched = {}
		if groups:
			for r in frappe.db.sql(
				"""SELECT pso.order_pick_list, ps.team, pso.sequence FROM `tabPackhouse Schedule Order` pso
				JOIN `tabPackhouse Schedule` ps ON ps.name = pso.parent
				WHERE pso.order_pick_list IN %(o)s ORDER BY ps.schedule_date ASC, ps.modified ASC""",
				{"o": tuple(g["opl_name"] for g in groups)},
				as_dict=True,
			):
				sched[r.order_pick_list] = r
		for g in groups:
			sc = sched.get(g["opl_name"])
			g["schedule"] = int(sc.sequence or 0) if sc else 0
			g["team"] = (sc.team if sc else "") or ""
		groups.sort(key=lambda g: (not g["schedule"], g["schedule"], g["team"], g["delivery_date"]))
		first = next(
			(
				g
				for g in groups
				if g["shelved_count"] < g["total"] and not g["issued_count"] and not g["quality_b"]
			),
			None,
		)
		for g in groups:
			g["shelve_next"] = g is first

		frappe.response["message"] = {
			"status": "success",
			"from_date": from_date,
			"to_date": to_date,
			"groups": groups,
			"count": len(groups),
		}
	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e), "groups": []}


@frappe.whitelist()
def getSavedTrolleys():
	# v16: Pick List Item / Order Pick List fields are bare (bucket, trolley_id,
	# loaded_in_trolley, in_transit, transit_truck, shelf, …) — the v15 custom_*
	# names don't exist here. The OPL's pick table is `table_ytkc`, not `locations`.
	try:
		farm = frappe.form_dict.get("farm")
		if not farm:
			frappe.throw("farm is required")

		# Today's allocations only — OPLs created today. A trolley saved against an
		# older (yesterday's) pick list must not linger in today's list.
		opl_today = frappe.get_all(
			"Order Pick List",
			filters={"creation": [">=", frappe.utils.nowdate()]},
			fields=["name"],
			pluck="name",
		)

		rows = frappe.get_all(
			"Pick List Item",
			filters={
				"source_warehouse": ["like", farm + "%"],  # v16: warehouse is empty on pick rows
				"loaded_in_trolley": 1,
				"in_transit": 0,
				"trolley_id": ["is", "set"],
				"parent": ["in", opl_today],
			},
			fields=[
				"parent as opl_name",
				"trolley_id as trolley_id",
				"bucket as bucket_id",
				"item_code",
				"item_name",
				"shelf as shelf_location",
				"stem_length as stem_length",
				"qty",
				"uom",
				"transit_truck as truck",
				"source_warehouse as warehouse",
			],
			order_by="trolley_id asc, idx asc",
		)

		trolley_map = {}
		for row in rows:
			tid = row.get("trolley_id")
			if tid not in trolley_map:
				trolley_map[tid] = {"trolley_id": tid, "truck_id": "", "buckets": []}
			trolley_map[tid]["buckets"].append(
				{
					"opl_name": row.get("opl_name"),
					"bucket_id": row.get("bucket_id"),
					"item_code": row.get("item_code"),
					"item_name": row.get("item_name"),
					"shelf_location": row.get("shelf_location"),
					"stem_length": row.get("stem_length"),
					"qty": row.get("qty"),
					"uom": row.get("uom"),
					"truck": row.get("truck"),
					"warehouse": row.get("warehouse"),
				}
			)

		trolleys = list(trolley_map.values())

		frappe.response["message"] = {"status": "success", "data": trolleys}

	except Exception as e:
		frappe.log_error("getSavedTrolleys error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def getShelfAvailability():
	varieties = frappe.form_dict.get("varieties")
	stem_length = frappe.form_dict.get("stem_length")

	if isinstance(varieties, str):
		try:
			varieties = json.loads(varieties)
		except Exception:
			varieties = [v.strip() for v in varieties.split(",") if v.strip()]

	if not varieties:
		frappe.response["availability"] = {}
	else:
		item_filters = {"variety": ["in", varieties]}
		if stem_length:
			item_filters["stem_length"] = stem_length

		rows = frappe.get_all("Shelf Item", filters=item_filters, fields=["variety", "stem_qty", "parent"])
		parents = list({r.parent for r in rows if r.parent})
		shelf_farm = {}
		if parents:
			for s in frappe.get_all("Shelf", filters={"name": ["in", parents]}, fields=["name", "farm"]):
				shelf_farm[s.name] = s.farm or "Unknown"

		agg = {}
		for r in rows:
			farm = shelf_farm.get(r.parent) or "Unknown"
			agg.setdefault(r.variety, {})
			agg[r.variety][farm] = agg[r.variety].get(farm, 0) + (r.stem_qty or 0)

		frappe.response["availability"] = agg
		frappe.response["stem_length"] = stem_length


@frappe.whitelist()
def getShelvingDemand():
	# Frappe Server Script (Type: API), api_method = getShelvingDemand
	# Shelving target board: for TOMORROW's delivery date (what is processed today),
	# aggregate demand per variety from Sales Orders and compare to what is already
	# covered — reserved (Bucket Allocation Status) and physically on the shelf
	# (Shelf Item) — so the shelving person sees how much of each variety still
	# needs to be brought in, and can avoid over-shelving slow movers.
	#
	# Non-double-count rule: an allocated bucket is normally still on its shelf
	# (allocated stems are a subset of shelf stems), but once transferred it leaves
	# the shelf. So coverage per variety = MAX(on_shelf, allocated) — the greater of
	# what is physically present or what is reserved — which credits allocated stems
	# that already left the shelf without counting an allocated-still-on-shelf bucket
	# twice. target_to_shelve = max(0, demand - coverage).
	# Payload: optional { "date": "YYYY-MM-DD", "farm": "<Farm>" }.
	#   date  -> defaults to tomorrow.
	#   farm  -> when supplied, ON-SHELF and ALLOCATED are scoped to that farm's
	#            shelves (the station's farm), so the shelver sees THIS farm's
	#            coverage of tomorrow's demand. Demand stays the full tomorrow total
	#            (the target to fill). Blank farm = company-wide (all farms).
	frappe.response["message"] = {"status": "error", "rows": []}
	try:
		data = frappe.request.get_json() or {}
		target_date = data.get("date")
		if not target_date:
			target_date = str(frappe.utils.add_days(frappe.utils.today(), 1))
		farm = (data.get("farm") or "").strip()

		# Sales farms are the ones flagged sales_shelf=1 in Production Settings'
		# shelf_locations child table. The shelving guide is only relevant to a
		# sales farm (that is where allocation picks from). A non-sales farm gets a
		# clear "not applicable" so the app can hide the guide for it.
		sales_farms = {}
		ps = frappe.get_doc("Production Settings", "Production Settings")
		for loc in ps.get("shelf_locations") or []:
			if loc.get("sales_shelf"):
				sales_farms[loc.get("farm")] = 1
		is_sales_farm = 1 if (farm and farm in sales_farms) else 0
		not_applicable = bool(farm) and not is_sales_farm

		# ── Demand: tomorrow's delivery, stems per variety (stock_qty = stems) ─────
		demand_rows = frappe.db.sql(
			"""
            SELECT soi.item_code AS variety, COALESCE(SUM(soi.stock_qty), 0) AS stems
            FROM `tabSales Order Item` soi
            INNER JOIN `tabSales Order` so ON so.name = soi.parent
            WHERE so.docstatus = 1
              AND so.delivery_date = %(d)s
              AND so.company = 'Karen Roses'
              AND so.status NOT IN ('Cancelled', 'Closed')
            GROUP BY soi.item_code
            """,
			{"d": target_date},
			as_dict=True,
		)

		# ── Allocated (reserved) stems per variety, from the live allocation table.
		#    Scoped to the station's farm (shelf_farm) when a farm is supplied. ─────
		alloc_params = {}
		alloc_farm_cond = ""
		if farm:
			alloc_farm_cond = " AND shelf_farm = %(farm)s"
			alloc_params["farm"] = farm
		alloc_rows = frappe.db.sql(
			"""
            SELECT item_code AS variety, COALESCE(SUM(allocated_quantity), 0) AS stems
            FROM `tabBucket Allocation Status`
            WHERE item_code IS NOT NULL AND item_code != ''
            """
			+ alloc_farm_cond
			+ """
            GROUP BY item_code
            """,
			alloc_params,
			as_dict=True,
		)

		# ── On-shelf stems per variety. Scoped to the station's farm when supplied,
		#    else all Karen Roses farms. ────────────────────────────────────────────
		shelf_params = {}
		shelf_farm_cond = ""
		if farm:
			shelf_farm_cond = " AND sh.farm = %(farm)s"
			shelf_params["farm"] = farm
		shelf_rows = frappe.db.sql(
			"""
            SELECT si.variety AS variety, COALESCE(SUM(si.stem_qty), 0) AS stems,
                   COUNT(DISTINCT si.bucket_id) AS buckets
            FROM `tabShelf Item` si
            INNER JOIN `tabShelf` sh ON sh.name = si.parent
            INNER JOIN `tabFarm` f ON f.name = sh.farm
            WHERE si.variety IS NOT NULL AND si.variety != ''
              AND si.stem_qty > 0
              AND f.company = 'Karen Roses'
            """
			+ shelf_farm_cond
			+ """
            GROUP BY si.variety
            """,
			shelf_params,
			as_dict=True,
		)

		demand = {}
		for r in demand_rows:
			demand[r["variety"]] = float(r["stems"] or 0)
		allocated = {}
		for r in alloc_rows:
			allocated[r["variety"]] = float(r["stems"] or 0)
		shelf = {}
		shelf_buckets = {}
		for r in shelf_rows:
			shelf[r["variety"]] = float(r["stems"] or 0)
			shelf_buckets[r["variety"]] = int(r["buckets"] or 0)

		# Union of varieties that have demand (the board is demand-driven; a variety
		# with stock but no demand for tomorrow is a slow mover -> target 0, shown so
		# the shelver can SEE it is over-stocked).
		varieties = {}
		for v in demand:
			varieties[v] = 1
		for v in allocated:
			varieties[v] = 1
		for v in shelf:
			varieties[v] = 1

		rows = []
		total_demand = 0.0
		total_target = 0.0
		for v in varieties:
			dem = demand.get(v, 0.0)
			alc = allocated.get(v, 0.0)
			shf = shelf.get(v, 0.0)
			coverage = shf if shf > alc else alc  # max(shelf, allocated)
			target = dem - coverage
			if target < 0:
				target = 0.0
			rows.append(
				{
					"variety": v,
					"demand": dem,
					"allocated": alc,
					"on_shelf": shf,
					"shelf_buckets": shelf_buckets.get(v, 0),
					"coverage": coverage,
					"target_to_shelve": target,
				}
			)
			total_demand = total_demand + dem
			total_target = total_target + target

		# Biggest shelving gaps first; ties broken by demand.
		rows = sorted(rows, key=lambda x: (x["target_to_shelve"], x["demand"]), reverse=True)

		if not_applicable:
			frappe.response["message"] = {
				"status": "not_applicable",
				"date": target_date,
				"farm": farm,
				"is_sales_farm": 0,
				"rows": [],
				"totals": {"demand": 0, "target_to_shelve": 0, "varieties": 0},
			}
		else:
			frappe.response["message"] = {
				"status": "success",
				"date": target_date,
				"farm": farm,
				"is_sales_farm": is_sales_farm,
				"rows": rows,
				"totals": {
					"demand": total_demand,
					"target_to_shelve": total_target,
					"varieties": len(rows),
				},
			}
	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e), "rows": []}


@frappe.whitelist()
def getBoxTraceability():
	# getBoxTraceability — scan a box, return greenhouse->dispatch trail per bucket.
	# Live-schema safe. Buckets are reused, so each stage is the latest Stock Entry
	# for the bucket on/before the order's Sales Order date. Precise per-box via the
	# Pick List Item custom_box_id (= box number); falls back to all order buckets.
	try:
		data = frappe.form_dict
		box_name = (data.get("box_label", "") or "").strip()
		if not box_name:
			frappe.response["message"] = {"success": False, "error": "Missing box_label"}
		else:
			box = frappe.db.get_value(
				"Box Label",
				box_name,
				[
					"name",
					"order_pick_list",
					"box_number",
					"box_total_count",
					"customer",
					"length",
					"pack_rate",
					"farm",
					"customer_purchase_order",
					"consignee",
					"truck_details",
					"freight_agent",
					"delivery_point",
					"delivery_note",
					"date",
					"delivered",
					"owner",
					"creation",
				],
				as_dict=1,
			)

			if not box:
				alt = frappe.db.get_value("Box Label", {"box_label": box_name}, "name")
				if alt:
					box_name = alt
					box = frappe.db.get_value(
						"Box Label",
						box_name,
						[
							"name",
							"order_pick_list",
							"box_number",
							"box_total_count",
							"customer",
							"length",
							"pack_rate",
							"farm",
							"customer_purchase_order",
							"consignee",
							"truck_details",
							"freight_agent",
							"delivery_point",
							"delivery_note",
							"date",
							"delivered",
							"owner",
							"creation",
						],
						as_dict=1,
					)

			if not box:
				frappe.response["message"] = {"success": False, "error": "Box not found: " + box_name}
			else:
				opl = box.get("order_pick_list") or ""
				box_number = box.get("box_number")
				so_name = box.get("customer_purchase_order") or ""

				order_name = ""
				so_date = None
				so_consignee = ""
				if so_name and frappe.db.exists("Sales Order", so_name):
					so_row = frappe.db.get_value(
						"Sales Order",
						so_name,
						["custom_order_name", "creation", "custom_consignee"],
						as_dict=1,
					)
					if so_row:
						order_name = so_row.get("custom_order_name") or ""
						if so_row.get("creation"):
							so_date = str(so_row.get("creation"))[:10]
						so_consignee = so_row.get("custom_consignee") or ""
				if opl and not order_name:
					order_name = frappe.db.get_value("Order Pick List", opl, "order_name") or ""
				cutoff = (
					so_date or str(box.get("date") or box.get("creation") or "")[:10] or frappe.utils.today()
				)

				# ── Buckets in THIS box (exact via custom_box_id = box_number) ──────
				pick_rows = []
				if opl:
					pick_rows = frappe.db.sql(
						"SELECT bucket, item_code AS variety, stem_length, shelf,"
						"  custom_box_id AS box_id, owner AS picked_by, creation AS picked_on"
						" FROM `tabPick List Item`"
						" WHERE parent = %(opl)s AND parenttype = 'Order Pick List'"
						"   AND bucket IS NOT NULL AND bucket != ''"
						"   AND custom_box_id = %(bn)s"
						" ORDER BY item_code, bucket",
						{"opl": opl, "bn": box_number},
						as_dict=1,
					)
					if not pick_rows:
						# Fallback: box items not tagged -> all buckets for the order.
						pick_rows = frappe.db.sql(
							"SELECT bucket, item_code AS variety, stem_length, shelf,"
							"  custom_box_id AS box_id, owner AS picked_by, creation AS picked_on"
							" FROM `tabPick List Item`"
							" WHERE parent = %(opl)s AND parenttype = 'Order Pick List'"
							"   AND bucket IS NOT NULL AND bucket != ''"
							" ORDER BY item_code, bucket",
							{"opl": opl},
							as_dict=1,
						)

				def emp_name(val):
					if not val:
						return ""
					nm = frappe.db.get_value("Employee", val, "employee_name")
					if nm:
						return nm
					nm = frappe.db.get_value("User", val, "full_name")
					return nm or val

				def latest(entry_types, bucket, variety, need_variety):
					type_list = []
					for t in entry_types:
						type_list.append(frappe.db.escape(t))
					type_in = ", ".join(type_list)
					join = ""
					vcond = ""
					params = {"b": bucket, "cut": cutoff}
					if need_variety and variety:
						join = " INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name"
						vcond = " AND sed.item_code = %(v)s"
						params["v"] = variety
					rows = frappe.db.sql(
						"SELECT se.name AS name, se.custom_greenhouse AS greenhouse, se.farm AS farm,"
						"  se.custom_harvester AS harvester, se.custom_cut_stage AS cut_stage,"
						"  se.custom_graded_by AS graded_by, se.custom_stem_length AS stem_length,"
						"  se.custom_bunch_id AS bunch_id, se.to_warehouse AS warehouse,"
						"  se.posting_date AS pdate, se.posting_time AS ptime, se.owner AS owner"
						" FROM `tabStock Entry` se"
						+ join
						+ " WHERE se.stock_entry_type IN ("
						+ type_in
						+ ") AND se.docstatus = 1"
						"   AND se.custom_bucket_id = %(b)s AND se.posting_date <= %(cut)s"
						+ vcond
						+ " ORDER BY se.posting_date DESC, se.posting_time DESC LIMIT 1",
						params,
						as_dict=1,
					)
					return rows[0] if rows else None

				def fmt_time(t):
					s = str(t or "")
					if "." in s:
						s = s.split(".")[0]
					return s[:8]

				buckets_out = []
				for pr in pick_rows:
					b = pr.get("bucket")
					v = pr.get("variety") or ""

					h = latest(["Harvesting"], b, v, True)
					r = latest(["Receiving", "Late Receipt"], b, v, False)
					g = latest(["Grading"], b, v, False)

					# Shelving: durable Shelving Log. It keeps every shelving of the
					# bucket, so bound to the one that fed THIS order's pick (shelved
					# on/before the pick) -- otherwise a later reuse would show.
					sh = None
					picked_on = pr.get("picked_on")
					if picked_on:
						log_rows = frappe.db.sql(
							"SELECT shelf, greenhouse, stem_length, stem_qty, shelved_on, shelved_by"
							" FROM `tabShelving Log` WHERE bucket_id = %(b)s AND shelved_on <= %(p)s"
							" ORDER BY shelved_on DESC LIMIT 1",
							{"b": b, "p": picked_on},
							as_dict=1,
						)
					else:
						log_rows = frappe.db.sql(
							"SELECT shelf, greenhouse, stem_length, stem_qty, shelved_on, shelved_by"
							" FROM `tabShelving Log` WHERE bucket_id = %(b)s"
							" ORDER BY shelved_on DESC LIMIT 1",
							{"b": b},
							as_dict=1,
						)
					if log_rows:
						sh = log_rows[0]

					harvest = None
					if h:
						harvest = {
							"greenhouse": h.get("greenhouse") or "",
							"farm": h.get("farm") or "",
							"harvester": emp_name(h.get("harvester")),
							"cut_stage": h.get("cut_stage") or "",
							"date": str(h.get("pdate") or ""),
							"time": fmt_time(h.get("ptime")),
						}
					receiving = None
					if r:
						receiving = {
							"warehouse": r.get("warehouse") or "",
							"date": str(r.get("pdate") or ""),
							"time": fmt_time(r.get("ptime")),
						}
					grading = None
					if g:
						grading = {
							"graded_by": emp_name(g.get("graded_by")),
							"stem_length": g.get("stem_length") or "",
							"bunch_id": g.get("bunch_id") or "",
							"date": str(g.get("pdate") or ""),
						}
					shelving = None
					if sh:
						shelving = {
							"shelf": pr.get("shelf") or sh.get("shelf") or "",
							"greenhouse": sh.get("greenhouse") or "",
							"date": str(sh.get("shelved_on") or "")[:19],
							"shelved_by": emp_name(sh.get("shelved_by")),
						}
					elif pr.get("shelf"):
						shelving = {"shelf": pr.get("shelf"), "greenhouse": "", "date": "", "shelved_by": ""}

					picked = {
						"for_box": pr.get("box_id"),
						"date": str(pr.get("picked_on") or "")[:19],
						"picked_by": emp_name(pr.get("picked_by")),
					}

					buckets_out.append(
						{
							"bucket": b,
							"variety": v,
							"stem_length": pr.get("stem_length") or "",
							"harvest": harvest,
							"receiving": receiving,
							"grading": grading,
							"shelving": shelving,
							"picked": picked,
						}
					)

				box_out = {
					"box_label": box.get("name"),
					"box_number": box.get("box_number"),
					"box_total_count": box.get("box_total_count"),
					"order_pick_list": opl,
					"order_name": order_name,
					"customer": box.get("customer") or "",
					"length": box.get("length") or "",
					"pack_rate": box.get("pack_rate") or 0,
					"farm": box.get("farm") or "",
					"packed_on": str(box.get("creation") or "")[:19],
					"packed_by": box.get("owner") or "",
					"exact_buckets": 1 if (pick_rows and pick_rows[0].get("box_id") == box_number) else 0,
				}
				dispatch = {
					"sales_order": so_name,
					"order_name": order_name,
					"customer": box.get("customer") or "",
					"consignee": box.get("consignee") or so_consignee or "",
					"delivery_point": box.get("delivery_point") or "",
					"freight_agent": box.get("freight_agent") or "",
					"truck": box.get("truck_details") or "",
					"delivery_note": box.get("delivery_note") or "",
					"delivered": box.get("delivered") or 0,
					"date": str(box.get("date") or ""),
				}

				frappe.response["message"] = {
					"success": True,
					"box": box_out,
					"buckets": buckets_out,
					"dispatch": dispatch,
				}
	except Exception as e:
		frappe.log_error(str(e), "getBoxTraceability")
		frappe.response["message"] = {"success": False, "error": str(e)}


def _with_user_names(obj, _cache=None):
	"""Every "user" value in a traceability payload (a user id, or several joined
	by ", ") as the people's full names: the app shows names, not emails."""
	cache = {} if _cache is None else _cache

	def name(uid):
		uid = uid.strip()
		if uid not in cache:
			cache[uid] = frappe.utils.get_fullname(uid) if uid else ""
		return cache[uid]

	if isinstance(obj, dict):
		return {
			k: (
				", ".join(name(u) for u in v.split(","))
				if k == "user" and isinstance(v, str) and v
				else _with_user_names(v, cache)
			)
			for k, v in obj.items()
		}
	if isinstance(obj, list):
		return [_with_user_names(v, cache) for v in obj]
	return obj


def _greenhouse_farm(greenhouse):
	"""The farm a greenhouse (warehouse) belongs to, or None."""
	if not greenhouse or not frappe.db.has_column("Warehouse", "custom_farm"):
		return None
	return frappe.db.get_value("Warehouse", greenhouse, "custom_farm")


def _bucket_contents(shelf_bucket_id, receipt_rows):
	"""[{variety, stem_length, stems}] the bucket holds: its Shelf Item rows when `shelf_bucket_id` is given (on a
	shelf now), else `receipt_rows` (its receipt's item rows); a variety at one length once."""
	if shelf_bucket_id:
		rows = [
			(r.variety, r.stem_length, r.stem_qty)
			for r in frappe.get_all(
				"Shelf Item",
				filters={"bucket_id": shelf_bucket_id},
				fields=["variety", "stem_length", "stem_qty"],
				order_by="idx asc",
			)
		]
	else:
		rows = []
	if not any(frappe.utils.flt(r[2]) > 0 for r in rows):
		rows = [(r.get("item_code"), r.get("custom_stem_length"), r.get("qty")) for r in receipt_rows]
	merged = {}
	for variety, length, stems in rows:
		if not variety or frappe.utils.flt(stems) <= 0:
			continue
		key = (variety, length or "")
		merged[key] = merged.get(key, 0) + round(frappe.utils.flt(stems))
	return [{"variety": v, "stem_length": ln, "stems": n} for (v, ln), n in merged.items()]


def _refilled_since(shelved_on, entries, anchor):
	"""True when the bucket was harvested into again after `shelved_on`, up to the `anchor` entry of the fill being
	looked at: that shelving held an earlier fill, so its farm, length and shelf are not this one's."""
	if not (shelved_on and anchor):
		return False
	shelved_at = frappe.utils.get_datetime(shelved_on)
	anchor_at = frappe.utils.get_datetime(anchor.get("creation"))
	return any(
		se.get("stock_entry_type") == "Harvesting"
		and shelved_at < frappe.utils.get_datetime(se.get("creation")) <= anchor_at
		for se in entries
	)


@frappe.whitelist()
def getTraceability():
	# getTraceability — bucket/bunch journey for the mobile Traceability scan.
	#
	# Rewritten for the kaitet-group live schema, which differs from the schema the
	# previous version was authored against. On live, Stock Entry has NO
	# custom_harvest_batch_no / custom_farm / custom_received_bucket_id. Instead:
	#   - farm                     (Link)   — the source farm
	#   - custom_bucket_id         (Link)   — the bucket (single field, no "received" variant)
	#   - custom_receiving_batch_id(Data)   — an opaque receiving-RUN code, shared across
	#                                          many buckets, so it is NOT a per-session key
	#   - variety lives on the item rows (Stock Entry Detail.item_code), not the header
	#
	# Because a bucket is reused across many harvest sessions over time, we scope a
	# scan to the CURRENT session by anchoring on the most recent Stock Entry for the
	# bucket and clustering by date-gap: entries chained within GAP_DAYS of each other
	# form one session; a larger gap marks a boundary (prior reuse is excluded).

	WINDOW_DAYS = 5

	bucket_id = frappe.form_dict.get("bucket_id")
	bunch_id = frappe.form_dict.get("bunch_id")

	if not bucket_id and not bunch_id:
		frappe.response["data"] = {"error": "Missing bucket_id or bunch_id"}

	if bucket_id or bunch_id:
		try:
			kind = "bucket"
			scanned_bunch_id = bunch_id or ""
			anchor_grading_name = ""

			# ── Resolve bunch -> its grading SE -> bucket ──────────────────────────
			if bunch_id and not bucket_id:
				kind = "bunch"
				grading_for_bunch = frappe.get_all(
					"Stock Entry",
					filters={
						"custom_bunch_id": bunch_id,
						"stock_entry_type": "Grading",
						"docstatus": ["<", 2],
					},
					fields=["name", "custom_bucket_id"],
					order_by="creation desc",
					limit=1,
				)
				if grading_for_bunch:
					bucket_id = grading_for_bunch[0].get("custom_bucket_id") or ""
					anchor_grading_name = grading_for_bunch[0].get("name") or ""

			# ── All Stock Entries for this bucket (newest first) ───────────────────
			all_ses = []
			if bucket_id:
				all_ses = frappe.get_all(
					"Stock Entry",
					filters={"custom_bucket_id": bucket_id, "docstatus": ["<", 2]},
					fields=[
						"name",
						"owner",
						"stock_entry_type",
						"posting_date",
						"posting_time",
						"creation",
						"farm",
						"custom_greenhouse",
						"custom_stem_length",
						"custom_harvester",
						"custom_bunch_id",
						"custom_graded_by",
						"custom_issued_to",
						"custom_receiving_batch_id",
						"to_warehouse",
						"custom_cut_stage",
					],
					order_by="posting_date desc, posting_time desc, creation desc",
					limit=200,
				)

			def abs_gap_days(a, b):
				# date_diff needs a plain date; posting_date is already one, but be
				# defensive against timestamps by taking the date portion.
				ad = str(a or "").split(" ")[0]
				bd = str(b or "").split(" ")[0]
				if not ad or not bd:
					return 999
				try:
					d = frappe.utils.date_diff(ad, bd)
					return d if d >= 0 else -d
				except Exception:
					return 999

			# ── Item rows for every entry (variety + qty live on the rows, not the
			#    header) — one bulk query, used both to scope the session by variety
			#    and to total stems per stage. ───────────────────────────────────────
			all_names = [se.get("name") for se in all_ses if se.get("name")]
			parent_item = {}
			parent_qty = {}
			parent_rows = {}  # entry -> its item rows (a mixed bucket's receipt has one per variety and length)
			if all_names:
				sed_rows = frappe.get_all(
					"Stock Entry Detail",
					filters={"parent": ["in", all_names]},
					fields=["parent", "item_code", "qty", "transfer_qty", "custom_stem_length"],
				)
				for rr in sed_rows:
					p = rr.get("parent") or ""
					if not p:
						continue
					parent_rows.setdefault(p, []).append(rr)
					if p not in parent_item and rr.get("item_code"):
						parent_item[p] = rr.get("item_code")
					q = float(rr.get("transfer_qty") or rr.get("qty") or 0)
					parent_qty[p] = parent_qty.get(p, 0.0) + q

			def variety_of(se):
				return parent_item.get(se.get("name") or "", "")

			def varieties_of(se):
				return {
					(r.get("item_code") or "").strip().lower()
					for r in parent_rows.get(se.get("name") or "", [])
					if r.get("item_code")
				}

			# ── Scope to the current session by variety + a tight date window ──────
			# A bucket is reused across many sessions, and busy buckets are harvested
			# into daily, so a pure date-gap chain never breaks. The current session
			# is defined by the most recent Grading/Receiving (the current contents);
			# we keep entries of that same variety within WINDOW_DAYS of it.
			session_ses = []
			anchor = None
			if all_ses:
				if anchor_grading_name:
					for se in all_ses:
						if se.get("name") == anchor_grading_name:
							anchor = se
							break
				if anchor is None:
					for se in all_ses:  # all_ses is posting_date desc
						if se.get("stock_entry_type") in ("Grading", "Receiving", "Late Receipt"):
							anchor = se
							break
				if anchor is None:
					anchor = all_ses[0]

				anchor_variety = variety_of(anchor)
				if not anchor_variety and scanned_bunch_id:
					anchor_variety = ""  # fall back to no-variety filter below
				anchor_variety_lc = (anchor_variety or "").strip().lower()
				anchor_date = anchor.get("posting_date")
				# A mixed bucket: the session is every variety of the receipt of the anchor's fill (the
				# receipt nearest the anchor that holds its variety), not only the anchor's own variety.
				session_varieties = varieties_of(anchor) or (
					{anchor_variety_lc} if anchor_variety_lc else set()
				)
				fill_receipts = [
					se
					for se in all_ses
					if se.get("stock_entry_type") in ("Receiving", "Late Receipt")
					and abs_gap_days(anchor_date, se.get("posting_date")) <= WINDOW_DAYS
					and (not session_varieties or session_varieties & varieties_of(se))
				]
				if fill_receipts:
					anchor_at = frappe.utils.get_datetime(anchor.get("creation"))
					nearest = min(
						fill_receipts,
						key=lambda se: abs(
							(frappe.utils.get_datetime(se.get("creation")) - anchor_at).total_seconds()
						),
					)
					session_varieties = session_varieties | varieties_of(nearest)

				for se in all_ses:
					if abs_gap_days(anchor_date, se.get("posting_date")) > WINDOW_DAYS:
						continue
					sv = varieties_of(se)
					# Keep when a variety matches the session, or when we have no
					# session variety to match on, or the entry itself has none.
					if session_varieties and sv and not (sv & session_varieties):
						continue
					session_ses.append(se)

			# Split by stage, each ordered oldest-first for display.
			def by_type(types):
				out = []
				for se in session_ses:
					if se.get("stock_entry_type") in types:
						out.append(se)
				out.reverse()  # session_ses is newest-first
				return out

			harvest_ses = by_type(("Harvesting",))
			grading_ses = by_type(("Grading",))
			receive_ses = by_type(("Receiving", "Late Receipt"))
			reject_ses = by_type(("Quarantine Rejects",))

			def stage_variety(se_list):
				for se in se_list:
					v = parent_item.get(se.get("name") or "")
					if v:
						return v
				return ""

			def sum_stems(se_list):
				if not se_list:
					return None
				total = 0.0
				for se in se_list:
					total = total + parent_qty.get(se.get("name") or "", 0.0)
				return total if total else None

			harvest_qty = sum_stems(harvest_ses)
			grading_qty = sum_stems(grading_ses)
			receive_qty = sum_stems(receive_ses)

			# ── Shelf (live) / Shelving Log (durable, for issued buckets) ──────────
			shelf = None
			on_shelf_live = False
			shelf_from_log = False
			if bucket_id:
				try:
					shelf_rows = frappe.get_all(
						"Shelf Item",
						filters={"bucket_id": bucket_id},
						fields=[
							"name",
							"owner",
							"parent",
							"variety",
							"stem_length",
							"stem_qty",
							"greenhouse",
							"date_added",
						],
						order_by="date_added desc",
						limit=1,
					)
					if shelf_rows:
						shelf = shelf_rows[0]
						on_shelf_live = True
						shelf_farm_rows = frappe.get_all(
							"Shelf", filters={"name": shelf["parent"]}, fields=["farm"], limit=1
						)
						shelf["shelf_farm"] = shelf_farm_rows[0].get("farm") if shelf_farm_rows else ""
				except Exception:
					shelf = None
				if not shelf:
					try:
						log_rows = frappe.get_all(
							"Shelving Log",
							filters={"bucket_id": bucket_id},
							fields=[
								"shelf",
								"farm",
								"variety",
								"stem_length",
								"stem_qty",
								"greenhouse",
								"shelved_on",
								"shelved_by",
							],
							order_by="shelved_on desc",
							limit=1,
						)
						if log_rows and not _refilled_since(log_rows[0].get("shelved_on"), all_ses, anchor):
							lr = log_rows[0]
							shelf = {
								"parent": lr.get("shelf"),
								"owner": lr.get("shelved_by"),
								"variety": lr.get("variety"),
								"stem_length": lr.get("stem_length"),
								"stem_qty": lr.get("stem_qty"),
								"greenhouse": lr.get("greenhouse"),
								"date_added": lr.get("shelved_on"),
								"shelf_farm": lr.get("farm"),
							}
							shelf_from_log = True
					except Exception:
						shelf = None

			# ── Order Pick List allocation lines for this bucket ───────────────────
			session_start_date = ""
			if session_ses:
				session_start_date = str(session_ses[-1].get("posting_date") or "")
			opl_rows = []
			if bucket_id:
				try:
					opl_filters = {"bucket": bucket_id}
					if session_start_date:
						opl_filters["creation"] = [">=", session_start_date + " 00:00:00"]
					opl_rows = frappe.get_all(
						"Pick List Item",
						filters=opl_filters,
						fields=[
							"name",
							"owner",
							"parent",
							"issued",
							"stock_qty",
							"item_code",
							"stem_length",
							"creation",
						],
						order_by="creation desc",
						limit=50,
					)
				except Exception:
					opl_rows = []

			bunch_info = None
			has_data = harvest_ses or grading_ses or receive_ses or shelf or opl_rows
			if not has_data:
				frappe.response["data"] = {"error": "No records found for this bucket or bunch."}

			if has_data:
				rose_type = "Standards"
				if grading_ses or scanned_bunch_id:
					rose_type = "Spray Roses"

				# Primary variety: prefer receiving, then grading, then harvest, then shelf.
				variety = (
					stage_variety(receive_ses)
					or stage_variety(grading_ses)
					or stage_variety(harvest_ses)
					or (shelf or {}).get("variety")
					or ""
				)

				# Resolve the bunch (scanned, or the first grading bunch in the session).
				resolved_bunch_id = scanned_bunch_id or ""
				if not resolved_bunch_id:
					for se in grading_ses:
						if se.get("custom_bunch_id"):
							resolved_bunch_id = se.get("custom_bunch_id")
							break
				if resolved_bunch_id:
					try:
						if frappe.db.exists("Bunch QR Code", resolved_bunch_id):
							b = frappe.get_doc("Bunch QR Code", resolved_bunch_id)
							bunch_info = {
								"bunch_id": resolved_bunch_id,
								"variety": b.get("item_code") or "",
								"stem_length": b.get("stem_length") or "",
								"bunch_size": str(b.get("bunch_size") or ""),
								"farm": b.get("farm") or "",
							}
					except Exception:
						bunch_info = None

				# Bulk-resolve grader full names.
				grading_owners = set()
				for g in grading_ses:
					if g.get("owner"):
						grading_owners.add(g.get("owner"))
				user_names = {}
				if grading_owners:
					users = frappe.get_all(
						"User", filters={"name": ["in", list(grading_owners)]}, fields=["name", "full_name"]
					)
					for u in users:
						user_names[u["name"]] = u.get("full_name") or u["name"]

				# Bulk-fetch Bunch QR Code rows for every session bunch.
				bunch_ids_needed = []
				for g in grading_ses:
					bid = g.get("custom_bunch_id") or ""
					if bid and bid not in bunch_ids_needed:
						bunch_ids_needed.append(bid)
				bunch_qr_map = {}
				if bunch_ids_needed:
					try:
						qr_rows = frappe.get_all(
							"Bunch QR Code",
							filters={"name": ["in", bunch_ids_needed]},
							fields=["name", "item_code", "stem_length", "bunch_size"],
						)
						for q in qr_rows:
							bunch_qr_map[q["name"]] = q
					except Exception:
						bunch_qr_map = {}

				bunches = []
				for g in grading_ses:
					bid = g.get("custom_bunch_id") or ""
					if not bid:
						continue
					qr = bunch_qr_map.get(bid, {})
					submitter_name = user_names.get(g.get("owner") or "", g.get("owner") or "")
					bunches.append(
						{
							"bunch_id": bid,
							"variety": qr.get("item_code") or "",
							"stem_length": qr.get("stem_length") or "",
							"bunch_size": str(qr.get("bunch_size") or ""),
							"grading_se": g.get("name") or "",
							"grading_stem_length": g.get("custom_stem_length") or "",
							"graded_by": submitter_name,
							"issued_opl": g.get("custom_issued_to") or "",
						}
					)

				# Quarantine rejects removed from this bucket in the session.
				quarantine_rejected_qty = sum_stems(reject_ses) or 0.0

				number_of_stems = receive_qty or grading_qty or harvest_qty
				if number_of_stems is not None and quarantine_rejected_qty:
					net_stems = float(number_of_stems) - float(quarantine_rejected_qty)
					number_of_stems = net_stems if net_stems > 0 else 0

				issued_count = 0
				for r in opl_rows:
					if r.get("issued") == 1:
						issued_count = issued_count + 1
				on_opl = bool(opl_rows)
				on_shelf = on_shelf_live
				received = bool(receive_ses)
				graded = bool(grading_ses)

				partially_issued = issued_count > 0 and issued_count < len(opl_rows)
				fully_issued = issued_count > 0 and issued_count == len(opl_rows) and on_opl

				if fully_issued:
					status = "Issued"
				elif on_opl and (partially_issued or issued_count == 0):
					status = "Pending Issue"
				elif on_shelf:
					status = "On Shelf"
				elif received:
					status = "Received"
				elif graded:
					status = "Graded"
				else:
					status = "Harvested"

				h = harvest_ses[0] if harvest_ses else {}
				recv = receive_ses[-1] if receive_ses else {}

				stem_length = (
					(shelf or {}).get("stem_length")
					or recv.get("custom_stem_length")
					or (grading_ses[0].get("custom_stem_length") if grading_ses else "")
					or h.get("custom_stem_length")
					or ""
				)
				greenhouse_full = (
					(shelf or {}).get("greenhouse")
					or h.get("custom_greenhouse")
					or recv.get("custom_greenhouse")
					or ""
				)
				greenhouse = greenhouse_full.split(" - ")[0]
				# the farm the flowers grew at: the greenhouse's own farm, never a bunch label's (labels of
				# another farm's roll are used at times, and the harvest entry takes the label's farm)
				farm = (
					_greenhouse_farm(greenhouse_full)
					or recv.get("farm")
					or h.get("farm")
					or (shelf or {}).get("shelf_farm")
					or (bunch_info or {}).get("farm")
					or ""
				)

				# What the bucket holds, per variety and length: its shelf rows while it is on a shelf, else
				# its receipt. A mixed bucket lists them all in the header, not one variety with every stem.
				contents = _bucket_contents(
					bucket_id if on_shelf_live else None, parent_rows.get(recv.get("name") or "", [])
				)
				if contents:
					variety = ", ".join(dict.fromkeys(c["variety"] for c in contents))
					stem_length = (
						", ".join(dict.fromkeys(c["stem_length"] for c in contents if c["stem_length"]))
						or stem_length
					)
					number_of_stems = sum(c["stems"] for c in contents)

				all_dates = []
				for se in harvest_ses + grading_ses + receive_ses:
					if se.get("posting_date"):
						all_dates.append(str(se["posting_date"]))
				if shelf and shelf.get("date_added"):
					all_dates.append(str(shelf["date_added"]).split(" ")[0])
				all_dates.sort()
				latest_date = all_dates[-1] if all_dates else ""

				# Session batch code (opaque receiving-run id) for display only.
				batch_no = recv.get("custom_receiving_batch_id") or ""

				stages = []

				if harvest_ses:
					h_first = harvest_ses[0]
					h_last = harvest_ses[-1]
					harvester = h_first.get("custom_harvester") or ""
					multi_note = ""
					if len(harvest_ses) > 1:
						multi_note = " (" + str(len(harvest_ses)) + " entries)"
					stages.append(
						{
							"stage": "Harvest",
							"doc": h_last.get("name") or "",
							"date": str(h_first.get("posting_date") or ""),
							"datetime": str(h_first.get("posting_date") or "")
							+ " "
							+ str(h_first.get("posting_time") or ""),
							"variety": stage_variety(harvest_ses) or variety,
							"stem_length": h_first.get("custom_stem_length") or "",
							"qty": harvest_qty,
							"who": harvester,
							"who_kind": "payroll" if harvester else "",
							"user": h_first.get("owner") or "",
							"detail": (h_first.get("custom_greenhouse") or "").split(" - ")[0] + multi_note,
							"harvest_time": str(h_first.get("posting_time") or "").split(".")[0],
							"cut_stage": h_first.get("custom_cut_stage") or "",
						}
					)

				if grading_ses:
					g_first = grading_ses[0]
					g_last = grading_ses[-1]
					grading_submitters = []
					for g in grading_ses:
						nm = user_names.get(g.get("owner") or "", g.get("owner") or "")
						if nm and nm not in grading_submitters:
							grading_submitters.append(nm)
					grader_label = ", ".join(grading_submitters)
					stages.append(
						{
							"stage": "Grading",
							"doc": g_last.get("name") or "",
							"date": str(g_first.get("posting_date") or ""),
							"datetime": str(g_first.get("posting_date") or "")
							+ " "
							+ str(g_first.get("posting_time") or ""),
							"variety": stage_variety(grading_ses) or variety,
							"stem_length": g_first.get("custom_stem_length") or "",
							"qty": grading_qty,
							"who": grader_label,
							"who_kind": "user" if grader_label else "",
							"user": g_first.get("owner") or "",
							"detail": str(len(grading_ses)) + " bunches",
						}
					)

				if receive_ses:
					r0 = receive_ses[-1]
					stages.append(
						{
							"stage": "Receiving",
							"doc": r0.get("name") or "",
							"date": str(r0.get("posting_date") or ""),
							"datetime": str(r0.get("posting_date") or "")
							+ " "
							+ str(r0.get("posting_time") or ""),
							"receiving_time": str(r0.get("posting_time") or "").split(".")[0],
							"variety": stage_variety(receive_ses) or variety,
							"stem_length": r0.get("custom_stem_length") or "",
							"qty": receive_qty,
							"who": "",
							"who_kind": "",
							"user": r0.get("owner") or "",
							"detail": (r0.get("to_warehouse") or "").split(" - ")[0]
							+ (" (Late)" if r0.get("stock_entry_type") == "Late Receipt" else ""),
						}
					)

				if reject_ses and quarantine_rejected_qty:
					rj_first = reject_ses[0]
					rj_last = reject_ses[-1]
					stages.append(
						{
							"stage": "Quarantine Rejects",
							"doc": rj_last.get("name") or "",
							"date": str(rj_first.get("posting_date") or ""),
							"datetime": str(rj_first.get("posting_date") or "")
							+ " "
							+ str(rj_first.get("posting_time") or ""),
							"variety": variety,
							"stem_length": stem_length,
							"qty": quarantine_rejected_qty,
							"who": "",
							"who_kind": "",
							"user": rj_first.get("owner") or "",
							"detail": str(int(quarantine_rejected_qty))
							+ " stems rejected from quarantine (removed from inventory)",
						}
					)

				if shelf:
					stages.append(
						{
							"stage": "Shelving",
							"doc": shelf.get("parent") or "",
							"date": str(shelf.get("date_added") or "").split(" ")[0],
							"datetime": str(shelf.get("date_added") or ""),
							"shelving_time": (str(shelf.get("date_added") or "").split(" ")[1].split(".")[0])
							if (" " in str(shelf.get("date_added") or ""))
							else "",
							"variety": shelf.get("variety") or variety,
							"stem_length": shelf.get("stem_length") or "",
							"qty": float(shelf.get("stem_qty") or 0) or None,
							"who": "",
							"who_kind": "",
							"user": shelf.get("owner") or "",
							"detail": "Shelf "
							+ (shelf.get("parent") or "")
							+ (" (issued/cleared)" if shelf_from_log else ""),
						}
					)

				if on_opl:
					opl_to_stems = {}
					for r in opl_rows:
						parent = r.get("parent") or ""
						if not parent:
							continue
						opl_to_stems[parent] = opl_to_stems.get(parent, 0.0) + float(r.get("stock_qty") or 0)
					opl_qty_total = sum(opl_to_stems.values())
					opl_first = opl_rows[0]
					if len(opl_to_stems) == 1:
						only_opl = list(opl_to_stems.keys())[0]
						opl_label = only_opl + " — " + str(int(opl_to_stems[only_opl])) + " stems"
					else:
						opl_label = str(len(opl_to_stems)) + " OPLs — " + str(int(opl_qty_total)) + " stems"
					stages.append(
						{
							"stage": "Allocation",
							"doc": opl_first.get("parent") or "",
							"date": "",
							"datetime": "",
							"variety": opl_first.get("item_code") or variety,
							"stem_length": "",
							"qty": opl_qty_total if opl_qty_total else None,
							"who": "",
							"who_kind": "",
							"user": opl_first.get("owner") or "",
							"detail": opl_label,
						}
					)

				if issued_count > 0:
					issued_qty_total = 0.0
					issued_users = set()
					issued_opls = set()
					for r in opl_rows:
						if r.get("issued") == 1:
							issued_qty_total = issued_qty_total + float(r.get("stock_qty") or 0)
							if r.get("owner"):
								issued_users.add(r.get("owner"))
							if r.get("parent"):
								issued_opls.add(r.get("parent"))
					issued_label = (
						str(int(issued_qty_total))
						+ " stems issued ("
						+ str(issued_count)
						+ " of "
						+ str(len(opl_rows))
						+ " lines)"
					)
					stages.append(
						{
							"stage": "Issued",
							"doc": ", ".join(sorted(issued_opls)) if issued_opls else "",
							"date": "",
							"datetime": "",
							"variety": variety,
							"stem_length": "",
							"qty": issued_qty_total if issued_qty_total else None,
							"who": "",
							"who_kind": "",
							"user": ", ".join(sorted(issued_users)) if issued_users else "",
							"detail": issued_label,
						}
					)

				# ── Warnings ───────────────────────────────────────────────────────
				warnings = []
				if quarantine_rejected_qty and quarantine_rejected_qty > 0:
					warnings.append(
						str(int(quarantine_rejected_qty))
						+ " stems rejected from quarantine (Quarantine Rejects) -- removed from this bucket"
					)

				variety_lc = (variety or "").strip().lower()
				wrong_bunch_varieties = set()
				for bnch in bunches:
					bv = (bnch.get("variety") or "").strip().lower()
					if bv and variety_lc and bv != variety_lc:
						wrong_bunch_varieties.add(bnch.get("variety") or "")
				if wrong_bunch_varieties:
					warnings.append(
						"Bunches in this bucket claim variety "
						+ ", ".join(sorted(wrong_bunch_varieties))
						+ " but the session is "
						+ (variety or "?")
						+ " — physical bucket may contain mixed varieties"
					)

				varieties_seen = []
				for st in stages:
					v = (st.get("variety") or "").strip().lower()
					if v and v not in varieties_seen:
						varieties_seen.append(v)
				if len(varieties_seen) > 1:
					warnings.append("Variety differs across stages: " + ", ".join(varieties_seen))

				lengths_seen = []
				for st in stages:
					lv = (st.get("stem_length") or "").strip().lower()
					if lv and lv not in lengths_seen:
						lengths_seen.append(lv)
				if len(lengths_seen) > 1:
					warnings.append("Stem length differs across stages: " + ", ".join(lengths_seen))

				# ── Bucket Allocation Status (canonical allocation totals) ──────────
				allocation = None
				if bucket_id:
					try:
						bas_rows = frappe.get_all(
							"Bucket Allocation Status",
							filters={"bucket_id": bucket_id},
							fields=[
								"name",
								"item_code",
								"stem_length",
								"shelf_location",
								"shelf_farm",
								"total_quantity",
								"allocated_quantity",
								"available_quantity",
								"harvest_date",
							],
							order_by="modified desc",
							limit=1,
						)
						if bas_rows:
							ba = bas_rows[0]
							total = float(ba.get("total_quantity") or 0)
							alloc = float(ba.get("allocated_quantity") or 0)
							avail = float(ba.get("available_quantity") or 0)
							allocation = {
								"exists": True,
								"variety": ba.get("item_code") or "",
								"stem_length": ba.get("stem_length") or "",
								"shelf_location": ba.get("shelf_location") or "",
								"shelf_farm": ba.get("shelf_farm") or "",
								"total_quantity": total,
								"allocated_quantity": alloc,
								"available_quantity": avail,
								"is_allocated": alloc > 0,
								"fully_allocated": total > 0 and alloc >= total,
								"harvest_date": str(ba.get("harvest_date") or ""),
							}
						else:
							allocation = {
								"exists": False,
								"is_allocated": False,
								"fully_allocated": False,
								"total_quantity": 0,
								"allocated_quantity": 0,
								"available_quantity": 0,
							}
					except Exception:
						allocation = None

				# Remote transfers this bucket was trucked in (farm → packhouse): truck,
				# run and trip, when it was loaded, dispatched and shelved — or not found.
				remote_transfers = []
				if bucket_id:
					try:
						from upande_packhouse.api.transfer_control import bucket_transfer_trace

						remote_transfers = bucket_transfer_trace(bucket_id)
					except Exception:
						frappe.log_error("getTraceability: remote transfers", frappe.get_traceback())
				for tr in remote_transfers:
					if tr["state"] == "not_found":
						warnings.append(
							"Not found at {0} for {1} — left out of that transfer".format(
								tr["from_farm"], tr["order_name"]
							)
						)

				frappe.response["data"] = _with_user_names(
					{
						"remote_transfers": remote_transfers,
						"kind": kind,
						"rose_type": rose_type,
						"bucket_id": bucket_id or "",
						"bunch_id": resolved_bunch_id,
						"status": status,
						"variety": variety,
						"farm": farm,
						"greenhouse": greenhouse,
						"stem_length": stem_length,
						"number_of_stems": number_of_stems,
						"contents": contents,
						"stems_rejected": quarantine_rejected_qty or 0,
						"date": latest_date,
						"batch_no": batch_no,
						"session_size": len(bunches),
						"bunch_info": bunch_info,
						"bunches": bunches,
						"stages": stages,
						"warnings": warnings,
						"allocation": allocation,
						# where the bucket is right now: its live shelf row, blank when it is on no shelf
						"current_shelf": shelf.get("parent") if (shelf and on_shelf_live) else "",
						"current_shelf_farm": shelf.get("shelf_farm") if (shelf and on_shelf_live) else "",
						# on no shelf: the last shelf it was actually on (Shelving Log, every move) -- never the
						# allocation record's shelf, which is set at allocation and goes stale when the bucket moves
						"last_shelf": (
							""
							if (shelf and on_shelf_live) or not bucket_id
							else (
								frappe.db.sql(
									"""SELECT shelf FROM `tabShelving Log` WHERE bucket_id = %s AND IFNULL(shelf, '') != ''
									ORDER BY COALESCE(removed_on, shelved_on) DESC LIMIT 1""",
									(bucket_id,),
								)
								or [[""]]
							)[0][0]
						),
					}
				)

		except Exception as e:
			frappe.log_error("getTraceability error: " + str(e))
			frappe.response["data"] = {"error": str(e)}


@frappe.whitelist(methods=["POST"])
def clearShelfItem(shelf_item: str | None = None):
	"""Take one bucket row off its shelf -- a bucket the shelf holds on the system but not physically -- logged as
	"Shelf Cleared". Shelf Clearer role (or Administrator), checked here, not only in the app. The same as live's
	"Clear Shelf Item" Server Script, in the app so every site has it."""
	name = (shelf_item or frappe.form_dict.get("shelf_item") or "").strip()
	if not name:
		return {"status": "error", "message": "shelf_item is required"}
	if frappe.session.user != "Administrator" and "Shelf Clearer" not in frappe.get_roles():
		return {"status": "error", "message": "You need the Shelf Clearer role to use this."}
	row = frappe.db.get_value(
		"Shelf Item",
		name,
		[
			"parent",
			"bucket_id",
			"variety",
			"stem_qty",
			"stem_length",
			"farm",
			"greenhouse",
			"warehouse",
			"harvest_date",
		],
		as_dict=True,
	)
	if not row:
		return {"status": "not_found", "message": "Shelf item not found: " + name}
	frappe.delete_doc("Shelf Item", name, force=1, ignore_permissions=True)
	now = frappe.utils.now()
	open_log = frappe.db.get_value(
		"Shelving Log",
		{
			"bucket_id": row.bucket_id,
			"shelf_item": name,
			"reason": "Shelved",
			"removed_on": ["is", "not set"],
		},
		"name",
	)
	if open_log:
		frappe.db.set_value(
			"Shelving Log", open_log, {"removed_on": now, "reason": "Shelf Cleared"}, update_modified=False
		)
	else:
		frappe.get_doc(
			{
				"doctype": "Shelving Log",
				"bucket_id": row.bucket_id,
				"shelf": row.parent,
				"farm": row.farm,
				"variety": row.variety,
				"stem_length": row.stem_length,
				"stem_qty": row.stem_qty,
				"greenhouse": row.greenhouse,
				"warehouse": row.warehouse,
				"harvest_date": row.harvest_date,
				"reason": "Shelf Cleared",
				"shelved_on": now,
				"shelved_by": frappe.session.user,
				"removed_on": now,
				"shelf_item": name,
			}
		).insert(ignore_permissions=True)
	if row.parent and frappe.db.exists("Shelf", row.parent):
		frappe.db.set_value("Shelf", row.parent, "modified", now, update_modified=False)
	frappe.db.commit()
	return {"status": "success", "shelf": row.parent, "cleared": name, "bucket_id": row.bucket_id}


@frappe.whitelist(methods=["POST"])
def reconcileShelvesFromStockTake(stock_take: str | None = None, execute: int | str | None = 0):
	"""Shelf rows a Cold Store Stock Take contradicts: a bucket the take scanned as Unshelved, or as Shelved on
	another shelf, that a shelf of the take's cold store still holds. execute=0 lists them with the open Order Pick
	Lists still pointing at them; execute=1 takes them off their shelves, logged as "Shelf Cleared" (Shelf Clearer
	role or Administrator). Buckets the take did not scan, and unshelved buckets on no shelf, are left alone.
	Backs the "Reconcile Shelves" button on the Cold Store Stock Take form."""
	name = (stock_take or frappe.form_dict.get("stock_take") or "").strip()
	run = frappe.utils.cint(execute if execute is not None else frappe.form_dict.get("execute"))
	if not name:
		return {"success": False, "error": "stock_take is required"}
	if not frappe.db.exists("Cold Store Stock Take", name):
		return {"success": False, "error": f"Stock take {name} not found"}
	if run and frappe.session.user != "Administrator" and "Shelf Clearer" not in frappe.get_roles():
		return {"success": False, "error": "You need the Shelf Clearer role to remove shelf items."}

	coldstore = frappe.db.get_value("Cold Store Stock Take", name, "coldstore")
	scanned = {}
	for b in frappe.get_all(
		"Cold Store Stock Take Bucket",
		filters={"parent": name, "parenttype": "Cold Store Stock Take"},
		fields=["bucket_id", "status", "shelf"],
	):
		if b.bucket_id:
			scanned[str(b.bucket_id).upper()] = b

	stale = []
	if scanned and coldstore:
		for si in frappe.get_all(
			"Shelf Item",
			filters={"parenttype": "Shelf", "warehouse": coldstore, "bucket_id": ["in", list(scanned)]},
			fields=[
				"name",
				"parent",
				"bucket_id",
				"variety",
				"stem_length",
				"stem_qty",
				"harvest_date",
				"farm",
				"greenhouse",
				"warehouse",
			],
		):
			seen = scanned.get(str(si.bucket_id).upper())
			if seen and not (seen.status == "Shelved" and seen.shelf == si.parent):
				stale.append(si)

	ids = sorted({si.bucket_id for si in stale})
	affected = {}
	if ids:
		rows = frappe.get_all(
			"Pick List Item",
			filters={
				"bucket": ["in", ids],
				"parenttype": "Order Pick List",
				"parentfield": "table_ytkc",
				"issued": 0,
			},
			fields=["parent", "bucket", "shelf", "item_code", "stem_length", "qty", "picked_qty"],
		)
		meta = {
			o.name: o
			for o in frappe.get_all(
				"Order Pick List",
				filters={"name": ["in", list({r.parent for r in rows}) or [""]], "docstatus": ["!=", 2]},
				fields=["name", "docstatus", "sales_order", "customer", "order_name", "farm", "team"],
			)
		}
		for r in rows:
			o = meta.get(r.parent)
			if not o:
				continue
			affected.setdefault(str(r.bucket).upper(), []).append(
				{
					"opl": r.parent,
					"docstatus": o.docstatus,
					"sales_order": o.sales_order,
					"customer": o.customer,
					"order_name": o.order_name,
					"farm": o.farm,
					"team": o.team,
					"shelf_on_opl": r.shelf,
					"item_code": r.item_code,
					"stem_length": r.stem_length,
					"qty": r.qty,
					"picked_qty": r.picked_qty,
				}
			)
	opl_count = len({a["opl"] for lst in affected.values() for a in lst})

	if not run:
		return {
			"success": True,
			"dry_run": True,
			"coldstore": coldstore,
			"stale_count": len(stale),
			"stale": [dict(si, affected_opls=affected.get(str(si.bucket_id).upper(), [])) for si in stale],
			"affected_opl_count": opl_count,
		}

	removed = []
	for si in stale:
		res = clearShelfItem(si.name)
		if res.get("status") == "success":
			removed.append(
				{
					"bucket_id": si.bucket_id,
					"shelf": si.parent,
					"variety": si.variety,
					"affected_opls": affected.get(str(si.bucket_id).upper(), []),
				}
			)
	return {
		"success": True,
		"dry_run": False,
		"coldstore": coldstore,
		"removed_count": len(removed),
		"removed": removed,
		"affected_opl_count": opl_count,
	}


@frappe.whitelist(methods=["GET", "POST"])
def getShelfTraceability(shelf: str | None = None):
	"""Traceability of a shelf: the buckets on it now (what each holds, since when, the orders holding it) and its
	latest moves -- each bucket shelved onto it or taken off, and why -- newest first.
	Payload: { "shelf": "<shelf QR json or id>" }"""
	from upande_packhouse.api.not_found_report import parse_shelf

	raw = shelf or frappe.form_dict.get("shelf")
	if not raw and getattr(frappe, "request", None) and frappe.request.method == "POST":
		raw = (frappe.request.get_json(silent=True) or {}).get("shelf")
	shelf_id = parse_shelf(raw)
	if not shelf_id:
		return {"status": "error", "message": "Scan a shelf QR."}
	row = frappe.db.get_value("Shelf", shelf_id, ["name", "farm"], as_dict=True)
	if not row:
		return {"status": "error", "message": f"{shelf_id} is not a shelf."}

	today = frappe.utils.getdate(frappe.utils.nowdate())
	items = frappe.db.sql(
		"""SELECT name, bucket_id, variety, stem_length, stem_qty, greenhouse, date_added, harvest_date, owner
		FROM `tabShelf Item` WHERE parent = %s AND parenttype = 'Shelf' ORDER BY date_added""",
		(row.name,),
		as_dict=True,
	)
	ids = sorted({str(i.bucket_id).upper() for i in items if i.bucket_id})
	held = {}
	if ids:
		for a in frappe.db.sql(
			"""SELECT bas.bucket_id, bas.item_code, so.name AS sales_order, ba.quantity_allocated,
				COALESCE((SELECT o.order_name FROM `tabOrder Pick List` o WHERE o.sales_order = so.name
				          AND IFNULL(o.order_name, '') != '' LIMIT 1), so.customer, so.name) AS order_name
			FROM `tabBucket Allocation Status` bas
			JOIN `tabBucket Allocations` ba ON ba.parent = bas.name AND IFNULL(ba.cancelled, 0) = 0
				AND IFNULL(ba.issued, 0) = 0 AND ba.quantity_allocated > 0
			JOIN `tabSales Order` so ON so.name = ba.sales_order
			WHERE bas.bucket_id IN %(b)s AND bas.allocated_quantity > 0""",
			{"b": tuple(ids)},
			as_dict=True,
		):
			held.setdefault((str(a.bucket_id).upper(), a.item_code or ""), []).append(
				{"order": a.order_name, "sales_order": a.sales_order, "stems": a.quantity_allocated}
			)
	on_shelf = [
		{
			"shelf_item": i.name,  # the row Clear from shelf removes
			"bucket_id": i.bucket_id,
			"variety": i.variety or "",
			"stem_length": i.stem_length or "",
			"stems": i.stem_qty or 0,
			"greenhouse": i.greenhouse or "",
			"shelved_on": str(i.date_added or ""),
			"harvest_date": str(i.harvest_date or ""),
			"age_days": frappe.utils.date_diff(today, i.harvest_date or i.date_added)
			if (i.harvest_date or i.date_added)
			else None,
			"user": i.owner or "",
			"orders": held.get((str(i.bucket_id).upper(), i.variety or ""), []),
		}
		for i in items
	]
	history = [
		{
			"bucket_id": h.bucket_id,
			"variety": h.variety or "",
			"stem_length": h.stem_length or "",
			"stems": h.stem_qty or 0,
			"reason": h.reason or "",
			"shelved_on": str(h.shelved_on or ""),
			"removed_on": str(h.removed_on or ""),
			"user": h.shelved_by or "",
		}
		for h in frappe.db.sql(
			"""SELECT bucket_id, variety, stem_length, stem_qty, reason, shelved_on, removed_on, shelved_by
			FROM `tabShelving Log` WHERE shelf = %s
			ORDER BY COALESCE(removed_on, shelved_on) DESC LIMIT 30""",
			(row.name,),
			as_dict=True,
		)
	]
	return _with_user_names(
		{
			"status": "success",
			"shelf": row.name,
			"farm": row.farm or "",
			"capacity": 2,
			"buckets": len(ids),
			"on_shelf": on_shelf,
			"history": history,
		}
	)


@frappe.whitelist()
def gradingReplacementOptions():
	data = frappe.request.get_json()
	order_pick_list = (data.get("order_pick_list") or "").strip()
	variety = (data.get("variety") or "").strip()
	stem_length_in = (data.get("stem_length") or "").strip()
	bucket_in = (data.get("bucket_id") or "").strip()

	def farm_max_age(farm_name):
		ps = frappe.get_cached_doc("Production Settings")
		for row in ps.shelf_locations or []:
			if row.farm == farm_name and row.enabled:
				return int(frappe.utils.flt(row.max_allocation_age) or frappe.utils.flt(ps.discard_age))
		return int(frappe.utils.flt(ps.discard_age))

	def latest_harvest_dates(bucket_ids):
		if not bucket_ids:
			return {}
		placeholders = ", ".join(["%s"] * len(bucket_ids))
		hd_rows = frappe.db.sql(
			"SELECT bucket_id, harvest_date FROM ("
			" SELECT custom_bucket_id AS bucket_id, posting_date AS harvest_date,"
			" ROW_NUMBER() OVER (PARTITION BY custom_bucket_id ORDER BY creation DESC) AS rn"
			" FROM `tabStock Entry`"
			" WHERE stock_entry_type = 'Harvesting' AND docstatus = 1"
			" AND custom_bucket_id IN (" + placeholders + ")"
			" ) ranked WHERE rn = 1",
			list(bucket_ids),
			as_dict=True,
		)
		result = {}
		for r in hd_rows:
			bid = r.get("bucket_id")
			if bid:
				result[str(bid).upper()] = r.get("harvest_date")
		return result

	def sort_fifo(rows):
		# Lambda is blocked in server scripts; sort by (harvest_date, date_added)
		# via an index-keyed tuple so rows never get compared directly.
		keyed = []
		pos = 0
		for fr in rows:
			keyed.append((str(fr.get("harvest_date")), str(fr.get("date_added")), pos, fr))
			pos = pos + 1
		keyed.sort()
		return [t[3] for t in keyed]

	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if not order_pick_list or not variety:
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {"error": "order_pick_list and variety are required."}

		if order_pick_list and variety:
			try:
				item_group = frappe.db.get_value("Item", variety, "item_group") or ""
				# Varieties sit in sub-groups ("Spray Roses - Garden", ...): anything under
				# the Spray Roses tree counts, via the nested set, not a name match.
				is_spray = item_group == "Spray Roses"
				if not is_spray and item_group:
					root = frappe.db.get_value("Item Group", "Spray Roses", ["lft", "rgt"], as_dict=True)
					leaf = frappe.db.get_value("Item Group", item_group, ["lft", "rgt"], as_dict=True)
					is_spray = bool(root and leaf and root.lft <= leaf.lft and leaf.rgt <= root.rgt)

				if not is_spray:
					frappe.response["data"] = {
						"supported": False,
						"item_group": item_group,
						"candidates": [],
						"count": 0,
						"message": "Replacement is only available for Spray Roses for now.",
					}

				if is_spray:
					pli_filters = {"parent": order_pick_list, "item_code": variety}
					if bucket_in:
						pli_filters["bucket"] = bucket_in
					pli_rows = frappe.get_all(
						"Pick List Item",
						filters=pli_filters,
						fields=[
							"name",
							"stem_length",
							"shelf",
							"bucket",
							"warehouse",
							"conversion_factor",
						],
						order_by="idx asc",
						limit=1,
					)
					if not pli_rows and bucket_in:
						frappe.response["http_status_code"] = 404
						frappe.response["data"] = {
							"error": "Scanned bucket "
							+ bucket_in
							+ " isn't part of this order for "
							+ variety
							+ "."
						}
					elif not pli_rows:
						frappe.response["http_status_code"] = 404
						frappe.response["data"] = {
							"error": "No pick list line for variety "
							+ variety
							+ " on "
							+ order_pick_list
							+ "."
						}

					if pli_rows:
						pli = pli_rows[0]
						pick_list_item = pli.get("name")
						destination_bucket = pli.get("bucket") or bucket_in or ""
						stem_length = stem_length_in or (pli.get("stem_length") or "")
						shelf_name = pli.get("shelf") or ""
						conv = float(pli.get("conversion_factor") or 10) or 10.0

						farm = ""
						if shelf_name:
							shelf_meta = frappe.get_all(
								"Shelf", filters={"name": shelf_name}, fields=["farm"], limit=1
							)
							if shelf_meta:
								farm = shelf_meta[0].get("farm") or ""
						if not farm and destination_bucket:
							hv = frappe.get_all(
								"Stock Entry",
								filters={
									"custom_bucket_id": destination_bucket,
									"stock_entry_type": "Harvesting",
								},
								fields=["farm"],
								order_by="posting_date desc, creation desc",
								limit=1,
							)
							if hv:
								farm = hv[0].get("farm") or ""

						if not stem_length or not farm:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Cannot determine stem length / farm for this order line."
							}

						if stem_length and farm and _quality_b_opl(order_pick_list):
							# a Quality B order's stems come from Grade B buckets only, never fresh stock
							candidates = _quality_b_candidates(
								{
									"parent": order_pick_list,
									"bucket": destination_bucket,
									"item_code": variety,
									"stem_length": stem_length,
									"stock_qty": conv,
								},
								farm,
							)
							frappe.response["data"] = {
								"supported": True,
								"item_group": item_group,
								"pick_list_item": pick_list_item,
								"destination_bucket": destination_bucket,
								"conversion_factor": int(conv),
								"criteria": {
									"variety": variety,
									"stem_length": stem_length,
									"farm": farm,
									"grade_b": 1,
								},
								"candidates": candidates,
								"count": len(candidates),
							}
						elif stem_length and farm:
							discard_age = discard_age_for(variety)
							max_age = farm_max_age(farm)
							today = frappe.utils.nowdate()

							params = [variety, stem_length, farm]
							exclude_dest = ""
							if destination_bucket:
								exclude_dest = " AND si.bucket_id != %s"
								params.append(destination_bucket)

							base_rows = frappe.db.sql(
								"""
                                SELECT si.name AS shelf_item, si.parent AS shelf,
                                       si.bucket_id, si.variety, si.stem_length,
                                       si.stem_qty, si.date_added, si.warehouse, si.greenhouse,
                                       s.farm,
                                       COALESCE(bas.allocated_quantity, 0) AS allocated_qty,
                                       (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) AS available_qty
                                FROM `tabShelf Item` si
                                INNER JOIN `tabShelf` s ON s.name = si.parent
                                LEFT JOIN `tabBucket Allocation Status` bas
                                   ON bas.bucket_id = si.bucket_id AND bas.item_code = si.variety
                                WHERE si.variety = %s
                                  AND si.stem_length = %s
                                  AND s.farm = %s"""
								+ exclude_dest
								+ """
                                  AND (bas.in_transit = 0 OR bas.in_transit IS NULL)
                                  AND (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) > 0
                                  AND si.bucket_id NOT IN (
                                      SELECT drb.bucket_id
                                      FROM `tabDiscard Request Bucket` drb
                                      INNER JOIN `tabDiscard Request` dr ON dr.name = drb.parent
                                      WHERE dr.docstatus = 1
                                        AND drb.discarded = 0 AND drb.bucket_id IS NOT NULL
                                  )
                                LIMIT 500
                                """,
								tuple(params),
								as_dict=True,
							)

							bucket_ids = list({r.get("bucket_id") for r in base_rows if r.get("bucket_id")})
							hd_map = latest_harvest_dates(bucket_ids)

							fresh = []
							for r in base_rows:
								bid = r.get("bucket_id")
								hd = hd_map.get(str(bid).upper()) if bid else None
								if not hd:
									continue
								age_days = frappe.utils.date_diff(today, str(hd))
								if age_days >= discard_age or age_days > max_age:
									continue
								r["harvest_date"] = hd
								r["age_days"] = age_days
								fresh.append(r)

							fresh = sort_fifo(fresh)

							candidates = []
							for r in fresh:
								candidates.append(
									{
										"bucket_id": r.get("bucket_id") or "",
										"shelf": r.get("shelf") or "",
										"shelf_item": r.get("shelf_item") or "",
										"variety": r.get("variety") or "",
										"stem_length": r.get("stem_length") or "",
										"stem_qty": float(r.get("stem_qty") or 0) or None,
										"allocated_qty": float(r.get("allocated_qty") or 0),
										"available_qty": float(r.get("available_qty") or 0),
										"greenhouse": (r.get("greenhouse") or "").split(" - ")[0],
										"warehouse": r.get("warehouse") or "",
										"date_added": str(r.get("harvest_date")).split(" ")[0],
										"age_days": r.get("age_days"),
									}
								)

							frappe.response["data"] = {
								"supported": True,
								"item_group": item_group,
								"pick_list_item": pick_list_item,
								"destination_bucket": destination_bucket,
								"conversion_factor": int(conv),
								"criteria": {
									"variety": variety,
									"stem_length": stem_length,
									"farm": farm,
								},
								"candidates": candidates,
								"count": len(candidates),
							}

			except Exception as e:
				try:
					frappe.log_error(title="gradingReplacementOptions error", message=str(e))
				except Exception:
					pass
				frappe.response["http_status_code"] = 500
				frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def listBucketOpls():
	data = frappe.request.get_json()
	bucket_id = (data.get("bucket_id") or "").strip()

	if not bucket_id:
		frappe.response["http_status_code"] = 400
		frappe.response["data"] = {"error": "bucket_id is required."}

	if bucket_id:
		try:
			# Pick List Items referencing this bucket
			pli_rows = frappe.get_all(
				"Pick List Item",
				filters={"bucket": bucket_id},
				fields=[
					"name",
					"parent",
					"item_code",
					"stock_qty",
					"qty",
					"issued",
					"custom_sale_order_item",
					"stem_length",
					"creation",
				],
				order_by="creation desc",
				limit=50,
			)

			# Bulk-fetch parent OPL info for these PLIs
			opl_names = list({r["parent"] for r in pli_rows if r.get("parent")})
			opl_map = {}
			if opl_names:
				opl_rows = frappe.get_all(
					"Order Pick List",
					filters={"name": ["in", opl_names]},
					fields=[
						"name",
						"customer",
						"order_name",
						"date_created",
						"custom_total_stems",
						"docstatus",
						"team",
						"custom_business_unit",
						"sales_order",
					],
				)
				for o in opl_rows:
					opl_map[o["name"]] = o

			# Build response, grouped by Pick List Item (one row per PLI)
			opls = []
			for r in pli_rows:
				parent = r.get("parent") or ""
				o = opl_map.get(parent, {})
				stems = 0
				try:
					stems = int(float(r.get("stock_qty") or 0))
				except Exception:
					stems = 0
				bunches = 0
				try:
					bunches = int(float(r.get("qty") or 0))
				except Exception:
					bunches = 0
				opls.append(
					{
						"pick_list_item": r["name"],
						"opl_name": parent,
						"order_name": o.get("order_name") or "",
						"customer": o.get("customer") or "",
						"team": o.get("team") or "",
						"date_created": str(o.get("date_created") or ""),
						"total_stems": round(frappe.utils.flt(o.get("custom_total_stems")))
						if o.get("custom_total_stems")
						else 0,
						# No status field on this schema: the document state stands in.
						"opl_status": {0: "Draft", 1: "Submitted", 2: "Cancelled"}.get(
							o.get("docstatus"), ""
						),
						"sales_order": o.get("sales_order") or "",
						"sale_order_item": r.get("custom_sale_order_item") or "",
						"item_code": r.get("item_code") or "",
						"stem_length": r.get("stem_length") or "",
						"stems_from_this_bucket": stems,
						"bunches_from_this_bucket": bunches,
						"issued": r.get("issued") == 1,
						"creation": str(r.get("creation") or ""),
					}
				)

			frappe.response["data"] = {
				"bucket_id": bucket_id,
				"opls": opls,
				"count": len(opls),
			}

		except Exception as e:
			frappe.log_error("listBucketOpls error: " + str(e))
			frappe.response["http_status_code"] = 500
			frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def listBunchDestinations():
	data = frappe.request.get_json()
	variety = (data.get("variety") or "").strip()
	stem_length = (data.get("stem_length") or "").strip()
	farm = (data.get("farm") or "").strip()
	exclude_bucket = (data.get("exclude_bucket") or "").strip()

	def farm_max_age(farm_name):
		ps = frappe.get_cached_doc("Production Settings")
		for row in ps.shelf_locations or []:
			if row.farm == farm_name and row.enabled:
				return int(frappe.utils.flt(row.max_allocation_age) or frappe.utils.flt(ps.discard_age))
		return int(frappe.utils.flt(ps.discard_age))

	def latest_harvest_dates(bucket_ids):
		if not bucket_ids:
			return {}
		placeholders = ", ".join(["%s"] * len(bucket_ids))
		hd_rows = frappe.db.sql(
			"SELECT bucket_id, harvest_date FROM ("
			" SELECT custom_bucket_id AS bucket_id, posting_date AS harvest_date,"
			" ROW_NUMBER() OVER (PARTITION BY custom_bucket_id ORDER BY creation DESC) AS rn"
			" FROM `tabStock Entry`"
			" WHERE stock_entry_type = 'Harvesting' AND docstatus = 1"
			" AND custom_bucket_id IN (" + placeholders + ")"
			" ) ranked WHERE rn = 1",
			list(bucket_ids),
			as_dict=True,
		)
		result = {}
		for r in hd_rows:
			bid = r.get("bucket_id")
			if bid:
				result[str(bid).upper()] = r.get("harvest_date")
		return result

	def sort_fifo(rows):
		keyed = []
		pos = 0
		for fr in rows:
			keyed.append((str(fr.get("harvest_date")), str(fr.get("date_added")), pos, fr))
			pos = pos + 1
		keyed.sort()
		return [t[3] for t in keyed]

	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if not variety or not stem_length or not farm:
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {"error": "variety, stem_length and farm are required."}

		if variety and stem_length and farm:
			try:
				discard_age = discard_age_for(variety)
				max_age = farm_max_age(farm)
				today = frappe.utils.nowdate()

				params = [variety, stem_length, farm]
				extra = ""
				if exclude_bucket:
					extra = " AND si.bucket_id != %s"
					params.append(exclude_bucket)

				base_rows = frappe.db.sql(
					"""
                    SELECT si.name AS shelf_item, si.parent AS shelf,
                           si.bucket_id, si.variety, si.stem_length,
                           si.stem_qty, si.date_added, si.warehouse, si.greenhouse,
                           s.farm,
                           COALESCE(bas.allocated_quantity, 0) AS allocated_qty,
                           (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) AS available_qty
                    FROM `tabShelf Item` si
                    INNER JOIN `tabShelf` s ON s.name = si.parent
                    LEFT JOIN `tabBucket Allocation Status` bas
                       ON bas.bucket_id = si.bucket_id AND bas.item_code = si.variety
                    WHERE si.variety = %s
                      AND si.stem_length = %s
                      AND s.farm = %s"""
					+ extra
					+ """
                      AND (bas.in_transit = 0 OR bas.in_transit IS NULL)
                      AND (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) > 0
                      AND si.bucket_id NOT IN (
                          SELECT drb.bucket_id
                          FROM `tabDiscard Request Bucket` drb
                          INNER JOIN `tabDiscard Request` dr ON dr.name = drb.parent
                          WHERE dr.docstatus = 1
                            AND drb.discarded = 0 AND drb.bucket_id IS NOT NULL
                      )
                    LIMIT 500
                    """,
					tuple(params),
					as_dict=True,
				)

				bucket_ids = list({r.get("bucket_id") for r in base_rows if r.get("bucket_id")})
				hd_map = latest_harvest_dates(bucket_ids)

				fresh = []
				for r in base_rows:
					bid = r.get("bucket_id")
					hd = hd_map.get(str(bid).upper()) if bid else None
					if not hd:
						continue
					age_days = frappe.utils.date_diff(today, str(hd))
					if age_days >= discard_age or age_days > max_age:
						continue
					r["harvest_date"] = hd
					r["age_days"] = age_days
					fresh.append(r)

				fresh = sort_fifo(fresh)

				destinations = []
				for r in fresh:
					destinations.append(
						{
							"bucket_id": r.get("bucket_id") or "",
							"shelf": r.get("shelf") or "",
							"shelf_item": r.get("shelf_item") or "",
							"variety": r.get("variety") or "",
							"stem_length": r.get("stem_length") or "",
							"stem_qty": float(r.get("stem_qty") or 0) or None,
							"allocated_qty": float(r.get("allocated_qty") or 0),
							"available_qty": float(r.get("available_qty") or 0),
							"greenhouse": (r.get("greenhouse") or "").split(" - ")[0],
							"warehouse": r.get("warehouse") or "",
							"date_added": str(r.get("harvest_date")).split(" ")[0],
							"age_days": r.get("age_days"),
						}
					)

				frappe.response["data"] = {
					"criteria": {
						"variety": variety,
						"stem_length": stem_length,
						"farm": farm,
					},
					"destinations": destinations,
					"count": len(destinations),
				}

			except Exception as e:
				try:
					frappe.log_error(title="listBunchDestinations error", message=str(e))
				except Exception:
					pass
				frappe.response["http_status_code"] = 500
				frappe.response["data"] = {"error": str(e)}


def _has_pending_source_bucket():
	"""custom_pending_source_bucket is created by the add_pending_reshelving_fields
	patch; until a site migrates, reading or writing it fails with an unknown column."""
	return frappe.db.has_column("Stock Entry", "custom_pending_source_bucket")


@frappe.whitelist()
def listPendingReshelving():
	# No permission gate — viewing pending bunches is informational.
	# Action (reshelving) goes through moveBunch.

	try:
		rows = frappe.get_all(
			"Stock Entry",
			filters={
				"custom_pending_reshelving": 1,
				"stock_entry_type": "Grading",
			},
			fields=[
				"name",
				"custom_bunch_id",
				# Missing on sites that haven't run the
				# add_pending_reshelving_fields patch yet.
				*(["custom_pending_source_bucket"] if _has_pending_source_bucket() else []),
				"custom_pending_since",
				"custom_stem_length",
				"farm",
				"owner",
				"modified_by",
			],
			order_by="custom_pending_since asc",
			limit_page_length=200,
		)

		# Resolve full names of who flagged each bunch
		user_keys = set()
		for r in rows:
			if r.get("modified_by"):
				user_keys.add(r["modified_by"])
		user_names = {}
		if user_keys:
			users = frappe.get_all(
				"User",
				filters={"name": ["in", list(user_keys)]},
				fields=["name", "full_name"],
			)
			for u in users:
				user_names[u["name"]] = u.get("full_name") or u["name"]

		# Fetch corrected variety from Bunch QR Code for each bunch
		bunch_ids = list({r["custom_bunch_id"] for r in rows if r.get("custom_bunch_id")})
		bunch_meta = {}
		if bunch_ids:
			b_rows = frappe.get_all(
				"Bunch QR Code",
				filters={"name": ["in", bunch_ids]},
				fields=["name", "item_code", "stem_length", "bunch_size", "farm"],
			)
			for b in b_rows:
				bunch_meta[b["name"]] = b

		pending = []
		for r in rows:
			bid = r.get("custom_bunch_id") or ""
			b = bunch_meta.get(bid, {})
			pending.append(
				{
					"grading_se": r["name"],
					"bunch_id": bid,
					"source_bucket": r.get("custom_pending_source_bucket") or "",
					"pending_since": str(r.get("custom_pending_since") or ""),
					"variety": b.get("item_code") or "",
					"stem_length": b.get("stem_length") or r.get("custom_stem_length") or "",
					"bunch_size": str(b.get("bunch_size") or ""),
					"farm": b.get("farm") or r.get("farm") or "",
					"flagged_by": user_names.get(r.get("modified_by") or "", r.get("modified_by") or ""),
				}
			)

		frappe.response["data"] = {
			"pending": pending,
			"count": len(pending),
		}

	except Exception as e:
		frappe.log_error("listPendingReshelving error: " + str(e))
		frappe.response["http_status_code"] = 500
		frappe.response["data"] = {"error": str(e)}


def _quality_b_opl(opl_name):
	"""A Quality B (webstore) pick list: it is replaced from Grade B buckets only, never fresh stock."""
	try:
		from upande_packhouse.quality_b import is_quality_b_opl
	except ImportError:
		return False
	return bool(opl_name) and is_quality_b_opl(opl_name)


def _quality_b_candidates(pli, farm):
	"""listReplacementCandidates for a Quality B pick list's bucket: its free Grade B buckets."""
	from upande_packhouse.quality_b import replacement_candidates

	anchor = frappe._dict(
		parent=pli.get("parent"),
		bucket=pli.get("bucket") or "",
		item_code=pli.get("item_code"),
		stem_length=pli.get("stem_length") or "",
	)
	return [
		{
			"bucket_id": c.bucket_id or "",
			"shelf": c.shelf or "",
			"shelf_item": "",
			"variety": c.variety or "",
			"stem_length": c.stem_length or "",
			"stem_qty": float(c.stem_qty or 0) or None,
			"allocated_qty": 0.0,
			"available_qty": float(c.available_qty or 0),
			"greenhouse": "",
			"warehouse": c.warehouse or "",
			"date_added": str(c.harvest_date or "").split(" ")[0],
			"age_days": None,
			"grade_b": 1,
		}
		for c in replacement_candidates(anchor, farm, frappe.utils.flt(pli.get("stock_qty")), limit=100)
	]


@frappe.whitelist()
def listReplacementCandidates():
	data = frappe.request.get_json()
	bucket_id = (data.get("bucket_id") or "").strip()

	def farm_max_age(farm_name):
		ps = frappe.get_cached_doc("Production Settings")
		for row in ps.shelf_locations or []:
			if row.farm == farm_name and row.enabled:
				return int(frappe.utils.flt(row.max_allocation_age) or frappe.utils.flt(ps.discard_age))
		return int(frappe.utils.flt(ps.discard_age))

	def latest_harvest_dates(bucket_ids):
		if not bucket_ids:
			return {}
		placeholders = ", ".join(["%s"] * len(bucket_ids))
		hd_rows = frappe.db.sql(
			"SELECT bucket_id, harvest_date FROM ("
			" SELECT custom_bucket_id AS bucket_id, posting_date AS harvest_date,"
			" ROW_NUMBER() OVER (PARTITION BY custom_bucket_id ORDER BY creation DESC) AS rn"
			" FROM `tabStock Entry`"
			" WHERE stock_entry_type = 'Harvesting' AND docstatus = 1"
			" AND custom_bucket_id IN (" + placeholders + ")"
			" ) ranked WHERE rn = 1",
			list(bucket_ids),
			as_dict=True,
		)
		result = {}
		for r in hd_rows:
			bid = r.get("bucket_id")
			if bid:
				result[str(bid).upper()] = r.get("harvest_date")
		return result

	def sort_fifo(rows):
		keyed = []
		pos = 0
		for fr in rows:
			keyed.append((str(fr.get("harvest_date")), str(fr.get("date_added")), pos, fr))
			pos = pos + 1
		keyed.sort()
		return [t[3] for t in keyed]

	# Permission check
	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if not bucket_id:
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {"error": "bucket_id is required."}

		if bucket_id:
			try:
				pli_rows = frappe.get_all(
					"Pick List Item",
					filters={"bucket": bucket_id},
					fields=[
						"item_code",
						"stem_length",
						"shelf",
						"warehouse",
						"parent",
						"parenttype",
						"stock_qty",
						"bucket",
						"issued",
					],
					order_by="creation desc",
					limit=1,
				)

				variety = ""
				stem_length = ""
				shelf_name = ""
				if pli_rows:
					variety = pli_rows[0].get("item_code") or ""
					stem_length = pli_rows[0].get("stem_length") or ""
					shelf_name = pli_rows[0].get("shelf") or ""

				farm = ""
				if shelf_name:
					shelf_meta = frappe.get_all(
						"Shelf",
						filters={"name": shelf_name},
						fields=["farm"],
						limit=1,
					)
					if shelf_meta:
						farm = shelf_meta[0].get("farm") or ""

				if not farm:
					old_harvest_rows = frappe.get_all(
						"Stock Entry",
						filters={"custom_bucket_id": bucket_id, "stock_entry_type": "Harvesting"},
						fields=["farm"],
						order_by="posting_date desc, posting_time desc, creation desc",
						limit=1,
					)
					if old_harvest_rows:
						farm = old_harvest_rows[0].get("farm") or ""

				if not variety or not stem_length or not farm:
					frappe.response["http_status_code"] = 400
					frappe.response["data"] = {
						"error": "Cannot determine variety/length/farm for bucket " + bucket_id
					}

				quality_b = (
					pli_rows
					and pli_rows[0].get("parenttype") == "Order Pick List"
					and not frappe.utils.cint(pli_rows[0].get("issued"))
					and _quality_b_opl(pli_rows[0].get("parent"))
				)
				if quality_b and variety and farm:
					candidates = _quality_b_candidates(pli_rows[0], farm)
					frappe.response["data"] = {
						"criteria": {
							"variety": variety,
							"stem_length": stem_length,
							"farm": farm,
							"grade_b": 1,
						},
						"candidates": candidates,
						"count": len(candidates),
					}
				elif variety and stem_length and farm:
					discard_age = discard_age_for(variety)
					max_age = farm_max_age(farm)
					today = frappe.utils.nowdate()

					base_rows = frappe.db.sql(
						"""
                        SELECT si.name AS shelf_item, si.parent AS shelf,
                               si.bucket_id, si.variety, si.stem_length,
                               si.stem_qty, si.date_added, si.warehouse, si.greenhouse,
                               s.farm,
                               COALESCE(bas.allocated_quantity, 0) AS allocated_qty,
                               (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) AS available_qty
                        FROM `tabShelf Item` si
                        INNER JOIN `tabShelf` s ON s.name = si.parent
                        LEFT JOIN `tabBucket Allocation Status` bas
                           ON bas.bucket_id = si.bucket_id AND bas.item_code = si.variety
                        WHERE si.variety = %s
                          AND si.stem_length = %s
                          AND s.farm = %s
                          AND si.bucket_id != %s
                          AND (bas.in_transit = 0 OR bas.in_transit IS NULL)
                          AND (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) > 0
                          AND si.bucket_id NOT IN (
                              SELECT drb.bucket_id
                              FROM `tabDiscard Request Bucket` drb
                              INNER JOIN `tabDiscard Request` dr ON dr.name = drb.parent
                              WHERE dr.docstatus = 1
                                AND drb.discarded = 0 AND drb.bucket_id IS NOT NULL
                          )
                        LIMIT 500
                        """,
						(variety, stem_length, farm, bucket_id),
						as_dict=True,
					)

					bucket_ids = list({r.get("bucket_id") for r in base_rows if r.get("bucket_id")})
					hd_map = latest_harvest_dates(bucket_ids)

					fresh = []
					for r in base_rows:
						bid = r.get("bucket_id")
						hd = hd_map.get(str(bid).upper()) if bid else None
						if not hd:
							continue
						age_days = frappe.utils.date_diff(today, str(hd))
						if age_days >= discard_age or age_days > max_age:
							continue
						r["harvest_date"] = hd
						r["age_days"] = age_days
						fresh.append(r)

					fresh = sort_fifo(fresh)

					candidates = []
					for r in fresh:
						candidates.append(
							{
								"bucket_id": r.get("bucket_id") or "",
								"shelf": r.get("shelf") or "",
								"shelf_item": r.get("shelf_item") or "",
								"variety": r.get("variety") or "",
								"stem_length": r.get("stem_length") or "",
								"stem_qty": float(r.get("stem_qty") or 0) or None,
								"allocated_qty": float(r.get("allocated_qty") or 0),
								"available_qty": float(r.get("available_qty") or 0),
								"greenhouse": (r.get("greenhouse") or "").split(" - ")[0],
								"warehouse": r.get("warehouse") or "",
								"date_added": str(r.get("harvest_date")).split(" ")[0],
								"age_days": r.get("age_days"),
							}
						)

					frappe.response["data"] = {
						"criteria": {
							"variety": variety,
							"stem_length": stem_length,
							"farm": farm,
						},
						"candidates": candidates,
						"count": len(candidates),
					}

			except Exception as e:
				try:
					frappe.log_error(title="listReplacementCandidates error", message=str(e))
				except Exception:
					pass
				frappe.response["http_status_code"] = 500
				frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def loadTrolleyInTruck():
	# v16: Pick List Item / Order Pick List fields are bare (bucket, trolley_id,
	# loaded_in_trolley, in_transit, transit_truck, shelf, …) — the v15 custom_*
	# names don't exist here. The OPL's pick table is `table_ytkc`, not `locations`.
	try:
		data = frappe.form_dict.get("data")
		if not data:
			frappe.throw("No data provided")

		if isinstance(data, str):
			data = frappe.parse_json(data)

		trolley_id = data.get("trolley_id")
		transit_truck = data.get("truck_id")

		if not trolley_id:
			frappe.throw("trolley_id is required")

		if not transit_truck:
			frappe.throw("transit_truck is required")

		from upande_packhouse.api.transfer_control import TRANSFER_TRUCK_OK

		# On a transfer truck: loaded on it or on the road. transit_truck alone is no
		# proof: allocation pre-fills it with the order's delivery label ("SIM Truck").
		on_truck_flags = "pli.loaded_in_trolley = 1 OR pli.in_transit = 1"
		if frappe.db.has_column("Pick List Item", "loaded_on_truck"):
			on_truck_flags += " OR IFNULL(pli.loaded_on_truck, 0) = 1"
		on_truck = "((" + on_truck_flags + ") AND " + TRANSFER_TRUCK_OK + ")"
		# Only this load's buckets: a reused trolley id still carries its earlier loads,
		# and those are on a truck (and its trip) already. A bucket rides one truck only,
		# so they stay there and are never stamped onto this one.
		trolley_rows = frappe.db.sql(
			"""SELECT pli.name, pli.parent, pli.bucket, pli.transit_truck,
			  (IFNULL(pli.in_transit, 0) = 1 OR """
			+ on_truck
			+ """) AS on_truck
			FROM `tabPick List Item` pli
			WHERE pli.parenttype = 'Order Pick List' AND pli.trolley_id = %(t)s
			  AND pli.loaded_in_trolley = 1 AND IFNULL(pli.not_found, 0) = 0
			ORDER BY pli.parent ASC""",
			{"t": trolley_id},
			as_dict=True,
		)
		rows = [r for r in trolley_rows if not r.on_truck]
		# A bucket of this load already on another truck (under another order) stays there.
		on_other = {}
		if rows:
			for b in frappe.db.sql(
				"""SELECT pli.bucket, pli.transit_truck FROM `tabPick List Item` pli
				JOIN `tabOrder Pick List` opl ON opl.name = pli.parent AND opl.docstatus < 2
				WHERE pli.parenttype = 'Order Pick List' AND pli.bucket IN %(b)s
				  AND IFNULL(pli.not_found, 0) = 0 AND IFNULL(pli.shelved, 0) = 0 AND """
				+ on_truck
				+ """ AND UPPER(TRIM(pli.transit_truck)) != UPPER(TRIM(%(truck)s))""",
				{"b": tuple({r.bucket for r in rows if r.bucket}) or ("",), "truck": transit_truck},
				as_dict=True,
			):
				on_other[(b.bucket or "").upper()] = b.transit_truck
			rows = [r for r in rows if (r.bucket or "").upper() not in on_other]
			# A bucket several orders share is on the trolley for all of them: their rows
			# of it go on the truck too (only one order's row carries the trolley id).
			from upande_packhouse.api.transfer_control import shared_buckets

			have = {r.name for r in rows}
			for (bkt, _f), g in shared_buckets({r.bucket for r in rows if r.bucket}).items():
				if not any(n in have for names in g["rows"].values() for n in names):
					continue  # the same bucket id at another farm
				for opl_name, names in g["rows"].items():
					for n in names:
						if n not in have and bkt not in on_other:
							have.add(n)
							rows.append(frappe._dict(name=n, parent=opl_name, bucket=bkt))
		refused = "".join(" {0} is already on {1}.".format(b, t) for b, t in sorted(on_other.items()))
		# Nothing new and the trolley's buckets already on this truck: a repeated Load (the
		# reply was lost) is not an error.
		already = not rows and any(
			r.on_truck and (r.transit_truck or "").strip().upper() == str(transit_truck).strip().upper()
			for r in trolley_rows
		)

		if already:
			frappe.response["message"] = {
				"status": "success",
				"message": "Trolley "
				+ str(trolley_id)
				+ " is already loaded to "
				+ str(transit_truck)
				+ "."
				+ refused,
			}
		elif not rows:
			frappe.response["message"] = {
				"status": "error",
				"message": ("No buckets found for trolley " + str(trolley_id) + "." + refused).strip(),
			}
		else:
			opl_map = {}
			bucket_ids = []
			for row in rows:
				parent = row.get("parent")
				if parent not in opl_map:
					opl_map[parent] = []
				opl_map[parent].append(row.get("name"))
				bid = row.get("bucket")
				if bid and bid not in bucket_ids:
					bucket_ids.append(bid)

			updated_count = 0
			for opl_name, child_names in opl_map.items():
				doc = frappe.get_doc("Order Pick List", opl_name)
				for loc_row in doc.get("table_ytkc") or doc.get("locations") or []:
					if loc_row.name in child_names:
						# On the truck, not yet in transit: the bucket logistics supervisor's
						# Dispatch (packhouse app) puts the trip's buckets in transit.
						loc_row.loaded_in_trolley = 1
						loc_row.transit_truck = transit_truck
						loc_row.shelf = ""
						updated_count += 1
				doc.save(ignore_permissions=True)

			# Record the load on the truck's Bucket Request Trip so Remote Transfers
			# shows the trip; the flags above are the source of truth either way.
			loaded_rows = [row.get("name") for row in rows]
			try:
				from upande_packhouse.api.transfer_control import record_truck_load

				record_truck_load(loaded_rows)
			except Exception:
				frappe.log_error("loadTrolleyInTruck: recording trip failed", frappe.get_traceback())

			# Bulk-remove these buckets from their Shelf child tables — once loaded to
			# a truck they have physically left the remote shelf. One save per Shelf.
			shelf_removed_count = 0
			if bucket_ids:
				lower_ids = [b.lower() for b in bucket_ids]
				shelf_items = frappe.get_all(
					"Shelf Item", filters={"bucket_id": ["in", bucket_ids]}, fields=["parent"]
				)
				shelf_names = []
				for si in shelf_items:
					if si.parent not in shelf_names:
						shelf_names.append(si.parent)
				for shelf_name in shelf_names:
					shelf_doc = frappe.get_doc("Shelf", shelf_name)
					kept = [it for it in shelf_doc.items if (it.bucket_id or "").lower() not in lower_ids]
					removed = len(shelf_doc.items) - len(kept)
					if removed > 0:
						shelf_doc.items = kept
						shelf_doc.save(ignore_permissions=True)
						shelf_removed_count += removed

			frappe.db.commit()

			frappe.response["message"] = {
				"status": "success",
				"message": str(updated_count)
				+ " bucket(s) from trolley "
				+ str(trolley_id)
				+ " loaded to "
				+ str(transit_truck)
				+ ". "
				+ str(shelf_removed_count)
				+ " shelf row(s) removed."
				+ refused,
			}

	except Exception as e:
		frappe.log_error("loadTrolleyInTruck error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def moveBunch():
	data = frappe.request.get_json()
	bunch_id = (data.get("bunch_id") or "").strip()
	source_bucket_id = (data.get("source_bucket_id") or "").strip()
	new_variety = (data.get("variety") or "").strip()
	new_stem_length = (data.get("stem_length") or "").strip()
	dest_bucket_id = (data.get("dest_bucket_id") or "").strip()

	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if not bunch_id or not source_bucket_id:
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {"error": "bunch_id and source_bucket_id are required."}

		if bunch_id and source_bucket_id:
			try:
				# 1. Find the bunch's grading SE (must be in the source bucket's session)
				source_session = _bucket_session_entries(source_bucket_id)
				grading_rows = [
					g
					for g in source_session
					if g.stock_entry_type == "Grading" and g.custom_bunch_id == bunch_id
				][:1]
				if not grading_rows:
					frappe.response["http_status_code"] = 404
					frappe.response["data"] = {
						"error": "No grading record for bunch " + bunch_id + " in bucket " + source_bucket_id
					}

				if grading_rows:
					grading = grading_rows[0]
					grading_name = grading["name"]
					# The round's harvest entry (for stem_length updates)
					harvest_name = next(
						(h.name for h in source_session if h.stock_entry_type == "Harvesting"), ""
					)

					log = []

					# 2. Apply corrections to Bunch QR Code + Grading SE + paired Harvest SE
					if frappe.db.exists("Bunch QR Code", bunch_id):
						bunch_doc = frappe.get_doc("Bunch QR Code", bunch_id)
						changed = False
						if new_variety and bunch_doc.item_code != new_variety:
							bunch_doc.item_code = new_variety
							changed = True
						if new_stem_length and bunch_doc.stem_length != new_stem_length:
							bunch_doc.stem_length = new_stem_length
							changed = True
						if changed:
							bunch_doc.save(ignore_permissions=True)
							log.append("Bunch QR Code " + bunch_id + " updated")

					if new_stem_length and grading.get("custom_stem_length") != new_stem_length:
						frappe.db.set_value(
							"Stock Entry", grading_name, "custom_stem_length", new_stem_length
						)
						log.append("Grading SE " + grading_name + " stem length updated")
						if harvest_name:
							frappe.db.set_value(
								"Stock Entry", harvest_name, "custom_stem_length", new_stem_length
							)
							log.append("Harvest SE " + harvest_name + " stem length updated")

					# Propagate variety correction to the bunch's own Grading SE + paired
					# Harvest SE detail rows. Each bunch in a sprays session has its own
					# SE pair, so this only touches THIS bunch's records.
					if new_variety:
						for se_name in [grading_name] + ([harvest_name] if harvest_name else []):
							detail_rows = frappe.get_all(
								"Stock Entry Detail",
								filters={"parent": se_name},
								fields=["name", "item_code"],
							)
							for row in detail_rows:
								if row.get("item_code") != new_variety:
									frappe.db.set_value(
										"Stock Entry Detail",
										row["name"],
										{
											"item_code": new_variety,
											"item_name": new_variety,
											"description": new_variety,
										},
									)
							if detail_rows:
								log.append("SE " + se_name + " items[].item_code → " + new_variety)

					# 3. Decide what the bunch's "true" variety / length now is
					final_variety = new_variety
					final_length = new_stem_length
					if not final_variety:
						# No variety correction — use existing bunch QR's value
						if frappe.db.exists("Bunch QR Code", bunch_id):
							bq = frappe.get_doc("Bunch QR Code", bunch_id)
							final_variety = bq.get("item_code") or ""
					if not final_length:
						if frappe.db.exists("Bunch QR Code", bunch_id):
							bq = frappe.get_doc("Bunch QR Code", bunch_id)
							final_length = bq.get("stem_length") or ""

					# 4. Determine the source PLI + farm + bunch_size
					source_pli_rows = frappe.get_all(
						"Pick List Item",
						filters={"bucket": source_bucket_id},
						fields=["name", "parent", "qty", "stock_qty", "conversion_factor", "shelf"],
						order_by="creation desc",
						limit=1,
					)
					source_pli = source_pli_rows[0] if source_pli_rows else None

					# Farm of the source bucket — preferred from OPL's shelf, else from harvest SE
					source_farm = ""
					if source_pli and source_pli.get("shelf"):
						sh = frappe.get_all(
							"Shelf",
							filters={"name": source_pli["shelf"]},
							fields=["farm"],
							limit=1,
						)
						if sh:
							source_farm = sh[0].get("farm") or ""
					if not source_farm:
						source_farm = grading.get("farm") or ""

					# Bunch size in stems — from Grading SE detail rows
					bunch_size_stems = 10
					grading_items = frappe.get_all(
						"Stock Entry Detail",
						filters={"parent": grading_name},
						fields=["transfer_qty", "qty"],
					)
					ss = 0.0
					for gi in grading_items:
						ss = ss + float(gi.get("transfer_qty") or gi.get("qty") or 0)
					if ss > 0:
						bunch_size_stems = int(ss)

					# 5. Validate / locate the destination bucket
					dest_shelf_item = None
					if dest_bucket_id:
						matched = frappe.db.sql(
							"""
                            SELECT si.name AS shelf_item, si.parent AS shelf,
                                   si.bucket_id, si.variety, si.stem_length, si.stem_qty,
                                   s.farm
                            FROM `tabShelf Item` si
                            INNER JOIN `tabShelf` s ON s.name = si.parent
                            WHERE si.bucket_id = %s
                              AND si.variety = %s
                              AND si.stem_length = %s
                              AND s.farm = %s
                            LIMIT 1
                            """,
							(dest_bucket_id, final_variety, final_length, source_farm),
							as_dict=True,
						)
						if not matched:
							frappe.response["http_status_code"] = 404
							frappe.response["data"] = {
								"error": "Destination "
								+ dest_bucket_id
								+ " is not a valid shelved bucket for "
								+ final_variety
								+ " / "
								+ final_length
								+ " from "
								+ source_farm
								+ "."
							}
						if matched:
							dest_shelf_item = matched[0]

					# 6. Either move the bunch OR flag pending reshelving
					if dest_shelf_item is None and not dest_bucket_id:
						# No destination requested → flag pending
						now_ts = frappe.utils.now()
						frappe.db.set_value(
							"Stock Entry",
							grading_name,
							{
								"custom_pending_reshelving": 1,
								"custom_pending_since": now_ts,
								**(
									{"custom_pending_source_bucket": source_bucket_id}
									if _has_pending_source_bucket()
									else {}
								),
							},
						)
						log.append("Bunch flagged pending reshelving")

						# Reduce source PLI by one bunch
						if source_pli:
							new_qty = max(0, (source_pli.get("qty") or 0) - 1)
							new_stock_qty = max(0, (source_pli.get("stock_qty") or 0) - bunch_size_stems)
							if new_qty <= 0 and new_stock_qty <= 0:
								# Delete empty PLI
								frappe.delete_doc(
									"Pick List Item", source_pli["name"], force=1, ignore_permissions=True
								)
								log.append("Empty PLI deleted from " + (source_pli.get("parent") or ""))
							else:
								frappe.db.set_value(
									"Pick List Item",
									source_pli["name"],
									{
										"qty": new_qty,
										"stock_qty": new_stock_qty,
									},
								)
								log.append("Source PLI reduced to " + str(new_qty) + " bunches")

						# Clear the bunch's issued_to (it's no longer with the order)
						frappe.db.set_value("Stock Entry", grading_name, "custom_issued_to", None)

						# Decrement source bucket's Shelf Item if still shelved — the
						# bunch physically left the bucket to wait on the packhouse floor.
						src_shelf_rows = frappe.get_all(
							"Shelf Item",
							filters={"bucket_id": source_bucket_id},
							fields=["name", "parent", "stem_qty"],
							order_by="date_added desc",
							limit=1,
						)
						if src_shelf_rows:
							src_si = src_shelf_rows[0]
							src_current = 0.0
							try:
								src_current = float(src_si.get("stem_qty") or 0)
							except Exception:
								src_current = 0.0
							src_new = max(0, src_current - bunch_size_stems)
							frappe.db.set_value("Shelf Item", src_si["name"], "stem_qty", src_new)
							if src_si.get("parent"):
								frappe.db.set_value("Shelf", src_si["parent"], "modified", now_ts)
							log.append(
								"Source shelf item "
								+ str(src_si["name"])
								+ " stem_qty "
								+ str(int(src_current))
								+ " → "
								+ str(int(src_new))
							)

						frappe.db.commit()

						frappe.response["data"] = {
							"status": "pending",
							"message": "Bunch "
							+ bunch_id
							+ " moved to pending reshelving. Awaiting a matching bucket.",
							"bunch_id": bunch_id,
							"source_bucket": source_bucket_id,
							"corrected_variety": final_variety,
							"corrected_stem_length": final_length,
							"updates": log,
						}

					elif dest_shelf_item is not None:
						# Execute the move
						now_ts = frappe.utils.now()

						# a) Clear state-only fields on Grading SE — do NOT rewrite
						#    custom_bucket_id (would falsify "where this bunch was graded").
						#    Variety/length already updated above on items[] + custom_stem_length.
						frappe.db.set_value(
							"Stock Entry",
							grading_name,
							{
								"custom_pending_reshelving": 0,
								"custom_pending_since": None,
								**(
									{"custom_pending_source_bucket": None}
									if _has_pending_source_bucket()
									else {}
								),
								"custom_issued_to": None,
							},
						)

						# b) Reduce source PLI (or delete if empty)
						if source_pli:
							new_qty = max(0, (source_pli.get("qty") or 0) - 1)
							new_stock_qty = max(0, (source_pli.get("stock_qty") or 0) - bunch_size_stems)
							if new_qty <= 0 and new_stock_qty <= 0:
								frappe.delete_doc(
									"Pick List Item", source_pli["name"], force=1, ignore_permissions=True
								)
								log.append("Empty PLI deleted from " + (source_pli.get("parent") or ""))
							else:
								frappe.db.set_value(
									"Pick List Item",
									source_pli["name"],
									{
										"qty": new_qty,
										"stock_qty": new_stock_qty,
									},
								)
								log.append("Source PLI reduced to " + str(new_qty) + " bunches")
							# Touch parent OPL
							if source_pli.get("parent"):
								frappe.db.set_value(
									"Order Pick List", source_pli["parent"], "modified", now_ts
								)

						# c) Decrement source bucket's Shelf Item (if still on a shelf).
						#    The bunch physically left, so the source shelf shouldn't
						#    keep counting these stems.
						src_shelf_rows = frappe.get_all(
							"Shelf Item",
							filters={"bucket_id": source_bucket_id},
							fields=["name", "parent", "stem_qty"],
							order_by="date_added desc",
							limit=1,
						)
						if src_shelf_rows:
							src_si = src_shelf_rows[0]
							src_current = 0.0
							try:
								src_current = float(src_si.get("stem_qty") or 0)
							except Exception:
								src_current = 0.0
							src_new = max(0, src_current - bunch_size_stems)
							frappe.db.set_value("Shelf Item", src_si["name"], "stem_qty", src_new)
							if src_si.get("parent"):
								frappe.db.set_value("Shelf", src_si["parent"], "modified", now_ts)
							log.append(
								"Source shelf item "
								+ str(src_si["name"])
								+ " stem_qty "
								+ str(int(src_current))
								+ " → "
								+ str(int(src_new))
							)

						# d) Increase destination Shelf Item stems
						current = dest_shelf_item.get("stem_qty") or 0
						try:
							current = float(current)
						except Exception:
							current = 0.0
						new_stem_qty = current + bunch_size_stems
						frappe.db.set_value(
							"Shelf Item", dest_shelf_item["shelf_item"], "stem_qty", new_stem_qty
						)
						frappe.db.set_value("Shelf", dest_shelf_item["shelf"], "modified", now_ts)
						log.append(
							"Destination shelf item "
							+ str(dest_shelf_item["shelf_item"])
							+ " stem_qty "
							+ str(int(current))
							+ " → "
							+ str(int(new_stem_qty))
						)

						frappe.db.commit()

						frappe.response["data"] = {
							"status": "moved",
							"message": "Bunch "
							+ bunch_id
							+ " moved from "
							+ source_bucket_id
							+ " to "
							+ dest_bucket_id
							+ ".",
							"bunch_id": bunch_id,
							"source_bucket": source_bucket_id,
							"dest_bucket": dest_bucket_id,
							"dest_shelf": dest_shelf_item.get("shelf") or "",
							"stems_moved": bunch_size_stems,
							"corrected_variety": final_variety,
							"corrected_stem_length": final_length,
							"updates": log,
						}

			except Exception as e:
				frappe.db.rollback()
				frappe.log_error("moveBunch error: " + str(e))
				frappe.response["http_status_code"] = 500
				frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def releaseFromQuarantine():
	"""Release one bucket from quarantine: every stem of every variety leaves quarantine in one submit (see
	_resolve_bucket_quarantine for where each goes)."""
	data = frappe.request.get_json()
	bucket_id = (data.get("bucket_id") or "").strip()
	batch_no = data.get("batch_no", "")
	action = data.get("action", "")
	if not bucket_id:
		frappe.throw("bucket_id is required")
	if not batch_no:
		frappe.throw("batch_no is required")
	if action not in QUARANTINE_ACTIONS:
		frappe.throw("action must be one of: " + ", ".join(QUARANTINE_ACTIONS))
	try:
		res = _resolve_bucket_quarantine(bucket_id, batch_no, action, data.get("stems_to_release"))
	except ValueError as e:
		frappe.throw(str(e))
	frappe.db.commit()

	frappe.response["status"] = "success"
	frappe.response["message"] = "Bucket %s (Batch: %s): %s." % (res["bucket_id"], batch_no, res["detail"])
	frappe.response["stock_entries"] = res["stock_entries"]
	frappe.response["stock_entry"] = res["stock_entries"][0] if res["stock_entries"] else None
	frappe.response["accepted_stems"] = res["accepted_stems"]
	frappe.response["rejected_stems"] = res["rejected_stems"]
	frappe.response["stems_released"] = res["accepted_stems"]
	frappe.response["remaining_in_quarantine"] = res["remaining_in_quarantine"]
	frappe.response["target_warehouse"] = res["target_warehouse"]
	frappe.response["rejects_warehouse"] = res["rejects_warehouse"]


#: Where a quarantined stem goes once QC decides: (stock entry type, target warehouse key).
QUARANTINE_ACTIONS = {
	"accept": ("Quarantine Accept", "cold_store"),
	"reject": ("Quarantine Rejects", "rejects"),
	"receiving_reject": ("Quarantine Rejects", "receiving_rejects"),
	"discard": ("Discard", "rejects"),
}
RECEIVING_REJECTS_WAREHOUSE = "Kapkolia Receiving Quality B - KR"


def _accepted_into(bucket_id, item_code, since):
	"""The cold store this fill's `item_code` stems were last accepted into out of quarantine (since its receipt
	at `since`), or None: a bucket quarantined at another farm than the one that received it is there now."""
	rows = frappe.db.sql(
		"""SELECT sed.t_warehouse FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.stock_entry_type = 'Quarantine Accept'
		  AND se.custom_bucket_id = %(b)s AND sed.item_code = %(item)s AND se.creation > %(since)s
		ORDER BY se.creation DESC LIMIT 1""",
		{"b": (bucket_id or "").strip().lower(), "item": item_code, "since": since},
	)
	return rows[0][0] if rows else None


def _farm_cold_store(farm, company=None):
	"""`farm`'s receiving cold store ("Kapkolia Receiving Cold Store - KR"), or None."""
	return _farm_warehouse(farm, " Receiving Cold Store%", company)


def _farm_warehouse(farm, pattern, company=None):
	farm = (farm or "").strip()
	if not farm:
		return None
	filters = {"name": ["like", farm + pattern], "is_group": 0, "disabled": 0}
	if company:
		filters["company"] = company
	return frappe.db.get_value("Warehouse", filters, "name", order_by="name asc")


def _farm_quarantine_warehouse(farm, company=None):
	"""The quarantine store of the farm the bucket is quarantined at ("Simotwo Receiving Quarantined - KR",
	"Chepsito Quarantine - KR"): its stems stay at that farm, and accepting them puts them in its cold store.
	None when the farm has none."""
	return _farm_warehouse(farm, " %Quarantin%", company)


def _stems_held_in(bucket_id, batch_no, item_code, warehouse):
	"""Stems of this variety that this bucket's receiving batch moved into the warehouse and has not moved out."""
	if not (bucket_id and batch_no and item_code and warehouse):
		return 0
	row = frappe.db.sql(
		"""
		SELECT SUM(CASE WHEN sei.t_warehouse = %(wh)s THEN sei.qty ELSE 0 END)
		     - SUM(CASE WHEN sei.s_warehouse = %(wh)s THEN sei.qty ELSE 0 END)
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sei ON sei.parent = se.name
		WHERE se.custom_bucket_id = %(bucket)s AND se.custom_receiving_batch_id = %(batch)s
		  AND se.docstatus = 1 AND sei.item_code = %(item)s
		""",
		{"wh": warehouse, "bucket": bucket_id.strip().lower(), "batch": batch_no, "item": item_code},
	)
	return max(frappe.utils.flt(row[0][0]) if row and row[0][0] else 0, 0)


def _rejects_warehouse(company):
	"""The company's Rejects warehouse (tracked, not written off)."""
	return (
		frappe.db.get_value(
			"Warehouse",
			{"company": company, "disabled": 0, "warehouse_name": ["like", "%Reject%"]},
			"name",
		)
		or "Rejects - KR"
	)


def _stock_entry_column(fieldname, alias=None):
	"""`fieldname` of Stock Entry for a SELECT, or NULL under its name on a site without it (the harvest batch
	number is upande_harvest's field: Kaitet has no such column, and reading it failed every quarantine
	release there)."""
	column = "{0}.{1}".format(alias, fieldname) if alias else fieldname
	if frappe.db.has_column("Stock Entry", fieldname):
		return column
	return "NULL AS {0}".format(fieldname)


def _quarantine_rows(bucket_id, batch_no):
	"""Stems still in quarantine for this bucket and receiving batch, one row per variety: item_code, net, the
	quarantine warehouse, the cold store it came from and the entry that moved it in (company, cost center,
	rate, greenhouse, harvester)."""
	rows = frappe.db.sql(
		"""
		SELECT sei.item_code, sei.item_name, sei.s_warehouse, sei.t_warehouse, sei.qty, sei.cost_center,
		       sei.basic_rate, se.stock_entry_type, se.company, se.custom_greenhouse, se.custom_harvester, se.farm,
		       {harvest_batch}, se.creation
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sei ON sei.parent = se.name
		WHERE se.custom_bucket_id = %s AND se.custom_receiving_batch_id = %s AND se.docstatus = 1
		ORDER BY se.creation ASC, sei.idx ASC
		""".format(harvest_batch=_stock_entry_column("custom_harvest_batch_no", "se")),
		(bucket_id.strip().lower(), batch_no),
		as_dict=1,
	)
	out = {}
	for r in rows:
		into = "quarantin" in (r.t_warehouse or "").lower()
		out_of = "quarantin" in (r.s_warehouse or "").lower()
		if not (into or out_of) or not r.item_code:
			continue
		v = out.setdefault(r.item_code, frappe._dict(item_code=r.item_code, net=0.0, entry=None))
		if into:
			v.net += frappe.utils.flt(r.qty)
			v.entry = r  # the latest move in names the quarantine warehouse and where it came from
		if out_of:
			v.net -= frappe.utils.flt(r.qty)
	return [v for v in out.values() if v.entry and v.net > 0]


def _resolve_bucket_quarantine(bucket_id, batch_no, action, stems_to_release):
	"""Fully resolve ONE bucket out of quarantine, every variety in it, without committing (the batch endpoint
	commits once). Nothing stays in quarantine: the stems named go where the action says and the rest the other
	way --
	    accept N            -> N to the cold store it came from, the rest to Quarantine Rejects (Rejects)
	    reject N            -> N to Quarantine Rejects (Rejects), the rest back to the cold store
	    receiving_reject N  -> N to Receiving Rejects (Quality B), the rest back to the cold store
	    discard N           -> N discarded (Rejects), the rest back to the cold store
	N (stems_to_release) counts across the bucket's varieties in the order they were quarantined; left out, it
	is the whole bucket. Raises ValueError on a bad or empty bucket."""
	if action not in QUARANTINE_ACTIONS:
		raise ValueError("action must be one of: " + ", ".join(QUARANTINE_ACTIONS))
	bucket_id_lower = bucket_id.strip().lower()
	bucket_id_upper = bucket_id.strip().upper()

	rows = _quarantine_rows(bucket_id, batch_no)
	if not rows:
		raise ValueError(
			"Bucket %s (Batch: %s) has no stems remaining in quarantine." % (bucket_id_upper, batch_no)
		)
	available = int(sum(r.net for r in rows))
	wanted = available if stems_to_release in (None, "") else int(stems_to_release)
	if wanted < 0 or wanted > available:
		raise ValueError(
			"Only %s stems available in quarantine for bucket %s (Batch: %s)"
			% (available, bucket_id_upper, batch_no)
		)

	rejects_warehouse = _rejects_warehouse(rows[0].entry.company or "")

	def warehouse_for(key, entry):
		if key == "cold_store":
			# the cold store of the farm it was quarantined at; an entry with no farm recorded (before 22 Dec,
			# when every farm used Kapkolia's quarantine store) goes back to the cold store it came from
			return (
				_farm_cold_store(entry.farm, entry.company)
				or entry.s_warehouse
				or "Kapkolia Receiving Storage - KR"
			)
		if key == "receiving_rejects":
			return RECEIVING_REJECTS_WAREHOUSE
		return rejects_warehouse

	def move(entry_type, target, qty, entry):
		qty = int(qty)
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": entry_type,
				"purpose": "Material Transfer",
				"custom_bucket_id": bucket_id_lower,
				"custom_harvest_batch_no": entry.get("custom_harvest_batch_no") or "",
				"custom_receiving_batch_id": batch_no,
				"company": entry.company or "",
				"posting_date": frappe.utils.nowdate(),
				"posting_time": frappe.utils.nowtime(),
				"set_posting_time": 1,
				"custom_greenhouse": entry.get("custom_greenhouse") or None,
				"custom_harvester": entry.get("custom_harvester") or None,
				"items": [
					{
						"item_code": entry.item_code,
						"item_name": entry.item_name or "",
						"qty": qty,
						"transfer_qty": qty,
						"uom": "Stems",
						"stock_uom": "Stems",
						"conversion_factor": 1.0,
						"s_warehouse": entry.t_warehouse,
						"t_warehouse": target,
						"cost_center": entry.cost_center or "",
						"basic_rate": entry.basic_rate or 0,
						"basic_amount": qty * (entry.basic_rate or 0),
						"allow_zero_valuation_rate": 1,
					}
				],
			}
		)
		# a missing continuity master (e.g. Harvester) never aborts the release
		se.flags.ignore_links = True
		se.insert(ignore_permissions=True)
		se.submit()
		return se.name

	chosen_type, chosen_key = QUARANTINE_ACTIONS[action]
	rest_type, rest_key = QUARANTINE_ACTIONS["reject" if action == "accept" else "accept"]
	stock_entries, moved, accepted, rejected = [], {}, 0, 0
	left = wanted
	for r in rows:
		take = min(int(r.net), left)
		left -= take
		for entry_type, key, qty in (
			(chosen_type, chosen_key, take),
			(rest_type, rest_key, int(r.net) - take),
		):
			if qty <= 0:
				continue
			target = warehouse_for(key, r.entry)
			stock_entries.append(move(entry_type, target, qty, r.entry))
			moved[(entry_type, target)] = moved.get((entry_type, target), 0) + qty
			if key == "cold_store":
				accepted += qty
			else:
				rejected += qty

	detail = "; ".join("%s %s -> %s" % (q, t, w) for (t, w), q in moved.items()) or "no stems processed"
	return {
		"bucket_id": bucket_id_upper,
		"action": action,
		"accepted_stems": accepted,
		"rejected_stems": rejected,
		"stock_entries": stock_entries,
		"moved": [{"stock_entry_type": t, "warehouse": w, "stems": q} for (t, w), q in moved.items()],
		"detail": detail,
		"target_warehouse": warehouse_for("cold_store", rows[0].entry),
		"rejects_warehouse": rejects_warehouse,
		"remaining_in_quarantine": available - accepted - rejected,
	}


@frappe.whitelist()
def releaseBatchFromQuarantine():
	"""Resolve an ENTIRE quarantined batch in one submit.

	Payload:
	  { "batch_no": "...",
	    "buckets": [
	        {"bucket_id": "...", "rejected_stems": N},   # accept the rest
	        {"bucket_id": "..."},                        # no issues -> accept all
	        ...
	    ] }

	Per bucket the flagged `rejected_stems` go to Quarantine Rejects and everything
	else in that bucket is accepted (Quarantine Accept); a bucket with no
	`rejected_stems` (or 0) is fully accepted. No bucket is left partially in
	quarantine. `action` + `stems_to_release` are still honoured if a caller sends
	them instead. Each bucket is isolated with a savepoint, so one bad bucket is
	reported in `errors` and never rolls back the others; a single commit persists
	everything that succeeded.
	"""
	data = frappe.request.get_json()
	data = data.get("data", data)

	batch_no = data.get("batch_no", "")
	buckets = data.get("buckets", []) or []

	if not batch_no:
		frappe.throw("batch_no is required")
	if not buckets:
		frappe.throw("buckets is required")

	results = []
	errors = []
	total_accepted = 0
	total_rejected = 0

	for i, b in enumerate(buckets):
		bucket_id = (b.get("bucket_id") or "").strip()
		if not bucket_id:
			continue

		# Preferred input: a per-bucket rejected count (rest is accepted).
		# Falls back to an explicit action + stems_to_release if provided.
		if b.get("rejected_stems") not in (None, ""):
			action = "reject"
			stems_to_release = int(b.get("rejected_stems"))
		else:
			action = b.get("action") or "accept"
			if action not in QUARANTINE_ACTIONS:
				action = "accept"
			stems_to_release = b.get("stems_to_release")

		sp = "bkt_%d" % i
		frappe.db.savepoint(sp)
		try:
			res = _resolve_bucket_quarantine(bucket_id, batch_no, action, stems_to_release)
			total_accepted += res["accepted_stems"]
			total_rejected += res["rejected_stems"]
			results.append(res)
		except Exception as e:
			frappe.db.rollback(save_point=sp)
			errors.append({"bucket_id": bucket_id.upper(), "error": str(e)})

	frappe.db.commit()

	frappe.response["status"] = "success" if results else "error"
	frappe.response["message"] = "Batch %s: %d bucket(s) resolved (%d accepted, %d rejected)%s." % (
		batch_no,
		len(results),
		total_accepted,
		total_rejected,
		("; %d failed" % len(errors)) if errors else "",
	)
	frappe.response["batch_no"] = batch_no
	frappe.response["buckets_resolved"] = len(results)
	frappe.response["total_accepted_stems"] = total_accepted
	frappe.response["total_rejected_stems"] = total_rejected
	frappe.response["results"] = results
	frappe.response["errors"] = errors


@frappe.whitelist()
def replaceBucket():
	data = frappe.request.get_json()
	bucket_id = (data.get("bucket_id") or "").strip()
	requested_new_bucket = (data.get("new_bucket_id") or "").strip()
	# Specific Pick List Item to swap. Required when a bucket is allocated to multiple
	# OPLs — the caller must pick one so other orders aren't affected.
	requested_pli = (data.get("pick_list_item") or "").strip()

	# Permission check via Has Role (same role as bunch correction)
	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if not bucket_id:
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {"error": "bucket_id is required."}

		if bucket_id:
			try:
				# 1. Find Pick List Item(s) that own this bucket.
				#    If pick_list_item is given, scope to that exact row. Otherwise,
				#    fall back to the latest — but require a single match. If multiple
				#    PLIs exist and the caller didn't pick, return 409 with the list.
				base_pli_filters = {"bucket": bucket_id}
				if requested_pli:
					base_pli_filters["name"] = requested_pli
				pli_rows = frappe.get_all(
					"Pick List Item",
					filters=base_pli_filters,
					fields=[
						"name",
						"parent",
						"parenttype",
						"item_code",
						"item_name",
						"description",
						"qty",
						"stock_qty",
						"uom",
						"conversion_factor",
						"stock_uom",
						"warehouse",
						"stem_length",
						"shelf",
						"custom_sale_order_item",
						"custom_box_id",
						"sales_order",
						"sales_order_item",
						"issued",
						"creation",
					],
					order_by="creation desc",
					limit=50 if not requested_pli else 1,
				)

				if not pli_rows:
					frappe.response["http_status_code"] = 404
					frappe.response["data"] = {
						"error": "No allocation found for bucket "
						+ bucket_id
						+ (" (pick_list_item " + requested_pli + ")" if requested_pli else "")
						+ "."
					}

				if pli_rows and not requested_pli and len(pli_rows) > 1:
					# Bucket is allocated to multiple OPLs — caller must pick one.
					opl_names = list({r["parent"] for r in pli_rows if r.get("parent")})
					frappe.response["http_status_code"] = 409
					frappe.response["data"] = {
						"error": "Bucket "
						+ bucket_id
						+ " is allocated to "
						+ str(len(pli_rows))
						+ " Pick List Items across "
						+ str(len(opl_names))
						+ " OPL(s). "
						+ "Supply pick_list_item to choose one.",
						"needs_pick_list_item": True,
						"candidate_pick_list_items": [r["name"] for r in pli_rows],
					}

				if pli_rows and (requested_pli or len(pli_rows) == 1):
					pli = pli_rows[0]
					opl_name = pli.get("parent")
					# a Quality B pick list is replaced from Grade B buckets only, never fresh stock
					if pli.get("parenttype") == "Order Pick List" and _quality_b_opl(opl_name):
						from upande_packhouse.quality_b import replace_row

						res = replace_row(
							pli["name"], requested_new_bucket or None, reason=data.get("reason")
						)
						if not res.get("success"):
							frappe.db.rollback()
							frappe.response["http_status_code"] = 404
							frappe.response["data"] = {"error": res.get("message")}
							return
						frappe.db.commit()
						frappe.response["data"] = {
							"status": "success",
							"message": res.get("message"),
							"old_bucket": res.get("old_bucket") or bucket_id,
							"new_bucket": res.get("new_bucket"),
							"opl": opl_name,
							"sale_order_item": pli.get("custom_sale_order_item"),
							"variety": pli.get("item_code") or "",
							"stem_length": pli.get("stem_length") or "",
							"farm": "",
							"grade_b": 1,
						}
						return
					sale_order_item = pli.get("custom_sale_order_item")
					so_name = pli.get("sales_order")
					variety = pli.get("item_code") or ""
					stem_length = pli.get("stem_length") or ""

					# 2. Determine farm — prefer the shelf the bucket was picked from (OPL's source).
					# This stays consistent even when the same bucket has been reused across farms.
					shelf_name = pli.get("shelf") or ""
					farm = ""
					if shelf_name:
						shelf_meta = frappe.get_all(
							"Shelf",
							filters={"name": shelf_name},
							fields=["farm"],
							limit=1,
						)
						if shelf_meta:
							farm = shelf_meta[0].get("farm") or ""
					if not farm:
						old_harvest_rows = frappe.get_all(
							"Stock Entry",
							filters={"custom_bucket_id": bucket_id, "stock_entry_type": "Harvesting"},
							fields=["farm"],
							order_by="posting_date desc, posting_time desc, creation desc",
							limit=1,
						)
						if old_harvest_rows:
							farm = old_harvest_rows[0].get("farm") or ""

					if not variety or not stem_length or not farm:
						frappe.response["http_status_code"] = 400
						frappe.response["data"] = {
							"error": "Cannot determine variety/length/farm for bucket " + bucket_id
						}

					if variety and stem_length and farm:
						# 3. Find candidate replacement Shelf Item(s)
						# If new_bucket_id is provided, validate THAT bucket matches the criteria.
						# Otherwise, fall back to FIFO auto-pick.
						if requested_new_bucket:
							candidates = frappe.db.sql(
								"""
                                SELECT si.name AS shelf_item, si.parent AS shelf,
                                       si.bucket_id, si.variety, si.stem_length,
                                       si.stem_qty, si.date_added,
                                       si.warehouse, si.greenhouse
                                FROM `tabShelf Item` si
                                INNER JOIN `tabShelf` s ON s.name = si.parent
                                WHERE si.variety = %s
                                  AND si.stem_length = %s
                                  AND s.farm = %s
                                  AND si.bucket_id = %s
                                  AND si.bucket_id != %s
                                LIMIT 1
                                """,
								(variety, stem_length, farm, requested_new_bucket, bucket_id),
								as_dict=True,
							)
							if not candidates:
								frappe.response["http_status_code"] = 404
								frappe.response["data"] = {
									"error": "Bucket "
									+ requested_new_bucket
									+ " is not a valid replacement (must be shelved, "
									+ variety
									+ " "
									+ stem_length
									+ " from "
									+ farm
									+ ")."
								}
						else:
							candidates = frappe.db.sql(
								"""
                                SELECT si.name AS shelf_item, si.parent AS shelf,
                                       si.bucket_id, si.variety, si.stem_length,
                                       si.stem_qty, si.date_added,
                                       si.warehouse, si.greenhouse
                                FROM `tabShelf Item` si
                                INNER JOIN `tabShelf` s ON s.name = si.parent
                                WHERE si.variety = %s
                                  AND si.stem_length = %s
                                  AND s.farm = %s
                                  AND si.bucket_id != %s
                                ORDER BY si.date_added ASC
                                LIMIT 1
                                """,
								(variety, stem_length, farm, bucket_id),
								as_dict=True,
							)

							if not candidates:
								frappe.response["http_status_code"] = 404
								frappe.response["data"] = {
									"error": "No replacement available for "
									+ variety
									+ " "
									+ stem_length
									+ " from "
									+ farm
									+ "."
								}

						if candidates:
							new = candidates[0]
							new_bucket_id = new["bucket_id"]
							new_shelf = new["shelf"]
							new_shelf_item = new["shelf_item"]
							new_warehouse = new.get("warehouse") or pli.get("warehouse") or ""
							now_ts = frappe.utils.now()

							# Swap-in-place: update the existing Pick List Item to point at the
							# new bucket. This avoids adding/removing rows on a submitted OPL.
							frappe.db.set_value(
								"Pick List Item",
								pli["name"],
								{
									"bucket": new_bucket_id,
									"shelf": new_shelf,
									"warehouse": new_warehouse,
									"issued": 1,
								},
							)

							# Un-issue the old bucket's latest SE
							old_se_rows = frappe.get_all(
								"Stock Entry",
								filters={"custom_bucket_id": bucket_id, "docstatus": 1},
								fields=["name"],
								order_by="creation desc",
								limit=1,
							)
							if old_se_rows:
								frappe.db.set_value(
									"Stock Entry", old_se_rows[0]["name"], "custom_issued_to", None
								)

							# Issue the replacement bucket's latest SE
							new_se_rows = frappe.get_all(
								"Stock Entry",
								filters={"custom_bucket_id": new_bucket_id, "docstatus": 1},
								fields=["name"],
								order_by="creation desc",
								limit=1,
							)
							if new_se_rows:
								frappe.db.set_value(
									"Stock Entry", new_se_rows[0]["name"], "custom_issued_to", sale_order_item
								)

							# Remove the replacement bucket from its shelf
							shl_log = frappe.db.get_value(
								"Shelving Log", {"shelf_item": new_shelf_item, "reason": "Shelved"}, "name"
							)
							if shl_log:
								frappe.db.set_value(
									"Shelving Log",
									shl_log,
									{"reason": "Replaced", "removed_on": frappe.utils.now_datetime()},
									update_modified=False,
								)
							frappe.delete_doc("Shelf Item", new_shelf_item, force=1, ignore_permissions=True)
							frappe.db.set_value("Shelf", new_shelf, "modified", now_ts)

							# Touch parent OPL
							frappe.db.set_value("Order Pick List", opl_name, "modified", now_ts)

							frappe.db.commit()

							frappe.response["data"] = {
								"status": "success",
								"message": "Bucket " + bucket_id + " replaced with " + new_bucket_id + ".",
								"old_bucket": bucket_id,
								"new_bucket": new_bucket_id,
								"opl": opl_name,
								"sale_order_item": sale_order_item,
								"variety": variety,
								"stem_length": stem_length,
								"farm": farm,
							}

			except Exception as e:
				frappe.db.rollback()
				frappe.log_error("replaceBucket error: " + str(e))
				frappe.response["http_status_code"] = 500
				frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def replaceBunchInOpl():
	data = frappe.request.get_json()
	pick_list_item = (data.get("pick_list_item") or "").strip()
	donor_bucket_id = (data.get("donor_bucket_id") or "").strip()
	stems_in = data.get("stems")
	reason = (data.get("reason") or "Bunch replacement").strip()

	def farm_max_age(farm_name):
		ps = frappe.get_cached_doc("Production Settings")
		for row in ps.shelf_locations or []:
			if row.farm == farm_name and row.enabled:
				return int(frappe.utils.flt(row.max_allocation_age) or frappe.utils.flt(ps.discard_age))
		return int(frappe.utils.flt(ps.discard_age))

	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if not pick_list_item or not donor_bucket_id:
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {"error": "pick_list_item and donor_bucket_id are required."}

		if pick_list_item and donor_bucket_id:
			try:
				pli_rows = frappe.get_all(
					"Pick List Item",
					filters={"name": pick_list_item},
					fields=[
						"name",
						"parent",
						"qty",
						"stock_qty",
						"conversion_factor",
						"item_code",
						"stem_length",
						"bucket",
						"shelf",
						"warehouse",
					],
					limit=1,
				)
				if not pli_rows:
					frappe.response["http_status_code"] = 404
					frappe.response["data"] = {"error": "Pick List Item " + pick_list_item + " not found."}

				if pli_rows:
					pli = pli_rows[0]
					opl_name = pli.get("parent") or ""
					req_variety = pli.get("item_code") or ""
					req_length = pli.get("stem_length") or ""

					conv = float(pli.get("conversion_factor") or 10) or 10.0
					if stems_in is not None:
						try:
							stems = int(float(stems_in))
						except Exception:
							stems = int(conv)
					else:
						stems = int(conv)
					if stems <= 0:
						stems = 10

					donor_rows = frappe.db.sql(
						"""
                        SELECT si.name AS shelf_item, si.parent AS shelf,
                               si.bucket_id, si.variety, si.stem_length, si.stem_qty,
                               s.farm,
                               (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) AS available_qty,
                               COALESCE(bas.in_transit, 0) AS in_transit,
                               (SELECT seh.posting_date FROM `tabStock Entry` seh
                                 WHERE seh.stock_entry_type = 'Harvesting' AND seh.docstatus = 1
                                   AND seh.custom_bucket_id = si.bucket_id
                                 ORDER BY seh.creation DESC LIMIT 1) AS harvest_date,
                               (EXISTS (
                                   SELECT 1 FROM `tabDiscard Request Bucket` drb
                                   INNER JOIN `tabDiscard Request` dr ON dr.name = drb.parent
                                   WHERE dr.docstatus = 1
                                     AND drb.discarded = 0
                                     AND drb.bucket_id = si.bucket_id
                               )) AS on_discard_list
                        FROM `tabShelf Item` si
                        INNER JOIN `tabShelf` s ON s.name = si.parent
                        LEFT JOIN `tabBucket Allocation Status` bas
                           ON bas.bucket_id = si.bucket_id AND bas.item_code = si.variety
                        WHERE si.bucket_id = %s
                        LIMIT 1
                        """,
						(donor_bucket_id,),
						as_dict=True,
					)
					if not donor_rows:
						frappe.response["http_status_code"] = 404
						frappe.response["data"] = {
							"error": "Donor bucket " + donor_bucket_id + " not found on any shelf."
						}

					if donor_rows:
						donor = donor_rows[0]
						donor_variety = donor.get("variety") or ""
						donor_length = donor.get("stem_length") or ""
						donor_available = float(donor.get("available_qty") or 0)
						in_transit = 1 if donor.get("in_transit") else 0
						on_discard = 1 if donor.get("on_discard_list") else 0
						harvest_date = donor.get("harvest_date")
						discard_age = discard_age_for(donor_variety)
						max_age = farm_max_age(donor.get("farm"))
						age_days = (
							frappe.utils.date_diff(frappe.utils.nowdate(), str(harvest_date))
							if harvest_date
							else None
						)

						if on_discard:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Donor bucket "
								+ donor_bucket_id
								+ " is on today's discard list and can't be used for replacement."
							}

						elif in_transit:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Donor bucket "
								+ donor_bucket_id
								+ " is in transit between farms and can't be used for replacement."
							}

						elif not harvest_date:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Donor bucket "
								+ donor_bucket_id
								+ " has no Harvesting entry, so its age can't be verified."
							}

						elif age_days >= discard_age or age_days > max_age:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Donor bucket "
								+ donor_bucket_id
								+ " is "
								+ str(int(age_days))
								+ " days old and past the allocation age limit."
							}

						elif req_variety and donor_variety and donor_variety != req_variety:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Donor variety '"
								+ donor_variety
								+ "' does not match the order's required variety '"
								+ req_variety
								+ "'."
							}

						elif req_length and donor_length and donor_length != req_length:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Donor stem length '"
								+ donor_length
								+ "' does not match the order's required length '"
								+ req_length
								+ "'."
							}

						elif donor_available < stems:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {
								"error": "Donor only has "
								+ str(int(donor_available))
								+ " stems available; need "
								+ str(stems)
								+ "."
							}

						else:
							now_ts = frappe.utils.now()
							log = []

							new_qty = float(pli.get("qty") or 0) + 1
							new_stock_qty = float(pli.get("stock_qty") or 0) + stems
							frappe.db.set_value(
								"Pick List Item",
								pli["name"],
								{
									"qty": new_qty,
									"stock_qty": new_stock_qty,
								},
							)
							log.append(
								"PLI "
								+ pli["name"]
								+ " restored: qty "
								+ str(int(new_qty))
								+ " / "
								+ str(int(new_stock_qty))
								+ " stems"
							)
							if opl_name:
								frappe.db.set_value("Order Pick List", opl_name, "modified", now_ts)

							donor_si_current = float(donor.get("stem_qty") or 0)
							donor_si_new = max(0, donor_si_current - stems)
							frappe.db.set_value("Shelf Item", donor["shelf_item"], "stem_qty", donor_si_new)
							frappe.db.set_value("Shelf", donor["shelf"], "modified", now_ts)
							log.append(
								"Donor shelf item "
								+ str(donor["shelf_item"])
								+ " stem_qty "
								+ str(int(donor_si_current))
								+ " -> "
								+ str(int(donor_si_new))
							)

							try:
								log_doc = frappe.get_doc(
									{
										"doctype": "Stem Replacement Log",
										"pick_list_item": pli["name"],
										"opl": opl_name,
										"destination_bucket": pli.get("bucket") or "",
										"donor_bucket": donor_bucket_id,
										"donor_shelf": donor["shelf"] or "",
										"variety": donor_variety or req_variety,
										"stem_length": donor_length or req_length,
										"stems": stems,
										"replaced_at": now_ts,
										"reason": reason,
									}
								)
								log_doc.insert(ignore_permissions=True)
								log.append("Audit log " + log_doc.name + " written")
							except Exception as le:
								log.append("Audit log write failed: " + str(le))

							frappe.db.commit()

							frappe.response["data"] = {
								"status": "replaced",
								"message": "Replacement bunch ("
								+ str(stems)
								+ " stems) allocated to OPL "
								+ opl_name
								+ " from bucket "
								+ donor_bucket_id
								+ ".",
								"pick_list_item": pli["name"],
								"opl": opl_name,
								"destination_bucket": pli.get("bucket") or "",
								"donor_bucket": donor_bucket_id,
								"donor_shelf": donor["shelf"] or "",
								"stems": stems,
								"variety": donor_variety or req_variety,
								"stem_length": donor_length or req_length,
								"updates": log,
							}

			except Exception as e:
				frappe.db.rollback()
				try:
					frappe.log_error(title="replaceBunchInOpl error", message=str(e))
				except Exception:
					pass
				frappe.response["http_status_code"] = 500
				frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def replaceStems():
	data = frappe.request.get_json()
	pick_list_item = (data.get("pick_list_item") or "").strip()
	donor_bucket_id = (data.get("donor_bucket_id") or "").strip()
	stems = data.get("stems") or 1
	try:
		stems = int(stems)
	except Exception:
		stems = 1
	reason = (data.get("reason") or "").strip()

	def farm_max_age(farm_name):
		ps = frappe.get_cached_doc("Production Settings")
		for row in ps.shelf_locations or []:
			if row.farm == farm_name and row.enabled:
				return int(frappe.utils.flt(row.max_allocation_age) or frappe.utils.flt(ps.discard_age))
		return int(frappe.utils.flt(ps.discard_age))

	# Open to every signed-in user: the Harvest Details Updater role is no longer required.
	user_has_role = True

	if user_has_role:
		if not pick_list_item or not donor_bucket_id or stems <= 0:
			frappe.response["http_status_code"] = 400
			frappe.response["data"] = {
				"error": "pick_list_item, donor_bucket_id and stems > 0 are required.",
			}

		if pick_list_item and donor_bucket_id and stems > 0:
			try:
				pli = frappe.db.get_value(
					"Pick List Item",
					pick_list_item,
					[
						"name",
						"parent",
						"bucket",
						"item_code",
						"stem_length",
						"custom_sale_order_item",
					],
					as_dict=True,
				)
				if not pli:
					frappe.response["http_status_code"] = 404
					frappe.response["data"] = {"error": "Pick List Item " + pick_list_item + " not found."}

				if pli:
					donor_shelf_items = frappe.db.sql(
						"""
                        SELECT si.name AS shelf_item, si.parent AS shelf, si.stem_qty,
                               si.variety, si.stem_length, s.farm, si.warehouse,
                               COALESCE(bas.allocated_quantity, 0) AS allocated_qty,
                               (COALESCE(si.stem_qty, 0) - COALESCE(bas.allocated_quantity, 0)) AS available_qty,
                               COALESCE(bas.in_transit, 0) AS in_transit,
                               (SELECT seh.posting_date FROM `tabStock Entry` seh
                                 WHERE seh.stock_entry_type = 'Harvesting' AND seh.docstatus = 1
                                   AND seh.custom_bucket_id = si.bucket_id
                                 ORDER BY seh.creation DESC LIMIT 1) AS harvest_date,
                               (EXISTS (
                                   SELECT 1 FROM `tabDiscard Request Bucket` drb
                                   INNER JOIN `tabDiscard Request` dr ON dr.name = drb.parent
                                   WHERE dr.docstatus = 1
                                     AND drb.discarded = 0
                                     AND drb.bucket_id = si.bucket_id
                               )) AS on_discard_list
                        FROM `tabShelf Item` si
                        INNER JOIN `tabShelf` s ON s.name = si.parent
                        LEFT JOIN `tabBucket Allocation Status` bas
                           ON bas.bucket_id = si.bucket_id AND bas.item_code = si.variety
                        WHERE si.bucket_id = %s
                        ORDER BY si.date_added DESC
                        LIMIT 1
                        """,
						(donor_bucket_id,),
						as_dict=True,
					)

					if not donor_shelf_items:
						frappe.response["http_status_code"] = 404
						frappe.response["data"] = {
							"error": "Donor bucket " + donor_bucket_id + " isn't on a shelf.",
						}

					if donor_shelf_items:
						donor = donor_shelf_items[0]
						try:
							shelf_qty = float(donor.get("stem_qty") or 0)
							available = float(donor.get("available_qty") or 0)
							allocated = float(donor.get("allocated_qty") or 0)
						except Exception:
							shelf_qty = 0
							available = 0
							allocated = 0

						in_transit = 1 if donor.get("in_transit") else 0
						on_discard = 1 if donor.get("on_discard_list") else 0
						harvest_date = donor.get("harvest_date")
						discard_age = discard_age_for(donor.get("variety"))
						max_age = farm_max_age(donor.get("farm"))
						age_days = (
							frappe.utils.date_diff(frappe.utils.nowdate(), str(harvest_date))
							if harvest_date
							else None
						)

						block = ""
						if on_discard:
							block = (
								"Donor bucket "
								+ donor_bucket_id
								+ " is on today's discard list and can't be used for replacement."
							)
						elif in_transit:
							block = (
								"Donor bucket "
								+ donor_bucket_id
								+ " is in transit between farms and can't be used for replacement."
							)
						elif not harvest_date:
							block = (
								"Donor bucket "
								+ donor_bucket_id
								+ " has no Harvesting entry, so its age can't be verified."
							)
						elif age_days >= discard_age or age_days > max_age:
							block = (
								"Donor bucket "
								+ donor_bucket_id
								+ " is "
								+ str(int(age_days))
								+ " days old and past the allocation age limit."
							)
						elif available < stems:
							block = (
								"Donor bucket "
								+ donor_bucket_id
								+ " has only "
								+ str(int(available))
								+ " stems available "
								+ "("
								+ str(int(allocated))
								+ " of "
								+ str(int(shelf_qty))
								+ " already allocated)."
							)

						if block:
							frappe.response["http_status_code"] = 400
							frappe.response["data"] = {"error": block}
						else:
							now_ts = frappe.utils.now()
							new_qty = shelf_qty - stems

							frappe.db.set_value(
								"Shelf Item",
								donor["shelf_item"],
								"stem_qty",
								new_qty,
							)
							frappe.db.set_value("Shelf", donor["shelf"], "modified", now_ts)

							# Stock: the donor's stems are sold to this line and issued to the
							# packhouse, as a packing replacement's are. A leg that can't post
							# raises and the whole replacement rolls back (below).
							from upande_packhouse.api.packing_reject import post_donor_stock

							post_donor_stock(
								donor_bucket=donor_bucket_id,
								variety=donor.get("variety") or pli.get("item_code"),
								stem_length=donor.get("stem_length") or pli.get("stem_length") or "",
								stems=stems,
								warehouse=donor.get("warehouse"),
								farm=donor.get("farm"),
								sales_order=frappe.db.get_value(
									"Order Pick List", pli.get("parent"), "sales_order"
								),
								so_item=pli.get("custom_sale_order_item") or "",
								opl=pli.get("parent") or "",
							)

							log_name = ""
							try:
								log = frappe.new_doc("Stem Replacement Log")
								log.pick_list_item = pick_list_item
								log.opl = pli.get("parent") or ""
								log.sale_order_item = pli.get("custom_sale_order_item") or ""
								log.destination_bucket = pli.get("bucket") or ""
								log.donor_bucket = donor_bucket_id
								log.donor_shelf = donor["shelf"]
								log.variety = donor.get("variety") or pli.get("item_code") or ""
								log.stem_length = donor.get("stem_length") or pli.get("stem_length") or ""
								log.stems = stems
								log.replaced_at = now_ts
								if reason:
									log.reason = reason
								log.insert(ignore_permissions=True)
								log_name = log.name
							except Exception:
								log_name = ""

							frappe.db.commit()

							frappe.response["data"] = {
								"status": "success",
								"message": (
									"Take "
									+ str(stems)
									+ " stem"
									+ ("" if stems == 1 else "s")
									+ " from bucket "
									+ donor_bucket_id
									+ " on shelf "
									+ donor["shelf"]
									+ "."
								),
								"log_name": log_name,
								"donor_bucket": donor_bucket_id,
								"donor_shelf": donor["shelf"],
								"stems": stems,
								"donor_remaining_stems": int(new_qty),
								"donor_remaining_available": int(max(0, available - stems)),
								"destination_bucket": pli.get("bucket") or "",
								"opl": pli.get("parent") or "",
							}

			except Exception as e:
				frappe.db.rollback()
				try:
					frappe.log_error(title="replaceStems error", message=str(e))
				except Exception:
					pass
				frappe.response["http_status_code"] = 500
				frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def savePackhouseQC():
	try:
		data = frappe.form_dict

		def greenhouse_from_wh(wh):
			if not wh:
				return ""
			if " - " in wh:
				wh = wh.rsplit(" - ", 1)[0]
			non_gh = ["Packhouse", "Rejects", "WIP", "Transit", "Main Store", "Cold Room", "Finished"]
			for skip in non_gh:
				if skip in wh:
					return ""
			for clip in ["Receiving", "Cold"]:
				if clip in wh:
					wh = wh.split(clip)[0].strip()
					break
			return wh.strip()

		qc_stage = data.get("qc_stage", "")
		inspection_type = data.get("inspection_type", "") or (
			"Online QC" if "Online" in qc_stage else "Final QC"
		)
		inspection_mode = data.get("inspection_mode", "")
		if not qc_stage:
			if inspection_type == "Online QC":
				qc_stage = (
					"Online QC - Grading QC"
					if inspection_mode == "Grading QC"
					else "Online QC - Reject Recorder"
				)
			else:
				qc_stage = "Final QC"
		date_val = data.get("date", frappe.utils.today())

		# Grading QC does NOT create a Packhouse reject stock entry for rejected
		# stems -- those rejected bunches are handled through the replacement flow
		# instead. Reject Recorder / Final QC / Airport Returns still do.
		is_grading = inspection_type == "Online QC" and inspection_mode == "Grading QC"
		# Reject Recorder must NOT raise a CAR -- Grading QC already raises the CAR
		# for the same order/variety, so doing it here would duplicate it.
		is_reject_recorder = inspection_type == "Online QC" and inspection_mode == "Reject Recorder"

		control_point = data.get("control_point", "")
		control_area = data.get("control_area", "")
		if control_point and not control_area:
			try:
				control_area = (
					frappe.db.get_value("QC Control Point", control_point, "control_area") or control_point
				)
			except Exception:
				control_area = control_point

		# Airport Returns is a scan-based return QC (control area "Airport
		# Returns"). Its stems are dispositioned as Reuse (shelved back to the
		# Kapkolia cold store) or Reject (moved to rejects) -- and it never
		# raises a CAR, since a customer return isn't a production defect.
		is_airport = (control_area or "").strip().lower() == "airport returns"
		# Give returns their own QC stage so the report doesn't lump them in
		# with genuine Final QC records.
		if is_airport:
			qc_stage = "Airport Returns"

		order_pick_list = (
			data.get("order_pick_list", "") or data.get("order_spec", "") or data.get("order_spec_id", "")
		)
		# custom_order_pick_list is now a Link on Quality Reporting -- keep only valid ids
		if order_pick_list and not frappe.db.exists("Order Pick List", order_pick_list):
			order_pick_list = ""

		variety = data.get("variety", "")
		greenhouse = data.get("greenhouse", "")
		farm = data.get("farm", "")
		box_label_raw = data.get("box_label", "")
		box_label = box_label_raw if frappe.db.exists("Box Label", box_label_raw) else ""

		specification_raw = data.get("specification", "")
		specification = specification_raw if frappe.db.exists("Specifications", specification_raw) else ""

		length = data.get("length", "")
		if not length and box_label:
			length = frappe.db.get_value("Box Label Item", {"parent": box_label}, "length") or ""
		if not length and order_pick_list and variety:
			length = (
				frappe.db.get_value(
					"Pick List Item", {"parent": order_pick_list, "item_code": variety}, "stem_length"
				)
				or ""
			)
		# custom_length is now a Link to Stem Length -- keep only valid values
		if length and not frappe.db.exists("Stem Length", length):
			length = ""

		stems_affected = int(data.get("stems_affected", 0) or 0)
		bunches_affected = int(data.get("bunches_affected", 0) or 0)
		stems_checked = int(data.get("stems_checked", 0) or 0) or stems_affected
		boxes_checked = int(data.get("boxes_checked", 0) or 0)
		boxes_staged = int(data.get("boxes_staged", 0) or 0)
		boxes_quarantined = int(data.get("boxes_quarantined", 0) or 0)
		sampled_stems = int(data.get("sampled_stems", 0) or 0)
		bunches_sampled = int(data.get("bunches_sampled", 0) or 0)
		bunches_allocated = int(data.get("total_bunches", 0) or 0)
		# Grading QC replacement outcome -- stems taken from donor buckets, and
		# rejected bunches that were left short (not fully replaced).
		stems_replaced = int(data.get("stems_replaced", 0) or 0)
		incomplete_stems = int(data.get("incomplete_stems", 0) or 0)
		incomplete_bunches = int(data.get("incomplete_bunches", 0) or 0)
		# Airport Returns extras carried on the QC record.
		invoice_number = data.get("invoice_number", "")
		packhouse = data.get("packhouse", "")
		stock_age = int(data.get("stock_age", 0) or 0)

		qc_incharge = data.get("qc_incharge", "") or data.get("inspector", "")
		recorder = frappe.session.user

		reason = data.get("reason", "")
		remarks = data.get("remarks", "")
		issues_raw = data.get("issues", "[]")
		if isinstance(issues_raw, str):
			issues_list = frappe.parse_json(issues_raw)
		else:
			issues_list = issues_raw or []

		customer = data.get("customer", "")
		team = data.get("team", "")
		opl_data = {}
		if order_pick_list:
			opl_data = (
				frappe.db.get_value(
					"Order Pick List",
					order_pick_list,
					["customer", "team", "farm", "custom_total_stems"],
					as_dict=1,
				)
				or {}
			)
			customer = customer or opl_data.get("customer", "")
			team = team or opl_data.get("team", "")
			if not farm:
				farm = opl_data.get("farm", "")
		# custom_customer is now a Link to Customer -- keep only valid values
		if customer and not frappe.db.exists("Customer", customer):
			customer = ""

		def true_greenhouse_warehouse(bucket_id, fallback_wh):
			if bucket_id:
				rows = frappe.db.sql(
					"SELECT custom_greenhouse FROM `tabStock Entry`"
					" WHERE custom_bucket_id = %(bucket)s"
					" AND stock_entry_type IN ('Receiving', 'Late Receipt')"
					" AND docstatus = 1"
					" AND custom_greenhouse IS NOT NULL AND custom_greenhouse != ''"
					" ORDER BY creation DESC LIMIT 1",
					{"bucket": bucket_id},
					as_dict=1,
				)
				if rows:
					return rows[0]["custom_greenhouse"]
			return fallback_wh

		opl_variety_gh_pairs = []
		if order_pick_list:
			loc_rows = frappe.db.sql(
				"SELECT DISTINCT item_code, warehouse, bucket FROM `tabPick List Item` WHERE parent = %s",
				order_pick_list,
				as_dict=1,
			)
			seen_pairs = set()
			for loc in loc_rows:
				v = loc.get("item_code", "")
				cold_room_wh = loc.get("warehouse", "")
				wh = true_greenhouse_warehouse(loc.get("bucket", ""), cold_room_wh)
				gh = greenhouse_from_wh(wh)
				if v and gh:
					pair_key = v + "|" + gh
					if pair_key not in seen_pairs:
						seen_pairs.add(pair_key)
						opl_variety_gh_pairs.append(
							{
								"variety": v,
								"greenhouse": gh,
								"warehouse": wh,
								"cold_room_warehouse": cold_room_wh,
							}
						)

			if not greenhouse and opl_variety_gh_pairs:
				greenhouse = opl_variety_gh_pairs[0].get("greenhouse", "")

		# -- Tally issues --
		stems_quarantined = 0
		stems_rejected = 0
		reuse_stems = 0
		for issue in issues_list:
			cnt = int(issue.get("count", 0) or 0)
			action = issue.get("action", "")
			if action == "Quarantine":
				stems_quarantined += cnt
			elif action == "Reject":
				stems_rejected += cnt
			elif action == "Reuse":
				reuse_stems += cnt

		stems_accepted = max(0, stems_checked - stems_quarantined - stems_rejected)

		# Airport Returns: the good returned stems go back to stock (reused).
		# reused = stems_returned - rejected (stems_checked is just "inspected");
		# stems_accepted mirrors the reused figure. The per-issue Reject rows were
		# already summed into stems_rejected above.
		if is_airport:
			stems_returned_in = int(data.get("stems_returned", 0) or 0)
			reuse_stems = max(0, stems_returned_in - stems_rejected)
			stems_accepted = reuse_stems

		if stems_accepted > 0:
			overall_result = "Accepted"
		elif stems_rejected > 0:
			overall_result = "Rejected"
		elif stems_quarantined > 0:
			overall_result = "Quarantined"
		else:
			overall_result = "Accepted"

		final_decision = data.get("final_decision", "")
		if final_decision in ("Accept", "Quarantine", "Reject"):
			order_total_stems = round(frappe.utils.flt(opl_data.get("custom_total_stems")))
			stems_checked = order_total_stems or stems_checked
			if final_decision == "Accept":
				stems_quarantined = 0
				stems_accepted = max(0, stems_checked - stems_rejected)
				overall_result = "Accepted"
			elif final_decision == "Quarantine":
				stems_accepted = 0
				stems_quarantined = stems_checked
				stems_rejected = 0
				overall_result = "Quarantined"
			else:
				stems_accepted = 0
				stems_quarantined = 0
				stems_rejected = stems_checked
				overall_result = "Rejected"

		issue_rows = []
		for i, iss in enumerate(issues_list):
			param = iss.get("parameter", "")
			cnt = int(iss.get("count", 0) or 0)
			if param and cnt > 0:
				issue_rows.append(
					{
						"doctype": "Packhouse QC Issue",
						"parameter": param,
						"count": cnt,
						"action": iss.get("action", ""),
						"remarks": iss.get("remarks", ""),
						"idx": i + 1,
					}
				)

		# Map packhouse issues -> Quality Reporting quality_parameters (valid QC Parameters only)
		qr_params = []
		for r in issue_rows:
			pname = r.get("parameter")
			if pname and frappe.db.exists("QC Parameters", pname):
				act = r.get("action")
				qr_params.append(
					{
						"parameter_name": pname,
						"count": r.get("count", 0),
						"action": act if act in ("Accepted", "Reject", "Quarantined") else "",
					}
				)

		# control_point is a required Link to QC Control Point (staging: Intake/Packhouse)
		if not (control_point and frappe.db.exists("QC Control Point", control_point)):
			control_point = "Packhouse"

		# Sequential name: ControlPoint-Farm-NNN
		qr_prefix = str(control_point) + "-" + str(farm or "NA") + "-"
		existing_qr = frappe.get_all(
			"Quality Reporting", filters=[["name", "like", qr_prefix + "%"]], fields=["name"]
		)
		qr_seq = len(existing_qr) + 1
		qr_name = qr_prefix + str(qr_seq).zfill(3)
		while frappe.db.exists("Quality Reporting", qr_name):
			qr_seq = qr_seq + 1
			qr_name = qr_prefix + str(qr_seq).zfill(3)

		doc = frappe.get_doc(
			{
				"doctype": "Quality Reporting",
				"control_point": control_point,
				"farm": farm if (farm and frappe.db.exists("Farm", farm)) else None,
				"variety": variety if (variety and frappe.db.exists("Item", variety)) else None,
				"ghouse": greenhouse,
				"control_action": overall_result,
				"stems_received": stems_checked,
				"stems_checked": stems_checked,
				"quarantined_stems": stems_quarantined,
				"quality_parameters": qr_params,
				"item_group": data.get("item_group", ""),
				"bunches_allocated": bunches_allocated,
				"bunches_sampled": bunches_sampled,
				"bunches_affected": bunches_affected,
				"inspection_type": inspection_type,
				"inspection_mode": inspection_mode,
				"control_area": control_area,
				"boxes_checked": boxes_checked,
				"boxes_staged": boxes_staged,
				"boxes_quarantined": boxes_quarantined,
				"stems_accepted": stems_accepted,
				"stems_rejected": stems_rejected,
				"stems_affected": stems_affected,
				"custom_order_pick_list": order_pick_list,
				"custom_team": team,
				"custom_length": length,
				"custom_stems_affected": stems_affected,
				"custom_bunches_affected": bunches_affected,
				"custom_boxes_checked": boxes_checked,
				"custom_boxes_staged": boxes_staged,
				"custom_boxes_quarantined": boxes_quarantined,
			}
		)
		# Standard fields are canonical: also write the standard Link fields
		# (existence-checked so a stale value can never fail the insert).
		# order_pick_list / box_label / specification / length were already
		# blanked above when invalid; customer / team are checked here.
		if customer and frappe.db.exists("Customer", customer):
			doc.customer = customer
		if team and frappe.db.exists("Packing Teams", team):
			doc.team = team
		if specification:
			doc.specification = specification
		if length:
			doc.length = length
		if order_pick_list:
			doc.order_pick_list = order_pick_list
		if box_label:
			doc.box_label = box_label
		doc.name = qr_name
		doc.flags.name_set = True
		doc.insert(ignore_permissions=True)

		created_cars = []
		car_errors = []

		car_rows = [r for r in issue_rows if is_pest_or_disease(r.get("parameter"))]
		car_worthy = bool(car_rows)
		# Airport Returns never raise CARs -- a customer return isn't a farm defect.
		has_issues = (
			bool(issue_rows)
			and (stems_rejected > 0 or stems_quarantined > 0)
			and car_worthy
			and not is_airport
			and not is_reject_recorder
		)

		CAR_ASSIGNEE = CAR_ASSIGNEES["Post Harvest"]

		# CAR.control_point links to QC Control Point; "Grading"/"Packing" don't exist there, so
		# every packhouse CAR insert used to fail link validation.
		CAR_CP_MAP = {
			"intake": "Intake",
			"cold room": "Coldroom",
			"coldroom": "Coldroom",
		}

		def to_car_control_point(*texts):
			for text in texts:
				lowered = (text or "").strip().lower()
				for key, val in CAR_CP_MAP.items():
					if key in lowered:
						return val
			return "Packhouse"

		car_control_point = to_car_control_point(control_area, control_point)

		if has_issues and opl_variety_gh_pairs:
			issue_summary = "; ".join(r["parameter"] + " x" + str(r["count"]) for r in car_rows)
			concern_names = [r["parameter"] for r in car_rows]

			for pair in opl_variety_gh_pairs:
				pair_variety = pair.get("variety", "")
				pair_greenhouse = pair.get("greenhouse", "")
				pair_warehouse = pair.get("warehouse", "")
				if not pair_variety or not pair_warehouse:
					continue
				if not frappe.db.exists("Warehouse", pair_warehouse):
					car_errors.append(
						{
							"variety": pair_variety,
							"greenhouse": pair_greenhouse,
							"error": "Warehouse %s not found" % pair_warehouse,
						}
					)
					continue

				try:
					# one open CAR per greenhouse + concern, whatever the variety
					existing_car = open_car_for_concerns(pair_warehouse, concern_names, pair_variety)

					if existing_car:
						created_cars.append(
							{
								"variety": pair_variety,
								"greenhouse": pair_greenhouse,
								"car": existing_car,
								"new": False,
							}
						)
					else:
						car_doc = frappe.get_doc(
							{
								"doctype": "Corrective Action Report",
								"variety": pair_variety,
								"issue": issue_summary,
								"date_of_incident": date_val,
								"farm": farm,
								"requested_by": qc_incharge or frappe.session.user,
								"control_point": car_control_point,
								"assigned_to": CAR_ASSIGNEE,
								"status": "Pending",
								"custom_greenhouse": pair_warehouse,
								"custom_specification": specification,
								"root_cause": reason or issue_summary or "See linked Packhouse QC for detail",
								"corrective_action_plan": "Pending review",
								"target_date": frappe.utils.add_days(date_val, 7),
							}
						)
						car_doc.insert(ignore_permissions=True)
						created_cars.append(
							{
								"variety": pair_variety,
								"greenhouse": pair_greenhouse,
								"car": car_doc.name,
								"new": True,
							}
						)
				except Exception as car_exc:
					car_errors.append(
						{"variety": pair_variety, "greenhouse": pair_greenhouse, "error": str(car_exc)}
					)

		new_cars = [c for c in created_cars if c.get("new")]
		if new_cars:
			try:
				# Packhouse/Grading QC: keep the legacy custom link only. The
				# standard corrective_action_report link is populated for INTAKE
				# only (per requirement) -- see the batch-quality functions.
				frappe.db.set_value(
					"Quality Reporting",
					doc.name,
					"custom_corrective_action_report",
					new_cars[0]["car"],
					update_modified=False,
				)
			except Exception:
				pass

		# -- Stock Entry for rejected stems --
		# Grading QC is intentionally SKIPPED here (is_grading): its rejected bunches
		# are handled via the replacement flow, so we don't also move them to the
		# Rejects warehouse. Reject Recorder / Final QC / Airport Returns still post.
		se_name = None
		se_error = None
		if stems_rejected > 0 and not is_grading:
			try:
				se_greenhouse_warehouse = ""
				se_source_warehouse = ""
				for pair in opl_variety_gh_pairs:
					if pair.get("greenhouse") == greenhouse:
						se_greenhouse_warehouse = pair.get("warehouse", "")
						se_source_warehouse = pair.get("cold_room_warehouse", "")
						break
				if not se_greenhouse_warehouse and opl_variety_gh_pairs:
					se_greenhouse_warehouse = opl_variety_gh_pairs[0].get("warehouse", "")
					se_source_warehouse = opl_variety_gh_pairs[0].get("cold_room_warehouse", "")

				reject_item_code = (
					variety if variety and frappe.db.exists("Item", variety) else "PACKHOUSE-REJECTS-KR"
				)
				reject_item_uom = frappe.db.get_value("Item", reject_item_code, "stock_uom") or "Nos"

				# Source warehouse to issue the rejected stems from (OPL location / cold room).
				source_wh = ""
				for cand in (se_source_warehouse, se_greenhouse_warehouse):
					if cand and frappe.db.exists("Warehouse", cand):
						source_wh = cand
						break

				if is_airport:
					# Airport returns have no live source -> receive into Rejects.
					se_item = {
						"doctype": "Stock Entry Detail",
						"item_code": reject_item_code,
						"qty": stems_rejected,
						"uom": reject_item_uom,
						"t_warehouse": "Rejects - KR",
						"farm": farm if frappe.db.exists("Farm", farm) else "",
						"custom_greenhouse": greenhouse,
						"basic_rate": 0,
						"allow_zero_valuation_rate": 1,
					}
					se_type = "Airport Rejects"
					se_purpose = "Material Receipt"
				else:
					# Packhouse rejects: transfer from source cold store to Rejects - KR.
					se_item = {
						"doctype": "Stock Entry Detail",
						"item_code": reject_item_code,
						"qty": stems_rejected,
						"uom": reject_item_uom,
						"s_warehouse": source_wh,
						"t_warehouse": "Rejects - KR",
						"farm": farm if frappe.db.exists("Farm", farm) else "",
						"custom_greenhouse": greenhouse,
						"basic_rate": 0,
						"allow_zero_valuation_rate": 1,
					}
					se_type = "Packhouse Rejects"
					se_purpose = "Material Transfer"

				se_doc = {
					"doctype": "Stock Entry",
					"stock_entry_type": se_type,
					"purpose": se_purpose,
					"company": "Karen Roses",
					"posting_date": date_val,
					"custom_packhouse_qc": doc.name,
					"team": team,
					"items": [se_item],
				}
				if farm and frappe.db.exists("Farm", farm):
					se_doc["farm"] = farm
				if se_greenhouse_warehouse and frappe.db.exists("Warehouse", se_greenhouse_warehouse):
					se_doc["custom_greenhouse"] = se_greenhouse_warehouse

				se = frappe.get_doc(se_doc)
				se.insert(ignore_permissions=True)
				se.submit()
				se_name = se.name
			except Exception as se_exc:
				se_error = str(se_exc)

		# -- Reuse shelving (Airport Returns) --
		# Reused stems are shelved back into stock at the Kapkolia cold store,
		# keeping their farm/greenhouse. A plain Material Receipt is used; the
		# original stock age is recorded on the QC (true ledger-age carry-through
		# would need the original batch, which returns don't carry).
		reuse_se_name = None
		reuse_se_error = None
		if is_airport and reuse_stems > 0:
			try:
				reuse_wh = "Kapkolia Receiving Cold Store - KR"
				reuse_item = variety if (variety and frappe.db.exists("Item", variety)) else ""
				if not frappe.db.exists("Warehouse", reuse_wh):
					reuse_se_error = "Warehouse %s not found" % reuse_wh
				elif not reuse_item:
					reuse_se_error = "Variety item '%s' not found" % variety
				else:
					reuse_uom = frappe.db.get_value("Item", reuse_item, "stock_uom") or "Stems"
					days_in_stock_val = int(data.get("stock_age", 0) or data.get("days_in_stock", 0) or 0)
					r_item = {
						"doctype": "Stock Entry Detail",
						"item_code": reuse_item,
						"qty": reuse_stems,
						"uom": reuse_uom,
						"t_warehouse": reuse_wh,
						"basic_rate": 0,
						"farm": farm if frappe.db.exists("Farm", farm) else "",
						"custom_greenhouse": greenhouse,
					}
					r_doc = {
						"doctype": "Stock Entry",
						"stock_entry_type": "Airport Reuse",
						"purpose": "Material Receipt",
						"company": "Karen Roses",
						"posting_date": date_val,
						"custom_packhouse_qc": doc.name,
						"team": team,
						"remarks": "Airport return reuse -- days in stock: " + str(days_in_stock_val),
						"items": [r_item],
					}
					if farm and frappe.db.exists("Farm", farm):
						r_doc["farm"] = farm
					r_se = frappe.get_doc(r_doc)
					r_se.insert(ignore_permissions=True)
					r_se.submit()
					reuse_se_name = r_se.name
			except Exception as reuse_exc:
				reuse_se_error = str(reuse_exc)

		frappe.response["message"] = {
			"success": True,
			"name": doc.name,
			"overall_result": overall_result,
			"stems_accepted": stems_accepted,
			"stems_quarantined": stems_quarantined,
			"stems_rejected": stems_rejected,
			"stems_reused": reuse_stems,
			"stems_replaced": stems_replaced,
			"incomplete_stems": incomplete_stems,
			"incomplete_bunches": incomplete_bunches,
			"corrective_action_reports": created_cars,
			"car_errors": car_errors,
			"stock_entry": se_name,
			"stock_entry_error": se_error,
			"reuse_stock_entry": reuse_se_name,
			"reuse_stock_entry_error": reuse_se_error,
		}

	except Exception as e:
		frappe.log_error(str(e), "savePackhouseQC Error")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def saveTrolleyData():
	# v16: Pick List Item / Order Pick List fields are bare (bucket, trolley_id,
	# loaded_in_trolley, in_transit, transit_truck, shelf, …) — the v15 custom_*
	# names don't exist here. The OPL's pick table is `table_ytkc`, not `locations`.
	try:
		data = frappe.form_dict.get("data")
		if not data:
			frappe.throw("No data provided")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		trolley_id = data.get("trolley_id")
		buckets = data.get("buckets", [])
		# The trip the farm app has open: a bucket of an order on another trip is refused.
		trip = data.get("trip") or ""
		if not trolley_id:
			frappe.throw("trolley_id is required")
		if not buckets:
			frappe.throw("No buckets provided")
		updated_count = 0
		shelf_removed_count = 0
		errors = []
		for bucket in buckets:
			opl_name = bucket.get("opl_name")
			bucket_id = bucket.get("bucket_id")
			if not opl_name or not bucket_id:
				errors.append({"bucket_id": bucket_id, "error": "Missing opl_name or bucket_id"})
				continue
			doc = frappe.get_doc("Order Pick List", opl_name)
			# Not Scheduled (on no truck trip to its farm yet): never onto a trolley.
			mine = [r.name for r in doc.get("table_ytkc") or [] if r.bucket == bucket_id]
			if mine and set(mine) <= _unscheduled_rows(mine):
				errors.append(
					{
						"bucket_id": bucket_id,
						"error": bucket_id + " is not on this trip -- it is not scheduled yet.",
					}
				)
				continue
			off = _off_trip_rows(mine, trip) if trip else {}
			if mine and set(mine) <= set(off):
				where = next((v for v in off.values() if v), "")
				errors.append(
					{
						"bucket_id": bucket_id,
						"error": bucket_id
						+ " is not on this trip -- "
						+ ("it is on " + where if where else "it is not scheduled yet")
						+ ".",
					}
				)
				continue
			found = False
			# v16 keeps one pick row per BOX, so a bucket spans several rows of the
			# OPL: flag every one of them. The live script stopped at the first row,
			# which left the rest awaiting transfer and put only part of the bucket
			# on the truck in loadTrolleyInTruck (it moves the rows carrying trolley_id).
			for row in doc.get("table_ytkc") or doc.get("locations") or []:
				if row.bucket == bucket_id:
					row.loaded_in_trolley = 1
					row.trolley_id = trolley_id
					row.awaiting_transfer = 0
					found = True
			if found:
				doc.save(ignore_permissions=True)
				from upande_packhouse.api import transfer_control as tc

				tc.log_transfer_event(
					bucket_id, "On trolley", opl=opl_name, details="Trolley {0}".format(trolley_id)
				)
				updated_count += 1

				# Remove bucket from shelf
				shelf_items = frappe.get_all(
					"Shelf Item", filters={"bucket_id": bucket_id}, fields=["name", "parent"], limit=1
				)
				if shelf_items:
					shl_log = frappe.db.get_value(
						"Shelving Log", {"shelf_item": shelf_items[0].name, "reason": "Shelved"}, "name"
					)
					if shl_log:
						frappe.db.set_value(
							"Shelving Log",
							shl_log,
							{
								"reason": "Transferred (Trolley/Truck)",
								"removed_on": frappe.utils.now_datetime(),
							},
							update_modified=False,
						)
					shelf_name = shelf_items[0].parent
					shelf_doc = frappe.get_doc("Shelf", shelf_name)
					shelf_doc.items = [
						item for item in shelf_doc.items if item.bucket_id.lower() != bucket_id.lower()
					]
					shelf_doc.save(ignore_permissions=True)
					shelf_removed_count += 1
			else:
				errors.append({"bucket_id": bucket_id, "error": "Bucket not found in OPL"})
		frappe.db.commit()
		msg = str(updated_count) + " bucket(s) loaded to trolley " + str(trolley_id)
		if shelf_removed_count > 0:
			msg += ". " + str(shelf_removed_count) + " bucket(s) removed from shelf"
		response = {
			"status": "success",
			"message": msg,
			"updated_count": updated_count,
			"shelf_removed_count": shelf_removed_count,
		}
		if errors:
			response["errors"] = errors
			if updated_count == 0:
				response["status"] = "error"
				response["message"] = "No buckets were saved"
		frappe.response["message"] = response
	except Exception as e:
		frappe.log_error("saveTrolleyData error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def setOfflineTrolleyFlags():
	# v16: Pick List Item / Order Pick List fields are bare (bucket, trolley_id,
	# loaded_in_trolley, in_transit, transit_truck, shelf, …) — the v15 custom_*
	# names don't exist here. The OPL's pick table is `table_ytkc`, not `locations`.
	# Frappe Server Script (Type: API), api_method = setOfflineTrolleyFlags
	# Additive-only sync for the offline Bucket Requests app. Marks specific
	# Pick List Item rows as loaded-in-trolley or in-transit WITHOUT submitting the
	# OPL (stays draft). Targets exact rows by their Pick List Item name (the app
	# stored pick_list_item_id at download), so bucket-QR reuse can never hit the
	# wrong OPL. Once a bucket is loaded/in-transit it has physically left its
	# shelf, so its Shelf Item is deleted too (mirrors the discard flow).
	# Payload: { "data": { "pli_ids": ["<name>", ...], "flag": "loaded" | "transit",
	#                       "truck": "<Vehicle name>" (optional, only used on loaded) } }

	def remove_bucket_from_shelf(bucket_id, farm=None):
		"""Delete the bucket's Shelf Item row(s) on its remote farm's shelves so it no
		longer shows there. Idempotent — no Shelf Item is a no-op. Returns the shelves
		touched. Only that farm's shelves: a reused bucket ID can sit on another farm's
		shelf for a different harvest."""
		removed = []
		if not bucket_id:
			return removed
		try:
			shelf_items = frappe.db.sql(
				"""SELECT si.name, si.parent FROM `tabShelf Item` si
				JOIN `tabShelf` s ON s.name = si.parent
				WHERE si.bucket_id = %(b)s AND (%(farm)s = '' OR s.farm = %(farm)s)""",
				{"b": bucket_id, "farm": farm or ""},
				as_dict=True,
			)
			for item in shelf_items:
				# Record when it left the remote shelf (same as saveTrolleyData), so the
				# bucket's transfer journey shows it; the Shelf Item itself is deleted.
				frappe.db.set_value(
					"Shelving Log",
					{"shelf_item": item.name, "reason": "Shelved"},
					{"reason": "Transferred (Trolley/Truck)", "removed_on": frappe.utils.now_datetime()},
					update_modified=False,
				)
				# Farm users (Coldstore Attendant) have no delete on Shelf: without
				# ignore_permissions this raised, was swallowed, and the bucket stayed
				# on the remote shelf after it left on the truck.
				frappe.delete_doc("Shelf Item", item.name, force=1, ignore_permissions=True)
				removed.append(item.parent)
				# Touch parent Shelf (keeps UI + modified in sync)
				frappe.db.set_value("Shelf", item.parent, "modified", frappe.utils.now())
				from upande_packhouse.api import transfer_control as tc

				tc.log_transfer_event(bucket_id, "Left remote shelf", farm=farm, shelf=item.parent)
		except Exception:
			# Shelf removal must not fail the flag sync — but leave a trace.
			frappe.log_error(
				"setOfflineTrolleyFlags: shelf removal failed for " + str(bucket_id), frappe.get_traceback()
			)
		return removed

	frappe.response["message"] = {"status": "error", "message": "Script failed"}

	try:
		data = frappe.request.get_json()
		if isinstance(data, dict) and "data" in data:
			data = data.get("data")
		data = data or {}

		pli_ids = data.get("pli_ids") or []
		flag = data.get("flag") or ""
		truck = data.get("truck") or ""
		# keep_shelf: the Bucket Requests app flagging a trolley scan as it happens (so
		# the bucket can't also be issued offline) -- the bucket is still at the farm,
		# so its shelf row stays until Load to truck. A mis-scan then costs nothing.
		keep_shelf = bool(frappe.utils.cint(data.get("keep_shelf")))
		from upande_packhouse.api.transfer_control import TRANSFER_TRUCK_OK

		on_truck_flags = "pli.loaded_in_trolley = 1 OR pli.in_transit = 1"
		if frappe.db.has_column("Pick List Item", "loaded_on_truck"):
			on_truck_flags += " OR IFNULL(pli.loaded_on_truck, 0) = 1"

		field = None
		if flag == "loaded":
			field = "loaded_in_trolley"
		elif flag == "transit":
			# Loaded on the truck. In transit only once the trip is dispatched (the
			# bucket logistics supervisor's Dispatch in the packhouse app).
			field = "loaded_in_trolley"

		if not field:
			frappe.response["message"] = {
				"status": "error",
				"message": "Invalid flag (expected 'loaded' or 'transit').",
			}
		elif not pli_ids:
			frappe.response["message"] = {"status": "error", "message": "No pick list items supplied."}
		else:
			updated = 0
			missing = 0
			removed_shelves = []
			went_in_transit = []
			flag_changes = {}
			conflicts = []
			# A shared bucket's row of an order it rides with is checked as its lead's row.
			lead_row = _lead_rows(pli_ids)
			checked = list(dict.fromkeys(list(pli_ids) + list(lead_row.values())))
			# Not Scheduled rows (a draft order on no truck trip yet) are never flagged.
			unscheduled = _unscheduled_rows(checked)
			not_scheduled = []
			# The trip the farm app has open: rows of an order on another trip are refused
			# (reason other_trip, with the trip it is on), never flagged for this one.
			off_trip = _off_trip_rows(checked, data.get("trip") or "")
			# The open trip has already left (in transit / received): nothing more goes on it
			# -- neither loaded nor marked on its way (the app's second call of Load to truck).
			trip_left = None
			# The pick rows this call flagged (the app marks only these on the truck).
			accepted = []
			if data.get("trip"):
				tl = frappe.db.get_value(
					"Bucket Request Trip", data.get("trip"), ["status", "vehicle", "run"], as_dict=True
				)
				if tl and tl.status in ("Dispatched", "Received"):
					trip_left = (tl.vehicle or "") + (" Trip " + str(tl.run) if tl.run else "")
			# The farm app's trolley scan (no truck yet) for the trip it has open.
			scan_only = flag == "loaded" and keep_shelf and not truck and bool(data.get("trip"))
			earlier_cache = {}
			i = 0
			while i < len(pli_ids):
				name = pli_ids[i]
				# A bucket the farm marked "not found" never goes on a trolley or truck.
				if name and frappe.db.get_value("Pick List Item", name, "not_found"):
					i = i + 1
					continue
				check = lead_row.get(name, name)
				if check in unscheduled:
					not_scheduled.append(frappe.db.get_value("Pick List Item", name, "bucket") or name)
					i = i + 1
					continue
				if trip_left:
					conflicts.append(
						{
							"pli": name,
							"bucket": frappe.db.get_value("Pick List Item", name, "bucket") or name,
							"reason": "trip_left",
							"truck": trip_left,
						}
					)
					i = i + 1
					continue
				if check in off_trip:
					conflicts.append(
						{
							"pli": name,
							"bucket": frappe.db.get_value("Pick List Item", name, "bucket") or name,
							"reason": "other_trip",
							"truck": off_trip[check] or None,
						}
					)
					i = i + 1
					continue
				# A trolley scan for a later run of an order whose earlier run (planned at this
				# farm) still has buckets waiting: those go first, one bucket one trip. Sent as
				# other_trip on the earlier run (what older app builds can word); `earlier`
				# tells the current app it is the run to fill first.
				first = _earlier_run_first(check, data.get("trip"), earlier_cache) if scan_only else None
				if first:
					conflicts.append(
						{
							"pli": name,
							"bucket": frappe.db.get_value("Pick List Item", name, "bucket") or name,
							"reason": "other_trip",
							"truck": first,
							"earlier": 1,
						}
					)
					i = i + 1
					continue
				if name and frappe.db.exists("Pick List Item", name):
					# A bucket may occupy MULTIPLE rows of the same OPL (mixed-box /
					# split allocations); the app only holds ONE row per bucket, so
					# flag every sibling row for that bucket in the same OPL — scanning
					# the bucket once must update them all, or the OPL never completes.
					parent = frappe.db.get_value("Pick List Item", name, "parent")
					bucket = frappe.db.get_value("Pick List Item", name, "bucket")
					sibs = []
					if parent and bucket:
						# The bucket's rows on EVERY open order (a bucket split over two orders
						# is one physical bucket: loading it for one order loads it for both,
						# else the second order's rows stay open and it gets loaded twice).
						# Same farm only, and never shelved / issued / not-found rows.
						farm = frappe.db.get_value("Pick List Item", name, "farm")
						# on_truck: the row is on a transfer truck (an internal Vehicle, loaded or
						# moving). Allocation pre-fills transit_truck with the order's delivery
						# label ("SIM Truck"), which is no truck at all.
						sibs = frappe.db.sql(
							"""SELECT pli.name, pli.parent, pli.in_transit, pli.transit_truck, pli.shelved, pli.issued,
							  (("""
							+ on_truck_flags
							+ """) AND """
							+ TRANSFER_TRUCK_OK
							+ """) AS on_truck
							FROM `tabPick List Item` pli
							JOIN `tabOrder Pick List` opl ON opl.name = pli.parent AND opl.docstatus < 2
							LEFT JOIN `tabSales Order` so ON so.name = opl.sales_order
							WHERE pli.parenttype = 'Order Pick List' AND pli.bucket = %(b)s
							  AND IFNULL(pli.not_found, 0) = 0
							  AND (pli.parent = %(p)s OR (COALESCE(pli.farm, '') = COALESCE(%(f)s, '')
							       AND (pli.awaiting_transfer = 1 OR pli.loaded_in_trolley = 1 OR pli.in_transit = 1)
							       -- Another order's row only when the farm app works that order:
							       -- delivering today or later, a draft (or an ASAP replacement).
							       AND (so.delivery_date IS NULL OR so.delivery_date >= %(today)s)
							       AND (opl.docstatus = 0 OR IFNULL(pli.transfer_priority, '') = 'ASAP' OR """
							+ _quality_b_sql()
							+ """)))""",
							{"b": bucket, "p": parent, "f": farm, "today": frappe.utils.today()},
							as_dict=True,
						)
						# ...and on a truck trip to the farm (a Not Scheduled order's row waits).
						others = [r.name for r in sibs if r.parent != parent]
						if others:
							waiting_rows = _unscheduled_rows(others)
							sibs = [r for r in sibs if r.parent == parent or r.name not in waiting_rows]
					if not sibs:
						sibs = [frappe._dict(name=name, parent=parent)]
					# Already on another transfer truck (loaded or on the road), or shelved /
					# issued: it can't be loaded (or moved to another truck) again from here. A
					# bucket rides one truck only; the same truck again is a harmless re-scan.
					on_other = next(
						(
							r
							for r in sibs
							if r.get("on_truck")
							and truck
							and (r.get("transit_truck") or "").strip().upper() != truck.strip().upper()
						),
						None,
					)
					if on_other or any(r.get("shelved") or r.get("issued") for r in sibs):
						from upande_packhouse.api import transfer_control as tc

						tc.log_transfer_event(
							bucket,
							"Load refused",
							outcome="Refused",
							opl=parent,
							vehicle=truck,
							details="Already on {0}".format(on_other.get("transit_truck"))
							if on_other
							else "Already shelved / issued at the packhouse",
						)
						conflicts.append(
							{
								"pli": name,
								"bucket": bucket,
								"reason": "on_truck" if on_other else "already_arrived",
								"truck": on_other.get("transit_truck") if on_other else None,
							}
						)
						i = i + 1
						continue
					# On its way only once on a transfer truck: a row the farm app's load refused
					# (or never loaded with a truck) stays on its trolley instead of riding as in
					# transit. Only for the farm app (it always sends its trip): the packhouse's
					# offline issue (_load_on_truck) puts a row in transit with no truck known.
					if (
						flag == "transit"
						and not truck
						and data.get("trip")
						and not any(r.get("on_truck") for r in sibs if r.get("name") == name)
					):
						conflicts.append(
							{
								"pli": name,
								"bucket": bucket,
								"reason": "not_loaded",
								"truck": None,
								"message": "{0} is not on the truck yet: load it first.".format(bucket),
							}
						)
						i = i + 1
						continue
					# Additive only: set the one flag to 1, leave everything else.
					accepted.append(name)
					for sib in sibs:
						cur = frappe.db.get_value("Pick List Item", sib["name"], [field, "idx"], as_dict=True)
						if flag == "transit":
							went_in_transit.append(sib["name"])
						if not (cur and cur.get(field)):
							flag_changes.setdefault(sib.get("parent") or parent, []).append(
								["table_ytkc", (cur or {}).get("idx"), sib["name"], [[field, 0, 1]]]
							)
						frappe.db.set_value("Pick List Item", sib["name"], field, 1, update_modified=True)
						# On load, also stamp the chosen truck onto the row (Data field).
						if truck:
							frappe.db.set_value(
								"Pick List Item", sib["name"], "transit_truck", truck, update_modified=True
							)
					from upande_packhouse.api import transfer_control as tc

					tc.log_transfer_event(
						bucket,
						# A trolley scan sends "loaded" with no truck: the bucket is in a
						# trolley at the farm, not on a truck yet.
						"Loaded on truck" if (truck or flag == "transit") else "Loaded in trolley",
						opl=parent,
						vehicle=truck or frappe.db.get_value("Pick List Item", name, "transit_truck"),
					)
					# The bucket has left the shelf now it's on the trolley/truck —
					# remove its Shelf Item so the shelf reflects reality.
					if not keep_shelf:
						removed_shelves = removed_shelves + remove_bucket_from_shelf(
							bucket, frappe.db.get_value("Pick List Item", name, "farm")
						)
					updated = updated + 1
				else:
					missing = missing + 1
				i = i + 1
			# set_value leaves no Version: write one per OPL, so when (and by whom) a bucket
			# went on the trolley / truck shows on the OPL and in the bucket's transfer trace.
			for opl_name, changes in flag_changes.items():
				try:
					frappe.get_doc(
						{
							"doctype": "Version",
							"ref_doctype": "Order Pick List",
							"docname": opl_name,
							"data": frappe.as_json(
								{"row_changed": changes, "changed": [], "added": [], "removed": []}
							),
						}
					).insert(ignore_permissions=True)
				except Exception:
					frappe.log_error("setOfflineTrolleyFlags: version log failed", frappe.get_traceback())
			if went_in_transit:
				try:
					from upande_packhouse.api.transfer_control import record_truck_load

					record_truck_load(went_in_transit)
				except Exception:
					frappe.log_error("setOfflineTrolleyFlags: recording trip failed", frappe.get_traceback())
			frappe.db.commit()
			frappe.response["message"] = {
				"status": "success",
				"updated": updated,
				"missing": missing,
				"not_scheduled": not_scheduled,
				"accepted": accepted,
				"flag": flag,
				"removed_from_shelves": list(set(removed_shelves)),
				# Buckets refused: already on another truck, or already arrived / issued.
				"conflicts": conflicts,
			}

	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def submitBatchQuality():
	# Server Script: submit_batch_quality   (API method: submitBatchQuality)
	#
	# Creates a Quality Reporting doc per (variety, action) for a scanned batch and,
	# for Quarantined / Rejected varieties, a Corrective Action Report.
	#
	# Design notes / why this version exists:
	#  - Bucket data (item_code, warehouse, greenhouse, farm, rate, cost center) is
	#    read from the PAYLOAD first. The frontend already has it from
	#    getBatchByBucket, so reporting no longer depends on a submitted "Receiving"
	#    Stock Entry existing. A Receiving entry is now only used (when present) to
	#    fill gaps and to source the warehouse for the quarantine/reject stock move.
	#  - quality_concerns is VARIETY-KEYED: { item_code: { param_key: { count } } }.
	#  - quality_parameters.parameter_name is a Link to "QC Parameters", so each
	#    incoming param_key is resolved back to a real QC Parameters name. Unknown
	#    keys are dropped instead of crashing the insert.
	#  - Every Stock Entry, Quality Reporting and CAR insert is wrapped in its own
	#    try/except. A failure in one (e.g. a bad CAR field) is logged and skipped
	#    so it can NEVER roll back the others. The single commit at the end then
	#    persists everything that succeeded. This is the root-cause fix for "after
	#    a change the Quality Report AND the CAR both stopped being generated":
	#    previously any exception before the final commit rolled back the whole
	#    transaction, including reports that had already been inserted.

	data = frappe.request.get_json()
	data = data.get("data", data)
	frappe.log_error(json.dumps(data, indent=2), "Submit Batch Quality Payload")

	batch_no = data.get("batch_no", "")
	control_point = data.get("control_point", "Intake")
	batch_decision = data.get("batch_decision", "ACCEPT")
	quarantine_scope = data.get("quarantine_scope", "buckets")
	checked_stems = data.get("checked_stems_sampled", 0)
	solution_level = data.get("solution_level_liters", 0)
	solution_hygiene = data.get("solution_hygiene", "")
	chlorine_ppm = data.get("chlorine_ppm", 0)
	solution_ph = data.get("solution_ph", "")
	farm = data.get("farm", "")
	company = data.get("company", "")
	buckets_data = data.get("buckets", [])
	concerns_by_variety = data.get("quality_concerns", {}) or {}
	stems_by_variety = data.get("stems_checked_by_variety", {}) or {}

	if not batch_no:
		frappe.throw("Missing batch number")

	def normalize_action(action):
		action = (action or "").strip().upper()
		if action in ["ACCEPT", "ACCEPTED"]:
			return "Accepted"
		elif action in ["QUARANTINE", "QUARANTINED"]:
			return "Quarantined"
		elif action in ["REJECT", "REJECTED"]:
			return "Rejected"
		return ""

	# Normalise a parameter label the same way the frontend does:
	#   trim -> drop punctuation (keep word chars + spaces) -> spaces to "_" -> lower
	def norm_param(s):
		s = (s or "").strip().lower()
		out = []
		prev_us = False
		for ch in s:
			if ch.isalnum() or ch == "_":
				out.append(ch)
				prev_us = ch == "_"
			elif ch.isspace():
				if not prev_us:
					out.append("_")
					prev_us = True
			# any other punctuation is dropped
		return "".join(out)

	# Map normalised param key -> canonical QC Parameters name (the Link target)
	qc_param_map = {}
	for p in frappe.get_all("QC Parameters", fields=["name", "parameter"]):
		if p.get("parameter"):
			qc_param_map[norm_param(p.get("parameter"))] = p.get("name")
		qc_param_map[norm_param(p.get("name"))] = p.get("name")

	# CAR.control_point is a Select with a DIFFERENT option set than the QC form,
	# so map the incoming control point to a valid CAR option (default Intake).
	CAR_CP_MAP = {
		"intake": "Intake",
		"coldroom": "Cold Room",
		"cold room": "Cold Room",
		"grading": "Grading",
		"packhouse": "Packing",
		"packing": "Packing",
		"dispatch": "Dispatch",
		"field": "Intake",
	}
	car_control_point = CAR_CP_MAP.get((control_point or "").strip().lower(), "Intake")

	# Quality Reporting Select guards (an out-of-range value would fail validation).
	VALID_PH = {"3.0", "3.5", "4.0", "4.5", "5.0", "5.5", "6.0", "6.5"}
	solution_ph_val = str(solution_ph) if str(solution_ph) in VALID_PH else ""
	solution_hygiene_val = solution_hygiene if solution_hygiene in ("Clean", "Not Clean") else ""

	WAREHOUSE_CONFIG = {
		"rejected": "Kapkolia Receiving Quality B - KR",
		"quarantined": "Kapkolia Receiving Quarantined - KR",
	}
	STOCK_ENTRY_TYPES = {
		"quarantined": "Receiving Quarantined",
		"rejected": "Quarantine Rejects",
	}

	created_reports = []
	stock_entries = []
	corrective_action_reports = []
	skipped_buckets = []
	stock_move_errors = []
	total_accepted_stems = 0
	total_quarantined_stems = 0
	total_rejected_stems = 0

	def extract_time_string(pt_val):
		if not pt_val:
			return ""
		try:
			raw = str(pt_val)
			if "," in raw:
				raw = raw.split(",")[1].strip()
			if "." in raw:
				raw = raw.split(".")[0]
			parts = raw.strip().split(":")
			if len(parts) == 3:
				return str(parts[0]).zfill(2) + ":" + str(parts[1]).zfill(2) + ":" + str(parts[2]).zfill(2)
			if len(parts) == 2:
				return str(parts[0]).zfill(2) + ":" + str(parts[1]).zfill(2) + ":00"
			return ""
		except Exception:
			return ""

	def get_first_time(greenhouse, entry_type):
		if not greenhouse:
			return ""
		today = frappe.utils.nowdate()
		entry = frappe.db.sql(
			"""
            SELECT posting_time
            FROM `tabStock Entry`
            WHERE custom_greenhouse = %s
                AND stock_entry_type = %s
                AND posting_date = %s
                AND docstatus = 1
            ORDER BY posting_time ASC
            LIMIT 1
        """,
			(greenhouse, entry_type, today),
			as_dict=1,
		)
		if entry:
			return extract_time_string(entry[0].posting_time)
		return ""

	def compute_transit_time(harvest_time_str, arrival_time_str):
		if not harvest_time_str or not arrival_time_str:
			return ""
		try:
			today = frappe.utils.nowdate()
			harvest_dt = frappe.utils.get_datetime(str(today) + " " + harvest_time_str)
			arrival_dt = frappe.utils.get_datetime(str(today) + " " + arrival_time_str)
			if arrival_dt > harvest_dt:
				diff = arrival_dt - harvest_dt
				total_secs = int(diff.total_seconds())
				t_hours = total_secs // 3600
				t_minutes = (total_secs % 3600) // 60
				return str(t_hours) + "h " + str(t_minutes).zfill(2) + "m"
		except Exception:
			pass
		return ""

	# Resolve a farm's Unit Manager: first (alphabetical) enabled User holding the
	# per-farm role profile "Farm Manager {farm}". Cached per farm for this run.
	farm_unit_manager_cache = {}

	def farm_unit_manager(farm_name):
		fname = (farm_name or "").strip()
		if not fname:
			return ""
		if fname in farm_unit_manager_cache:
			return farm_unit_manager_cache[fname]
		result = ""
		try:
			rows = frappe.get_all(
				"User",
				filters=[["enabled", "=", 1], ["role_profiles.role_profile", "=", "Farm Manager " + fname]],
				fields=["name"],
				order_by="name asc",
				limit_page_length=1,
			)
			if rows:
				result = rows[0].get("name") or ""
		except Exception:
			result = ""
		farm_unit_manager_cache[fname] = result
		return result

	unit_manager = ""

	def build_child_entries(item_code, action):
		"""Per-variety quality_parameters rows, resolving each param key to a valid
		QC Parameters Link. Unknown keys are skipped so the insert never crashes."""
		entries = []
		concerns = concerns_by_variety.get(item_code, {}) or {}
		if not isinstance(concerns, dict):
			return entries
		for param_key, details in concerns.items():
			if not isinstance(details, dict):
				continue
			count = int(details.get("count") or 0)
			if count <= 0:
				continue
			real_name = qc_param_map.get(norm_param(param_key))
			if not real_name:
				continue
			entries.append(
				{
					"parameter_name": real_name,
					"count": count,
					"action": action
					if action in ("Quarantined", "Accepted", "Rejected", "Monitor")
					else "Monitor",
					"photo": details.get("photo", "") or "",
				}
			)
		return entries

	# ═══════════════════════════════════════════════════════════════════════════
	# PHASE 1: process each bucket - accumulate per variety + optional stock move
	# ═══════════════════════════════════════════════════════════════════════════
	variety_groups = {}
	variety_stems_received = {}
	variety_greenhouse = {}
	variety_farm = {}

	for bucket in _split_by_variety(buckets_data):
		bucket_id = (bucket.get("bucket_id") or "").upper()
		bucket_stems = int(bucket.get("stems") or 0)
		bucket_selected = bucket.get("selected", False)

		if quarantine_scope == "buckets" and not bucket_selected:
			effective_action = "Accepted"
		elif quarantine_scope == "batch":
			effective_action = normalize_action(batch_decision)
		else:
			effective_action = normalize_action(bucket.get("action", batch_decision))

		# ── Bucket details from the payload (preferred) ──
		item_code = bucket.get("item_code") or ""
		item_name = bucket.get("item_name") or ""
		source_warehouse = bucket.get("warehouse") or ""
		basic_rate = bucket.get("basic_rate") or 0
		cost_center = bucket.get("cost_center") or ""
		greenhouse = bucket.get("greenhouse") or ""
		bucket_farm = bucket.get("farm") or farm

		# ── Optional Receiving Stock Entry: fill gaps + source for stock movement ──
		receiving_doc = None
		try:
			se_name = bucket.get("stock_entry") or ""
			if se_name and frappe.db.exists("Stock Entry", se_name):
				receiving_doc = frappe.get_doc("Stock Entry", se_name)
			else:
				receiving = frappe.db.sql(
					"""
                    SELECT name FROM `tabStock Entry`
                    WHERE TRIM(LOWER(custom_bucket_id)) = %s
                        AND stock_entry_type = 'Receiving'
                        AND docstatus = 1
                    ORDER BY creation DESC LIMIT 1
                """,
					(bucket_id.lower(),),
					as_dict=1,
				)
				if receiving:
					receiving_doc = frappe.get_doc("Stock Entry", receiving[0].name)
		except Exception:
			receiving_doc = None

		if receiving_doc and receiving_doc.items:
			first_item = receiving_doc.items[0]
			if not item_code:
				item_code = first_item.item_code
			if not item_name:
				item_name = first_item.item_name
			if not source_warehouse:
				source_warehouse = first_item.t_warehouse
			if not basic_rate:
				basic_rate = first_item.basic_rate or 0
			if not cost_center:
				cost_center = first_item.cost_center or ""
			if not greenhouse:
				greenhouse = receiving_doc.custom_greenhouse or ""
			if not bucket_farm:
				bucket_farm = receiving_doc.get("farm") or farm

		# Without a variety there is nothing to report on.
		if not item_code:
			skipped_buckets.append(bucket_id)
			continue

		variety_stems_received[item_code] = variety_stems_received.get(item_code, 0) + bucket_stems
		if item_code not in variety_greenhouse and greenhouse:
			variety_greenhouse[item_code] = greenhouse
		if item_code not in variety_farm and bucket_farm:
			variety_farm[item_code] = bucket_farm

		effective_rejected = int(bucket.get("rejected_stems", 0) or 0)

		group_key = item_code + "|" + effective_action
		if group_key not in variety_groups:
			variety_groups[group_key] = {
				"item_code": item_code,
				"farm": bucket_farm,
				"greenhouse": greenhouse,
				"effective_action": effective_action,
				"total_quarantined_stems": 0,
				"total_accepted_stems": 0,
				"total_rejected_stems": 0,
				"bucket_count": 0,
			}
		group = variety_groups[group_key]
		group["bucket_count"] = group["bucket_count"] + 1
		if not group["greenhouse"] and greenhouse:
			group["greenhouse"] = greenhouse

		if effective_action == "Accepted":
			group["total_accepted_stems"] = group["total_accepted_stems"] + (
				bucket_stems - effective_rejected
			)
			group["total_rejected_stems"] = group["total_rejected_stems"] + effective_rejected
		elif effective_action == "Quarantined":
			group["total_quarantined_stems"] = group["total_quarantined_stems"] + bucket_stems
			group["total_rejected_stems"] = group["total_rejected_stems"] + effective_rejected
		elif effective_action == "Rejected":
			group["total_rejected_stems"] = group["total_rejected_stems"] + bucket_stems

		# ── Stock movement (quarantine / reject only). Best-effort: never blocks. ──
		if effective_action in ("Quarantined", "Rejected") and receiving_doc and source_warehouse:
			target_key = "quarantined" if effective_action == "Quarantined" else "rejected"
			# quarantined where the QC is done (the station submitting it), else at the bucket's farm
			quarantine_farm = farm or bucket_farm
			target_warehouse = (
				_farm_quarantine_warehouse(quarantine_farm, company or receiving_doc.company)
				if target_key == "quarantined"
				else None
			) or WAREHOUSE_CONFIG[target_key]
			entry_type = STOCK_ENTRY_TYPES[target_key]
			qty_to_move = (
				bucket_stems if effective_action == "Rejected" else (bucket_stems - effective_rejected)
			)
			if qty_to_move > 0 and _stems_held_in(
				bucket_id, receiving_doc.custom_receiving_batch_id or "", item_code, target_warehouse
			):
				# a repeated submit (double tap, retry): the stems are already there, never move them twice
				qty_to_move = 0
			if qty_to_move > 0:
				try:
					se_data = {
						"doctype": "Stock Entry",
						"stock_entry_type": entry_type,
						"purpose": "Material Transfer",
						"custom_bucket_id": bucket_id.lower(),
						"custom_harvest_batch_no": (receiving_doc.get("custom_harvest_batch_no") or ""),
						"custom_receiving_batch_id": receiving_doc.custom_receiving_batch_id or "",
						"company": company or receiving_doc.company or "",
						"posting_date": frappe.utils.nowdate(),
						"posting_time": frappe.utils.nowtime(),
						"set_posting_time": 1,
						"items": [
							{
								"item_code": item_code,
								"item_name": item_name,
								"qty": qty_to_move,
								"transfer_qty": qty_to_move,
								"uom": "Stems",
								"stock_uom": "Stems",
								"conversion_factor": 1.0,
								"s_warehouse": source_warehouse,
								"t_warehouse": target_warehouse,
								"cost_center": cost_center,
								"basic_rate": basic_rate,
								"basic_amount": qty_to_move * basic_rate,
								"allow_zero_valuation_rate": 1,
							}
						],
					}
					continuity_fields = [
						"custom_farm",
						"custom_location",
						"custom_business_unit",
						"custom_employee",
						"custom_employee_name",
						"custom_greenhouse",
						"custom_harvester",
						"custom_stem_length",
						"custom_graded_by",
						"custom_grader_payroll_number",
						"custom_biometric_verified",
					]
					for field in continuity_fields:
						if receiving_doc.get(field):
							se_data[field] = receiving_doc.get(field)
					if target_key == "quarantined" and quarantine_farm:
						# the farm it is quarantined at: accepting it puts it in that farm's cold store
						se_data["farm"] = quarantine_farm
					se_doc = frappe.get_doc(se_data)
					# Skip link checks so a missing continuity master (e.g. Harvester)
					# never aborts the quarantine/reject stock move; mirrors the QR/CAR inserts.
					se_doc.flags.ignore_links = True
					se_doc.insert(ignore_permissions=True)
					se_doc.submit()
					stock_entries.append(se_doc.name)

					# Only update the Receiving document when we create a "Quarantine Rejects" entry
					if effective_action == "Rejected" and receiving_doc:
						try:
							# Update the Receiving document with reject information
							receiving_doc.custom_total_rejected_qty = (
								receiving_doc.custom_total_rejected_qty or 0
							) + qty_to_move
							receiving_doc.custom_rejection_stock_entry = se_doc.name
							receiving_doc.custom_rejection_date = frappe.utils.nowdate()
							receiving_doc.save(ignore_permissions=True)

							frappe.log_error(
								f"Updated Receiving {receiving_doc.name} with reject qty {qty_to_move} from {se_doc.name}",
								"Reject Population Success",
							)
						except Exception as pop_err:
							frappe.log_error(
								str(pop_err),
								f"Failed to update Receiving doc with rejects for bucket {bucket_id}",
							)
							# end of new addition (Quarantine rejects)

				except Exception as e:
					stock_move_errors.append(bucket_id + ": " + str(e))
					frappe.log_error(str(e), "Submit Batch Quality - stock move " + bucket_id)

	# ═══════════════════════════════════════════════════════════════════════════
	# PHASE 2: one Quality Reporting per (variety, action) + CAR for Q / R
	# ═══════════════════════════════════════════════════════════════════════════
	for group_key, group in variety_groups.items():
		item_code = group["item_code"]
		effective_action = group["effective_action"]
		greenhouse = group["greenhouse"] or variety_greenhouse.get(item_code, "")
		group_farm = group["farm"] or variety_farm.get(item_code, "") or farm
		group_unit_manager = farm_unit_manager(group_farm)

		gh_val = greenhouse if (greenhouse and frappe.db.exists("Warehouse", greenhouse)) else None
		farm_val = group_farm if (group_farm and frappe.db.exists("Farm", group_farm)) else None
		variety_val = item_code if frappe.db.exists("Item", item_code) else None

		harvest_time = get_first_time(greenhouse, "Harvesting")
		arrival_time = get_first_time(greenhouse, "Receiving")
		transit_time = compute_transit_time(harvest_time, arrival_time)

		quarantined_stems = group["total_quarantined_stems"] if effective_action == "Quarantined" else 0
		report_quality_params = (
			build_child_entries(item_code, effective_action)
			if effective_action in ("Quarantined", "Rejected")
			else []
		)
		stems_checked_for_variety = int(stems_by_variety.get(item_code) or checked_stems or 0)

		intake_data = {
			"doctype": "Quality Reporting",
			"control_point": control_point,
			"farm": farm_val,
			"ghouse": gh_val,
			"variety": variety_val,
			"harvest_time": harvest_time,
			"arrival_time": arrival_time,
			"transit_time": transit_time,
			"stems_received": variety_stems_received.get(item_code, 0),
			"stems_checked": stems_checked_for_variety,
			"stems_per_bucket": 0,
			"solution_level": solution_level,
			"solution_hygeine": solution_hygiene_val,
			"solution_ph": solution_ph_val,
			"chlorine_ppm": chlorine_ppm,
			"control_action": effective_action,
			"quarantined_stems": quarantined_stems,
			"quality_parameters": report_quality_params,
			"prepared_by": frappe.session.user,
			"unit_manager": group_unit_manager or None,
		}

		qr_prefix = str(control_point) + "-" + str(group_farm or farm or "NA") + "-"
		existing_qr = frappe.get_all(
			"Quality Reporting", filters=[["name", "like", qr_prefix + "%"]], fields=["name"]
		)
		qr_seq = len(existing_qr) + 1
		qr_name = qr_prefix + str(qr_seq).zfill(3)
		while frappe.db.exists("Quality Reporting", qr_name):
			qr_seq = qr_seq + 1
			qr_name = qr_prefix + str(qr_seq).zfill(3)

		try:
			intake_doc = frappe.get_doc(intake_data)
			intake_doc.name = qr_name
			intake_doc.flags.name_set = True
			intake_doc.insert(ignore_permissions=True)
			created_reports.append(intake_doc.name)
		except Exception as e:
			frappe.log_error(str(e), "Submit Batch Quality - QR " + item_code + "/" + effective_action)
			continue

		# ── Corrective Action Report (isolated: never rolls back the report) ──
		if effective_action in ("Quarantined", "Rejected") and variety_val:
			try:
				# Build issue text from quality concerns for this variety
				issue_parts = []
				variety_concerns = concerns_by_variety.get(item_code, {}) or {}
				if isinstance(variety_concerns, dict):
					for param_key, param_details in variety_concerns.items():
						if isinstance(param_details, dict):
							param_count = int(param_details.get("count") or 0)
							if param_count > 0:
								issue_parts.append(
									str(param_key).replace("_", " ").title() + " (" + str(param_count) + ")"
								)
						elif param_details:
							issue_parts.append(str(param_key).replace("_", " ").title())
				# only pest/disease concerns raise a CAR; none means no CAR (never an empty one)
				issue_parts = [p for p in issue_parts if is_pest_or_disease(p.split(" (")[0])]
				issue_text = ", ".join(issue_parts)
				# one open CAR per greenhouse + concern, whatever the variety
				concern_names = [p.split(" (")[0] for p in issue_parts]
				if issue_parts and not open_car_for_concerns(greenhouse, concern_names, item_code):
					car_data = {
						"doctype": "Corrective Action Report",
						"variety": variety_val,
						"date_of_incident": frappe.utils.nowdate(),
						"requested_by": frappe.session.user,
						"control_point": car_control_point,
						"assigned_to": CAR_ASSIGNEES.get(group_farm)
						or group_unit_manager
						or frappe.session.user,
						"status": "Pending",
						"issue": issue_text,
						"root_cause": "To be determined",
						"corrective_action_plan": "To be determined",
						"target_date": frappe.utils.add_days(frappe.utils.nowdate(), 7),
					}
					if gh_val:
						car_data["custom_greenhouse"] = gh_val
					car_doc = frappe.get_doc(car_data)
					car_doc.insert(ignore_permissions=True)
					corrective_action_reports.append(car_doc.name)
					# Link this Intake QC record to the CAR it raised (canonical
					# Link field + legacy custom field). Intake only.
					if car_control_point == "Intake":
						try:
							frappe.db.set_value(
								"Quality Reporting",
								intake_doc.name,
								{
									"corrective_action_report": car_doc.name,
									"custom_corrective_action_report": car_doc.name,
								},
								update_modified=False,
							)
						except Exception:
							pass
			except Exception as e:
				frappe.log_error(str(e), "Submit Batch Quality - CAR " + item_code)

		total_accepted_stems += group["total_accepted_stems"]
		total_quarantined_stems += group["total_quarantined_stems"]
		total_rejected_stems += group["total_rejected_stems"]

	frappe.db.commit()

	frappe.response["status"] = "success"
	frappe.response["message"] = (
		"Batch "
		+ batch_no
		+ ": "
		+ str(len(created_reports))
		+ " Quality Reports created. "
		+ "Accepted: "
		+ str(total_accepted_stems)
		+ ", Quarantined: "
		+ str(total_quarantined_stems)
		+ ", Rejected: "
		+ str(total_rejected_stems)
		+ " stems. "
		+ str(len(corrective_action_reports))
		+ " Corrective Action Report(s) raised."
	)
	frappe.response["reports"] = created_reports
	frappe.response["stock_entries"] = stock_entries
	frappe.response["corrective_action_reports"] = corrective_action_reports
	frappe.response["skipped_buckets"] = skipped_buckets
	frappe.response["stock_move_errors"] = stock_move_errors
	frappe.response["summary"] = {
		"total_accepted": total_accepted_stems,
		"total_quarantined": total_quarantined_stems,
		"total_rejected": total_rejected_stems,
		"varieties_processed": len(variety_groups),
		# a bucket of several varieties is in several groups, and is still one bucket
		"buckets_processed": len(
			{(b.get("bucket_id") or "").upper() for b in buckets_data} - set(skipped_buckets)
		),
		"buckets_skipped": len(skipped_buckets),
		"corrective_actions_raised": len(corrective_action_reports),
	}


def _submit_batch_quality_impl():
	# Server Script: submit_batch_quality   (API method: submitBatchQuality)
	#
	# Creates a Quality Reporting doc per (variety, action) for a scanned batch and,
	# for Quarantined / Rejected varieties, a Corrective Action Report.
	#
	# Design notes / why this version exists:
	#  - Bucket data (item_code, warehouse, greenhouse, farm, rate, cost center) is
	#    read from the PAYLOAD first. The frontend already has it from
	#    getBatchByBucket, so reporting no longer depends on a submitted "Receiving"
	#    Stock Entry existing. A Receiving entry is now only used (when present) to
	#    fill gaps and to source the warehouse for the quarantine/reject stock move.
	#  - quality_concerns is VARIETY-KEYED: { item_code: { param_key: { count } } }.
	#  - quality_parameters.parameter_name is a Link to "QC Parameters", so each
	#    incoming param_key is resolved back to a real QC Parameters name. Unknown
	#    keys are dropped instead of crashing the insert.
	#  - Every Stock Entry, Quality Reporting and CAR insert is wrapped in its own
	#    try/except. A failure in one (e.g. a bad CAR field) is logged and skipped
	#    so it can NEVER roll back the others. The single commit at the end then
	#    persists everything that succeeded. This is the root-cause fix for "after
	#    a change the Quality Report AND the CAR both stopped being generated":
	#    previously any exception before the final commit rolled back the whole
	#    transaction, including reports that had already been inserted.

	data = frappe.request.get_json()
	data = data.get("data", data)
	frappe.log_error(json.dumps(data, indent=2), "Submit Batch Quality Payload")

	batch_no = data.get("batch_no", "")
	control_point = data.get("control_point", "Intake")
	batch_decision = data.get("batch_decision", "ACCEPT")
	quarantine_scope = data.get("quarantine_scope", "buckets")
	checked_stems = data.get("checked_stems_sampled", 0)
	solution_level = data.get("solution_level_liters", 0)
	solution_hygiene = data.get("solution_hygiene", "")
	chlorine_ppm = data.get("chlorine_ppm", 0)
	solution_ph = data.get("solution_ph", "")
	farm = data.get("farm", "")
	company = data.get("company", "")
	buckets_data = data.get("buckets", [])
	concerns_by_variety = data.get("quality_concerns", {}) or {}
	stems_by_variety = data.get("stems_checked_by_variety", {}) or {}

	if not batch_no:
		# Return the error in the same shape the client reads for success
		# (top-level `status`), so a failure is never mistaken for a submit.
		frappe.response["status"] = "error"
		frappe.response["http_status_code"] = 400
		frappe.response["message"] = "Missing batch number"
		return

	def normalize_action(action):
		action = (action or "").strip().upper()
		if action in ["ACCEPT", "ACCEPTED"]:
			return "Accepted"
		elif action in ["QUARANTINE", "QUARANTINED"]:
			return "Quarantined"
		elif action in ["REJECT", "REJECTED"]:
			return "Rejected"
		return ""

	# Normalise a parameter label the same way the frontend does:
	#   trim -> drop punctuation (keep word chars + spaces) -> spaces to "_" -> lower
	def norm_param(s):
		s = (s or "").strip().lower()
		out = []
		prev_us = False
		for ch in s:
			if ch.isalnum() or ch == "_":
				out.append(ch)
				prev_us = ch == "_"
			elif ch.isspace():
				if not prev_us:
					out.append("_")
					prev_us = True
			# any other punctuation is dropped
		return "".join(out)

	# Map normalised param key -> canonical QC Parameters name (the Link target)
	qc_param_map = {}
	for p in frappe.get_all("QC Parameters", fields=["name", "parameter"]):
		if p.get("parameter"):
			qc_param_map[norm_param(p.get("parameter"))] = p.get("name")
		qc_param_map[norm_param(p.get("name"))] = p.get("name")

	# CAR.control_point is a Select with a DIFFERENT option set than the QC form,
	# so map the incoming control point to a valid CAR option (default Intake).
	CAR_CP_MAP = {
		"intake": "Intake",
		"coldroom": "Cold Room",
		"cold room": "Cold Room",
		"grading": "Grading",
		"packhouse": "Packing",
		"packing": "Packing",
		"dispatch": "Dispatch",
		"field": "Intake",
	}
	car_control_point = CAR_CP_MAP.get((control_point or "").strip().lower(), "Intake")

	# Quality Reporting Select guards (an out-of-range value would fail validation).
	VALID_PH = {"3.0", "3.5", "4.0", "4.5", "5.0", "5.5", "6.0", "6.5"}
	solution_ph_val = str(solution_ph) if str(solution_ph) in VALID_PH else ""
	solution_hygiene_val = solution_hygiene if solution_hygiene in ("Clean", "Not Clean") else ""

	# Quarantine/reject target warehouses follow the same "{Farm} {Purpose} - {abbr}"
	# convention as every other farm warehouse (e.g. "Kapkolia Receiving Cold Store
	# - UFL"). This used to be a static dict hardcoded to "Kapkolia" + "- KR", which
	# only ever worked for that one farm on that one company — every other farm (or
	# any company not abbreviated "KR") silently failed to find its target
	# warehouse. Resolved per-bucket from that bucket's own farm below.
	STOCK_ENTRY_TYPES = {
		"quarantined": "Receiving Quarantined",
		"rejected": "Quarantine Rejects",
	}

	def warehouse_for(target_key, bucket_farm, company):
		abbr = frappe.db.get_value("Company", company, "abbr") if company else None
		if not (bucket_farm and abbr):
			return None
		suffix = "Receiving Quarantined" if target_key == "quarantined" else "Rejects"
		return str(bucket_farm) + " " + suffix + " - " + str(abbr)

	created_reports = []
	stock_entries = []
	corrective_action_reports = []
	skipped_buckets = []
	stock_move_errors = []
	total_accepted_stems = 0
	total_quarantined_stems = 0
	total_rejected_stems = 0

	def extract_time_string(pt_val):
		if not pt_val:
			return ""
		try:
			raw = str(pt_val)
			if "," in raw:
				raw = raw.split(",")[1].strip()
			if "." in raw:
				raw = raw.split(".")[0]
			parts = raw.strip().split(":")
			if len(parts) == 3:
				return str(parts[0]).zfill(2) + ":" + str(parts[1]).zfill(2) + ":" + str(parts[2]).zfill(2)
			if len(parts) == 2:
				return str(parts[0]).zfill(2) + ":" + str(parts[1]).zfill(2) + ":00"
			return ""
		except Exception:
			return ""

	def get_first_time(greenhouse, entry_type):
		if not greenhouse:
			return ""
		today = frappe.utils.nowdate()
		entry = frappe.db.sql(
			"""
            SELECT posting_time
            FROM `tabStock Entry`
            WHERE custom_greenhouse = %s
                AND stock_entry_type = %s
                AND posting_date = %s
                AND docstatus = 1
            ORDER BY posting_time ASC
            LIMIT 1
        """,
			(greenhouse, entry_type, today),
			as_dict=1,
		)
		if entry:
			return extract_time_string(entry[0].posting_time)
		return ""

	def compute_transit_time(harvest_time_str, arrival_time_str):
		if not harvest_time_str or not arrival_time_str:
			return ""
		try:
			today = frappe.utils.nowdate()
			harvest_dt = frappe.utils.get_datetime(str(today) + " " + harvest_time_str)
			arrival_dt = frappe.utils.get_datetime(str(today) + " " + arrival_time_str)
			if arrival_dt > harvest_dt:
				diff = arrival_dt - harvest_dt
				total_secs = int(diff.total_seconds())
				t_hours = total_secs // 3600
				t_minutes = (total_secs % 3600) // 60
				return str(t_hours) + "h " + str(t_minutes).zfill(2) + "m"
		except Exception:
			pass
		return ""

	# Unit manager = the active Section Head assigned to this farm (Employee whose
	# custom_farm is this farm and designation is "Section Head"). Quality
	# Reporting.unit_manager is Link -> Employee (matching Farm.unit_manager's own
	# design), so it's stored as the Employee reference directly — displayed by
	# name, not payroll number, and populated whether or not that Employee has a
	# linked User account. Corrective Action Report.assigned_to is a hard
	# Link -> User (Frappe's assignment/ToDo mechanism requires a User), so we
	# separately track the Employee's user_id for that, best-effort. If the farm
	# has no Section Head configured, block with a clear instruction so quality is
	# never submitted without an accountable unit manager.
	unit_manager = ""  # Employee reference -> Quality Reporting.unit_manager
	unit_manager_user = ""  # User reference (if any) -> CAR.assigned_to
	if farm:
		mgr = frappe.db.get_value(
			"Employee",
			{"custom_farm": farm, "designation": "Section Head", "status": "Active"},
			["name", "employee_name", "user_id"],
			as_dict=True,
		)
		if not mgr:
			# Return the error in the same shape the client reads for success
			# (top-level `status`), so a failure is never mistaken for a submit.
			frappe.response["status"] = "error"
			frappe.response["http_status_code"] = 400
			frappe.response["message"] = _(
				"Please contact your IT administrator to add the unit manager for farm {0}"
			).format(farm)
			return
		unit_manager = mgr.name or ""
		unit_manager_user = mgr.user_id or ""

	def should_create_car(car_farm, variety):
		# Corrective Action Report has no greenhouse field, only `farm` — dedupe
		# at that granularity (the field that actually exists and gets stored).
		if not variety or not car_farm:
			return True
		existing_cars = frappe.db.sql(
			"""
            SELECT name, status, target_date, actual_completion_date
            FROM `tabCorrective Action Report`
            WHERE variety = %s
                AND farm = %s
                AND status IN ('Pending', 'WIP')
            ORDER BY creation DESC
            LIMIT 1
        """,
			(variety, car_farm),
			as_dict=1,
		)
		if not existing_cars:
			return True
		car = existing_cars[0]
		today = frappe.utils.getdate(frappe.utils.nowdate())
		target = frappe.utils.getdate(car.target_date) if car.target_date else None
		if target and target >= today:
			return False
		if target and target < today and not car.actual_completion_date:
			return True
		if not target:
			return False
		return True

	def build_child_entries(item_code, action):
		"""Per-variety quality_parameters rows, resolving each param key to a valid
		QC Parameters Link. Unknown keys are skipped so the insert never crashes."""
		entries = []
		concerns = concerns_by_variety.get(item_code, {}) or {}
		if not isinstance(concerns, dict):
			return entries
		for param_key, details in concerns.items():
			if not isinstance(details, dict):
				continue
			count = int(details.get("count") or 0)
			if count <= 0:
				continue
			real_name = qc_param_map.get(norm_param(param_key))
			if not real_name:
				continue
			entries.append(
				{
					"parameter_name": real_name,
					"count": count,
					"action": action
					if action in ("Quarantined", "Accepted", "Rejected", "Monitor")
					else "Monitor",
					"photo": details.get("photo", "") or "",
				}
			)
		return entries

	# PHASE 1: process each bucket - accumulate per variety + optional stock move
	variety_groups = {}
	variety_stems_received = {}
	variety_greenhouse = {}
	variety_farm = {}

	for bucket in buckets_data:
		bucket_id = (bucket.get("bucket_id") or "").upper()
		bucket_stems = int(bucket.get("stems") or 0)
		bucket_selected = bucket.get("selected", False)

		if quarantine_scope == "buckets" and not bucket_selected:
			effective_action = "Accepted"
		elif quarantine_scope == "batch":
			effective_action = normalize_action(batch_decision)
		else:
			effective_action = normalize_action(bucket.get("action", batch_decision))

		# Bucket details from the payload (preferred)
		item_code = bucket.get("item_code") or ""
		item_name = bucket.get("item_name") or ""
		source_warehouse = bucket.get("warehouse") or ""
		basic_rate = bucket.get("basic_rate") or 0
		cost_center = bucket.get("cost_center") or ""
		greenhouse = bucket.get("greenhouse") or ""
		bucket_farm = bucket.get("farm") or farm

		# Optional Receiving Stock Entry: fill gaps + source for stock movement
		receiving_doc = None
		try:
			se_name = bucket.get("stock_entry") or ""
			if se_name and frappe.db.exists("Stock Entry", se_name):
				receiving_doc = frappe.get_doc("Stock Entry", se_name)
			else:
				receiving = frappe.db.sql(
					"""
                    SELECT name FROM `tabStock Entry`
                    WHERE TRIM(LOWER(custom_bucket_id)) = %s
                        AND stock_entry_type = 'Receiving'
                        AND docstatus = 1
                    ORDER BY creation DESC LIMIT 1
                """,
					(bucket_id.lower(),),
					as_dict=1,
				)
				if receiving:
					receiving_doc = frappe.get_doc("Stock Entry", receiving[0].name)
		except Exception:
			receiving_doc = None

		if receiving_doc and receiving_doc.items:
			first_item = receiving_doc.items[0]
			if not item_code:
				item_code = first_item.item_code
			if not item_name:
				item_name = first_item.item_name
			if not source_warehouse:
				source_warehouse = first_item.t_warehouse
			if not basic_rate:
				basic_rate = first_item.basic_rate or 0
			if not cost_center:
				cost_center = first_item.cost_center or ""
			if not greenhouse:
				greenhouse = receiving_doc.custom_greenhouse or ""
			if not bucket_farm:
				bucket_farm = receiving_doc.farm or farm

		# Without a variety there is nothing to report on.
		if not item_code:
			skipped_buckets.append(bucket_id)
			continue

		variety_stems_received[item_code] = variety_stems_received.get(item_code, 0) + bucket_stems
		if item_code not in variety_greenhouse and greenhouse:
			variety_greenhouse[item_code] = greenhouse
		if item_code not in variety_farm and bucket_farm:
			variety_farm[item_code] = bucket_farm

		effective_rejected = int(bucket.get("rejected_stems", 0) or 0)

		group_key = item_code + "|" + effective_action
		if group_key not in variety_groups:
			variety_groups[group_key] = {
				"item_code": item_code,
				"farm": bucket_farm,
				"greenhouse": greenhouse,
				"effective_action": effective_action,
				"total_quarantined_stems": 0,
				"total_accepted_stems": 0,
				"total_rejected_stems": 0,
				"bucket_count": 0,
			}
		group = variety_groups[group_key]
		group["bucket_count"] = group["bucket_count"] + 1
		if not group["greenhouse"] and greenhouse:
			group["greenhouse"] = greenhouse

		if effective_action == "Accepted":
			group["total_accepted_stems"] = group["total_accepted_stems"] + (
				bucket_stems - effective_rejected
			)
			group["total_rejected_stems"] = group["total_rejected_stems"] + effective_rejected
		elif effective_action == "Quarantined":
			group["total_quarantined_stems"] = group["total_quarantined_stems"] + bucket_stems
			group["total_rejected_stems"] = group["total_rejected_stems"] + effective_rejected
		elif effective_action == "Rejected":
			group["total_rejected_stems"] = group["total_rejected_stems"] + bucket_stems

		# Stock movement (quarantine / reject only). Best-effort: never blocks.
		if effective_action in ("Quarantined", "Rejected") and receiving_doc and source_warehouse:
			target_key = "quarantined" if effective_action == "Quarantined" else "rejected"
			target_warehouse = warehouse_for(target_key, bucket_farm, company or receiving_doc.company)
			if not target_warehouse:
				frappe.log_error(
					"No farm/company to resolve the " + target_key + " warehouse for bucket " + bucket_id,
					"Submit Batch Quality - stock move " + bucket_id,
				)
			entry_type = STOCK_ENTRY_TYPES[target_key]
			qty_to_move = (
				bucket_stems if effective_action == "Rejected" else (bucket_stems - effective_rejected)
			)
			if qty_to_move > 0 and _stems_held_in(
				bucket_id, receiving_doc.custom_receiving_batch_id or "", item_code, target_warehouse
			):
				# a repeated submit (double tap, retry): the stems are already there, never move them twice
				qty_to_move = 0
			if qty_to_move > 0:
				try:
					se_data = {
						"doctype": "Stock Entry",
						"stock_entry_type": entry_type,
						"purpose": "Material Transfer",
						"custom_bucket_id": bucket_id.lower(),
						"custom_receiving_batch_id": receiving_doc.custom_receiving_batch_id or "",
						"company": company or receiving_doc.company or "",
						"posting_date": frappe.utils.nowdate(),
						"posting_time": frappe.utils.nowtime(),
						"set_posting_time": 1,
						"items": [
							{
								"item_code": item_code,
								"item_name": item_name,
								"qty": qty_to_move,
								"transfer_qty": qty_to_move,
								"uom": "Stems",
								"stock_uom": "Stems",
								"conversion_factor": 1.0,
								"s_warehouse": source_warehouse,
								"t_warehouse": target_warehouse,
								"cost_center": cost_center,
								"basic_rate": basic_rate,
								"basic_amount": qty_to_move * basic_rate,
								"allow_zero_valuation_rate": 1,
							}
						],
					}
					continuity_fields = [
						"farm",
						"custom_location",
						"custom_business_unit",
						"custom_greenhouse",
						"custom_harvester",
						"custom_stem_length",
						"custom_graded_by",
						"biometric_verified",
					]
					for field in continuity_fields:
						if receiving_doc.get(field):
							se_data[field] = receiving_doc.get(field)
					se_doc = frappe.get_doc(se_data)
					se_doc.insert(ignore_permissions=True)
					se_doc.submit()
					stock_entries.append(se_doc.name)

					# Only update the Receiving document when we create a "Quarantine Rejects" entry
					if effective_action == "Rejected" and receiving_doc:
						try:
							# Update the Receiving document with reject information
							receiving_doc.custom_total_rejected_qty = (
								receiving_doc.custom_total_rejected_qty or 0
							) + qty_to_move
							receiving_doc.custom_rejection_stock_entry = se_doc.name
							receiving_doc.custom_rejection_date = frappe.utils.nowdate()
							receiving_doc.save(ignore_permissions=True)

							frappe.log_error(
								f"Updated Receiving {receiving_doc.name} with reject qty {qty_to_move} from {se_doc.name}",
								"Reject Population Success",
							)
						except Exception as pop_err:
							frappe.log_error(
								frappe.get_traceback(),
								f"Failed to update Receiving doc with rejects for bucket {bucket_id}",
							)
							# end of new addition (Quarantine rejects)

				except Exception as e:
					stock_move_errors.append(bucket_id + ": " + str(e))
					frappe.log_error(frappe.get_traceback(), "Submit Batch Quality - stock move " + bucket_id)

	# PHASE 2: one Quality Reporting per (variety, action) + CAR for Q / R
	for group_key, group in variety_groups.items():
		item_code = group["item_code"]
		effective_action = group["effective_action"]
		greenhouse = group["greenhouse"] or variety_greenhouse.get(item_code, "")
		group_farm = group["farm"] or variety_farm.get(item_code, "") or farm

		gh_val = greenhouse if (greenhouse and frappe.db.exists("Warehouse", greenhouse)) else None
		farm_val = group_farm if (group_farm and frappe.db.exists("Farm", group_farm)) else None
		variety_val = item_code if frappe.db.exists("Item", item_code) else None

		harvest_time = get_first_time(greenhouse, "Harvesting")
		arrival_time = get_first_time(greenhouse, "Receiving")
		transit_time = compute_transit_time(harvest_time, arrival_time)

		quarantined_stems = group["total_quarantined_stems"] if effective_action == "Quarantined" else 0
		report_quality_params = (
			build_child_entries(item_code, effective_action)
			if effective_action in ("Quarantined", "Rejected")
			else []
		)
		stems_checked_for_variety = int(stems_by_variety.get(item_code) or checked_stems or 0)

		intake_data = {
			"doctype": "Quality Reporting",
			"control_point": control_point,
			"farm": farm_val,
			"ghouse": gh_val,
			"variety": variety_val,
			"harvest_time": harvest_time,
			"arrival_time": arrival_time,
			"transit_time": transit_time,
			"stems_received": variety_stems_received.get(item_code, 0),
			"stems_checked": stems_checked_for_variety,
			"stems_per_bucket": 0,
			"solution_level": solution_level,
			"solution_hygeine": solution_hygiene_val,
			"solution_ph": solution_ph_val,
			"chlorine_ppm": chlorine_ppm,
			"control_action": effective_action,
			"quarantined_stems": quarantined_stems,
			"quality_parameters": report_quality_params,
			"prepared_by": frappe.session.user,
			"unit_manager": unit_manager or None,
		}

		try:
			intake_doc = frappe.get_doc(intake_data)
			intake_doc.insert(ignore_permissions=True)
			created_reports.append(intake_doc.name)
		except Exception as e:
			frappe.log_error(
				frappe.get_traceback(), "Submit Batch Quality - QR " + item_code + "/" + effective_action
			)
			continue

		# Corrective Action Report (isolated: never rolls back the report)
		if effective_action in ("Quarantined", "Rejected") and variety_val:
			try:
				if should_create_car(farm_val, item_code):
					# Build issue text from quality concerns for this variety
					issue_parts = []
					variety_concerns = concerns_by_variety.get(item_code, {}) or {}
					if isinstance(variety_concerns, dict):
						for param_key, param_details in variety_concerns.items():
							if isinstance(param_details, dict):
								param_count = int(param_details.get("count") or 0)
								if param_count > 0:
									issue_parts.append(
										str(param_key).replace("_", " ").title()
										+ " ("
										+ str(param_count)
										+ ")"
									)
							elif param_details:
								issue_parts.append(str(param_key).replace("_", " ").title())
					issue_text = ", ".join(issue_parts) if issue_parts else ""

					car_data = {
						"doctype": "Corrective Action Report",
						"variety": variety_val,
						"date_of_incident": frappe.utils.nowdate(),
						"requested_by": frappe.session.user,
						"control_point": car_control_point,
						"assigned_to": unit_manager_user or frappe.session.user,
						"status": "Pending",
						"issue": issue_text,
						"root_cause": "To be determined",
						"corrective_action_plan": "To be determined",
						"target_date": frappe.utils.add_days(frappe.utils.nowdate(), 7),
					}
					if farm_val:
						car_data["farm"] = farm_val
					car_doc = frappe.get_doc(car_data)
					car_doc.insert(ignore_permissions=True)
					corrective_action_reports.append(car_doc.name)
					# Link this Intake QC record to the CAR it raised (canonical
					# Link field + legacy custom field). Intake only.
					if car_control_point == "Intake":
						try:
							frappe.db.set_value(
								"Quality Reporting",
								intake_doc.name,
								{
									"corrective_action_report": car_doc.name,
									"custom_corrective_action_report": car_doc.name,
								},
								update_modified=False,
							)
						except Exception:
							pass
			except Exception as e:
				frappe.log_error(frappe.get_traceback(), "Submit Batch Quality - CAR " + item_code)

		total_accepted_stems += group["total_accepted_stems"]
		total_quarantined_stems += group["total_quarantined_stems"]
		total_rejected_stems += group["total_rejected_stems"]

	frappe.db.commit()

	frappe.response["status"] = "success"
	frappe.response["message"] = (
		"Batch "
		+ batch_no
		+ ": "
		+ str(len(created_reports))
		+ " Quality Reports created. "
		+ "Accepted: "
		+ str(total_accepted_stems)
		+ ", Quarantined: "
		+ str(total_quarantined_stems)
		+ ", Rejected: "
		+ str(total_rejected_stems)
		+ " stems. "
		+ str(len(corrective_action_reports))
		+ " Corrective Action Report(s) raised."
	)
	frappe.response["reports"] = created_reports
	frappe.response["stock_entries"] = stock_entries
	frappe.response["corrective_action_reports"] = corrective_action_reports
	frappe.response["skipped_buckets"] = skipped_buckets
	frappe.response["stock_move_errors"] = stock_move_errors
	frappe.response["summary"] = {
		"total_accepted": total_accepted_stems,
		"total_quarantined": total_quarantined_stems,
		"total_rejected": total_rejected_stems,
		"varieties_processed": len(variety_groups),
		"buckets_processed": sum(g["bucket_count"] for g in variety_groups.values()),
		"buckets_skipped": len(skipped_buckets),
		"corrective_actions_raised": len(corrective_action_reports),
	}


@frappe.whitelist()
def submitColdStoreTemperatureLog():
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")
		coldstore = data.get("coldstore")
		farm = data.get("farm")
		log_date = data.get("log_date") or frappe.utils.nowdate()
		if not coldstore:
			frappe.throw("coldstore is required")
		if not farm:
			frappe.throw("farm is required")

		name_guess = str(coldstore) + "-" + str(log_date)
		if frappe.db.exists("Cold Store Temperature Log", name_guess):
			doc = frappe.get_doc("Cold Store Temperature Log", name_guess)
		else:
			doc = frappe.new_doc("Cold Store Temperature Log")
			doc.farm = farm
			doc.coldstore = coldstore
			doc.log_date = log_date

		def fnum(x):
			if x is None:
				return 0.0
			if x == "":
				return 0.0
			try:
				return float(x)
			except:
				return 0.0

		doc.temp_8am = fnum(data.get("temp_8am"))
		doc.temp_10am = fnum(data.get("temp_10am"))
		doc.temp_12pm = fnum(data.get("temp_12pm"))
		doc.temp_2pm = fnum(data.get("temp_2pm"))
		doc.temp_4pm = fnum(data.get("temp_4pm"))
		doc.temp_6pm = fnum(data.get("temp_6pm"))
		doc.temp_8pm = fnum(data.get("temp_8pm"))
		doc.notes = data.get("notes") or doc.notes
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Temperature log " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitColdStoreTemperatureLog error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def submitColdroomCleaning():
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")
		if not data.get("farm"):
			frappe.throw("farm is required")
		if not data.get("mode_of_cleaning"):
			frappe.throw("mode_of_cleaning is required")
		doc = frappe.new_doc("Coldroom Cleaning Record")
		doc.farm = data.get("farm")
		doc.coldstore = data.get("coldstore") or None
		doc.cleaning_date = data.get("cleaning_date") or frappe.utils.nowdate()
		doc.mode_of_cleaning = data.get("mode_of_cleaning")
		doc.detergent_used = data.get("detergent_used") or None
		doc.detergent_rate = float(data.get("detergent_rate") or 0)
		doc.detergent_rate_unit = data.get("detergent_rate_unit") or "ml/L"
		doc.detergent_solution_volume_l = float(data.get("detergent_solution_volume_l") or 0)
		doc.disinfectant_used = data.get("disinfectant_used") or None
		doc.disinfectant_rate = float(data.get("disinfectant_rate") or 0)
		doc.disinfectant_rate_unit = data.get("disinfectant_rate_unit") or "ml/L"
		doc.disinfectant_solution_volume_l = float(data.get("disinfectant_solution_volume_l") or 0)
		doc.coldroom_volume_disinfected_m3 = float(data.get("coldroom_volume_disinfected_m3") or 0)
		doc.stock_quantity_stems = int(data.get("stock_quantity_stems") or 0)
		doc.equipment_used = data.get("equipment_used") or None
		doc.disinfected_by = data.get("disinfected_by") or ""
		doc.supervised_by = data.get("supervised_by") or ""
		doc.notes = data.get("notes") or ""
		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Cleaning record " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitColdroomCleaning error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def submitColdroomInspection():
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")
		if not data.get("farm"):
			frappe.throw("farm is required")

		AREAS = ["floor", "roof", "walls", "lights", "doors", "shelves", "drainage", "evaporators"]

		doc = frappe.new_doc("Coldroom Inspection Log")
		doc.farm = data.get("farm")
		doc.coldstore = data.get("coldstore") or None
		doc.inspection_date = data.get("inspection_date") or frappe.utils.nowdate()
		doc.inspected_by = data.get("inspected_by") or ""
		doc.notes = data.get("notes") or ""

		for area in AREAS:
			multi = data.get(area + "_conditions")
			single = data.get(area + "_condition")
			vals = []
			if isinstance(multi, list):
				vals = [v for v in multi if v]
			elif isinstance(multi, str) and multi:
				vals = [x.strip() for x in multi.split(",") if x.strip()]
			elif single:
				vals = [single]
			for v in vals:
				row = doc.append(area + "_conditions", {})
				row.condition = v

		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Inspection " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitColdroomInspection error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def submitPackhouseCleaning():
	# Packhouse Cleaning submit (rev2 - cache refresh)
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")
		if not data.get("area"):
			frappe.throw("area is required")

		def num(v):
			try:
				return float(v)
			except Exception:
				return 0

		doc = frappe.new_doc("Packhouse Cleaning Record")
		doc.date = data.get("date") or frappe.utils.nowdate()
		doc.area = data.get("area")
		doc.mode_of_cleaning = data.get("mode_of_cleaning") or ""
		doc.detergent_used = data.get("detergent_used") or ""
		doc.detergent_rate = num(data.get("detergent_rate"))
		doc.detergent_rate_unit = data.get("detergent_rate_unit") or ""
		doc.detergent_volume_l = num(data.get("detergent_volume_l"))
		doc.disinfectant_used = data.get("disinfectant_used") or ""
		doc.disinfectant_rate = num(data.get("disinfectant_rate"))
		doc.disinfectant_rate_unit = data.get("disinfectant_rate_unit") or ""
		doc.disinfectant_volume_l = num(data.get("disinfectant_volume_l"))
		doc.disinfection_equipment = data.get("disinfection_equipment") or ""
		doc.inspected_by = data.get("inspected_by") or ""
		doc.remarks = data.get("remarks") or ""

		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Cleaning " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitPackhouseCleaning error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def submitPackhouseGlass():
	# Packhouse Glass Inspection submit (rev3 - per-component Table MultiSelect)
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = json.loads(data)
		if not data:
			frappe.throw("data is required")
		if not data.get("area"):
			frappe.throw("area is required")

		doc = frappe.new_doc("Packhouse Glass Inspection")
		doc.date = data.get("date") or frappe.utils.nowdate()
		doc.area = data.get("area")
		doc.inspected_by = data.get("inspected_by") or ""
		doc.remarks = data.get("remarks") or ""

		# Valid per-component Table MultiSelect fieldnames on the parent.
		ms_fields = [
			"window_glass",
			"fluorescent_tube",
			"digital_thermometer",
			"high_bay_lamps",
			"flood_lamps",
			"door_glass",
			"fire_extinguisher_glass",
			"cba_frame",
			"phone_gadget",
			"computer_screen",
			"photo_frames",
			"wall_clock",
			"weighing_scale",
			"vase_container",
			"wall_temp",
			"fire_exits",
			"printer_dashboard",
			"temperature_wall_check_box",
		]

		def slugify(s):
			chars = []
			for ch in (s or "").lower():
				chars.append(ch if ch.isalnum() else " ")
			return "_".join("".join(chars).split())

		checks = data.get("checks") or []
		if isinstance(checks, str):
			checks = json.loads(checks)

		seen = {}
		for c in checks:
			if not isinstance(c, dict):
				continue
			comp = (c.get("component") or "").strip()
			cond = (c.get("condition") or "").strip()
			if not (comp and cond):
				continue
			# route each condition into its component's Table MultiSelect field
			fn = slugify(comp)
			if fn in ms_fields:
				picked = seen.get(fn) or []
				if cond not in picked:
					picked.append(cond)
					seen[fn] = picked
					mrow = doc.append(fn, {})
					mrow.condition = cond

		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Glass inspection " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitPackhouseGlass error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


def packhouse_inspection_items():
	"""Active Packhouse Inspection Items in sort order: [{label, options, ok}] - `options` are the conditions the
	inspector can pick, `ok` those ticked "Counts as OK". Quality Managers maintain them in the desk."""
	names = frappe.get_all(
		"Packhouse Inspection Item",
		filters={"active": 1},
		pluck="name",
		order_by="sort_order asc, name asc",
	)
	rows = {}
	for c in frappe.get_all(
		"Packhouse Inspection Condition",
		filters={"parenttype": "Packhouse Inspection Item", "parent": ["in", names or ["-"]]},
		fields=["parent", "condition", "counts_as_ok"],
		order_by="idx asc",
	):
		rows.setdefault(c.parent, []).append(c)
	return [
		{
			"label": n,
			"options": [c.condition for c in rows.get(n, [])],
			"ok": [c.condition for c in rows.get(n, []) if c.counts_as_ok],
		}
		for n in names
	]


@frappe.whitelist()
def getPackhouseInspectionSetup():
	"""What the app's Packhouse Inspection Log offers: the areas (Post Harvest Team) and the items with their
	conditions, both maintained in the desk. -> {areas: [...], components: [{label, options, ok}]}"""
	return {
		"areas": frappe.get_all("Post Harvest Team", pluck="name", order_by="name asc")
		if frappe.db.exists("DocType", "Post Harvest Team")
		else [],
		"components": packhouse_inspection_items(),
	}


@frappe.whitelist()
def submitPackhouseInspection():
	# Packhouse Inspection Log submit (rev5 - derive status from conditions)
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = json.loads(data)
		if not data:
			frappe.throw("data is required")
		if not data.get("area"):
			frappe.throw("area is required")

		doc = frappe.new_doc("Packhouse Inspection Log")
		doc.date = data.get("date") or frappe.utils.nowdate()
		doc.area = data.get("area")
		doc.inspected_by = data.get("inspected_by") or ""
		doc.remarks = data.get("remarks") or ""

		items = packhouse_inspection_items()
		ok_by_item = {it["label"]: set(it["ok"]) for it in items}
		any_ok = set().union(*ok_by_item.values()) if ok_by_item else set()

		checks = data.get("checks") or []
		if isinstance(checks, str):
			checks = json.loads(checks)

		grouped = {}
		order = []
		for c in checks:
			if not isinstance(c, dict):
				continue
			comp = (c.get("component") or "").strip()
			cond = (c.get("condition") or "").strip()
			if not comp:
				continue
			if comp not in grouped:
				grouped[comp] = []
				order.append(comp)
			if cond and cond not in grouped[comp]:
				grouped[comp].append(cond)

		# The master's active items first (all of them, so unchecked ones read "Not Checked"), then any
		# extras an older app version sent.
		components = [it["label"] for it in items]
		for comp in order:
			if comp not in components:
				components.append(comp)

		for comp in components:
			conds = grouped.get(comp, [])
			row = doc.append("components", {})
			row.component = comp
			row.conditions = ", ".join(conds)
			if not conds:
				row.status = "Not Checked"
			elif all(x in ok_by_item.get(comp, any_ok) for x in conds):
				row.status = "√ Okay"
			else:
				row.status = "X Faulty"

		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Inspection " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitPackhouseInspection error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def submitSolutionMix():
	# ── submitSolutionMix ─────────────────────────────────────────────────
	# Body: { data: { farm, tank, mixing_date, mixing_time, ph, ppm, notes,
	#                 chemicals: [{chemical, amount, unit, photo, notes}] } }
	# Photos are URLs returned by /api/method/upload_file (already on disk).
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")

		farm = data.get("farm")
		tank = data.get("tank")
		chemicals = data.get("chemicals") or []
		if not farm:
			frappe.throw("farm is required")
		if not tank:
			frappe.throw("tank is required")
		if not chemicals:
			frappe.throw("at least one chemical is required")

		doc = frappe.new_doc("Solution Mix")
		doc.farm = farm
		doc.tank = tank
		doc.mixing_date = data.get("mixing_date") or frappe.utils.nowdate()
		doc.mixing_time = data.get("mixing_time") or frappe.utils.nowtime()
		doc.ph = data.get("ph") or 0
		doc.ppm = data.get("ppm") or 0
		doc.notes = data.get("notes") or ""

		for c in chemicals:
			if not c.get("chemical"):
				continue
			row = doc.append("chemicals", {})
			row.chemical = c.get("chemical")
			row.amount = c.get("amount") or 0
			row.unit = c.get("unit") or "g"
			row.photo = c.get("photo") or ""
			row.notes = c.get("notes") or ""

		doc.insert(ignore_permissions=True)

		# Link the per-chemical photos to the new doc so they appear in the
		# Attachments sidebar. Files uploaded via /api/method/upload_file with
		# no parent are floating — we adopt them here.
		photos = [c.get("photo") for c in chemicals if c.get("photo")]
		if photos:
			for url in photos:
				try:
					file_name = frappe.db.get_value("File", {"file_url": url}, "name")
					if file_name:
						f = frappe.get_doc("File", file_name)
						f.attached_to_doctype = "Solution Mix"
						f.attached_to_name = doc.name
						f.save(ignore_permissions=True)
				except Exception:
					# Don't fail the whole submit just because the file link
					# couldn't be repointed. The URL on the row is what matters.
					pass

		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Solution Mix " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitSolutionMix error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def update_submitted_field():
	# Frappe Server Script (Type: API), api_method = update_submitted_field
	# Directly patches a single field on a (possibly submitted) document via
	# frappe.db.set_value — bypasses the submit lock and doc validation.
	# Scoped to the Avocado Proforma Invoice doctypes so it can't be used to
	# rewrite arbitrary records.
	# Payload: { target_doctype, docname, fieldname, value }
	# Constraints: no import / def / += — keep it flat.

	frappe.response["message"] = {"success": False, "error": "Script failed"}

	try:
		dt = frappe.form_dict.get("target_doctype")
		dn = frappe.form_dict.get("docname")
		fieldname = frappe.form_dict.get("fieldname")
		value = frappe.form_dict.get("value")

		allowed = ["Avocado Proforma Invoice", "Avocado Proforma Invoice Item"]

		if dt not in allowed:
			frappe.response["message"] = {"success": False, "error": "Doctype not allowed: " + str(dt)}
		elif not dn or not fieldname:
			frappe.response["message"] = {"success": False, "error": "Missing docname or fieldname"}
		elif not frappe.db.exists(dt, dn):
			frappe.response["message"] = {"success": False, "error": str(dn) + " not found"}
		else:
			# Direct column write — no validate(), no on_update(), no submit guard.
			frappe.db.set_value(dt, dn, fieldname, value)
			frappe.db.commit()
			frappe.response["message"] = {"success": True, "fieldname": fieldname, "value": value}

	except Exception as e:
		frappe.response["message"] = {"success": False, "error": str(e)}


# Picker order for the Vaselife "Add Failure Reason" sections.
VASELIFE_FAILURE_CATEGORIES = [
	"Pest & Diseases",
	"Physical Damage",
	"Petal Disorders",
	"Foliage Disorders",
	"Stem & Neck",
	"Ageing",
	"Other",
]

# Fallback when a Vaselife Parameter has no Category set: first keyword hit wins.
_VASELIFE_CATEGORY_KEYWORDS = [
	(
		"Pest & Diseases",
		(
			"botrytis",
			"mildew",
			"thrip",
			"mite",
			"aphid",
			"pest",
			"disease",
			"fung",
			"mould",
			"mold",
			"rot",
			"downy",
			"caterpillar",
			"insect",
		),
	),
	("Stem & Neck", ("neck", "stem", "bent", "droop")),
	("Foliage Disorders", ("leaf", "leaves", "foliage", "yellow")),
	("Physical Damage", ("damage", "bruis", "broken", "crush", "torn", "mechanical")),
	(
		"Petal Disorders",
		("petal", "blue", "blacken", "burn", "edge", "spot", "discolo", "colour", "color", "fad"),
	),
	("Ageing", ("age", "aging", "ageing", "wilt", "open", "blown", "senesc", "drop", "dry")),
]


def _guess_vaselife_category(reason):
	text = (reason or "").lower()
	for category, words in _VASELIFE_CATEGORY_KEYWORDS:
		if any(w in text for w in words):
			return category
	return "Other"


def _todays_order_pick_lists():
	"""Today's Order Pick Lists for the Vaselife Line Code picker. Optional columns
	differ between sites, so only ask for the ones this site has."""
	meta = frappe.get_meta("Order Pick List")
	fields = ["name"] + [f for f in ("customer", "order_name", "team") if meta.has_field(f)]
	rows = frappe.get_all(
		"Order Pick List",
		filters={"date_created": frappe.utils.today(), "docstatus": ["<", 2]},
		fields=fields,
		order_by="creation desc",
		limit=500,
	)
	return [
		{
			"name": r.name,
			"customer": r.get("customer") or "",
			"order_name": r.get("order_name") or "",
			"team": r.get("team") or "",
		}
		for r in rows
	]


def _active_specifications():
	"""Active Specifications for the Vaselife picker. The doctype comes from another
	app, so a site without it gets an empty list rather than a failed form."""
	if not frappe.db.exists("DocType", "Specifications"):
		return []
	return frappe.get_all(
		"Specifications",
		filters={"status": "Active"},
		fields=["name", "customer"],
		order_by="name asc",
		limit_page_length=0,
	)


def _bucket_order_pick_list(bucket_id):
	"""The Order Pick List created today that this bucket is allocated to, if any."""
	rows = frappe.db.sql(
		"""
        SELECT pli.parent AS opl, pli.stem_length AS stem_length
        FROM `tabPick List Item` pli
        JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
        WHERE pli.parenttype = 'Order Pick List'
          AND pli.bucket = %s
          AND opl.docstatus < 2
          AND opl.date_created = %s
        ORDER BY pli.creation DESC
        LIMIT 1
    """,
		(bucket_id, frappe.utils.today()),
		as_dict=1,
	)
	return rows[0] if rows else None


@frappe.whitelist()
def fetchVaselifeFormData():
	frappe.response["message"] = {"success": False, "error": "Script failed"}

	# ── Variety → Breeder map (temporary hardcode; normalised keys) ──────────
	BREEDER_MAP = {
		"1027-18-05": "MEILLAND",
		"1027-21-03 NB": "MEILLAND",
		"1275-16-01": "MEILLAND",
		"1280-18-03": "MEILLAND",
		"1570-19-03": "MEILLAND",
		"1630-18-01 NB": "MEILLAND",
		"18-17-8150-07": "DELBARD",
		"20-19-8627-01": "DELBARD",
		"20-19-8708-04": "DELBARD",
		"20-19-8712-001": "DELBARD",
		"20-19-8752-01": "DELBARD",
		"20-19-8862-01": "DELBARD",
		"21-20-8901-06": "DELBARD",
		"4220-17-62": "MEILLAND",
		"AFFECTION": "INTERPLANT",
		"AIMY": "DUMMEN ORANGE",
		"AKRA(RS21-K1305)": "DUMMEN ORANGE",
		"ALCHEMY": "NIRP",
		"AQUA": "DERUITER",
		"ATHENA": "DERUITER",
		"BANDOLERO": "CONTINENTAL",
		"BARBADOS": "CONTINENTAL",
		"BELALINDA BONET": "CONTINENTAL",
		"BELALINDA CERISE": "CONTINENTAL",
		"BELALINDA LORELEI": "CONTINENTAL",
		"BELALINDA LOVE": "CONTINENTAL",
		"BELLA ZARA": "SELECT",
		"BIRD NEST MUTATION": "DUMMEN ORANGE",
		"BIRDS DREAM": "DUMMEN ORANGE",
		"BLUSH ROSEVER": "NIRP",
		"BOMBASTIC": "JAN SPEK",
		"BOOMER": "INTERPLANT",
		"BOSA NOVA": "NIRP",
		"BRIDAL ROSEVER": "NIRP",
		"BRITNEY": "INTERPLANT",
		"BROOKE MUTATION.": "SCHREURS!",
		"BURLESQUE": "NIRP",
		"BYBLOS": "NIRP",
		"C-15-0029-010": "DERUITER",
		"C-15-0034-005": "DERUITER",
		"C-16-0098-005": "DERUITER",
		"C-16-0098-017": "DERUITER",
		"C-16-2071-003": "DERUITER",
		"C-18-0073-002": "DERUITER",
		"C-18-0073-022": "DERUITER",
		"C-18-0964-001": "DERUITER",
		"C-18-2038-04": "DERUITER",
		"CABANA": "DUMMEN ORANGE",
		"CAMILA": "INTERPLANT",
		"CANDLE LIGHT": "VANKLEEF",
		"CANDY FLOSS": "DERUITER",
		"CARADONA": "INTERPLANT",
		"CARRIE": "INTERPLANT",
		"CATCHING TRENDSETTER": "INTERPLANT",
		"CATCHY": "INTERPLANT",
		"CHEYENNE": "INTERPLANT",
		"CLASSIC SENSATION MUTATION": "DUMMEN ORANGE",
		"CLEOPATRA NB": "SELECT",
		"CONFIDENTIAL": "DERUITER",
		"COPACABANA": "DERUITER",
		"CR-20-1514-001": "DERUITER",
		"D 14-01": "DUMMEN ORANGE",
		"DANCE PARTY": "JAN SPEK",
		"DESERT QUEEN": "SCHREURS!",
		"DESTINY": "INTERPLANT",
		"DINARA": "JAN SPEK",
		"DIONNE": "INTERPLANT",
		"DISHA": "DELBARD",
		"DOLCE ROSEVER": "NIRP",
		"DOMINICA": "INTERPLANT",
		"DUCATI": "SELECT",
		"EMMA WOOD HOUSE": "JAN SPEK",
		"EMMA WOOD HOUSE MUTATION": "JAN SPEK",
		"EMMANCELLA": "DUMMEN ORANGE",
		"ENGLISH ROSEVER": "NIRP",
		"EXPLORER": "INTERPLANT",
		"FAIR LADY": "DERUITER",
		"FASHION GIRL": "NIRP",
		"FATAL ATTRACTION": "INTERPLANT",
		"FEMKE MUTATION": "INTERPLANT",
		"FIBONACCI YANTRA": "DERUITER",
		"FIRE FLASH": "INTERPLANT",
		"FIRE FLY": "INTERPLANT",
		"FIREWORKS": "SCHREURS!",
		"FLAMBEU ROSEVER": "NIRP",
		"FLINDERS LANE": "INTERPLANT",
		"FLIRT (190646-08)": "KORDES",
		"FRIVOLITY": "DELBARD",
		"FURIOSA": "INTERPLANT",
		"G-8-070": "DUMMEN ORANGE",
		"G17-773": "DUMMEN ORANGE",
		"G18-112": "DUMMEN ORANGE",
		"GARDEN CITY": "NIRP",
		"GNR 20-13": "NIRP",
		"GOLD MINE": "NIRP",
		"GOOD MOOD": "INTERPLANT",
		"GRACE ROSEVER": "NIRP",
		"HARD ROCK": "NIRP",
		"HARLEM": "NIRP",
		"HARMITAGE": "NIRP",
		"HARMONIA CERIES MUTATION": "DUMMEN ORANGE",
		"HARPER!": "SCHREURS!",
		"HIGH & MAGIC": "INTERPLANT",
		"HOLLY": "INTERPLANT",
		"HYPERICUM MAGICAL TRIUMPH": "INTERPLANT",
		"INEVITABLE": "NIRP",
		"INKER CHRISTINE": "INTERPLANT",
		"JULIETA": "DUMMEN ORANGE",
		"JUST MORE!": "SCHREURS!",
		"K0524-22": "INTERPLANT",
		"K0707-23": "INTERPLANT",
		"K0883-23": "INTERPLANT",
		"K1062-20": "INTERPLANT",
		"K2564-22": "INTERPLANT",
		"K2968-22": "INTERPLANT",
		"K3261-20": "INTERPLANT",
		"K3948-22": "INTERPLANT",
		"K4480-19": "INTERPLANT",
		"K4603-22": "INTERPLANT",
		"K4943-22": "NIRP",
		"K5029-20": "INTERPLANT",
		"K5187-22": "INTERPLANT",
		"K5255-23": "INTERPLANT",
		"K5489-22": "INTERPLANT",
		"K5712-20": "INTERPLANT",
		"K5825-22": "INTERPLANT",
		"K6506-22": "INTERPLANT",
		"KEIJSERS CORAL": "INTERPLANT",
		"KHIVA": "SCHREURS!",
		"LADY ELLA": "JAN SPEK",
		"LILAC WONDER": "UNITED SELECTION",
		"LOVELY HARPER!": "SCHREURS!",
		"LYRICA": "INTERPLANT",
		"MADAM BOMBASTIC": "JAN SPEK",
		"MADAM RED": "JAN SPEK",
		"MADREPERLA": "NIRP",
		"MALIBU PURPLE": "INTERPLANT",
		"MANDALA": "DERUITER",
		"MANDARIN": "DERUITER",
		"MAUREEN": "JAN SPEK",
		"MC-21-0084": "DERUITER",
		"MEMORY": "KORDES",
		"MIAMI VENUS": "NIRP",
		"MILKY WAY": "INTERPLANT",
		"MISS BOMBASTIC": "JAN SPEK",
		"MISTY BUBBLES": "INTERPLANT",
		"MONT ROYAL": "JAN SPEK",
		"MOONWALK": "INTERPLANT",
		"MOSHI MOSHI": "MEILLAND",
		"MOUNTAIN HIGH": "INTERPLANT",
		"N1-19-1337": "NIRP",
		"NAMASTAR": "INTERPLANT",
		"NEA 24 82": "NIRP",
		"NEA 24-84": "NIRP",
		"NI 19-1295": "NIRP",
		"NI 20-1144": "NIRP",
		"NIGHTINGALE": "INTERPLANT",
		"NIK 16 178": "NIRP",
		"NOVA ROSEVER": "NIRP",
		"NOVA ZEMBA": "DUMMEN ORANGE",
		"ON FIRE": "DUMMEN ORANGE",
		"ORANGE SPICE": "SELECT",
		"ORANGE SPOT": "DUMMEN ORANGE",
		"PASION BLIZZARD": "INTERPLANT",
		"PAULETTE": "SCHREURS!",
		"PAVILION BLUE": "INTERPLANT",
		"PC 11*243-17 EB": "CONTINENTAL",
		"PC 11*392.14-18 EB": "CONTINENTAL",
		"PC 121*292-5-19": "INTERPLANT",
		"PC 121*292.19 EB": "CONTINENTAL",
		"PC 121*37.2.19": "CONTINENTAL",
		"PC 121*37.20-19.": "CONTINENTAL",
		"PC 396*392-15 NB": "VIKING",
		"PC 400*14.2-19": "CONTINENTAL",
		"PC 400*243.2.19": "CONTINENTAL",
		"PC 400*243.24.19 EB": "CONTINENTAL",
		"PC 400*243.30-19 NB": "CONTINENTAL",
		"PC 400*243.6.19.": "CONTINENTAL",
		"PC 444*392-19": "CONTINENTAL",
		"PC 614*243.4-22EB": "CONTINENTAL",
		"PEACH ARIENA": "MEILLAND",
		"PEACH DIMENSION": "DERUITER",
		"PILADIO": "SCHREURS!",
		"PINA COLADA": "INTERPLANT",
		"PINA COLADA YELLOW": "INTERPLANT",
		"PINK DIMENSION": "DERUITER",
		"PINK FLOYD": "SCHREURS!",
		"PINK ICE": "INTERPLANT",
		"PINK IN TUITION.": "DELBARD",
		"PINK RHODOS": "INTERPLANT",
		"PINK SORBET": "DUMMEN ORANGE",
		"POENIA ROSEVER": "NIRP",
		"PORTIFINO": "NIRP",
		"PORTIFINO GARDEN": "NIRP",
		"PRICILLA": "SCHREURS!",
		"PRINCE CHARMING": "SELECT",
		"QUEEN ROSEVER": "NIRP",
		"RED AMAROK": "INTERPLANT",
		"RED IMPACT": "SELECT",
		"RED IN TUITION": "DELBARD",
		"RED TRENDSETTER": "INTERPLANT",
		"RED TROPHY": "INTERPLANT",
		"REVOLUTION": "DERUITER",
		"RLM UNDER A MAJESTIC SUNRISE": "VIKING",
		"RLM UNDER A MAJESTIC SUNRISE MUTATION": "VIKING",
		"ROMA ROSE SPRAY": "NIRP",
		"ROSEMANTIC NB": "NIRP",
		"ROUGE ROSEVER": "NIRP",
		"ROYAL BLUSH": "JAN SPEK",
		"ROYAL PORCELLINA": "INTERPLANT",
		"RS20-K0196": "DUMMEN ORANGE",
		"RS21-K1332": "DUMMEN ORANGE",
		"RS21-K1714": "DUMMEN ORANGE",
		"RS21-K2225": "DUMMEN ORANGE",
		"RS21-KO196": "DUMMEN ORANGE",
		"RS22-K0894": "DUMMEN ORANGE",
		"RS22-K0969": "DUMMEN ORANGE",
		"RS22-K1180": "DUMMEN ORANGE",
		"RS22-K3379": "DUMMEN ORANGE",
		"RS22-K3466": "DUMMEN ORANGE",
		"RS22-K3749": "DUMMEN ORANGE",
		"RS22-KO971": "DUMMEN ORANGE",
		"RS23-K0260": "DUMMEN ORANGE",
		"SAFINA": "INTERPLANT",
		"SALINERO": "INTERPLANT",
		"SAMONEL": "SCHREURS!",
		"SANCERRE": "INTERPLANT",
		"SANDRGHAM": "INTERPLANT",
		"SAXONY": "INTERPLANT",
		"SCROPPINO(K1141-22)": "INTERPLANT",
		"SECRET WHISPER": "DUMMEN ORANGE",
		"SEE YOU SOON": "SCHREURS!",
		"SELECT 16923": "SELECT",
		"SILK": "NIRP",
		"SILVA PINK": "DUMMEN ORANGE",
		"SMOOTHIE": "INTERPLANT",
		"SNOWFLAKE": "INTERPLANT",
		"SNOWY TRENDSETTER": "INTERPLANT",
		"SONORA": "INTERPLANT",
		"SOPHIA LOREN": "JAN SPEK",
		"SP-12720 NB": "SELECT",
		"SP-23520": "SELECT",
		"SP-25620": "SELECT",
		"SP-30720": "SELECT",
		"SP-31920": "SELECT",
		"SP-7119 NB": "SELECT",
		"SP1023 NB": "SELECT",
		"SPE19/1868-07": "JAN SPEK",
		"SPE20/1761-02": "JAN SPEK",
		"SPE21/1849-02": "JAN SPEK",
		"SR 06487": "SCHREURS!",
		"SR 11924!": "SCHREURS!",
		"SR 18068": "SCHREURS!",
		"SR 18158": "SCHREURS!",
		"ST.GEMINI{SR 17863}": "SCHREURS!",
		"STARION": "NIRP",
		"SUMMER DANCE": "INTERPLANT",
		"SUMMER ROSE": "INTERPLANT",
		"SUNCATCHER": "SELECT",
		"SUNCELL{SR 20860}": "SCHREURS!",
		"SUNNY GLORY": "INTERPLANT",
		"SWEET CERIES": "DUMMEN ORANGE",
		"SWEET DIMENSION": "DERUITER",
		"SWEET GISELLE": "INTERPLANT",
		"SWEET HARPER!": "SCHREURS!",
		"SWEET SMOOTHIE": "INTERPLANT",
		"SWEET SPOT": "NIRP",
		"SWEET UNIQUE": "INTERPLANT",
		"T0090-22": "INTERPLANT",
		"T0174-22": "INTERPLANT",
		"T0308-22": "INTERPLANT",
		"T0320-22": "INTERPLANT",
		"T0356-22": "INTERPLANT",
		"T0492-20": "INTERPLANT",
		"T0492-22": "INTERPLANT",
		"T0519-19": "INTERPLANT",
		"T0696-22": "INTERPLANT",
		"T0734-22": "INTERPLANT",
		"T0746-22": "INTERPLANT",
		"T1044-22": "INTERPLANT",
		"T1111-18": "INTERPLANT",
		"T1197-22": "INTERPLANT",
		"T1282-19": "INTERPLANT",
		"T1444-19": "INTERPLANT",
		"T1474-22": "INTERPLANT",
		"T1593-22": "INTERPLANT",
		"T3950-23": "INTERPLANT",
		"TAPDANCE": "INTERPLANT",
		"THRILLER": "INTERPLANT",
		"TICKLE PINK": "INTERPLANT",
		"TO126-22": "INTERPLANT",
		"TO165-22": "INTERPLANT",
		"TO288-22": "INTERPLANT",
		"TO306-22": "INTERPLANT",
		"TO312-22": "INTERPLANT",
		"TO314-22": "INTERPLANT",
		"TO492-20": "INTERPLANT",
		"TO796-22": "INTERPLANT",
		"TONIC ROSEVER": "NIRP",
		"TRALALA": "INTERPLANT",
		"TROPICAL AMAZON": "INTERPLANT",
		"TUSCANY ROSEVER": "NIRP",
		"UNICORN": "INTERPLANT",
		"UPPER CLASS": "INTERPLANT",
		"US 2725 Z": "UNITED SELECTION",
		"US-0264 Y": "UNITED SELECTION",
		"US-6020TMO2": "UNITED SELECTION",
		"US-6055B": "UNITED SELECTION",
		"US-6098 B": "UNITED SELECTION",
		"US-6098B": "UNITED SELECTION",
		"US-6366WM20": "UNITED SELECTION",
		"VERONICA": "INTERPLANT",
		"VIK 19-048 P": "VIKING",
		"VIK 23-150 P": "VIKING",
		"VIK 23-166 NB": "VIKING",
		"VIK 23-480 NB": "VIKING",
		"VIK 24-036-P": "VIKING",
		"VIK 24-407 NB": "VIKING",
		"VIK S 21-176-X": "VIKING",
		"VIK S-21-010-X": "VIKING",
		"VIK-21-216-P": "VIKING",
		"VIK-21-222-P": "VIKING",
		"VIK-23-037-P": "VIKING",
		"VIK-23-116 P": "VIKING",
		"VIK-23-484 P": "VIKING",
		"VIKING C": "VIKING",
		"VIKING D": "VIKING",
		"VIKING E": "VIKING",
		"VIKING F": "VIKING",
		"VILLANDRY": "SCHREURS!",
		"VIOLET LADY": "INTERPLANT",
		"VOLTARE": "VIKING",
		"WANGARE MATHAI": "DELBARD",
		"WEDDING INVITE": "INTERPLANT",
		"WENDY KRISTY": "INTERPLANT",
		"WHAM": "INTERPLANT",
		"WHITE DIAMOND": "INTERPLANT",
		"WHITE ICE": "NIRP",
		"WINTER GLOW": "DUMMEN ORANGE",
		"WITH HEART & SOUL": "INTERPLANT",
		"XLENCE": "INTERPLANT",
		"YELLOW BABE": "INTERPLANT",
		"YELLOWEEN": "INTERPLANT",
		"YVETTE": "INTERPLANT",
		"ZAER": "MEILLAND",
	}
	BREEDER_LIST = [
		"CONTINENTAL",
		"DELBARD",
		"DERUITER",
		"DUMMEN ORANGE",
		"INTERPLANT",
		"JAN SPEK",
		"KORDES",
		"MEILLAND",
		"NIRP",
		"SCHREURS!",
		"SELECT",
		"UNITED SELECTION",
		"VANKLEEF",
		"VIKING",
	]

	def norm_variety(x):
		return " ".join(str(x or "").upper().split())

	try:
		# ── Option lists — EDIT these to your real values ─────────────────────
		crops = ["Rose", "Spray Rose"]
		commercial_statuses = ["Trials", "Semi Commercial", "Commercial"]
		cut_stages = ["<1.5", "1.5", "2.0", "2.5", "3.0", "3.5", "4.0", "4.5", "5.0", "5.0>"]

		# Failure reasons come from the Vaselife Parameter doctype (active only),
		# so QC can maintain them from the desk without touching this script.
		# Each carries its picker category: the Category field when set, else a
		# guess from the name, so the picker stays grouped before QC fills them in.
		has_category = frappe.get_meta("Vaselife Parameter").has_field("category")
		failure_reasons = [
			{
				"name": r.name,
				"category": (r.get("category") if has_category else None) or _guess_vaselife_category(r.name),
			}
			for r in frappe.get_all(
				"Vaselife Parameter",
				filters={"active": 1},
				fields=["name", "category"] if has_category else ["name"],
				order_by="name asc",
			)
		]

		# Existing samples for the Observation sample-code picker (and its Du Date
		# guard). A vase-life run lasts weeks, so look back well past that.
		samples = frappe.get_all(
			"Vaselife Sample",
			filters={"sampling_date": [">=", frappe.utils.add_days(frappe.utils.today(), -120)]},
			fields=["name", "variety", "sampling_date", "du_date"],
			order_by="sampling_date desc, creation desc",
			limit=1000,
		)

		# Items live in child groups (e.g. "Spray Roses - Regular"), so match every
		# descendant of the two parent trees via the Item Group nested set (lft/rgt).
		varieties_raw = frappe.db.sql(
			"""
            SELECT i.name AS name, i.item_name AS item_name, i.item_group AS item_group,
                   p.name AS root_group
            FROM `tabItem` i
            JOIN `tabItem Group` g ON i.item_group = g.name
            JOIN `tabItem Group` p ON g.lft >= p.lft AND g.rgt <= p.rgt
            WHERE i.disabled = 0
              AND p.name IN ('Spray Roses', 'Standard Roses')
            ORDER BY i.item_name ASC
        """,
			as_dict=1,
		)

		varieties = []
		for v in varieties_raw:
			vname = v.get("item_name") or v.get("name")
			# Match on display name first, then item code — normalised so minor
			# casing/spacing differences still resolve. No match -> blank, editable.
			breeder = (
				BREEDER_MAP.get(norm_variety(vname)) or BREEDER_MAP.get(norm_variety(v.get("name"))) or ""
			)
			varieties.append(
				{
					"name": v.get("name"),
					"variety": vname,
					"breeder": breeder,
					"item_group": v.get("item_group") or "",
					# Crop follows the variety's root group; the app fills Crop from it.
					"crop": "Spray Rose" if v.get("root_group") == "Spray Roses" else "Rose",
				}
			)

		frappe.response["message"] = {
			"success": True,
			"breeders": [{"name": b} for b in BREEDER_LIST],
			"varieties": varieties,
			"order_pick_lists": _todays_order_pick_lists(),
			"specifications": _active_specifications(),
			"crops": [{"name": x} for x in crops],
			"commercial_statuses": [{"name": x} for x in commercial_statuses],
			"cut_stages": [{"name": x} for x in cut_stages],
			"failure_reasons": failure_reasons,
			"failure_categories": [{"name": c} for c in VASELIFE_FAILURE_CATEGORIES],
			"samples": [
				{
					"name": sm.name,
					"variety": sm.variety or "",
					"sampling_date": str(sm.sampling_date or ""),
					"du_date": str(sm.du_date or ""),
				}
				for sm in samples
			],
		}

	except Exception as e:
		frappe.log_error(str(e), "fetchVaselifeFormData")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def getVaselifeBucket():
	frappe.response["message"] = {"success": False, "error": "Script failed"}

	def extract_time_string(pt_val):
		if not pt_val:
			return ""
		try:
			raw = str(pt_val)
			if "," in raw:
				raw = raw.split(",")[1].strip()
			if "." in raw:
				raw = raw.split(".")[0]
			parts = raw.strip().split(":")
			if len(parts) == 3:
				return str(parts[0]).zfill(2) + ":" + str(parts[1]).zfill(2) + ":" + str(parts[2]).zfill(2)
			if len(parts) == 2:
				return str(parts[0]).zfill(2) + ":" + str(parts[1]).zfill(2) + ":00"
			return ""
		except Exception:
			return ""

	try:
		data = frappe.request.get_json() or {}
		bucket_id = (data.get("bucket_id") or "").strip()

		if not bucket_id:
			frappe.response["message"] = {"success": False, "error": "bucket_id is required."}
		else:
			# custom_stem_length is a site custom field; read it only where it exists.
			length_col = (
				", custom_stem_length"
				if frappe.get_meta("Stock Entry").has_field("custom_stem_length")
				else ""
			)
			entry = frappe.db.sql(
				"""
                SELECT posting_date, posting_time,
                       farm, custom_greenhouse"""
				+ length_col
				+ """
                FROM `tabStock Entry`
                WHERE custom_bucket_id = %s
                  AND stock_entry_type = 'Harvesting'
                  AND docstatus = 1
                ORDER BY creation DESC
                LIMIT 1
            """,
				(bucket_id,),
				as_dict=1,
			)

			if not entry:
				frappe.response["message"] = {
					"success": False,
					"error": "No harvest record found for bucket " + bucket_id + ".",
				}
			else:
				e = entry[0]
				opl = _bucket_order_pick_list(bucket_id)
				frappe.response["message"] = {
					"success": True,
					"bucket_id": bucket_id,
					"harvest_date": str(e.posting_date) if e.posting_date else "",
					"harvest_time": extract_time_string(e.posting_time),
					"farm": e.farm or "",
					"greenhouse": e.custom_greenhouse or "",
					# Harvest length first; the pick list row's length if harvest has none.
					"length": e.get("custom_stem_length") or (opl.stem_length if opl else "") or "",
					"order_pick_list": opl.opl if opl else "",
				}

	except Exception as e:
		frappe.log_error(str(e), "getVaselifeBucket Error")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def saveVaselifeSample():
	frappe.response["message"] = {"status": "error", "message": "Script failed"}

	def extract_date_suffix(sampling_date):
		parts = (sampling_date or "").split("-")
		if len(parts) == 3:
			return parts[2] + parts[1] + parts[0][2:]
		return frappe.utils.nowdate().replace("-", "")[2:]

	def num_to_letters(n):
		result = ""
		n = n + 1
		while n > 0:
			n -= 1
			result = chr(65 + (n % 26)) + result
			n //= 26
		return result

	def generate_sample_code(variety, sampling_date):
		variety_slug = (variety or "").replace(" ", "")
		prefix = variety_slug + extract_date_suffix(sampling_date)
		existing = frappe.get_all(
			"Vaselife Sample",
			filters=[["name", "like", prefix + "%"]],
			fields=["name"],
		)
		return prefix + num_to_letters(len(existing))

	def safe_link(doctype, value):
		if not value:
			return None
		return value if frappe.db.exists(doctype, value) else None

	def to_float(v):
		try:
			return float(v) if v not in (None, "") else None
		except ValueError, TypeError:
			return None

	def to_int(v):
		try:
			return int(v) if v not in (None, "") else None
		except ValueError, TypeError:
			return None

	try:
		raw = frappe.request.get_json() or {}
		data = raw.get("data", raw)
		frappe.log_error(json.dumps(data, indent=2, default=str), "saveVaselifeSample Payload")

		sampling_date = (data.get("sampling_date") or "").strip()
		variety = (data.get("variety") or "").strip()

		if not sampling_date:
			frappe.response["message"] = {"status": "error", "message": "sampling_date is required."}
		elif not variety:
			frappe.response["message"] = {"status": "error", "message": "variety is required."}
		elif not frappe.db.exists("Item", variety):
			frappe.response["message"] = {
				"status": "error",
				"message": "Variety '" + variety + "' not found.",
			}
		else:
			sample_code = generate_sample_code(variety, sampling_date)

			sample_doc = frappe.get_doc(
				{
					"doctype": "Vaselife Sample",
					"name": sample_code,
					"sampling_date": sampling_date,
					"consignment": data.get("consignment") or "",
					"supermarket_date": data.get("supermarket_date") or None,
					"due_date": data.get("due_date") or None,
					"vase_date": data.get("vase_date") or None,
					"variety": variety,
					"breeder": safe_link("Breeder", data.get("breeder") or ""),
					"commercial_status": safe_link(
						"Vaselife Commercial Status", data.get("commercial_status") or ""
					),
					"crop": safe_link("Vaselife Crop", data.get("crop") or ""),
					"harvest_date": data.get("harvest_date") or None,
					"harvest_time": data.get("harvest_time") or None,
					"line_code": data.get("line_code") or "",
					"farm": safe_link("Farm", data.get("farm") or ""),
					"gh": data.get("gh") or "",
					"length": to_float(data.get("length")),
					"no_of_stems": to_int(data.get("no_of_stems")),
					"bud_height": to_float(data.get("bud_height")),
					"bud_width": to_float(data.get("bud_width")),
					"initial_cut_stage": data.get("initial_cut_stage") or None,
					"prepared_by": frappe.session.user,
				}
			)

			sample_doc.insert(ignore_permissions=True)
			frappe.db.commit()

			frappe.response["message"] = {
				"status": "success",
				"name": sample_doc.name,
				"sample_code": sample_doc.name,
				"message": "Sample " + sample_doc.name + " saved successfully.",
			}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "saveVaselifeSample Error")
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def saveVaselifeObservation():
	frappe.response["message"] = {"status": "error", "message": "Script failed"}

	try:
		raw = frappe.request.get_json() or {}
		data = raw.get("data", raw)
		frappe.log_error(json.dumps(data, indent=2, default=str), "saveVaselifeObservation Payload")

		sample_code = (data.get("sample_code") or "").strip()
		obs_date = (data.get("date") or "").strip()

		if not sample_code:
			frappe.response["message"] = {"status": "error", "message": "sample_code is required."}
		elif not obs_date:
			frappe.response["message"] = {"status": "error", "message": "date is required."}
		elif not frappe.db.exists("Vaselife Sample", sample_code):
			frappe.response["message"] = {
				"status": "error",
				"message": "Sample '" + sample_code + "' not found.",
			}
		else:
			stems_failed = data.get("stems_failed")
			try:
				stems_failed = int(stems_failed) if stems_failed not in (None, "") else 0
			except ValueError, TypeError:
				stems_failed = 0

			reasons_raw = data.get("failure_reasons") or []
			if not isinstance(reasons_raw, list):
				reasons_raw = []

			cut_stage = (
				str(data.get("cut_stage")).strip() if data.get("cut_stage") not in (None, "") else None
			)

			# Build the child-table rows from the reasons payload. Each entry is
			# either a plain reason name or a dict; only reasons that exist as a
			# Vaselife Parameter are linked (unknowns stay in the JSON audit blob).
			reason_rows = []
			for it in reasons_raw:
				if isinstance(it, str):
					nm, st = it.strip(), 0
				elif isinstance(it, dict):
					nm = (
						it.get("name") or it.get("reason") or it.get("parameter") or it.get("label") or ""
					).strip()
					st = it.get("count") or it.get("qty") or it.get("stems") or 0
				else:
					continue
				if not nm or not frappe.db.exists("Vaselife Parameter", nm):
					continue
				try:
					st = int(st)
				except ValueError, TypeError:
					st = 0
				reason_rows.append({"reason": nm, "stems": st})

			obs_doc = frappe.get_doc(
				{
					"doctype": "Vaselife Observation",
					"sample": sample_code,
					"date": obs_date,
					"stems_failed": stems_failed,
					"cut_stage": cut_stage,
					"failure_reasons_detail": reason_rows,
					"failure_reasons": json.dumps(reasons_raw),  # kept as audit/raw
					"notes": data.get("notes") or "",
					"prepared_by": frappe.session.user,
				}
			)

			obs_doc.insert(ignore_permissions=True)
			frappe.db.commit()

			frappe.response["message"] = {
				"status": "success",
				"name": obs_doc.name,
				"message": "Observation " + obs_doc.name + " saved for sample " + sample_code + ".",
			}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "saveVaselifeObservation Error")
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def getCurrentUserRoles():
	try:
		user = frappe.session.user
		rows = frappe.get_all(
			"Has Role",
			filters={"parent": user, "parenttype": "User"},
			fields=["role"],
		)
		roles = [r["role"] for r in rows if r.get("role")]
		frappe.response["data"] = {
			"user": user,
			# The app shows people by name, and most users cannot read their own
			# User record (only System Managers can), so the name comes from here.
			"full_name": frappe.utils.get_fullname(user),
			"roles": roles,
		}
	except Exception as e:
		frappe.log_error("getCurrentUserRoles error: " + str(e))
		frappe.response["http_status_code"] = 500
		frappe.response["data"] = {"error": str(e)}


@frappe.whitelist()
def getGreenhouseData():
	try:
		data = frappe.request.get_json()
		greenhouse_name = data.get("greenhouse_name")
		if not greenhouse_name:
			frappe.throw("Greenhouse name is required.")

		# Fetch varieties via the most recent Crop Cycle for this greenhouse
		varieties = []
		cycles = frappe.get_all(
			"Crop Cycle",
			filters={"greenhouse": greenhouse_name},
			fields=["name"],
			order_by="modified desc",
			limit=1,
		)
		if cycles:
			cycle_varieties = frappe.get_all(
				"Crop Cycle Variety",
				filters={"parent": cycles[0].name, "parenttype": "Crop Cycle"},
				fields=["variety", "area_m2"],
				order_by="variety asc",
			)
			varieties = [{"variety": v.variety, "area": v.area_m2} for v in cycle_varieties]

		# Fetch employees linked to this greenhouse
		employees = frappe.get_all(
			"Employee", filters={"custom_greenhouse": greenhouse_name}, fields=["employee_name"]
		)

		frappe.response["data"] = {"varieties": varieties, "employees": employees}
	except Exception as e:
		frappe.log_error(message=str(e), title="Get greenhouse data error")
		frappe.throw(_("Error fetching greenhouse data: ") + str(e))


@frappe.whitelist()
def reportAppVersion():
	# reportAppVersion
	# Record one Mobile App Version Log row per authenticated user per day.
	# Sandbox rules:
	#   - no imports
	#   - no return statements (set frappe.response instead)
	#   - no augmented assignment, no in-place slicing
	#   - no hasattr/isinstance, no os/file/exec
	#   - use str() for date conversions

	user = frappe.session.user

	if user == "Guest":
		frappe.throw("Authentication required.")

	data = frappe.form_dict or {}
	app_version = data.get("app_version")
	platform = data.get("platform")
	device_model = data.get("device_model")

	if not app_version:
		frappe.throw("app_version is required.")

	today_str = str(frappe.utils.today())
	now_str = str(frappe.utils.now())

	existing = frappe.db.get_all(
		"Mobile App Version Log",
		filters={
			"user": user,
			"reported_on": [">=", today_str + " 00:00:00"],
		},
		fields=["name"],
		limit_page_length=1,
		order_by="reported_on desc",
	)

	if existing:
		log_name = existing[0]["name"]
		frappe.db.set_value(
			"Mobile App Version Log",
			log_name,
			{
				"app_version": app_version,
				"platform": platform,
				"device_model": device_model,
				"reported_on": now_str,
			},
		)
		action = "updated"
	else:
		doc = frappe.get_doc(
			{
				"doctype": "Mobile App Version Log",
				"user": user,
				"app_version": app_version,
				"platform": platform,
				"device_model": device_model,
				"reported_on": now_str,
			}
		)
		doc.insert(ignore_permissions=True)
		log_name = doc.name
		action = "created"

	frappe.response["message"] = {
		"ok": True,
		"name": log_name,
		"action": action,
		"user": user,
		"app_version": app_version,
	}


@frappe.whitelist()
def reportDeviceTelemetry():
	# Server Script (API), api_method = reportDeviceTelemetry
	# Inserts one Device Telemetry record from the posted payload. Fail-safe, no submit.
	# Payload: { "data": { device_id, model, os, app_version, ... , captured_at, is_connected } }
	frappe.response["message"] = {"status": "error", "message": "Script failed"}
	try:
		data = frappe.request.get_json()
		if isinstance(data, dict) and "data" in data:
			data = data.get("data")
		data = data or {}

		fields = [
			"device_id",
			"device_name",
			"model",
			"brand",
			"os",
			"os_version",
			"app_name",
			"app_version",
			"build",
			"ota_update_id",
			"ota_channel",
			"battery_level",
			"battery_state",
			"network_type",
			"cellular_generation",
			"storage_free",
			"storage_total",
			"user",
			"user_full_name",
			"captured_at",
		]
		doc = {"doctype": "Device Telemetry"}
		i = 0
		while i < len(fields):
			f = fields[i]
			doc[f] = data.get(f)
			i = i + 1
		doc["is_connected"] = 1 if data.get("is_connected") else 0
		# Device sends ISO-8601 with a 'Z'/'T' which MySQL Datetime rejects — normalise
		# to 'YYYY-MM-DD HH:MM:SS.ffffff'.
		ts = data.get("captured_at")
		doc["captured_at"] = str(ts).replace("T", " ").replace("Z", "")[:26] if ts else None
		doc["raw_json"] = json.dumps(data)

		d = frappe.get_doc(doc)
		d.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {"status": "success", "name": d.name}
	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def submitFieldRejects():
	variety = frappe.form_dict.get("variety")
	no_of_stems = frappe.form_dict.get("no_of_stems")
	rejection_reason = frappe.form_dict.get("rejection_reason")
	farm = frappe.form_dict.get("farm")
	greenhouse = frappe.form_dict.get("greenhouse")

	if not variety or not no_of_stems or not rejection_reason or not farm or not greenhouse:
		frappe.throw("Missing required fields: variety, no_of_stems, rejection_reason, farm, greenhouse")

	qty = frappe.utils.cint(no_of_stems)
	if qty <= 0:
		frappe.throw("Number of stems must be greater than 0")

	doc = frappe.get_doc(
		{
			"doctype": "Stock Entry",
			"stock_entry_type": "Field Rejects",
			"posting_date": frappe.utils.today(),
			"posting_time": frappe.utils.nowtime(),
			"company": "Karen Roses",
			"farm": farm,
			"items": [
				{
					"s_warehouse": greenhouse,
					"t_warehouse": "Rejects - KR",
					"item_code": variety,
					"qty": qty,
					"custom_rejection_reason": rejection_reason,
				}
			],
		}
	)

	doc.insert()
	doc.submit()

	frappe.response["message"] = {
		"status": "success",
		"name": doc.name,
		"message": "Field rejection recorded successfully",
	}


@frappe.whitelist()
def fetchColdroomQCFormData():
	try:
		cp_rows = frappe.db.sql(
			"SELECT name, control_point, control_area FROM `tabQC Control Point` WHERE control_area = 'Cold Room' ORDER BY control_point",
			as_dict=1,
		)
		control_points = [
			{
				"name": r.get("name"),
				"control_point": r.get("control_point") or r.get("name"),
				"control_area": r.get("control_area") or "Cold Room",
			}
			for r in cp_rows
		]

		params = frappe.db.sql(
			"SELECT name, parameter, tolerance_thresholds FROM `tabQC Parameters` ORDER BY parameter",
			as_dict=1,
		)
		reasons = [
			{
				"name": p.get("name"),
				"parameter": p.get("parameter") or p.get("name"),
				"tolerance_thresholds": p.get("tolerance_thresholds"),
			}
			for p in params
		]

		qc_roles = [
			"Packhouse Manager",
			"Quality Manager",
			"QUALITY CONTROLLER",
			"System Manager",
			"Administrator",
		]
		role_ph = ",".join(["%s"] * len(qc_roles))
		incharge_rows = frappe.db.sql(
			"SELECT DISTINCT u.name, u.full_name FROM `tabUser` u JOIN `tabHas Role` r ON r.parent = u.name WHERE r.role IN ("
			+ role_ph
			+ ") AND u.enabled = 1 ORDER BY u.full_name LIMIT 50",
			qc_roles,
			as_dict=1,
		)
		if not incharge_rows:
			incharge_rows = frappe.db.sql(
				"SELECT name, full_name FROM `tabUser` WHERE enabled = 1 AND user_type = 'System User' ORDER BY full_name LIMIT 50",
				as_dict=1,
			)

		frappe.response["message"] = {
			"success": True,
			"control_points": control_points,
			"reasons": reasons,
			"qc_incharge_options": [dict(u) for u in incharge_rows],
		}
	except Exception as e:
		frappe.log_error(str(e), "fetchColdroomQCFormData Error")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def getColdroomBucket():
	try:
		data = frappe.form_dict
		bucket_id = (data.get("bucket_id") or "").strip()
		if not bucket_id:
			frappe.throw("bucket_id is required")
		bl = bucket_id.lower()

		# Buckets are REUSED across harvest sessions, so we must scope to the most
		# recent receiving for this bucket -- not aggregate its whole history (that
		# mixed farms and took the oldest date, exaggerating stock age).
		recv = frappe.db.sql(
			"""
            SELECT name, farm, custom_greenhouse AS greenhouse,
                   custom_stem_length AS length, custom_location AS location,
                   custom_receiving_batch_id AS harvest_batch, posting_date
            FROM `tabStock Entry`
            WHERE LOWER(custom_bucket_id) = %s
              AND stock_entry_type IN ('Receiving', 'Late Receipt')
              AND docstatus = 1
            ORDER BY creation DESC
            LIMIT 1
        """,
			(bl,),
			as_dict=1,
		)

		if not recv:
			frappe.throw("No receiving record found for bucket %s" % bucket_id.upper())

		entry = recv[0]

		def gh(w):
			w = w or ""
			if " - " in w:
				w = w.rsplit(" - ", 1)[0]
			return w.strip()

		# Stock Entry Detail has no stem-length column of its own — length is
		# only ever recorded on the parent Stock Entry, so every variety row
		# falls back to that header value.
		vrows = frappe.db.sql(
			"""
            SELECT item_code, item_name, SUM(qty) AS stems
            FROM `tabStock Entry Detail`
            WHERE parent = %s
            GROUP BY item_code, item_name
            ORDER BY item_code
        """,
			(entry.get("name"),),
			as_dict=1,
		)

		header_length = entry.get("length") or ""
		varieties = []
		for r in vrows:
			code = r.get("item_code") or r.get("item_name") or ""
			if not code:
				continue
			varieties.append(
				{
					"variety": code,
					"item_name": r.get("item_name") or "",
					"stems": int(r.get("stems") or 0),
					"length": header_length,
				}
			)

		# Stock age = today - HARVEST date. Harvest date is embedded in the harvest
		# batch no "{bucket}-{farm}-{variety}-{YYYY}-{MM}-{DD} HH:MM:SS"; fall back
		# to the receiving posting date if it can't be parsed.
		harvest_date = None
		hb = entry.get("harvest_batch") or ""
		parts = hb.split("-")
		if len(parts) >= 6:
			dd = parts[5].split(" ")[0]
			harvest_date = parts[3] + "-" + parts[4] + "-" + dd
		if not harvest_date and entry.get("posting_date"):
			harvest_date = str(entry.get("posting_date"))

		days_in_stock = 0
		if harvest_date:
			try:
				days_in_stock = frappe.utils.date_diff(frappe.utils.today(), harvest_date)
			except Exception:
				days_in_stock = 0
		if days_in_stock < 0:
			days_in_stock = 0

		frappe.response["message"] = {
			"success": True,
			"bucket_id": bucket_id.upper(),
			"farm": entry.get("farm") or "",
			"greenhouse": gh(entry.get("greenhouse")),
			"packhouse": entry.get("location") or "",
			"days_in_stock": days_in_stock,
			"harvest_date": harvest_date or "",
			"varieties": varieties,
		}
	except Exception as e:
		frappe.log_error(str(e), "getColdroomBucket Error")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def saveColdroomQC():
	try:
		data = frappe.form_dict
		payload = data.get("data")
		if isinstance(payload, str):
			payload = frappe.parse_json(payload)
		if not payload:
			payload = data

		control_point = payload.get("control_point", "")
		if not control_point:
			frappe.throw("control_point is required")
		control_area = frappe.db.get_value("QC Control Point", control_point, "control_area") or "Cold Room"

		bucket_id = payload.get("bucket_id", "")
		rejections = payload.get("rejections") or []
		if isinstance(rejections, str):
			rejections = frappe.parse_json(rejections)

		doc = frappe.new_doc("Coldroom QC")
		doc.date = payload.get("date") or frappe.utils.nowdate()
		doc.control_point = control_point
		doc.control_area = control_area
		doc.bucket_id = bucket_id
		doc.farm = payload.get("farm", "")
		doc.greenhouse = payload.get("greenhouse", "")
		doc.packhouse = payload.get("packhouse", "")
		doc.days_in_stock = int(payload.get("days_in_stock", 0) or 0)
		qi = payload.get("qc_incharge", "")
		doc.qc_incharge = qi if (qi and frappe.db.exists("User", qi)) else None
		doc.recorder = frappe.session.user
		doc.remarks = payload.get("remarks", "")

		clean = []
		total = 0
		for r in rejections:
			if not isinstance(r, dict):
				continue
			variety = (r.get("variety") or "").strip()
			reason = (r.get("reason") or "").strip()
			stems = int(r.get("stems", 0) or 0)
			if not variety or not reason or stems <= 0:
				continue
			row = doc.append("rejections", {})
			row.variety = variety
			row.reason = reason
			row.stems = stems
			row.length = r.get("length", "")
			clean.append({"variety": variety, "stems": stems})
			total = total + stems

		doc.total_stems_rejected = total
		doc.insert(ignore_permissions=True)

		# Rejected stems move out of the cold store: Material Transfer -> Rejects,
		# typed 'Coldroom rejects'. Best-effort -- the QC record persists even if the
		# stock move fails (e.g. the stems already left the cold store).
		se_name = None
		se_error = None
		if clean:
			try:
				bl = (bucket_id or "").lower()
				recv = frappe.db.sql(
					"""
                    SELECT name, company, custom_greenhouse, custom_receiving_batch_id,
                           {harvest_batch}
                    FROM `tabStock Entry`
                    WHERE LOWER(custom_received_bucket_id) = %s
                      AND stock_entry_type IN ('Receiving','Late Receipt') AND docstatus = 1
                    ORDER BY creation DESC LIMIT 1
                """.format(harvest_batch=_stock_entry_column("custom_harvest_batch_no")),
					(bl,),
					as_dict=1,
				)

				company = "Karen Roses"
				gh_full = ""
				harvest_batch = ""
				recv_batch = ""
				wh_by_item = {}
				if recv:
					r0 = recv[0]
					company = r0.get("company") or company
					gh_full = r0.get("custom_greenhouse") or ""
					harvest_batch = r0.get("custom_harvest_batch_no") or ""
					recv_batch = r0.get("custom_receiving_batch_id") or ""
					dets = frappe.db.sql(
						"""
                        SELECT item_code, t_warehouse, cost_center, basic_rate
                        FROM `tabStock Entry Detail` WHERE parent = %s
                    """,
						(r0.get("name"),),
						as_dict=1,
					)
					for d in dets:
						if d.get("item_code") and d.get("t_warehouse"):
							wh_by_item[d.get("item_code")] = d

				target_wh = "Rejects - KR"
				items = []
				for c in clean:
					det = wh_by_item.get(c["variety"])
					s_wh = det.get("t_warehouse") if det else ""
					if not s_wh:
						continue
					item = {
						"item_code": c["variety"],
						"qty": c["stems"],
						"transfer_qty": c["stems"],
						"uom": frappe.db.get_value("Item", c["variety"], "stock_uom") or "Stems",
						"conversion_factor": 1.0,
						"s_warehouse": s_wh,
						"t_warehouse": target_wh,
						"basic_rate": (det.get("basic_rate") if det else 0) or 0,
						"allow_zero_valuation_rate": 1,
					}
					if det and det.get("cost_center"):
						item["cost_center"] = det.get("cost_center")
					items.append(item)

				if items:
					se = frappe.get_doc(
						{
							"doctype": "Stock Entry",
							"stock_entry_type": "Coldroom rejects",
							"purpose": "Material Transfer",
							"company": company,
							"posting_date": frappe.utils.nowdate(),
							"posting_time": frappe.utils.nowtime(),
							"set_posting_time": 1,
							"custom_bucket_id": bl,
							"custom_harvest_batch_no": harvest_batch,
							"custom_receiving_batch_id": recv_batch,
							"farm": doc.farm,
							"custom_greenhouse": gh_full,
							"items": items,
						}
					)
					se.insert(ignore_permissions=True)
					se.submit()
					se_name = se.name
					frappe.db.set_value(
						"Coldroom QC", doc.name, "rejects_stock_entry", se_name, update_modified=False
					)
			except Exception as se_exc:
				se_error = str(se_exc)
				frappe.log_error(frappe.get_traceback(), "saveColdroomQC stock move " + (bucket_id or ""))

		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Coldroom QC " + doc.name + " submitted",
			"total_stems_rejected": total,
			"stock_entry": se_name,
			"stock_entry_error": se_error,
		}
	except Exception as e:
		frappe.log_error(str(e), "saveColdroomQC Error")
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def transferBucket():
	"""Move a bucket from its current shelf to another shelf on the SAME farm,
	re-syncing every place a bucket's location is cached for an existing order
	(Pick List Item.shelf, Bucket Allocation Status.shelf_location/shelf_farm)
	so a draft OPL never points a picker at a shelf the bucket has since left.
	Cross-farm moves are NOT handled here -- that's the separate truck-transfer
	flow (awaiting_transfer/in_transit/loaded_in_trolley on Pick List Item).
	A bucket moves as one physical unit: every Shelf Item row it has (one per
	variety/length) moves together."""
	try:
		data = frappe.request.get_json() or {}
		bucket_id = data.get("bucket_id")
		to_shelf_id = data.get("to_shelf_id")

		if not bucket_id:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "bucket_id_not_null",
				"message": "Bucket ID is missing.",
				"payload": {},
			}
			return
		if not to_shelf_id:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "to_shelf_id_not_null",
				"message": "Destination shelf ID is missing.",
				"payload": {"bucket_id": bucket_id},
			}
			return

		source_items = frappe.get_all(
			"Shelf Item",
			filters={"bucket_id": bucket_id},
			fields=[
				"name",
				"parent",
				"variety",
				"greenhouse",
				"warehouse",
				"stem_qty",
				"stem_length",
				"cut_stage",
				"harvest_date",
				"receiving_date",
				"farm",
				"harvester",
				"graded_by",
				"grading_date",
			],
		)
		if not source_items:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "not_on_shelf",
				"message": "This bucket is not currently on any shelf.",
				"payload": {"bucket_id": bucket_id},
			}
			return

		from_shelf_id = source_items[0].parent

		if from_shelf_id == to_shelf_id:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "same_shelf",
				"message": "The bucket is already on shelf {0}.".format(to_shelf_id),
				"payload": {"bucket_id": bucket_id, "shelf_id": to_shelf_id},
			}
			return

		if not frappe.db.exists("Shelf", to_shelf_id):
			frappe.response["data"] = {
				"status": "failed",
				"reason": "destination_not_found",
				"message": "Shelf {0} does not exist.".format(to_shelf_id),
				"payload": {"bucket_id": bucket_id, "to_shelf_id": to_shelf_id},
			}
			return

		from_farm = frappe.db.get_value("Shelf", from_shelf_id, "farm")
		to_farm = frappe.db.get_value("Shelf", to_shelf_id, "farm")
		if from_farm != to_farm:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "cross_farm_not_allowed",
				"message": "Cannot transfer from {0} ({1}) to {2} ({3}) -- shelf-to-shelf "
				"transfer only works within the same farm.".format(
					from_shelf_id, from_farm, to_shelf_id, to_farm
				),
				"payload": {
					"bucket_id": bucket_id,
					"from_shelf_id": from_shelf_id,
					"from_farm": from_farm,
					"to_shelf_id": to_shelf_id,
					"to_farm": to_farm,
				},
			}
			return

		mid_transfer = frappe.db.sql(
			"""
            SELECT pli.name FROM `tabPick List Item` pli
            JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
              AND (opl.docstatus = 0 OR """
			+ _quality_b_sql()
			+ """)
            WHERE pli.parenttype = 'Order Pick List' AND pli.bucket = %s
              AND (pli.awaiting_transfer = 1 OR pli.in_transit = 1
                   OR pli.loaded_in_trolley = 1) LIMIT 1""",
			bucket_id,
			as_dict=True,
		)
		if mid_transfer:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "mid_truck_transfer",
				"message": "This bucket is mid inter-farm transfer and can't be moved "
				"between shelves right now.",
				"payload": {"bucket_id": bucket_id},
			}
			return

		to_shelf = frappe.get_doc("Shelf", to_shelf_id)
		existing_buckets = {(it.bucket_id or "").lower() for it in (to_shelf.items or [])}
		existing_buckets.discard(bucket_id.lower())
		if len(existing_buckets) >= 2:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "two_buckets_per_shelf",
				"message": "The destination shelf is full.",
				"payload": {"bucket_id": bucket_id, "to_shelf_id": to_shelf_id},
			}
			return

		total_qty = 0
		new_items = []
		for src in source_items:
			new_item = to_shelf.append("items", {})
			new_item.bucket_id = bucket_id
			new_item.variety = src.variety
			new_item.greenhouse = src.greenhouse
			new_item.warehouse = src.warehouse
			new_item.stem_qty = src.stem_qty
			new_item.stem_length = src.stem_length
			new_item.date_added = frappe.utils.now_datetime()
			new_item.cut_stage = src.cut_stage
			new_item.harvest_date = src.harvest_date
			new_item.receiving_date = src.receiving_date
			new_item.farm = src.farm
			new_item.harvester = src.harvester
			new_item.graded_by = src.graded_by
			new_item.grading_date = src.grading_date
			new_items.append(new_item)
			total_qty += src.stem_qty or 0
		to_shelf.save(ignore_permissions=True)

		for src in source_items:
			frappe.delete_doc("Shelf Item", src.name, force=1, ignore_permissions=True)
		frappe.db.set_value("Shelf", from_shelf_id, "modified", frappe.utils.now())

		# Sync every not-yet-issued Pick List Item pointing at this bucket -- an
		# issued row's shelf is already moot, issuing already happened. Uses a raw
		# field update (not load-doc-then-save) because the parent Order Pick List
		# may already be submitted (a partially-picked order) and `shelf` has no
		# allow_on_submit flag -- loading the doc and calling .save() on it would
		# throw on a submitted OPL even with ignore_permissions=True, since that
		# only bypasses permission checks, not the submit-lock field validation.
		pli_rows = frappe.get_all(
			"Pick List Item", filters={"bucket": bucket_id, "issued": 0}, fields=["name", "parent"]
		)
		synced_opls = []
		for row in pli_rows:
			frappe.db.set_value("Pick List Item", row.name, "shelf", to_shelf_id, update_modified=False)
			synced_opls.append(row.parent)
		synced_opls = sorted(set(synced_opls))

		# Sync Bucket Allocation Status shelf fields, if a row exists per variety.
		bas_updated = []
		for src in source_items:
			bas_name = frappe.db.get_value(
				"Bucket Allocation Status", {"bucket_id": bucket_id, "item_code": src.variety}, "name"
			)
			if bas_name:
				frappe.db.set_value(
					"Bucket Allocation Status",
					bas_name,
					{"shelf_location": to_shelf_id, "shelf_farm": to_farm},
					update_modified=False,
				)
				bas_updated.append(bas_name)

		# Shelving Log: close the row this Shelf Item row opened (correlated by
		# shelf_item name), open a new "Shelved" row for the destination.
		for i, src in enumerate(source_items):
			open_log = frappe.db.get_value(
				"Shelving Log",
				{"shelf_item": src.name, "reason": "Shelved", "removed_on": ["is", "not set"]},
				"name",
			)
			if open_log:
				frappe.db.set_value(
					"Shelving Log",
					open_log,
					{"removed_on": frappe.utils.now(), "reason": "Transferred (Shelf-to-Shelf)"},
					update_modified=False,
				)
			_write_shelved_log(new_items[i], to_shelf_id, to_farm)

		frappe.db.commit()
		frappe.response["data"] = {
			"status": "success",
			"message": "Bucket {0} moved from {1} to {2} ({3} stems).".format(
				bucket_id, from_shelf_id, to_shelf_id, total_qty
			),
			"payload": {
				"bucket_id": bucket_id,
				"from_shelf_id": from_shelf_id,
				"to_shelf_id": to_shelf_id,
				"stems": total_qty,
				"synced_opls": synced_opls,
				"bas_updated": bas_updated,
			},
		}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "transferBucket Error")
		frappe.response["data"] = {
			"status": "error",
			"reason": "unknown_error",
			"message": "An unexpected error occurred: {0}".format(str(e)),
		}


# Offline removal reasons are free text typed on the farm app. Stems that are gone
# for good are written off; a bucket put on a truck by hand is still moving (the
# Remote Transfers leg moves its stems once it is shelved at the hub), so it never is.
# A reason naming both (or neither) is not written off.
OFFLINE_LOSS_REASON = re.compile(
	r"\b(damag|discard|reject|quality|lost\b|loss|missing|broke|rott|botrytis|diseas|"
	r"wilt|dump|destroy|spoil|wast|dispos|throw|thrown|dead|expired)",
	re.IGNORECASE,
)
OFFLINE_MOVED_REASON = re.compile(
	r"\b(truck|lorry|trolley|transfer|transport|dispatch|sent\b|send|load|kapkolia|hub\b|"
	r"packhouse|moved|move\b|deliver)",
	re.IGNORECASE,
)


def _offline_reason_writes_off(reason):
	return bool(OFFLINE_LOSS_REASON.search(reason or "")) and not OFFLINE_MOVED_REASON.search(reason or "")


@frappe.whitelist()
def createOfflineIssuingEntry():
	"""Report that a bucket was physically removed from its shelf for a reason
	other than a normal sales issue or a Discard-Request-driven discard (e.g.
	damage, quality hold, loaded on a truck by hand). Its Shelf Item rows are
	cleared and the Shelving Log closed with the reason. A loss (damaged,
	discarded, rejected, lost: _offline_reason_writes_off) also writes off the
	bucket's current-harvest stems in its farm store (Offline Issuing). Anything
	else is not written off: a bucket put on a truck by hand is still moving, and a
	write-off left it arriving at Kapkolia with no stock behind it. Blocked
	outright if the bucket is allocated to a sales order -- use normal issuing."""
	try:
		data = frappe.request.get_json() or {}
		bucket_id = data.get("bucket_id")
		reason = (data.get("reason") or "").strip()

		if not bucket_id:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "bucket_id_not_null",
				"message": "Bucket ID is missing.",
				"payload": {},
			}
			return
		if not reason:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "reason_not_null",
				"message": "A reason is required to report an offline removal.",
				"payload": {"bucket_id": bucket_id},
			}
			return

		shelf_items = frappe.get_all(
			"Shelf Item",
			filters={"bucket_id": bucket_id},
			fields=[
				"name",
				"parent",
				"variety",
				"greenhouse",
				"warehouse",
				"stem_qty",
				"stem_length",
				"farm",
			],
		)
		if not shelf_items:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "not_on_shelf",
				"message": "This bucket is not currently on any shelf.",
				"payload": {"bucket_id": bucket_id},
			}
			return

		allocated_orders = set()
		for si in shelf_items:
			bas_name = frappe.db.get_value(
				"Bucket Allocation Status", {"bucket_id": bucket_id, "item_code": si.variety}, "name"
			)
			if not bas_name:
				continue
			bas_doc = frappe.get_doc("Bucket Allocation Status", bas_name)
			if (bas_doc.allocated_quantity or 0) > 0:
				for row in bas_doc.bucket_allocations:
					if not row.cancelled and not row.issued and row.sales_order:
						allocated_orders.add(row.sales_order)
		if allocated_orders:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "bucket_allocated",
				"message": "This bucket is allocated to order(s) {0} -- use normal issuing "
				"instead of an offline removal report.".format(", ".join(sorted(allocated_orders))),
				"payload": {"bucket_id": bucket_id, "sales_orders": sorted(allocated_orders)},
			}
			return

		total_qty = sum(frappe.utils.flt(si.stem_qty) for si in shelf_items)

		entry = None
		written_off = 0
		if _offline_reason_writes_off(reason):
			from upande_packhouse import stock_movement

			# What this harvest of the bucket still has in its farm's store (a reused
			# bucket ID's earlier cycles don't count). One line per variety and store:
			# a bucket on two shelf rows is still one bucket.
			lines = {}
			for si in shelf_items:
				farm = frappe.db.get_value("Shelf", si.parent, "farm") or si.farm
				mapped = stock_movement.mapping_row_for_farm(farm, "Roses") if farm else None
				stores = [
					w
					for w in dict.fromkeys([mapped.source_warehouse if mapped else None, si.warehouse])
					if w and frappe.db.get_value("Warehouse", w, "custom_farm") == farm
				]
				for w in stores:
					if (si.variety, w) in lines:
						break
					have = stock_movement.bucket_balance(bucket_id, si.variety, w, current_cycle=True)
					if have > stock_movement.QTY_TOLERANCE:
						lines[(si.variety, w)] = (have, farm)
						break
			if lines:
				first_farm = next(iter(lines.values()))[1]
				entry = frappe.new_doc("Stock Entry")
				entry.stock_entry_type = "Offline Issuing"
				entry.purpose = "Material Issue"
				entry.company = frappe.db.get_value("Farm", first_farm, "company")
				entry.posting_date = frappe.utils.now_datetime().date()
				entry.posting_time = frappe.utils.now_datetime().time()
				entry.set_posting_time = 1
				entry.custom_bucket_id = bucket_id
				entry.remarks = reason
				entry.from_warehouse = next(iter(lines))[1]
				for (variety, w), (qty, _farm) in lines.items():
					item_meta = frappe.db.get_value(
						"Item", variety, ["item_name", "description", "item_group", "stock_uom"], as_dict=True
					)
					recv_row = frappe.db.sql(
						"""SELECT sed.expense_account, sed.cost_center
						FROM `tabStock Entry Detail` sed
						JOIN `tabStock Entry` se ON se.name = sed.parent
						WHERE se.stock_entry_type IN ('Receiving', 'Late Receipt')
						  AND se.custom_bucket_id = %s AND se.docstatus = 1 AND sed.item_code = %s
						ORDER BY se.creation DESC LIMIT 1""",
						(bucket_id, variety),
						as_dict=True,
					)
					row = entry.append("items", {})
					row.item_code = variety
					row.item_name = item_meta.item_name if item_meta else variety
					row.description = item_meta.description if item_meta else None
					row.item_group = item_meta.item_group if item_meta else None
					row.qty = qty
					row.uom = item_meta.stock_uom if item_meta else None
					row.stock_uom = item_meta.stock_uom if item_meta else None
					row.conversion_factor = 1
					row.s_warehouse = w
					row.allow_zero_valuation_rate = 1
					if recv_row:
						row.expense_account = recv_row[0].expense_account
						row.cost_center = recv_row[0].cost_center
					written_off += qty
				entry.insert(ignore_permissions=True)
				entry.submit()

		for si in shelf_items:
			frappe.delete_doc("Shelf Item", si.name, force=1, ignore_permissions=True)
			frappe.db.set_value("Shelf", si.parent, "modified", frappe.utils.now())

		for si in shelf_items:
			open_log = frappe.db.get_value(
				"Shelving Log",
				{"shelf_item": si.name, "reason": "Shelved", "removed_on": ["is", "not set"]},
				"name",
			)
			if open_log:
				frappe.db.set_value(
					"Shelving Log",
					open_log,
					{"removed_on": frappe.utils.now(), "reason": "Offline Issuing"},
					update_modified=False,
				)
				frappe.get_doc("Shelving Log", open_log).add_comment(
					"Info", "Removed from shelf offline: {0}".format(reason)
				)

		frappe.db.commit()
		frappe.response["data"] = {
			"status": "success",
			"message": "Bucket {0} removed from its shelf ({1} stems).".format(bucket_id, int(total_qty))
			+ (
				" {0} stems written off ({1}).".format(int(written_off), entry.name)
				if entry and entry.name
				else ""
			),
			"payload": {
				"bucket_id": bucket_id,
				"stems": total_qty,
				"written_off": written_off,
				"stock_entry": entry.name if entry else None,
			},
		}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "createOfflineIssuingEntry Error")
		frappe.response["data"] = {
			"status": "error",
			"reason": "unknown_error",
			"message": "An unexpected error occurred: {0}".format(str(e)),
		}


# ─────────────────────────────────────────────────────────────────────────────
# Flower Quality Audit (mobile)
# ─────────────────────────────────────────────────────────────────────────────
# One doctype ("Flower Quality Audit") backs four audits — Bud Count, Head
# Size, Stem Weight and Spray Diameter. The audit type decides which columns of
# the "Flower Audit Sample Item" child table are in play; the desk form hides
# the rest (see flower_quality_audit.js) and the app mirrors that mapping.

# audit_type -> child fieldnames that audit actually measures.
FLOWER_AUDIT_FIELDS = {
	"Bud Count": ["buds"],
	"Head Size": ["width", "height"],
	"Stem Weight": ["val_42", "val_52", "val_62"],
	"Spray Diameter": ["val_52", "val_62", "val_72"],
}

# Bud Count and Head Size are taken in the greenhouse, so they carry one.
# Stem Weight and Spray Diameter are graded post-harvest — no greenhouse.
FLOWER_AUDIT_GREENHOUSE = {"Bud Count", "Head Size"}


@frappe.whitelist()
def fetchFlowerAuditFormData():
	# Pickers for the Flower Audit screens: farms + rose varieties (Items).
	try:
		farms = [
			f.get("name")
			for f in frappe.get_all(
				"Farm",
				filters={"company": "Karen Roses"},
				fields=["name"],
				order_by="name asc",
				limit_page_length=0,
			)
		]

		# Varieties sit in child groups (e.g. "Spray Roses - Regular"), so walk
		# the Item Group nested set from the two parent trees.
		varieties = frappe.db.sql(
			"""
            SELECT i.name AS name, i.item_name AS item_name
            FROM `tabItem` i
            JOIN `tabItem Group` g ON i.item_group = g.name
            JOIN `tabItem Group` p ON g.lft >= p.lft AND g.rgt <= p.rgt
            WHERE i.disabled = 0
              AND p.name IN ('Spray Roses', 'Standard Roses')
            ORDER BY i.item_name ASC
        """,
			as_dict=1,
		)

		# Sent whole so the app can narrow the picker to the chosen farm
		# without another round trip.
		greenhouses = frappe.get_all(
			"Greenhouse",
			fields=["name", "farm"],
			order_by="name asc",
			limit_page_length=0,
		)

		frappe.response["message"] = {
			"success": True,
			"farms": farms,
			"greenhouses": [{"name": g.get("name"), "farm": g.get("farm") or ""} for g in greenhouses],
			"varieties": [
				{"name": v.get("name"), "variety": v.get("item_name") or v.get("name")} for v in varieties
			],
			"audit_types": list(FLOWER_AUDIT_FIELDS.keys()),
		}
	except Exception as e:
		frappe.log_error(str(e), "fetchFlowerAuditFormData")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def submitFlowerQualityAudit():
	# Body: { data: { audit_type, farm, variety, remarks,
	#                 samples: [{ sample_number, buds, width, height,
	#                             val_42, val_52, val_62, val_72 }] } }
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")

		audit_type = data.get("audit_type")
		if audit_type not in FLOWER_AUDIT_FIELDS:
			frappe.throw("audit_type must be one of: " + ", ".join(FLOWER_AUDIT_FIELDS))
		if not data.get("farm"):
			frappe.throw("farm is required")
		if not data.get("variety"):
			frappe.throw("variety is required")
		if audit_type in FLOWER_AUDIT_GREENHOUSE and not data.get("greenhouse"):
			frappe.throw("greenhouse is required for a " + audit_type + " audit")

		samples = data.get("samples") or []
		if isinstance(samples, str):
			samples = frappe.parse_json(samples)
		if not samples:
			frappe.throw("at least one sample is required")

		def num(v):
			try:
				return float(v)
			except Exception:
				return 0

		doc = frappe.new_doc("Flower Quality Audit")
		doc.audit_type = audit_type
		doc.farm = data.get("farm")
		# Ignored for the post-harvest audits even if the app sent one.
		if audit_type in FLOWER_AUDIT_GREENHOUSE:
			doc.greenhouse = data.get("greenhouse")
		doc.variety = data.get("variety")
		doc.remarks = data.get("remarks") or ""

		# Only the audit type's own measurements are written; the other columns
		# stay empty so a Bud Count audit never carries stray weight figures.
		# A reading the app didn't send is left unset, not written as 0 — a Stem
		# Weight audit may cover only some lengths (e.g. just 42cm).
		fields = FLOWER_AUDIT_FIELDS[audit_type]
		for idx, s in enumerate(samples, start=1):
			if not isinstance(s, dict):
				continue
			readings = {fn: num(s.get(fn)) for fn in fields if s.get(fn) not in (None, "")}
			if not readings:
				continue
			row = doc.append("samples", {})
			row.sample_number = int(num(s.get("sample_number")) or idx)
			for fn, value in readings.items():
				setattr(row, fn, value)

		if not doc.samples:
			frappe.throw("at least one sample with a reading is required")

		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": audit_type + " audit " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitFlowerQualityAudit error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# Shared sanitation item lookups
# ─────────────────────────────────────────────────────────────────────────────
# Item Group trees the sanitation pickers draw from — used by the Vehicle
# Hygiene and Bucket Cleaning screens. Retarget here if QC reorganises the item master.
CLEANING_DETERGENT_GROUPS = ["Refreshments and Toiletries", "Consumable"]
CLEANING_DISINFECTANT_GROUPS = ["Disinfectant"]


def _items_in_group_trees(groups):
	# Items sit in child groups, so walk the Item Group nested set from each
	# parent — same approach as the variety lookups above.
	if not groups:
		return []
	placeholders = ", ".join(["%s"] * len(groups))
	return frappe.db.sql(
		"""
        SELECT DISTINCT i.name AS name, i.item_name AS item_name
        FROM `tabItem` i
        JOIN `tabItem Group` g ON i.item_group = g.name
        JOIN `tabItem Group` p ON g.lft >= p.lft AND g.rgt <= p.rgt
        WHERE i.disabled = 0
          AND p.name IN ({0})
        ORDER BY i.item_name ASC
    """.format(placeholders),
		tuple(groups),
		as_dict=1,
	)


# ─────────────────────────────────────────────────────────────────────────────
# Vehicle Hygiene (mobile) -> Vehicle Inspection
# ─────────────────────────────────────────────────────────────────────────────
# One Vehicle Inspection per check. The app flags conditions per surface from
# the QC-maintained "Packhouse Condition" list (several per surface, joined
# with ", ").

VEHICLE_HYGIENE_SURFACES = {
	"Floors": "floors",
	"Roof": "roof",
	"Walls": "walls",
}


@frappe.whitelist()
def fetchVehicleHygieneFormData():
	# Pickers for the Vehicle Hygiene screen: vehicles, conditions, chemicals.
	try:
		vehicles = frappe.get_all(
			"Vehicle",
			fields=["name", "license_plate", "make", "model"],
			order_by="license_plate asc",
			limit_page_length=0,
		)

		conditions = [
			c.get("name")
			for c in frappe.get_all(
				"Packhouse Condition",
				fields=["name"],
				order_by="name asc",
				limit_page_length=0,
			)
		]

		def as_options(rows):
			return [{"name": r.get("name"), "item_name": r.get("item_name") or r.get("name")} for r in rows]

		frappe.response["message"] = {
			"success": True,
			"vehicles": [
				{
					"name": v.get("name"),
					"license_plate": v.get("license_plate") or v.get("name"),
					# Shown as the picker's sublabel; blank when unknown.
					"description": " ".join(
						x for x in [v.get("make"), v.get("model")] if x and x != "Unknown"
					),
				}
				for v in vehicles
			],
			"conditions": conditions,
			"detergents": as_options(_items_in_group_trees(CLEANING_DETERGENT_GROUPS)),
			"disinfectants": as_options(_items_in_group_trees(CLEANING_DISINFECTANT_GROUPS)),
		}
	except Exception as e:
		frappe.log_error(str(e), "fetchVehicleHygieneFormData")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def submitVehicleHygieneChecklist():
	# Body: { data: { vehicle, floors: [], roof: [], walls: [], remarks } }
	# The app also sends detergent_used / disinfectant_used; Vehicle Inspection
	# has no fields for them, so they are not stored.
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")
		if not data.get("vehicle"):
			frappe.throw("vehicle is required")

		def conditions(key):
			raw = data.get(key) or []
			if isinstance(raw, str):
				raw = frappe.parse_json(raw)
			picked = []
			for c in raw:
				c = (c or "").strip()
				if c and c not in picked:
					picked.append(c)
			return ", ".join(picked)

		statuses = {label: conditions(key) for label, key in VEHICLE_HYGIENE_SURFACES.items()}
		if not any(statuses.values()):
			frappe.throw("record a condition for at least one surface")

		# Packhouse Conditions carry no OK/Defective meaning, so they go into
		# defect_notes rather than being guessed into the per-surface selects.
		notes = [label + ": " + value for label, value in statuses.items() if value]
		if data.get("remarks"):
			notes.append("Remarks: " + data.get("remarks"))

		doc = frappe.new_doc("Vehicle Inspection")
		doc.vehicle = data.get("vehicle")
		doc.inspection_datetime = frappe.utils.now_datetime()
		doc.inspected_by = frappe.session.user
		doc.defect_notes = "\n".join(notes)

		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Vehicle inspection " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitVehicleHygieneChecklist error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# Bucket Cleaning Log (mobile)
# ─────────────────────────────────────────────────────────────────────────────
# One record per cleaning run: how many buckets, and what was used on them.
# Chemicals come from the shared sanitation Item Group trees above.


@frappe.whitelist()
def fetchBucketCleaningFormData():
	# Pickers for the Bucket Cleaning screen: detergents + disinfectants.
	try:

		def as_options(rows):
			return [{"name": r.get("name"), "item_name": r.get("item_name") or r.get("name")} for r in rows]

		frappe.response["message"] = {
			"success": True,
			"detergents": as_options(_items_in_group_trees(CLEANING_DETERGENT_GROUPS)),
			"disinfectants": as_options(_items_in_group_trees(CLEANING_DISINFECTANT_GROUPS)),
		}
	except Exception as e:
		frappe.log_error(str(e), "fetchBucketCleaningFormData")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def submitBucketCleaningLog():
	# Body: { data: { buckets_cleaned,
	#                 detergent_used, qty_of_detergent, volume_of_solution_detergent,
	#                 disinfectant_used, qty_of_disinfectant, volume_of_solution_disinfectant,
	#                 remarks } }
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")

		def num(v):
			try:
				return float(v)
			except Exception:
				return 0

		buckets = int(num(data.get("buckets_cleaned")))
		if buckets <= 0:
			frappe.throw("buckets_cleaned must be greater than zero")

		doc = frappe.new_doc("Bucket Cleaning Log")
		doc.buckets_cleaned = buckets
		doc.detergent_used = data.get("detergent_used") or ""
		doc.qty_of_detergent = num(data.get("qty_of_detergent"))
		doc.volume_of_solution_detergent = num(data.get("volume_of_solution_detergent"))
		doc.disinfectant_used = data.get("disinfectant_used") or ""
		doc.qty_of_disinfectant = num(data.get("qty_of_disinfectant"))
		doc.volume_of_solution_disinfectant = num(data.get("volume_of_solution_disinfectant"))
		doc.remarks = data.get("remarks") or ""

		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Bucket cleaning log " + doc.name + " saved",
		}
	except Exception as e:
		frappe.log_error("submitBucketCleaningLog error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# Packhouse Product Temperature Log (mobile)
# ─────────────────────────────────────────────────────────────────────────────
# One "Temperature Log Entry" per date + customer, holding a reading row per
# control point. Each row carries up to five box temperatures, and every
# temperature recorded must come with a photo of the probe.

# The control points this log covers, in the order the app shows them.
PRODUCT_TEMPERATURE_CONTROL_POINTS = ["Loading", "Precooling", "Staging"]

# box_1..box_5 / photo_1..photo_5 on "Temperature Inspection Reading Item".
PRODUCT_TEMPERATURE_BOXES = 5


@frappe.whitelist()
def fetchProductTemperatureFormData():
	# Pickers for the Product Temperature screen: control points + customers.
	try:
		# Only surface the control points that actually exist as QC Control
		# Point records — the child field is a Link, so a missing one would
		# fail on insert.
		existing = set(frappe.get_all("QC Control Point", pluck="name", limit_page_length=0))
		control_points = [cp for cp in PRODUCT_TEMPERATURE_CONTROL_POINTS if cp in existing]

		customers = frappe.get_all(
			"Customer",
			fields=["name", "customer_name"],
			order_by="customer_name asc",
			limit_page_length=0,
		)

		frappe.response["message"] = {
			"success": True,
			"control_points": control_points,
			"customers": [
				{"name": c.get("name"), "customer_name": c.get("customer_name") or c.get("name")}
				for c in customers
			],
			"boxes": PRODUCT_TEMPERATURE_BOXES,
		}
	except Exception as e:
		frappe.log_error(str(e), "fetchProductTemperatureFormData")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def submitProductTemperatureLog():
	# Body: { data: { date, customer, readings: [
	#           { control_point, boxes: [{ temp, photo }, ...] } ] } }
	# Photos are URLs returned by /api/method/upload_file (already on disk).
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")

		readings = data.get("readings") or []
		if isinstance(readings, str):
			readings = frappe.parse_json(readings)

		def num(v):
			try:
				return float(v)
			except Exception:
				return None

		# Validate everything before inserting, so a bad row can't leave a
		# half-filled log behind.
		cleaned = []
		for r in readings:
			if not isinstance(r, dict):
				continue
			cp = (r.get("control_point") or "").strip()
			if cp not in PRODUCT_TEMPERATURE_CONTROL_POINTS:
				frappe.throw("unknown control point: " + (cp or "(blank)"))
			boxes = r.get("boxes") or []
			if isinstance(boxes, str):
				boxes = frappe.parse_json(boxes)

			filled = []
			for idx, b in enumerate(boxes[:PRODUCT_TEMPERATURE_BOXES], start=1):
				if not isinstance(b, dict):
					continue
				temp = num(b.get("temp"))
				photo = (b.get("photo") or "").strip()
				if temp is None and not photo:
					continue
				if temp is None:
					frappe.throw("{0} box {1}: photo without a temperature".format(cp, idx))
				if not photo:
					frappe.throw("{0} box {1}: a photo is required".format(cp, idx))
				filled.append((idx, temp, photo))

			if filled:
				cleaned.append((cp, filled))

		if not cleaned:
			frappe.throw("record at least one box temperature")

		log_date = data.get("date") or frappe.utils.nowdate()
		customer = data.get("customer") or ""

		# The app submits one control point at a time, but the doctype groups
		# readings under a date + customer. Reuse that day's log if it exists so
		# Loading / Precooling / Staging land as rows on one sheet, and replace
		# a control point's row when it is recorded again.
		existing = frappe.db.get_value(
			"Temperature Log Entry",
			{"date": log_date, "customer": customer},
			"name",
		)
		if existing:
			doc = frappe.get_doc("Temperature Log Entry", existing)
		else:
			doc = frappe.new_doc("Temperature Log Entry")
			doc.date = log_date
			doc.customer = customer

		photos = []
		for cp, filled in cleaned:
			doc.readings = [r for r in doc.readings if r.control_point != cp]
			row = doc.append("readings", {})
			row.control_point = cp
			for idx, temp, photo in filled:
				setattr(row, "box_{0}".format(idx), temp)
				setattr(row, "photo_{0}".format(idx), photo)
				photos.append(photo)

		# Keep the sheet reading in control-point order even when a row was
		# replaced, since replacing appends it to the end.
		order = {cp: i for i, cp in enumerate(PRODUCT_TEMPERATURE_CONTROL_POINTS)}
		doc.readings.sort(key=lambda r: order.get(r.control_point, len(order)))
		for i, row in enumerate(doc.readings, start=1):
			row.idx = i

		if existing:
			doc.save(ignore_permissions=True)
		else:
			doc.insert(ignore_permissions=True)

		# Files uploaded via /api/method/upload_file have no parent — adopt them
		# so they show in the Attachments sidebar alongside the log.
		for url in photos:
			try:
				file_name = frappe.db.get_value("File", {"file_url": url}, "name")
				if file_name:
					f = frappe.get_doc("File", file_name)
					f.attached_to_doctype = "Temperature Log Entry"
					f.attached_to_name = doc.name
					f.save(ignore_permissions=True)
			except Exception:
				# The URL on the row is what matters — don't fail the submit
				# just because the File link couldn't be repointed.
				pass

		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"appended": bool(existing),
			"message": "{0} {1} {2}".format(
				", ".join(cp for cp, _ in cleaned),
				"added to log" if existing else "saved as log",
				doc.name,
			),
		}
	except Exception as e:
		frappe.log_error("submitProductTemperatureLog error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# Freight Dispatch Log (mobile)
# ─────────────────────────────────────────────────────────────────────────────
# A trip the driver fills in over hours, one stage at a time:
#   Depart farm  -> status "In Transit"  (vehicle, truck temp, docket photo)
#   Arrive agent -> status "At Agent"    (+ time taken from farm)
#   Offload      -> one row per customer (time stamped server-side)
#   Depart agent -> status "Completed"   (+ freight dwell time)
# The driver's own open trip is resumed on launch, so a backgrounded or
# restarted app never loses a trip in progress.

FREIGHT_OPEN_STATUSES = ["In Transit", "At Agent"]

# Only recorders may touch a dispatch log. The app hides the feature from
# everyone else, but that is presentation — this is the actual gate.
FREIGHT_DISPATCH_ROLE = "Freight Dispatch Recorder"


def _require_freight_role():
	roles = frappe.get_roles()
	if FREIGHT_DISPATCH_ROLE not in roles and "Administrator" not in roles:
		frappe.throw(
			"you need the {0} role to use freight dispatch".format(FREIGHT_DISPATCH_ROLE),
			frappe.PermissionError,
		)


def _freight_now_time():
	# nowtime() carries microseconds, which a Time field keeps and which then
	# breaks the strptime("%H:%M:%S") in FreightDispatchLog.validate(). Seconds
	# are all this log needs.
	return frappe.utils.nowtime().split(".")[0]


def _freight_time_str(value):
	# A stored Time reads back as a timedelta, which stringifies without a
	# leading zero ("6:15:00") — pad it so the app always gets HH:MM:SS.
	if not value:
		return ""
	parts = frappe.utils.format_timedelta(value).split(".")[0].split(":")
	return ":".join(p.zfill(2) for p in parts)


def _freight_trip_state(doc):
	# The shape the app renders a trip from.
	return {
		"name": doc.name,
		"status": doc.status,
		"vehicle": doc.vehicle,
		"truck_temperature": doc.truck_temperature,
		"freight_agent": doc.freight_agent,
		"drop_off_points": [r.delivery_point for r in doc.drop_off_points if r.delivery_point],
		"docket_photo": doc.docket_photo,
		"farm_departure_date": str(doc.farm_departure_date or ""),
		"farm_departure_time": _freight_time_str(doc.farm_departure_time),
		"freight_arrival_date": str(doc.freight_arrival_date or ""),
		"freight_arrival_time": _freight_time_str(doc.freight_arrival_time),
		"departure_time": _freight_time_str(doc.departure_time),
		"freight_dwell_time": doc.freight_dwell_time or "",
		"time_taken_from_farm": doc.time_taken_from_farm or "",
		"offloads": [
			{
				"delivery_point": r.delivery_point,
				"customer": r.customer,
				"start_offloading": _freight_time_str(r.start_offloading),
				"boxes_delivered": r.boxes_delivered or 0,
				"max_temperature": r.max_temperature or 0,
			}
			for r in doc.offloads
		],
	}


def _open_freight_trip():
	# This driver's own trip, not somebody else's.
	name = frappe.db.get_value(
		"Freight Dispatch Log",
		{"owner": frappe.session.user, "status": ["in", FREIGHT_OPEN_STATUSES]},
		"name",
		order_by="creation desc",
	)
	return frappe.get_doc("Freight Dispatch Log", name) if name else None


def _require_open_trip(trip_name, expected_status):
	doc = frappe.get_doc("Freight Dispatch Log", trip_name)
	if doc.owner != frappe.session.user:
		frappe.throw("this trip belongs to another driver")
	if doc.status != expected_status:
		frappe.throw("trip is {0}, expected {1}".format(doc.status, expected_status))
	return doc


@frappe.whitelist()
def fetchFreightDispatchFormData():
	# Pickers plus the driver's open trip, so the app resumes at the right stage.
	try:
		_require_freight_role()
		vehicles = frappe.get_all(
			"Vehicle",
			fields=["name", "license_plate", "make", "model"],
			order_by="license_plate asc",
			limit_page_length=0,
		)
		delivery_points = frappe.get_all(
			"Delivery Point", fields=["name"], order_by="name asc", limit_page_length=0
		)
		customers = frappe.get_all(
			"Customer",
			fields=["name", "customer_name"],
			order_by="customer_name asc",
			limit_page_length=0,
		)

		open_trip = _open_freight_trip()

		frappe.response["message"] = {
			"success": True,
			"vehicles": [
				{
					"name": v.get("name"),
					"license_plate": v.get("license_plate") or v.get("name"),
					"description": " ".join(
						x for x in [v.get("make"), v.get("model")] if x and x != "Unknown"
					),
				}
				for v in vehicles
			],
			"delivery_points": [p.get("name") for p in delivery_points],
			"customers": [
				{"name": c.get("name"), "customer_name": c.get("customer_name") or c.get("name")}
				for c in customers
			],
			"trip": _freight_trip_state(open_trip) if open_trip else None,
		}
	except Exception as e:
		frappe.log_error(str(e), "fetchFreightDispatchFormData")
		frappe.response["message"] = {"success": False, "error": str(e)}


@frappe.whitelist()
def startFreightDispatch():
	# Body: { data: { vehicle, truck_temperature, freight_agent, docket_photo } }
	# Stamps the farm departure server-side — the driver taps, the clock is ours.
	try:
		_require_freight_role()
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")
		if not data.get("vehicle"):
			frappe.throw("vehicle is required")
		if not data.get("docket_photo"):
			frappe.throw("a docket photo is required")

		points = data.get("drop_off_points") or []
		if isinstance(points, str):
			points = frappe.parse_json(points)
		# De-duplicate but keep the order the driver picked them in.
		picked = []
		for pt in points:
			pt = (pt or "").strip()
			if pt and pt not in picked:
				if not frappe.db.exists("Delivery Point", pt):
					frappe.throw("unknown drop off point: " + pt)
				picked.append(pt)
		if not picked:
			frappe.throw("pick at least one drop off point")

		if _open_freight_trip():
			frappe.throw("you already have a trip in progress")

		def num(v):
			try:
				return float(v)
			except Exception:
				return 0

		doc = frappe.new_doc("Freight Dispatch Log")
		doc.status = "In Transit"
		doc.vehicle = data.get("vehicle")
		doc.truck_temperature = num(data.get("truck_temperature"))
		# freight_agent stays the first point picked, so the existing reports
		# and the dwell-time logic keep working off a single value.
		doc.freight_agent = picked[0]
		for pt in picked:
			doc.append("drop_off_points", {"delivery_point": pt})
		doc.docket_photo = data.get("docket_photo")
		doc.farm_departure_date = frappe.utils.nowdate()
		doc.farm_departure_time = _freight_now_time()
		doc.insert(ignore_permissions=True)

		# Adopt the floating upload so it shows in the Attachments sidebar.
		try:
			file_name = frappe.db.get_value("File", {"file_url": doc.docket_photo}, "name")
			if file_name:
				f = frappe.get_doc("File", file_name)
				f.attached_to_doctype = "Freight Dispatch Log"
				f.attached_to_name = doc.name
				f.save(ignore_permissions=True)
		except Exception:
			pass

		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Departed farm — trip {0} via {1}".format(doc.name, ", ".join(picked)),
			"trip": _freight_trip_state(doc),
		}
	except Exception as e:
		frappe.log_error("startFreightDispatch error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def arriveAtFreightAgent():
	# Body: { data: { trip } }
	try:
		_require_freight_role()
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not (data and data.get("trip")):
			frappe.throw("trip is required")

		doc = _require_open_trip(data.get("trip"), "In Transit")
		doc.freight_arrival_date = frappe.utils.nowdate()
		doc.freight_arrival_time = _freight_now_time()
		# time_taken_from_farm is filled by the doctype's own validate().
		doc.status = "At Agent"
		doc.save(ignore_permissions=True)
		frappe.db.commit()

		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Arrived at " + (doc.freight_agent or "agent"),
			"trip": _freight_trip_state(doc),
		}
	except Exception as e:
		frappe.log_error("arriveAtFreightAgent error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def recordFreightOffload():
	# Body: { data: { trip, customer, boxes_delivered, max_temperature } }
	try:
		_require_freight_role()
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not (data and data.get("trip")):
			frappe.throw("trip is required")
		if not data.get("customer"):
			frappe.throw("customer is required")
		if not data.get("delivery_point"):
			frappe.throw("drop off point is required")

		def num(v):
			try:
				return float(v)
			except Exception:
				return 0

		boxes = int(num(data.get("boxes_delivered")))
		if boxes <= 0:
			frappe.throw("boxes delivered must be greater than zero")

		doc = _require_open_trip(data.get("trip"), "At Agent")

		# An offload can only happen at a point this trip is actually serving.
		point = data.get("delivery_point")
		on_trip = [r.delivery_point for r in doc.drop_off_points]
		if point not in on_trip:
			frappe.throw("{0} is not a drop off point on this trip".format(point))

		row = doc.append("offloads", {})
		row.delivery_point = point
		row.customer = data.get("customer")
		# The offload time is the moment the driver tapped, taken from the
		# server clock rather than the handset's.
		row.start_offloading = _freight_now_time()
		row.boxes_delivered = boxes
		row.max_temperature = num(data.get("max_temperature"))
		doc.save(ignore_permissions=True)
		frappe.db.commit()

		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Offloaded {0} boxes for {1} at {2}".format(boxes, row.customer, point),
			"trip": _freight_trip_state(doc),
		}
	except Exception as e:
		frappe.log_error("recordFreightOffload error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist()
def departFreightAgent():
	# Body: { data: { trip } } — closes the trip.
	try:
		_require_freight_role()
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not (data and data.get("trip")):
			frappe.throw("trip is required")

		doc = _require_open_trip(data.get("trip"), "At Agent")
		if not doc.offloads:
			frappe.throw("record at least one offload before departing")

		doc.departure_time = _freight_now_time()
		# freight_dwell_time is filled by the doctype's own validate().
		doc.status = "Completed"
		doc.save(ignore_permissions=True)
		frappe.db.commit()

		frappe.response["message"] = {
			"status": "success",
			"name": doc.name,
			"message": "Trip " + doc.name + " completed",
			"trip": None,
		}
	except Exception as e:
		frappe.log_error("departFreightAgent error", str(e))
		frappe.response["message"] = {"status": "error", "message": str(e)}


def _coldroom_rejects_since(bucket_id, posting_date, posting_time):
	"""Sum of Coldroom/Quarantine reject stems for a bucket at/after a receiving datetime."""
	rej = frappe.db.sql(
		"""
        SELECT COALESCE(SUM(md.qty), 0)
        FROM `tabStock Entry` m
        INNER JOIN `tabStock Entry Detail` md ON md.parent = m.name
        WHERE m.custom_bucket_id = %s
          AND m.stock_entry_type IN ('Coldroom Rejects', 'Quarantine Rejects')
          AND m.docstatus = 1
          AND TIMESTAMP(m.posting_date, SUBSTRING(m.posting_time, 1, 8))
              >= TIMESTAMP(%s, SUBSTRING(%s, 1, 8))
        """,
		(bucket_id, posting_date, str(posting_time or "00:00:00")),
	)
	return (rej[0][0] if rej else 0) or 0


@frappe.whitelist()
def fetchColdroomBucket():
	"""Scan a bucket in the coldroom -> farm/greenhouse/variety + true available stems.

	available = current-cycle receiving qty minus rejects (Coldroom/Quarantine) recorded
	on/after that receiving, so reused buckets reset each cycle.
	"""
	bucket_id = (frappe.form_dict.get("bucket_id") or "").strip()
	if not bucket_id:
		return {"status": "error", "message": "bucket_id is required."}

	recv = frappe.db.sql(
		"""
        SELECT m.name, m.posting_date, m.posting_time, m.farm, m.company,
               m.custom_greenhouse AS greenhouse,
               md.item_code AS variety, md.qty AS qty, md.t_warehouse AS t_warehouse
        FROM `tabStock Entry` m
        INNER JOIN `tabStock Entry Detail` md ON md.parent = m.name
        WHERE m.custom_bucket_id = %s
          AND m.stock_entry_type IN ('Receiving', 'Late Receipt')
          AND m.docstatus = 1
        ORDER BY m.posting_date DESC, m.posting_time DESC, m.creation DESC
        LIMIT 1
        """,
		(bucket_id,),
		as_dict=True,
	)
	if not recv:
		return {"status": "error", "message": "No Receiving entry found for bucket {0}.".format(bucket_id)}

	e = recv[0]
	received_qty = int(e.get("qty") or 0)
	rejected_so_far = int(_coldroom_rejects_since(bucket_id, e.get("posting_date"), e.get("posting_time")))
	available = max(0, received_qty - rejected_so_far)

	shelf = frappe.db.sql(
		"""
        SELECT si.warehouse, si.parent AS shelf
        FROM `tabShelf Item` si
        WHERE si.bucket_id = %s
        ORDER BY si.date_added DESC LIMIT 1
        """,
		(bucket_id,),
		as_dict=True,
	)

	farm = e.get("farm") or ""
	greenhouse = e.get("greenhouse") or ""
	if not farm and greenhouse:
		farm = greenhouse.split()[0]

	if shelf:
		is_shelved = 1
		source_warehouse = shelf[0].get("warehouse") or e.get("t_warehouse") or ""
	else:
		is_shelved = 0
		source_warehouse = e.get("t_warehouse") or ""

	return {
		"status": "success",
		"bucket_id": bucket_id,
		"farm": farm,
		"greenhouse": greenhouse,
		"variety": e.get("variety") or "",
		"company": e.get("company") or "",
		"stems_received": received_qty,
		"rejected_so_far": rejected_so_far,
		"available_stems": available,
		"is_shelved": is_shelved,
		"shelf": shelf[0].get("shelf") if shelf else "",
		"source_warehouse": source_warehouse,
		"receiving_entry": e.get("name"),
	}


@frappe.whitelist()
def saveColdroomReject():
	"""Coldroom QC reject: Quality Reporting (control point Coldroom) + Coldroom Rejects
	stock entry (Material Transfer -> Rejects - KR), reducing on-shelf/allocation qty when
	the bucket is already shelved. Over-rejection is blocked."""
	data = frappe.form_dict
	bucket_id = (data.get("bucket_id") or "").strip()
	failures = data.get("failures")
	if isinstance(failures, str):
		failures = frappe.parse_json(failures or "[]")
	if not isinstance(failures, list):
		failures = []

	whole_bucket = frappe.utils.cint(data.get("whole_bucket"))

	if not bucket_id:
		return {"status": "error", "message": "bucket_id is required."}

	info = fetchColdroomBucket()
	if info.get("status") != "success":
		return info

	available = info["available_stems"]
	if whole_bucket:
		reasons = [(f.get("reason") or "").strip() for f in failures if (f.get("reason") or "").strip()]
		if len(reasons) != 1:
			return {"status": "error", "message": "Pick one reason to reject the whole bucket."}
		if available <= 0:
			return {"status": "error", "message": "Bucket {0} has no stems left to reject.".format(bucket_id)}
		failures = [{"reason": reasons[0], "stems": available}]
	variety = info["variety"]
	farm = info["farm"]
	greenhouse = info["greenhouse"]
	company = info.get("company") or "Karen Roses"
	source_warehouse = info["source_warehouse"]
	is_shelved = info["is_shelved"]

	total_rejected = 0
	clean = []
	for f in failures:
		reason = (f.get("reason") or "").strip()
		try:
			stems = int(f.get("stems") or 0)
		except ValueError, TypeError:
			stems = 0
		if reason and stems > 0:
			if not frappe.db.exists("QC Parameters", reason):
				return {"status": "error", "message": "Unknown quality parameter: {0}.".format(reason)}
			clean.append({"reason": reason, "stems": stems})
			total_rejected += stems

	if total_rejected <= 0:
		return {"status": "error", "message": "Enter at least one reason with stems greater than 0."}
	if total_rejected > available:
		return {
			"status": "error",
			"message": "Cannot reject {0} stems; only {1} available in bucket {2}.".format(
				total_rejected, available, bucket_id
			),
		}

	try:
		qr_prefix = "Coldroom-{0}-".format(farm or "NA")
		# the highest number so far: names are zero-padded, so the longest then greatest is the last one
		existing = frappe.db.sql(
			"""SELECT name FROM `tabQuality Reporting` WHERE name LIKE %s
			ORDER BY LENGTH(name) DESC, name DESC LIMIT 1""",
			(qr_prefix + "%",),
			as_dict=True,
		)
		maxn = 0
		for row in existing:
			try:
				n = int(row["name"][len(qr_prefix) :])
			except ValueError, TypeError:
				n = 0
			maxn = max(maxn, n)
		qr_seq = maxn + 1
		qr_name = qr_prefix + str(qr_seq).zfill(4)
		while frappe.db.exists("Quality Reporting", qr_name):
			qr_seq += 1
			qr_name = qr_prefix + str(qr_seq).zfill(4)

		qr = frappe.get_doc(
			{
				"doctype": "Quality Reporting",
				"control_point": "Coldroom",
				"control_area": "Coldroom",
				"farm": farm or None,
				"ghouse": greenhouse,
				"variety": variety or None,
				"stems_received": info["stems_received"],
				"stems_checked": available,
				"stems_rejected": total_rejected,
				"quality_parameters": [
					{"parameter_name": c["reason"], "action": "Reject", "count": c["stems"]} for c in clean
				],
			}
		)
		qr.name = qr_name
		qr.flags.name_set = True
		qr.insert(ignore_permissions=True)

		# the type is set up by hand on live; a site without it gets it here (as live: a Material Transfer)
		if not frappe.db.exists("Stock Entry Type", "Coldroom Rejects"):
			frappe.get_doc(
				{"doctype": "Stock Entry Type", "name": "Coldroom Rejects", "purpose": "Material Transfer"}
			).insert(ignore_permissions=True)

		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Coldroom Rejects",
				"purpose": "Material Transfer",
				"company": company,
				"custom_bucket_id": bucket_id,
				"farm": farm or None,
				"custom_greenhouse": greenhouse,
				"items": [
					{
						"item_code": variety,
						"qty": total_rejected,
						"uom": "Stems",
						"stock_uom": "Stems",
						"conversion_factor": 1.0,
						"s_warehouse": source_warehouse,
						"t_warehouse": "Rejects - KR",
						"basic_rate": 0.0,
						"allow_zero_valuation_rate": 1,
						# the cold store's own cost centre (Post Harvest), as every reject on live carries
						"cost_center": frappe.db.get_value(
							"Warehouse", source_warehouse, "custom_cost_center"
						)
						or None,
					}
				],
			}
		)
		se.insert(ignore_permissions=True)
		se.submit()

		if whole_bucket:
			# kept on its pick lists, marked rejected: the issuer replaces it (no shelf to look on)
			_mark_rejected_on_pick_lists(bucket_id, _receiving_creation(info))

		shelf_new_qty = None
		if is_shelved:
			shelf = frappe.db.sql(
				"SELECT si.parent AS shelf FROM `tabShelf Item` si"
				" WHERE si.bucket_id = %s ORDER BY si.date_added DESC LIMIT 1",
				(bucket_id,),
				as_dict=True,
			)
			if shelf and whole_bucket:
				_take_rejected_bucket_off_shelves(bucket_id, since=_receiving_creation(info))
				shelf_new_qty = 0
			elif shelf:
				shelf_doc = frappe.get_doc("Shelf", shelf[0]["shelf"])
				for it in shelf_doc.items:
					if (it.bucket_id or "").upper() == bucket_id.upper():
						it.stem_qty = max(0, int(it.stem_qty or 0) - total_rejected)
						shelf_new_qty = it.stem_qty
				shelf_doc.save(ignore_permissions=True)

			bas = frappe.db.sql(
				"SELECT name FROM `tabBucket Allocation Status` WHERE bucket_id = %s",
				(bucket_id,),
				as_dict=True,
			)
			for b in bas:
				bas_doc = frappe.get_doc("Bucket Allocation Status", b["name"])
				bas_doc.total_quantity = max(0, (bas_doc.total_quantity or 0) - total_rejected)
				bas_doc.available_quantity = max(0, (bas_doc.available_quantity or 0) - total_rejected)
				bas_doc.save(ignore_permissions=True)

		frappe.db.commit()
		return {
			"status": "success",
			"quality_reporting": qr.name,
			"stock_entry": se.name,
			"bucket_id": bucket_id,
			"variety": variety,
			"total_rejected": total_rejected,
			"available_before": available,
			"available_after": available - total_rejected,
			"is_shelved": is_shelved,
			"shelf_new_qty": shelf_new_qty,
			"source_warehouse": source_warehouse,
			"whole_bucket": whole_bucket,
			"message": (
				"Bucket {0} rejected: all {1} stems ({2}).".format(bucket_id, total_rejected, qr.name)
				if whole_bucket
				else "Rejected {0} stems ({1}).".format(total_rejected, qr.name)
			),
		}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "saveColdroomReject Error")
		return {"status": "error", "message": str(e)}


def _receiving_creation(info):
	"""When the bucket's current fill was received (its stems in hand): older records are another fill's."""
	name = info.get("receiving_entry")
	return frappe.db.get_value("Stock Entry", name, "creation") if name else None


def _mark_rejected_on_pick_lists(bucket_id, since=None):
	"""A wholly rejected bucket stays on the pick lists it is on, marked rejected and not found: the app shows
	REJECTED with Replace, and the replacement needs no shelf scan (the row carries the shelf it was on)."""
	has_rejected = frappe.get_meta("Pick List Item").has_field("rejected")
	cond = " AND creation >= %(since)s" if since else ""
	rows = frappe.db.sql(
		"""SELECT name, shelf FROM `tabPick List Item`
		WHERE bucket = %(b)s AND parenttype = 'Order Pick List' AND IFNULL(issued, 0) = 0
		  AND IFNULL(not_found, 0) = 0 AND parent NOT LIKE %(rel)s"""
		+ cond,
		{"b": bucket_id, "rel": "%~released", "since": since},
		as_dict=True,
	)
	now, user = frappe.utils.now(), frappe.session.user
	for r in rows:
		values = {
			"not_found": 1,
			"not_found_at": now,
			"not_found_by": user,
			"report_shelf": r.shelf or "",
			"awaiting_transfer": 0,
			"loaded_in_trolley": 0,
			"trolley_id": "",
		}
		if has_rejected:
			values["rejected"] = 1
		frappe.db.set_value("Pick List Item", r.name, values)
	return [r.name for r in rows]


def _take_rejected_bucket_off_shelves(bucket_id, since=None):
	"""A wholly rejected bucket has nothing left to shelve: take its rows off every shelf, and close every open
	Shelving Log of its current fill (made since `since`) as "Discarded" -- a log left open by an earlier move too."""
	rows = frappe.db.sql(
		"SELECT name, parent FROM `tabShelf Item` WHERE bucket_id = %s",
		(bucket_id,),
		as_dict=True,
	)
	for r in rows:
		# bucket_id first: the log is indexed on it, a lookup by shelf_item alone reads the whole log
		log = frappe.db.get_value(
			"Shelving Log", {"bucket_id": bucket_id, "shelf_item": r.name, "reason": "Shelved"}, "name"
		)
		if log:
			frappe.db.set_value(
				"Shelving Log",
				log,
				{"reason": "Discarded", "removed_on": frappe.utils.now_datetime()},
				update_modified=False,
			)
		frappe.delete_doc("Shelf Item", r.name, force=1, ignore_permissions=True)
		frappe.db.set_value("Shelf", r.parent, "modified", frappe.utils.now())
	cond = " AND creation >= %(since)s" if since else ""
	for log in frappe.db.sql_list(
		"""SELECT name FROM `tabShelving Log` WHERE bucket_id = %(b)s AND reason = 'Shelved'
		AND removed_on IS NULL"""
		+ cond,
		{"b": bucket_id, "since": since},
	):
		frappe.db.set_value(
			"Shelving Log",
			log,
			{"reason": "Discarded", "removed_on": frappe.utils.now_datetime()},
			update_modified=False,
		)


COLDROOM_PARAM_CATEGORY_ORDER = [
	"Pests",
	"Diseases",
	"Physical Damage",
	"Ageing",
	"Cut Stage & Sizing",
	"Handling & Traceability",
	"Other",
]


def _categorize_coldroom_param(name):
	"""Bucket a QC Parameter into a Coldroom QC category (keyword-based)."""
	n = (name or "").lower()
	if any(
		k in n
		for k in [
			"de-suck",
			"desuck",
			"sucker",
			"defoliation",
			"traceab",
			"residue",
			"bucket rate",
			"variety",
		]
	):
		return "Handling & Traceability"
	if any(
		k in n
		for k in [
			"thrips",
			"aphid",
			"mite",
			"fcm",
			"helicoverpa",
			"spodoptera",
			"mealy",
			"white fl",
			"whitefl",
			"slug",
			"miner",
		]
	):
		return "Pests"
	if any(k in n for k in ["botrytis", "black spot", "mildew", "downy", "powdery", "rust", "rot"]):
		return "Diseases"
	if any(k in n for k in ["droop", "chlorosis", "blackening", "limp", "wither", "aging", "ageing"]):
		return "Ageing"
	if any(
		k in n
		for k in [
			"broken",
			"bruise",
			"bull head",
			"crooked",
			"hook",
			"pelican",
			"plucking",
			"scorch",
			"sunburn",
		]
	):
		return "Physical Damage"
	if any(k in n for k in ["cut stage", "fine stem", "short stem", "weak stem", "length", "sizing", "bud"]):
		return "Cut Stage & Sizing"
	return "Other"


@frappe.whitelist()
def fetchColdroomParameters():
	"""QC Parameters (same set Intake uses) grouped into clean categories for the
	Coldroom QC reason picker. Keyword-based so new parameters auto-bucket."""
	rows = frappe.get_all("QC Parameters", fields=["name"], order_by="name asc", limit_page_length=0)
	params = [
		{"name": r["name"], "label": r["name"], "category": _categorize_coldroom_param(r["name"])}
		for r in rows
	]
	return {
		"status": "success",
		"parameters": params,
		"categories": [{"name": c} for c in COLDROOM_PARAM_CATEGORY_ORDER],
	}


# ============================================================================
# BUCKET TRANSFERS — remote farm -> sales farm (ported from kaitet-group live,
# 2026-09-25; verbatim copies of the live scripts are in kaitet_group_scripts/).
# v16 renamed the v15 custom_* pick-row fields (custom_bucket -> bucket,
# custom_awaiting_transfer -> awaiting_transfer, …) and fills source_warehouse
# instead of warehouse on pick rows; the ports below use the v16 names.
# ============================================================================


@frappe.whitelist()
def getDriverBucketLogistics():
	# Frappe Server Script (Type: API), api_method = getDriverBucketLogistics
	# Driver Bucket Logistics — per (source farm, order) transfer summary for a
	# delivery date. Powers the app's driver screen: farms list + per-order status
	# and "% loaded in trolley". Source farm = first word of the source warehouse.
	# v16: a row counts as a transfer while it is awaiting, in a trolley, in transit
	# or shelved — v15 only looked at awaiting/shelved, but its own saveTrolleyData
	# clears awaiting_transfer, so trolley-loaded buckets dropped out of the screen.
	fd = frappe.form_dict
	delivery_date = fd.get("delivery_date") or frappe.utils.today()
	FARM_EXPR = "SUBSTRING_INDEX(COALESCE(NULLIF(pli.origin_warehouse,''), NULLIF(pli.source_warehouse,''), pli.warehouse), ' ', 1)"
	TRANSFER = (
		"(pli.awaiting_transfer = 1 OR pli.loaded_in_trolley = 1 OR pli.in_transit = 1 OR pli.shelved = 1)"
	)

	rows = frappe.db.sql(
		"""
        SELECT
            """
		+ FARM_EXPR
		+ """  AS farm,
            opl.name               AS opl,
            opl.order_name         AS order_name,
            so.customer            AS customer,
            so.delivery_date       AS delivery_date,
            COUNT(*)               AS total,
            SUM(pli.loaded_in_trolley = 1 OR pli.in_transit = 1 OR pli.shelved = 1) AS loaded,
            SUM(pli.loaded_in_trolley = 1) AS trolley,
            SUM(pli.awaiting_transfer = 1) AS awaiting,
            SUM(pli.in_transit = 1)        AS transit,
            SUM(pli.shelved = 1)           AS shelved,
            SUM(pli.custom_ready_for_packing = 1) AS ready,
            SUM(pli.issued = 1)            AS issued
        FROM `tabPick List Item` pli
        JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
        LEFT JOIN `tabSales Order` so ON so.name = opl.sales_order
        WHERE opl.docstatus < 2 AND pli.parenttype = 'Order Pick List'
          AND so.delivery_date = %(d)s AND """
		+ TRANSFER
		+ """
        GROUP BY """
		+ FARM_EXPR
		+ """, opl.name
        ORDER BY 1, opl.order_name
    """,
		{"d": delivery_date},
		as_dict=True,
	)

	for r in rows:
		for k in ["total", "loaded", "trolley", "awaiting", "transit", "shelved", "ready", "issued"]:
			r[k] = int(r.get(k) or 0)

	frappe.response["message"] = {"delivery_date": str(delivery_date), "rows": rows}


@frappe.whitelist()
def fixTransferShelvedOpls():
	# Frappe Server Script (Type: API), api_method = fixTransferShelvedOpls
	# One-off / maintenance: for OPL rows whose bucket is SHELVED but still carries
	# stale transfer flags (awaiting_transfer / in_transit / loaded_in_trolley),
	# clear those flags, then submit any draft OPL whose transfer buckets are all
	# shelved. Idempotent. Payload: { "data": { "opl": "<name>" } } — omit "opl" to
	# sweep every affected draft OPL.
	# v16: submits through the central readiness check (sales_allocation.
	# _try_submit_opl_if_complete) instead of a bare doc.submit(), so an OPL whose
	# buckets are shelved but whose lines aren't fully allocated stays in draft —
	# the same gate shelveBucket uses.
	from upande_packhouse.upande_packhouse.page.sales_allocation.sales_allocation import (
		_try_submit_opl_if_complete,
	)

	frappe.response["message"] = {"status": "error"}
	try:
		data = frappe.request.get_json(silent=True) if frappe.request else None
		if isinstance(data, dict) and "data" in data:
			data = data.get("data")
		data = data or frappe.form_dict or {}
		opl = data.get("opl")

		if opl:
			names = [opl]
		else:
			rows = frappe.db.sql(
				"""
                SELECT DISTINCT parent FROM `tabPick List Item`
                WHERE parenttype = 'Order Pick List' AND shelved = 1
                  AND (awaiting_transfer = 1 OR in_transit = 1 OR loaded_in_trolley = 1)
                """,
				as_dict=True,
			)
			names = [r.parent for r in rows]

		fixed = []
		submitted = []
		for name in names:
			doc = frappe.get_doc("Order Pick List", name)
			if doc.docstatus != 0:
				continue
			changed = False
			for row in doc.get("table_ytkc") or doc.get("locations") or []:
				is_transfer = (
					(row.in_transit or 0) == 1
					or (row.awaiting_transfer or 0) == 1
					or (row.loaded_in_trolley or 0) == 1
				)
				if is_transfer and (row.shelved or 0) == 1:
					row.in_transit = 0
					row.awaiting_transfer = 0
					row.loaded_in_trolley = 0
					changed = True
			if changed:
				doc.save(ignore_permissions=True)
				fixed.append(name)
			try:
				if _try_submit_opl_if_complete(name):
					submitted.append(name)
			except Exception:
				frappe.log_error("fixTransferShelvedOpls: submit failed", frappe.get_traceback())

		frappe.db.commit()
		frappe.response["message"] = {
			"status": "success",
			"candidates": len(names),
			"fixed": fixed,
			"submitted": submitted,
		}
	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e)}


# ----------------------------------------------------------------------------
# Trip / route / logistics endpoints. The v16 implementations live in
# upande_packhouse (api/transfer_control.py, api/bucket_logistics.py) — these
# are the same endpoints under upande_quality.mobile.api, delegating to that one
# implementation rather than keeping a second copy that would drift.
# Same form_dict in, same frappe.response out.
# ----------------------------------------------------------------------------


@frappe.whitelist()
def saveBucketTrip():
	# api_method = saveBucketTrip -> upande_packhouse.api.transfer_control.saveBucketTrip
	from upande_packhouse.api import transfer_control

	transfer_control.saveBucketTrip()


@frappe.whitelist()
def deleteBucketTrip():
	# api_method = deleteBucketTrip -> upande_packhouse.api.transfer_control.deleteBucketTrip
	from upande_packhouse.api import transfer_control

	transfer_control.deleteBucketTrip()


@frappe.whitelist()
def dispatchBucketTrip():
	# api_method = dispatchBucketTrip -> upande_packhouse.api.transfer_control.dispatchBucketTrip
	# (also flags the trip's buckets in_transit on the truck)
	from upande_packhouse.api import transfer_control

	transfer_control.dispatchBucketTrip()


@frappe.whitelist()
def receiveBucketTrip():
	# api_method = receiveBucketTrip -> upande_packhouse.api.transfer_control.receiveBucketTrip
	from upande_packhouse.api import transfer_control

	transfer_control.receiveBucketTrip()


@frappe.whitelist()
def saveBucketLogisticsRoute():
	# api_method = saveBucketLogisticsRoute -> upande_packhouse.api.transfer_control.saveBucketLogisticsRoute
	from upande_packhouse.api import transfer_control

	transfer_control.saveBucketLogisticsRoute()


@frappe.whitelist()
def getTransferControlData():
	# api_method = getTransferControlData -> upande_packhouse.api.transfer_control.getTransferControlData
	from upande_packhouse.api import transfer_control

	transfer_control.getTransferControlData()


@frappe.whitelist()
def getTransferScheduleData():
	# api_method = getTransferScheduleData -> upande_packhouse.api.transfer_control.getTransferScheduleData
	from upande_packhouse.api import transfer_control

	transfer_control.getTransferScheduleData()


@frappe.whitelist()
def getBucketLogistics():
	# api_method = getBucketLogistics -> upande_packhouse.api.bucket_logistics.getBucketLogistics
	from upande_packhouse.api import bucket_logistics

	bucket_logistics.getBucketLogistics()


@frappe.whitelist()
def getBucketLogisticsDetail():
	# api_method = getBucketLogisticsDetail -> upande_packhouse.api.bucket_logistics.getBucketLogisticsDetail
	from upande_packhouse.api import bucket_logistics

	bucket_logistics.getBucketLogisticsDetail()


@frappe.whitelist()
def get_vehicle_trips():
	# Frappe Server Script (Type: API), api_method = get_vehicle_trips
	# "Get Vehicle Trips" on kaitet-group live (modified 2026-06-08), ported verbatim.
	# Trips + stops + speed stats reconstructed from a vehicle's GPS fixes.
	try:
		DEG = 3.141592653589793 / 180.0
		EARTH_KM = 6371.0
		EARTH_M = 6371000.0
		STOP_RADIUS_M = 30.0
		STOP_SECS = 10 * 60.0
		MAX_KMH = 140.0
		SPEED_LIMIT = 80.0
		MIN_TRIP_KM = 0.2
		LAT_MIN = -5.0
		LAT_MAX = 5.0
		LNG_MIN = 33.0
		LNG_MAX = 42.0

		vehicle = frappe.form_dict.get("vehicle")
		imei_arg = frappe.form_dict.get("imei")
		from_date = frappe.form_dict.get("from_date")
		to_date = frappe.form_dict.get("to_date")

		# Build filter on the GPS table. Prefer vehicle (it's the link);
		# fall back to imei if only that was supplied.
		flt = {}
		if vehicle:
			flt["vehicle"] = vehicle
		elif imei_arg:
			flt["imei"] = imei_arg

		if not flt:
			frappe.response["message"] = {"error": "vehicle or imei is required"}
		else:
			if from_date and to_date:
				flt["timestamp"] = ["between", [from_date + " 00:00:00", to_date + " 23:59:59"]]
			elif from_date:
				flt["timestamp"] = [">=", from_date + " 00:00:00"]
			elif to_date:
				flt["timestamp"] = ["<=", to_date + " 23:59:59"]

			rows = frappe.get_all(
				"GPS",
				filters=flt,
				fields=["timestamp", "latitude", "longitude", "imei", "vehicle"],
				order_by="timestamp asc",
				limit_page_length=0,
			)

			resolved_imei = imei_arg
			resolved_vehicle = vehicle

			# ---- clean fixes ----
			fixes = []
			for r in rows:
				if not r.timestamp:
					continue
				lat = None
				lng = None
				try:
					lat = float(r.latitude)
					lng = float(r.longitude)
				except TypeError, ValueError:
					lat = None
				if lat is None:
					continue
				if lat < LAT_MIN or lat > LAT_MAX or lng < LNG_MIN or lng > LNG_MAX:
					continue
				if not resolved_imei and r.imei:
					resolved_imei = r.imei
				if not resolved_vehicle and r.vehicle:
					resolved_vehicle = r.vehicle
				fixes.append({"t": str(r.timestamp), "lat": lat, "lng": lng})

			n = len(fixes)

			# ---- per-segment distance + speed (for stats, not stop detection) ----
			idx = 1
			while idx < n:
				a = fixes[idx - 1]
				b = fixes[idx]
				mlat = (a["lat"] + b["lat"]) / 2.0 * DEG
				ct = 1.0
				tot = 1.0
				x2 = mlat * mlat
				cn = 1
				while cn <= 8:
					ct = -ct * x2 / ((2 * cn - 1) * (2 * cn))
					tot += ct
					cn += 1
				dx = (b["lng"] - a["lng"]) * DEG * tot
				dy = (b["lat"] - a["lat"]) * DEG
				dist_km = ((dx * dx + dy * dy) ** 0.5) * EARTH_KM
				dt = 0.0
				try:
					dt = (
						frappe.utils.get_datetime(b["t"]) - frappe.utils.get_datetime(a["t"])
					).total_seconds()
				except Exception:
					dt = 0.0
				kmh = (dist_km / dt * 3600.0) if dt > 0 else 0.0
				b["seg_km"] = dist_km
				b["seg_dt"] = dt
				b["kmh"] = kmh if kmh <= MAX_KMH else 0.0
				idx += 1
			if n > 0:
				fixes[0]["seg_km"] = 0.0
				fixes[0]["seg_dt"] = 0.0
				fixes[0]["kmh"] = 0.0

			# ---- POSITION-BASED stop detection + trip segmentation ----
			trips = []
			stops_all = []
			i = 0
			cur_start_i = None

			while i < n:
				anchor = fixes[i]
				j = i + 1
				while j < n:
					mlat = (anchor["lat"] + fixes[j]["lat"]) / 2.0 * DEG
					ct = 1.0
					tot = 1.0
					x2 = mlat * mlat
					cn = 1
					while cn <= 8:
						ct = -ct * x2 / ((2 * cn - 1) * (2 * cn))
						tot += ct
						cn += 1
					dx = (fixes[j]["lng"] - anchor["lng"]) * DEG * tot
					dy = (fixes[j]["lat"] - anchor["lat"]) * DEG
					d_m = ((dx * dx + dy * dy) ** 0.5) * EARTH_M
					if d_m > STOP_RADIUS_M:
						break
					j += 1
				cluster_secs = 0.0
				if j - 1 > i:
					try:
						cluster_secs = (
							frappe.utils.get_datetime(fixes[j - 1]["t"])
							- frappe.utils.get_datetime(anchor["t"])
						).total_seconds()
					except Exception:
						cluster_secs = 0.0

				if cluster_secs >= STOP_SECS:
					if cur_start_i is not None and i > cur_start_i:
						trips.append({"a": cur_start_i, "b": i})
					stops_all.append(
						{
							"lat": anchor["lat"],
							"lng": anchor["lng"],
							"from": anchor["t"],
							"to": fixes[j - 1]["t"],
							"minutes": round(cluster_secs / 60.0, 1),
						}
					)
					cur_start_i = j
					i = j
				else:
					if cur_start_i is None:
						cur_start_i = i
					i += 1

			if cur_start_i is not None and (n - 1) > cur_start_i:
				trips.append({"a": cur_start_i, "b": n - 1})

			# ---- build trip summaries ----
			out_trips = []
			total_km = 0.0
			total_stops = len(stops_all)
			trip_no = 0
			ti = 0
			while ti < len(trips):
				seg = trips[ti]
				a = seg["a"]
				b = seg["b"]
				dist_km = 0.0
				max_kmh = 0.0
				speed_sum = 0.0
				speed_n = 0
				move_secs = 0.0
				idle_secs = 0.0
				speeding = 0
				path = []
				path.append([fixes[a]["lat"], fixes[a]["lng"], 0.0])
				k = a + 1
				while k <= b:
					f = fixes[k]
					dist_km += f["seg_km"]
					kmh = f["kmh"]
					if kmh >= 3.0:
						move_secs += f["seg_dt"]
						speed_sum += kmh
						speed_n += 1
						if kmh > max_kmh:
							max_kmh = kmh
						if kmh > SPEED_LIMIT:
							speeding += 1
					else:
						idle_secs += f["seg_dt"]
					path.append([f["lat"], f["lng"], round(kmh, 1)])
					k += 1

				if dist_km < MIN_TRIP_KM:
					ti += 1
					continue

				trip_no += 1
				start_t = fixes[a]["t"]
				end_t = fixes[b]["t"]
				dur = 0.0
				try:
					dur = (
						frappe.utils.get_datetime(end_t) - frappe.utils.get_datetime(start_t)
					).total_seconds()
				except Exception:
					dur = 0.0
				avg_kmh = (speed_sum / speed_n) if speed_n else 0.0

				trip_stops = []
				si = 0
				while si < len(stops_all):
					s = stops_all[si]
					if s["from"] >= start_t and s["to"] <= end_t:
						trip_stops.append(s)
					si += 1

				out_trips.append(
					{
						"index": trip_no,
						"date": (start_t or "")[0:10],
						"start": start_t,
						"end": end_t,
						"distance_km": round(dist_km, 2),
						"max_speed_kmh": round(max_kmh, 1),
						"avg_moving_kmh": round(avg_kmh, 1),
						"duration_minutes": round(dur / 60.0, 1),
						"moving_minutes": round(move_secs / 60.0, 1),
						"idle_minutes": round(idle_secs / 60.0, 1),
						"stop_count": len(trip_stops),
						"stops": trip_stops,
						"speeding_segments": speeding,
						"over_limit": (max_kmh > SPEED_LIMIT),
						"speed_limit_kmh": 80,
						"path": path,
						"point_count": (b - a + 1),
					}
				)
				total_km += dist_km
				ti += 1

			assigned = 0
			ai = 0
			while ai < len(out_trips):
				assigned += out_trips[ai]["stop_count"]
				ai += 1
			parked_count = total_stops - assigned
			if parked_count < 0:
				parked_count = 0

			frappe.response["message"] = {
				"vehicle": resolved_vehicle,
				"imei": resolved_imei,
				"from_date": from_date,
				"to_date": to_date,
				"source": "GPS",
				"fix_count": n,
				"trip_count": len(out_trips),
				"total_distance_km": round(total_km, 2),
				"total_stops": total_stops,
				"parked_stop_count": parked_count,
				"stop_radius_m": 30,
				"stop_threshold_minutes": 10,
				"trips": out_trips,
			}

	except Exception as e:
		frappe.response["message"] = {
			"error": "server_exception",
			"detail": str(e),
		}


@frappe.whitelist()
def latestRoutes():
	# Frappe Server Script (Type: API), api_method = latestRoutes
	# "Latest Routes" on kaitet-group live (modified 2026-07-27), ported verbatim.
	# Each user's most recent desk route in the last 12 hours (Route History).

	if frappe.request.method == "GET":
		try:
			since = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-12)
			rows = frappe.db.sql(
				"""
                SELECT rh.user, rh.route, rh.modified
                FROM `tabRoute History` rh
                INNER JOIN (
                    SELECT user, MAX(modified) AS mx
                    FROM `tabRoute History`
                    WHERE modified >= %(since)s
                    GROUP BY user
                ) t ON t.user = rh.user AND rh.modified = t.mx
                WHERE rh.modified >= %(since)s
            """,
				{"since": since},
				as_dict=True,
			)

			seen = {}
			deduped = []
			for r in rows:
				if r["user"] in seen:
					continue
				seen[r["user"]] = 1
				deduped.append(
					{
						"user": r["user"],
						"route": r["route"],
						"modified": str(r["modified"]) if r.get("modified") else None,
					}
				)
			rows = deduped

			frappe.response.pop("docs", None)
			frappe.response["status"] = "success"
			frappe.response["data"] = {"routes": rows, "count": len(rows)}
			frappe.response.http_status_code = 200
		except Exception as e:
			frappe.log_error(title="Latest Routes API Error", message=str(e))
			frappe.response["status"] = "error"
			frappe.response["message"] = f"Failed: {e!s}"
			frappe.response.http_status_code = 500
	else:
		frappe.response["status"] = "error"
		frappe.response["message"] = "Method not allowed. Use GET."
		frappe.response.http_status_code = 405


def _bucket_request_payload():
	data = frappe.request.get_json(silent=True) if frappe.request else None
	if isinstance(data, dict) and "data" in data:
		data = data.get("data")
	return data or frappe.form_dict or {}


@frappe.whitelist()
def findRequestedBucketReplacement():
	# Bucket Requests app: preview the shelved bucket that would replace a requested
	# bucket missing from the cold room (same variety + stem length + farm, FIFO).
	# Payload: { "data": { "pick_list_item": "<name>" } }
	from upande_packhouse.upande_packhouse.page.sales_allocation import sales_allocation

	try:
		data = _bucket_request_payload()
		# farm: the phone's station -- replacements only come from there.
		res = sales_allocation.find_requested_bucket_replacement(
			data.get("pick_list_item"), farm=data.get("farm") or None
		)
		frappe.response["message"] = dict(res, status="success" if res.get("found") else "error")
	except getattr(sales_allocation, "BucketMovedOn", ()) as e:
		# Not missing -- on a trolley / truck, shelved or issued: information, not an error.
		frappe.local.message_log = []
		frappe.response["message"] = {"status": "info", "message": str(e), "moved": getattr(e, "moved", None)}
	except Exception as e:
		frappe.response["message"] = {"status": "error", "message": str(e)}


@frappe.whitelist(methods=["POST"])
def replaceRequestedBucket():
	# Bucket Requests app: swap a missing requested bucket for the matching one —
	# updates the OPL rows, the Bucket Allocation Status and the stock entries.
	# Payload: { "data": { "pick_list_item": "<name>", "new_bucket_id": "<previewed bucket>",
	#                     "reason": "Missing|Damaged|Wrong variety|Issued offline|Other", "notes": "<optional>",
	#                     "variety": "<real variety>", "stem_length": "<real length>" } }
	# Wrong variety: the old bucket is there, just mislabelled -- it stays on its shelf
	# and its record is corrected to the variety / stem length the farm entered
	# (offline_issue._correct, the same correction Issue Offline makes).
	from upande_packhouse.upande_packhouse.page.sales_allocation import sales_allocation

	data = _bucket_request_payload()
	wrong_variety = data.get("reason") == "Wrong variety"
	variety = (data.get("variety") or "").strip()
	stem_length = (data.get("stem_length") or "").strip()
	if wrong_variety and not (variety or stem_length):
		frappe.response["message"] = {
			"status": "error",
			"success": False,
			"message": _("Enter what the bucket really holds: its variety or stem length."),
		}
		return
	old_bucket = frappe.db.get_value("Pick List Item", data.get("pick_list_item"), "bucket")
	# Every reason: the shelf the system put it on, scanned, and a photo of it (not_found_report)
	from upande_packhouse.api import not_found_report

	try:
		report = not_found_report.evidence(
			data.get("pick_list_item"), data.get("scanned_shelf"), data.get("shelf_photo")
		)
	except frappe.ValidationError as e:
		frappe.local.message_log = []
		frappe.response["message"] = {"status": "error", "success": False, "message": str(e)}
		return
	frappe.flags.not_found_evidence = report
	try:
		res = sales_allocation.replace_requested_bucket(
			data.get("pick_list_item"),
			new_bucket_id=data.get("new_bucket_id"),
			reason=data.get("reason"),
			notes=data.get("notes"),
			keep_old_on_shelf=wrong_variety,
			farm=data.get("farm") or None,
		)
	finally:
		frappe.flags.not_found_evidence = None
	if res.get("success") and wrong_variety and old_bucket:
		from upande_packhouse.api import offline_issue

		correction = offline_issue._correct(old_bucket, variety, stem_length)
		res["correction"] = correction
		res["message"] = "{0} {1}".format(
			res.get("message") or "",
			_("{0} corrected to {1}.").format(old_bucket, " · ".join(x for x in (variety, stem_length) if x))
			if correction.get("ok")
			else _("Correcting {0} failed: {1}").format(old_bucket, correction.get("message")),
		).strip()
	frappe.response["message"] = dict(res, status="success" if res.get("success") else "error")


def _requested_bucket_issue_info(pick_list_item):
	"""Where the bucket on `pick_list_item` (a requested row) was issued: its own row,
	or rows of the same bucket on other orders. A packing line is the OPL's team."""
	row = frappe.db.get_value(
		"Pick List Item", pick_list_item, ["name", "parent", "parenttype", "bucket", "issued"], as_dict=True
	)
	if not row or row.parenttype != "Order Pick List" or not row.bucket:
		frappe.throw(_("Pick List Item {0} is not a requested bucket.").format(pick_list_item))
	line = frappe.db.get_value("Order Pick List", row.parent, "team") or ""
	issued = frappe.db.sql(
		"""SELECT DISTINCT pli.parent AS opl, opl.order_name, IFNULL(opl.team, '') AS team
		FROM `tabPick List Item` pli JOIN `tabOrder Pick List` opl ON opl.name = pli.parent
		WHERE pli.parenttype = 'Order Pick List' AND pli.issued = 1 AND pli.bucket = %s""",
		(row.bucket,),
		as_dict=True,
	)
	for r in issued:
		r["same_line"] = r.opl == row.parent or (bool(line) and r.team == line)
	return row, line, issued


@frappe.whitelist(methods=["POST"])
def requestedBucketIssueInfo():
	# Bucket Requests app, "Issued offline": which line (team) the requested bucket was
	# issued to, and whether that is this order's own line.
	# Payload: { "data": { "pick_list_item": "<name>" } }
	data = _bucket_request_payload()
	try:
		row, line, issued = _requested_bucket_issue_info(data.get("pick_list_item"))
	except frappe.ValidationError as e:
		frappe.response["message"] = {"status": "error", "message": str(e)}
		return
	frappe.response["message"] = {
		"status": "success",
		"bucket": row.bucket,
		"line": line,
		"this_issued": bool(frappe.utils.cint(row.issued)),
		"issued_to": issued,
		"same_line": bool(frappe.utils.cint(row.issued)) or any(r["same_line"] for r in issued),
	}


@frappe.whitelist(methods=["POST"])
def markRequestedBucketIssued():
	# Bucket Requests app: a requested bucket already issued offline to this order's own
	# line needs no replacement — it is marked issued (through the issuing scan's own
	# logic, so stock moves the same way). Issued to another line: refused, replace it.
	# Payload: { "data": { "pick_list_item": "<name>" } }
	from upande_packhouse.api import offline_issue

	data = _bucket_request_payload()
	try:
		row, line, issued = _requested_bucket_issue_info(data.get("pick_list_item"))
	except frappe.ValidationError as e:
		frappe.response["message"] = {"status": "error", "message": str(e)}
		return
	if frappe.utils.cint(row.issued):
		frappe.response["message"] = {
			"status": "success",
			"message": _("{0} is already issued.").format(row.bucket),
		}
		return
	if not any(r["same_line"] for r in issued):
		where = ", ".join("{0} ({1})".format(r.team or _("no team"), r.order_name or r.opl) for r in issued)
		frappe.response["message"] = {
			"status": "error",
			"message": _("{0} was issued to {1}, not this line — replace it instead.").format(
				row.bucket, where
			)
			if where
			else _("{0} has not been issued anywhere — replace it or mark it not found.").format(row.bucket),
		}
		return
	# the shelf the system put it on, scanned, and a photo of it (not_found_report)
	from upande_packhouse.api import not_found_report

	try:
		report = not_found_report.evidence(row.name, data.get("scanned_shelf"), data.get("shelf_photo"))
	except frappe.ValidationError as e:
		frappe.local.message_log = []
		frappe.response["message"] = {"status": "error", "message": str(e)}
		return
	results = offline_issue._issue(row.bucket, row.parent)
	ok = bool(results) and all(r["ok"] for r in results)
	if ok:
		not_found_report.save_on_rows(row.parent, row.bucket, report)
	frappe.response["message"] = {
		"status": "success" if ok else "error",
		"message": _("{0} marked issued to {1}.").format(row.bucket, line or row.parent)
		if ok
		else _("Could not mark {0} issued: {1}").format(
			row.bucket, "; ".join(str(r["message"]) for r in results if not r["ok"]) or _("nothing to issue")
		),
	}


def _parse_scanned_at(raw, fallback):
	"""The mobile app's local SQLite queue stamps scanned_at with JS's own
	Date.toISOString() - "2026-10-01T18:30:00.000Z", not MySQL's own
	"YYYY-MM-DD HH:MM:SS" - so assigning it straight to a Datetime field
	reached the database unconverted and MySQL rejected it outright
	("Incorrect datetime value"). frappe.utils.get_datetime parses ISO 8601
	correctly, but keeps it UTC-aware ("2026-10-01 18:30:00+00:00") - MySQL
	rejects that offset suffix too, so it's converted to the site's own
	timezone (matching what now_datetime() itself returns) and the tzinfo
	dropped before it's ever assigned to the field. Any other unparseable
	value (or none at all) falls back to the server's own now_datetime()
	rather than failing the whole sync."""
	if not raw:
		return fallback
	try:
		dt = frappe.utils.get_datetime(raw)
		if dt.tzinfo is not None:
			dt = frappe.utils.convert_utc_to_system_timezone(dt).replace(tzinfo=None)
		return dt
	except Exception:
		return fallback


@frappe.whitelist()
def syncStockTakeBuckets():
	"""Bulk-persist a locally-queued batch of stock-take scans in one round
	trip. Scanning itself happens fully offline (karen-stock-take-db.ts,
	expo-sqlite - no server round trip per bucket, so walking a cold store
	scanning thousands of buckets is instant regardless of connectivity).
	This is the one network call that actually resolves and saves them,
	built to stay fast at any batch size:
	  - ONE query resolves every scanned bucket's current Shelf Item
		(shelved), instead of one lookup per bucket.
	  - ONE query finds the latest Harvesting Stock Entry for whichever
		buckets weren't shelved (a single grouped query, not a lookup per
		bucket - a bucket is reused across many harvests, only the most
		recent one describes what's in it right now).
	  - ONE query fetches those entries' Stock Entry Detail varieties.
	  - One Cold Store Stock Take doc is loaded ONCE and every bucket in
		this batch is appended/updated on it in memory, then saved ONCE -
		never reloaded-and-resaved per bucket, which is what makes a large
		batch slow (each save would re-validate the whole, ever-growing
		child table just to add one row).
	The client chunks a big batch itself so one request can't time out;
	each chunk is still exactly this shape: 3 bulk reads + one append loop
	+ one save. Re-syncing a bucket already in today's document (a re-scan,
	or a retried chunk) updates its row in place rather than duplicating it.

	Payload: {coldstore, farm, stock_take_date, buckets: [{bucket_id,
	scanned_at}, ...]}. Returns per-bucket results so the client can mark
	each one synced (or show why it failed) without re-deriving anything
	itself."""
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")

		coldstore = data.get("coldstore")
		farm = data.get("farm")
		stock_take_date = data.get("stock_take_date") or frappe.utils.nowdate()
		scans = data.get("buckets") or []

		if not coldstore:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "coldstore_not_null",
				"message": "Cold store is missing.",
			}
			return
		if not farm:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "farm_not_null",
				"message": "Farm is missing.",
			}
			return
		if not scans:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "buckets_not_null",
				"message": "No buckets to sync.",
			}
			return

		bucket_ids = []
		scanned_at_by_bucket = {}
		for s in scans:
			bid = s.get("bucket_id")
			if not bid or bid in scanned_at_by_bucket:
				continue
			bucket_ids.append(bid)
			scanned_at_by_bucket[bid] = s.get("scanned_at")

		# Which of these are real, recognised buckets at all - anything else
		# is reported back as a per-bucket failure, not a whole-batch one.
		real_buckets = set(
			frappe.get_all("Bucket QR Code", filters={"name": ["in", bucket_ids]}, pluck="name")
		)

		# ── Bulk resolve: shelved (same lookup transferBucket uses, for
		# every bucket in this batch at once) ────────────────────────
		shelved_by_bucket = {}
		if real_buckets:
			shelf_items = frappe.get_all(
				"Shelf Item",
				# a row released from Stock Visibility (parent "<shelf>~released") is on no shelf
				filters={"bucket_id": ["in", list(real_buckets)], "parent": ["not like", "%~released"]},
				fields=["bucket_id", "parent", "variety", "stem_length", "harvest_date", "stem_qty"],
			)
			# Stems in each shelved bucket: all of its Shelf Item rows together.
			qty_by_bucket = {}
			for si in shelf_items:
				qty_by_bucket[si.bucket_id] = qty_by_bucket.get(si.bucket_id, 0) + frappe.utils.flt(
					si.stem_qty
				)
			for si in shelf_items:
				# A bucket's rows all share one shelf (it moves as one
				# physical unit - see transferBucket's own docstring), so the
				# first row seen for a bucket_id is as good as any other.
				shelved_by_bucket.setdefault(si.bucket_id, si)

		# ── Bulk resolve: unshelved -> latest Harvesting Stock Entry ─────
		unshelved_ids = [b for b in real_buckets if b not in shelved_by_bucket]
		harvest_by_bucket = {}
		variety_by_se = {}
		qty_by_se = {}
		if unshelved_ids:
			# creation is folded into the same MAX() key, not just
			# posting_date/posting_time - an amended Stock Entry (the "-1"
			# resubmission Frappe creates when one is cancelled and
			# corrected) carries the exact same posting_date/posting_time
			# as the original it replaced, which left this tied and
			# non-deterministic (confirmed live: two runs against the same
			# data picked two different entries). creation, to the
			# microsecond, is what actually tells them apart.
			rows = frappe.db.sql(
				"""
				select se.custom_bucket_id as bucket_id, se.name as se_name,
					   se.posting_date, se.posting_time, se.custom_stem_length
				from `tabStock Entry` se
				inner join (
					select custom_bucket_id,
						   max(concat(posting_date, ' ', coalesce(posting_time, '00:00:00'), ' ', creation)) as max_dt
					from `tabStock Entry`
					where stock_entry_type = 'Harvesting' and custom_bucket_id in %(ids)s
					group by custom_bucket_id
				) latest
				  on latest.custom_bucket_id = se.custom_bucket_id
				 and concat(se.posting_date, ' ', coalesce(se.posting_time, '00:00:00'), ' ', se.creation) = latest.max_dt
				where se.stock_entry_type = 'Harvesting'
				""",
				{"ids": tuple(unshelved_ids)},
				as_dict=True,
			)
			for r in rows:
				harvest_by_bucket.setdefault(r.bucket_id, r)  # first wins on a genuine full tie

			se_names = [r.se_name for r in harvest_by_bucket.values()]
			if se_names:
				details = frappe.get_all(
					"Stock Entry Detail",
					filters={"parent": ["in", se_names]},
					fields=["parent", "item_code", "qty"],
				)
				for d in details:
					variety_by_se.setdefault(d.parent, d.item_code)
					qty_by_se[d.parent] = qty_by_se.get(d.parent, 0) + frappe.utils.flt(d.qty)

		# Production Settings > Only Buckets Shelved at the Farm: a bucket is counted only from a shelf of this
		# farm; one on no shelf, or on another farm's, is to be shelved here first
		shelved_only = frappe.utils.cint(
			frappe.db.get_single_value("Production Settings", "stock_take_shelved_only")
		)
		shelf_farm = {}
		if shelved_only and shelved_by_bucket:
			shelf_farm = dict(
				frappe.get_all(
					"Shelf",
					filters={"name": ["in", list({si.parent for si in shelved_by_bucket.values()})]},
					fields=["name", "farm"],
					as_list=True,
				)
			)

		now_dt = frappe.utils.now_datetime()
		name_guess = "{0}-{1}".format(coldstore, stock_take_date)
		if frappe.db.exists("Cold Store Stock Take", name_guess):
			doc = frappe.get_doc("Cold Store Stock Take", name_guess)
		else:
			doc = frappe.new_doc("Cold Store Stock Take")
			doc.farm = farm
			doc.coldstore = coldstore
			doc.stock_take_date = stock_take_date

		existing_row_by_bucket = {r.bucket_id: r for r in doc.buckets}

		results = []
		for bucket_id in bucket_ids:
			if bucket_id not in real_buckets:
				results.append(
					{
						"bucket_id": bucket_id,
						"status": "failed",
						"reason": "bucket_not_found",
						"message": "Not a recognised bucket.",
					}
				)
				continue

			si = shelved_by_bucket.get(bucket_id)
			if shelved_only:
				on_farm = si and (shelf_farm.get(si.parent) or "").lower() == str(farm).lower()
				if not on_farm:
					results.append(
						{
							"bucket_id": bucket_id,
							"status": "failed",
							"reason": "shelve_first",
							"message": (
								"On {0} at {1}: shelve it here first, then scan it again.".format(
									si.parent, shelf_farm.get(si.parent) or "another farm"
								)
								if si
								else "Not on a shelf: shelve it first, then scan it again."
							),
						}
					)
					continue
			if si:
				status, shelf = "Shelved", si.parent
				variety, stem_length = si.variety, si.stem_length
				qty = qty_by_bucket.get(bucket_id)
				age_days = frappe.utils.date_diff(now_dt, si.harvest_date) if si.harvest_date else None
			else:
				he = harvest_by_bucket.get(bucket_id)
				if not he:
					results.append(
						{
							"bucket_id": bucket_id,
							"status": "failed",
							"reason": "no_harvest_history",
							"message": "No harvest record for this bucket.",
						}
					)
					continue
				status, shelf = "Unshelved", None
				stem_length = he.custom_stem_length
				variety = variety_by_se.get(he.se_name)
				qty = qty_by_se.get(he.se_name)
				posting_dt = frappe.utils.get_datetime(
					"{0} {1}".format(he.posting_date, he.posting_time or "00:00:00")
				)
				age_days = frappe.utils.date_diff(now_dt, posting_dt)

			row = existing_row_by_bucket.get(bucket_id)
			if not row:
				row = doc.append("buckets", {})
				existing_row_by_bucket[bucket_id] = row
			row.bucket_id = bucket_id
			row.status = status
			row.shelf = shelf
			row.variety = variety
			row.stem_length = stem_length
			row.qty = qty
			row.age_days = age_days
			row.scanned_at = _parse_scanned_at(scanned_at_by_bucket.get(bucket_id), now_dt)

			results.append(
				{
					"bucket_id": bucket_id,
					"status": "success",
					"payload": {
						"status": status,
						"shelf": shelf,
						"variety": variety,
						"stem_length": stem_length,
						"qty": qty,
						"age_days": age_days,
					},
				}
			)

		doc.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		frappe.response["data"] = {
			"status": "success",
			"message": "Synced {0} bucket(s).".format(len(results)),
			"payload": {"stock_take": doc.name, "results": results},
		}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "syncStockTakeBuckets Error")
		frappe.response["data"] = {
			"status": "error",
			"reason": "unknown_error",
			"message": "An unexpected error occurred: {0}".format(str(e)),
		}


@frappe.whitelist()
def syncBucketCountScans():
	"""Bulk-persist a locally-queued batch of Bucket Count scans in one round
	trip - the empty-bucket counterpart of syncStockTakeBuckets, same
	offline-first batch-sync shape (karen-bucket-count-db.ts, expo-sqlite),
	but much simpler: these buckets are empty, so there is no shelf/harvest
	lookup to resolve, just "is this a real bucket" plus wherever it was seen.

	Payload: {farm, count_date, buckets: [{bucket_id, location, scanned_at},
	...]}. One Bucket Count doc (per farm per day, name "{farm}-{count_date}")
	is loaded ONCE and every bucket in this batch is appended/updated on it in
	memory, then saved ONCE - same reasoning as syncStockTakeBuckets: never
	reload-and-resave per bucket.

	Re-syncing a bucket already in today's document UPDATES its location in
	place rather than leaving the old one - unlike stock take, a bucket here
	can genuinely move between zones (Greenhouse -> Washing Area -> Packhouse)
	within the same day, and the count should reflect wherever it was LAST
	seen.

	A bucket whose real current status is "In Use" (i.e. not actually empty)
	still records - the operator may be counting ahead of a stems update, or
	simply scanned a full bucket by mistake - but is flagged back with
	warning="already_in_use" so the app can show it, same spirit as
	syncStockTakeBuckets's per-row failures: never silently swallowed, never
	a hard stop that blocks the rest of the batch."""
	try:
		data = frappe.form_dict.get("data")
		if isinstance(data, str):
			data = frappe.parse_json(data)
		if not data:
			frappe.throw("data is required")

		farm = data.get("farm")
		count_date = data.get("count_date") or frappe.utils.nowdate()
		scans = data.get("buckets") or []

		if not farm:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "farm_not_null",
				"message": "Farm is missing.",
			}
			return
		if not scans:
			frappe.response["data"] = {
				"status": "failed",
				"reason": "buckets_not_null",
				"message": "No buckets to sync.",
			}
			return

		bucket_ids = []
		scan_by_bucket = {}
		for s in scans:
			bid = s.get("bucket_id")
			if not bid:
				continue
			bucket_ids.append(bid)
			scan_by_bucket[bid] = s  # last one in the batch wins if duplicated

		# Which of these are real, recognised buckets - anything else is
		# reported back as a per-bucket failure, not a whole-batch one. Status
		# is fetched in the same bulk query so an "In Use" bucket can be
		# flagged without a second round trip.
		bucket_status = {
			r.name: r.status
			for r in frappe.get_all(
				"Bucket QR Code", filters={"name": ["in", bucket_ids]}, fields=["name", "status"]
			)
		}

		now_dt = frappe.utils.now_datetime()
		name_guess = "{0}-{1}".format(farm, count_date)
		if frappe.db.exists("Bucket Count", name_guess):
			doc = frappe.get_doc("Bucket Count", name_guess)
		else:
			doc = frappe.new_doc("Bucket Count")
			doc.farm = farm
			doc.count_date = count_date

		existing_row_by_bucket = {r.bucket_id: r for r in doc.buckets}

		results = []
		for bucket_id in bucket_ids:
			if bucket_id not in bucket_status:
				results.append(
					{
						"bucket_id": bucket_id,
						"status": "failed",
						"reason": "bucket_not_found",
						"message": "Not a recognised bucket.",
					}
				)
				continue

			s = scan_by_bucket[bucket_id]
			location = s.get("location")
			if not location:
				results.append(
					{
						"bucket_id": bucket_id,
						"status": "failed",
						"reason": "location_not_null",
						"message": "Location is missing.",
					}
				)
				continue

			row = existing_row_by_bucket.get(bucket_id)
			if not row:
				row = doc.append("buckets", {})
				existing_row_by_bucket[bucket_id] = row
			row.bucket_id = bucket_id
			row.location = location
			row.scanned_at = _parse_scanned_at(s.get("scanned_at"), now_dt)

			warning = "already_in_use" if bucket_status.get(bucket_id) == "In Use" else None
			result = {
				"bucket_id": bucket_id,
				"status": "success",
				"payload": {"location": location},
			}
			if warning:
				result["warning"] = warning
			results.append(result)

		doc.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		frappe.response["data"] = {
			"status": "success",
			"message": "Synced {0} bucket(s).".format(len(results)),
			"payload": {"bucket_count": doc.name, "results": results},
		}
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(frappe.get_traceback(), "syncBucketCountScans Error")
		frappe.response["data"] = {
			"status": "error",
			"reason": "unknown_error",
			"message": "An unexpected error occurred: {0}".format(str(e)),
		}


@frappe.whitelist()
def getBucketCountLocations():
	"""The Bucket Count location picker for the app: every Bucket Count Location, so a
	location added from the Desk shows up without an app release."""
	try:
		locations = frappe.get_all(
			"Bucket Count Location", fields=["name as location"], order_by="creation asc, name asc"
		)
		frappe.response["data"] = {
			"status": "success",
			"payload": {"locations": [r.location for r in locations]},
		}
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "getBucketCountLocations Error")
		frappe.response["data"] = {
			"status": "error",
			"reason": "unknown_error",
			"message": "An unexpected error occurred: {0}".format(str(e)),
		}


def _quality_farm_scope(requested, station_farm, company):
	"""(farms the user may see, has all-farm rights, farm to show or None for all).

	All-farm rights: Administrator / System Manager, no Farm User Permission, or
	Farm User Permissions covering every farm of those farms' companies. Anyone
	else sees only their permitted farms, defaulting to the station farm."""
	user = frappe.session.user
	permitted = sorted(
		set(frappe.get_all("User Permission", filters={"user": user, "allow": "Farm"}, pluck="for_value"))
	)
	if permitted and user != "Administrator" and "System Manager" not in frappe.get_roles(user):
		companies = set(frappe.get_all("Farm", filters={"name": ["in", permitted]}, pluck="company"))
		company_farms = set(
			frappe.get_all("Farm", filters={"company": ["in", list(companies)]}, pluck="name")
		)
		if not company_farms.issubset(permitted):
			if requested in permitted:
				return permitted, False, requested
			if station_farm in permitted:
				return permitted, False, station_farm
			default = frappe.db.get_value(
				"User Permission", {"user": user, "allow": "Farm", "is_default": 1}, "for_value"
			)
			return permitted, False, default if default in permitted else permitted[0]
		farms = sorted(company_farms)
	else:
		# One company's farms: the app's tenant company, else the station farm's, else
		# the site's default -- never every company's farms on a shared site.
		company = (
			company
			or (frappe.db.get_value("Farm", station_farm, "company") if station_farm else None)
			or frappe.db.get_single_value("Global Defaults", "default_company")
			or ("Karen Roses" if frappe.db.exists("Company", "Karen Roses") else None)
		)
		farms = frappe.get_all(
			"Farm", filters={"company": company} if company else {}, pluck="name", order_by="name asc"
		)
	return farms, True, requested if requested in farms else None


def _not_received_buckets(day, scope):
	"""Buckets harvested on `day` whose harvest round has no Receiving / Late Receipt yet.

	A bucket is reused round after round, so the round is the bucket's harvests
	after its last closing entry before its final harvest of the day; a Grading
	also closes it (bunches graded at the farm never go through Receiving).
	`scope` is a list of farms, or None for every farm."""
	close_types = "('Receiving', 'Late Receipt', 'Grading')"
	rows = frappe.db.sql(
		"SELECT y.bucket, y.last_harvest, h.farm, h.custom_greenhouse AS greenhouse,"
		" sed.item_code, sed.qty"
		" FROM ("
		"  SELECT x.bucket, x.last_harvest, IFNULL(("
		"   SELECT MAX(TIMESTAMP(c.posting_date, c.posting_time)) FROM `tabStock Entry` c"
		"   WHERE c.custom_bucket_id = x.bucket AND c.docstatus = 1"
		"   AND c.stock_entry_type IN " + close_types + ""
		"   AND TIMESTAMP(c.posting_date, c.posting_time) < x.last_harvest), '1900-01-01') AS round_start"
		"  FROM ("
		"   SELECT h.custom_bucket_id AS bucket, MAX(TIMESTAMP(h.posting_date, h.posting_time)) AS last_harvest"
		"   FROM `tabStock Entry` h"
		"   WHERE h.stock_entry_type = 'Harvesting' AND h.docstatus = 1 AND h.posting_date = %(day)s"
		"   AND IFNULL(h.custom_bucket_id, '') != ''"
		+ (" AND h.farm IN %(farms)s" if scope else "")
		+ "   GROUP BY h.custom_bucket_id"
		"  ) AS x"
		"  WHERE NOT EXISTS ("
		"   SELECT 1 FROM `tabStock Entry` r"
		"   WHERE r.custom_bucket_id = x.bucket AND r.docstatus = 1"
		"   AND r.stock_entry_type IN " + close_types + ""
		"   AND TIMESTAMP(r.posting_date, r.posting_time) >= x.last_harvest)"
		" ) AS y"
		" INNER JOIN `tabStock Entry` h ON h.custom_bucket_id = y.bucket"
		"  AND h.stock_entry_type = 'Harvesting' AND h.docstatus = 1 AND h.posting_date = %(day)s"
		"  AND TIMESTAMP(h.posting_date, h.posting_time) > y.round_start"
		" INNER JOIN `tabStock Entry Detail` sed ON sed.parent = h.name",
		{"day": day, "farms": scope},
		as_dict=True,
	)
	buckets = {}
	for r in rows:
		b = buckets.setdefault(
			r.bucket,
			{
				"bucket": r.bucket,
				"farm": r.farm or "",
				"greenhouse": r.greenhouse or "",
				"varieties": [],
				"stems": 0.0,
				"last_harvest": str(r.last_harvest) if r.last_harvest else "",
			},
		)
		b["stems"] += frappe.utils.flt(r.qty)
		if r.item_code and r.item_code not in b["varieties"]:
			b["varieties"].append(r.item_code)
		if not b["greenhouse"] and r.greenhouse:
			b["greenhouse"] = r.greenhouse
	out = list(buckets.values())
	out.sort(key=lambda b: (b["last_harvest"], b["bucket"]))
	return out


@frappe.whitelist()
def getNotReceivedBuckets():
	"""Every bucket the Quality home's Not Received tile counts, for one day and farm scope."""
	day = frappe.utils.getdate(frappe.form_dict.get("date") or frappe.utils.nowdate())
	farms, all_farms, farm = _quality_farm_scope(
		(frappe.form_dict.get("farm") or "").strip(),
		(frappe.form_dict.get("station_farm") or "").strip(),
		(frappe.form_dict.get("company") or "").strip(),
	)
	scope = [farm] if farm else (None if all_farms else farms)
	return {"date": str(day), "farm": farm or "", "buckets": _not_received_buckets(day, scope)}


def _received_not_shelved_buckets(day, scope):
	"""Buckets received (Receiving / Late Receipt) on `day` that were never shelved after it.

	A bucket counts while, since its last receipt of the day, it was never shelved (no
	Shelving Log row -- whatever its reason now: a bucket taken off its shelf onto a
	trolley or truck reads "Transferred (Trolley/Truck)", but it was shelved), sits on no
	shelf, and has no other stock entry (harvested again, quarantined, transferred,
	issued, graded or discarded all move it on). Stems are
	what its receipts of that harvest round brought in. `scope` is a list of farms
	(the receiving farm), or None for every farm."""
	receipt_types = "('Receiving', 'Late Receipt')"
	rows = frappe.db.sql(
		"SELECT y.bucket, y.last_received, r.name AS entry, r.farm, r.custom_greenhouse AS greenhouse,"
		" sed.item_code, sed.qty"
		" FROM ("
		"  SELECT x.bucket, x.last_received, IFNULL(("
		"   SELECT MAX(TIMESTAMP(h.posting_date, h.posting_time)) FROM `tabStock Entry` h"
		"   WHERE h.custom_bucket_id = x.bucket AND h.docstatus = 1 AND h.stock_entry_type = 'Harvesting'"
		"   AND TIMESTAMP(h.posting_date, h.posting_time) < x.last_received), '1900-01-01') AS round_start"
		"  FROM ("
		"   SELECT r.custom_bucket_id AS bucket, MAX(TIMESTAMP(r.posting_date, r.posting_time)) AS last_received"
		"   FROM `tabStock Entry` r"
		"   WHERE r.stock_entry_type IN "
		+ receipt_types
		+ " AND r.docstatus = 1 AND r.posting_date = %(day)s"
		"   AND IFNULL(r.custom_bucket_id, '') != ''"
		+ (" AND r.farm IN %(farms)s" if scope else "")
		+ "   GROUP BY r.custom_bucket_id"
		"  ) AS x"
		"  WHERE NOT EXISTS ("
		"   SELECT 1 FROM `tabShelving Log` l"
		"   WHERE l.bucket_id = x.bucket AND l.shelved_on >= x.last_received)"
		"  AND NOT EXISTS (SELECT 1 FROM `tabShelf Item` si WHERE si.bucket_id = x.bucket)"
		"  AND NOT EXISTS ("
		"   SELECT 1 FROM `tabStock Entry` n"
		"   WHERE n.custom_bucket_id = x.bucket AND n.docstatus = 1"
		"   AND n.stock_entry_type NOT IN " + receipt_types + ""
		"   AND TIMESTAMP(n.posting_date, n.posting_time) > x.last_received)"
		" ) AS y"
		" INNER JOIN `tabStock Entry` r ON r.custom_bucket_id = y.bucket"
		"  AND r.stock_entry_type IN " + receipt_types + " AND r.docstatus = 1"
		"  AND TIMESTAMP(r.posting_date, r.posting_time) > y.round_start"
		"  AND TIMESTAMP(r.posting_date, r.posting_time) <= y.last_received"
		" INNER JOIN `tabStock Entry Detail` sed ON sed.parent = r.name",
		{"day": day, "farms": scope},
		as_dict=True,
	)
	# sea freight buckets are received and issued, never shelved: not waiting for a shelf
	try:
		from upande_packhouse.api.sea_freight import sea_freight_receipts
	except ImportError:  # an upande_packhouse without sea freight
		sea_freight_receipts = None
	if sea_freight_receipts and rows:
		sea_freight = sea_freight_receipts([r.entry for r in rows])
		sf_buckets = {r.bucket for r in rows if r.entry in sea_freight}
		rows = [r for r in rows if r.bucket not in sf_buckets]
	buckets = {}
	for r in rows:
		b = buckets.setdefault(
			r.bucket,
			{
				"bucket": r.bucket,
				"farm": r.farm or "",
				"greenhouse": r.greenhouse or "",
				"varieties": [],
				"stems": 0.0,
				"last_received": str(r.last_received) if r.last_received else "",
			},
		)
		b["stems"] += frappe.utils.flt(r.qty)
		if r.item_code and r.item_code not in b["varieties"]:
			b["varieties"].append(r.item_code)
		if not b["greenhouse"] and r.greenhouse:
			b["greenhouse"] = r.greenhouse
	out = list(buckets.values())
	out.sort(key=lambda b: (b["last_received"], b["bucket"]))
	return out


@frappe.whitelist()
def getReceivedNotShelvedBuckets():
	"""Every bucket the Quality home's Received Not Shelved tile counts, for one day and farm scope."""
	day = frappe.utils.getdate(frappe.form_dict.get("date") or frappe.utils.nowdate())
	farms, all_farms, farm = _quality_farm_scope(
		(frappe.form_dict.get("farm") or "").strip(),
		(frappe.form_dict.get("station_farm") or "").strip(),
		(frappe.form_dict.get("company") or "").strip(),
	)
	scope = [farm] if farm else (None if all_farms else farms)
	return {"date": str(day), "farm": farm or "", "buckets": _received_not_shelved_buckets(day, scope)}


@frappe.whitelist()
def getNeedsAttentionBuckets():
	"""What the Quality home's Needs Attention tile counts, one row each: bunches graded
	out of a bucket and waiting to be reshelved, and open Bucket Replacements. Not
	tied to a day, like the tile; limited to the dashboard's farm scope."""
	farms, all_farms, farm = _quality_farm_scope(
		(frappe.form_dict.get("farm") or "").strip(),
		(frappe.form_dict.get("station_farm") or "").strip(),
		(frappe.form_dict.get("company") or "").strip(),
	)
	scope = [farm] if farm else (None if all_farms else farms)
	scoped = {"farm": ["in", scope]} if scope else {}

	pending = frappe.get_all(
		"Stock Entry",
		filters={"custom_pending_reshelving": 1, "stock_entry_type": "Grading", **scoped},
		fields=[
			"name",
			"farm",
			"custom_bunch_id",
			"custom_bucket_id",
			*(["custom_pending_source_bucket"] if _has_pending_source_bucket() else []),
			"custom_pending_since",
			"custom_stem_length",
		],
		order_by="custom_pending_since asc",
	)
	bunch_ids = list({r.custom_bunch_id for r in pending if r.custom_bunch_id})
	bunches = (
		{
			b.name: b
			for b in frappe.get_all(
				"Bunch QR Code",
				filters={"name": ["in", bunch_ids]},
				fields=["name", "item_code", "stem_length", "bunch_size"],
			)
		}
		if bunch_ids
		else {}
	)
	rows = []
	for r in pending:
		b = bunches.get(r.custom_bunch_id) or {}
		rows.append(
			{
				"kind": "reshelve",
				"name": r.name,
				"bucket": r.get("custom_pending_source_bucket") or r.custom_bucket_id or "",
				"bunch": r.custom_bunch_id or "",
				"farm": r.farm or "",
				"variety": b.get("item_code") or "",
				"stem_length": str(b.get("stem_length") or r.custom_stem_length or ""),
				"stems": frappe.utils.flt(b.get("bunch_size")),
				"reason": "",
				"since": str(r.custom_pending_since or ""),
			}
		)

	# Bucket Replacement ships with upande_packhouse, which not every site has.
	if frappe.db.table_exists("Bucket Replacement"):
		for r in frappe.get_all(
			"Bucket Replacement",
			filters={"status": "Open", **scoped},
			fields=[
				"name",
				"old_bucket",
				"farm",
				"item_code",
				"stem_length",
				"stems",
				"reason",
				"reported_at",
				"creation",
			],
			order_by="reported_at asc",
		):
			rows.append(
				{
					"kind": "replacement",
					"name": r.name,
					"bucket": r.old_bucket or "",
					"bunch": "",
					"farm": r.farm or "",
					"variety": r.item_code or "",
					"stem_length": str(r.stem_length or ""),
					"stems": frappe.utils.flt(r.stems),
					"reason": r.reason or "",
					"since": str(r.reported_at or r.creation or ""),
				}
			)

	return {"farm": farm or "", "items": rows}


@frappe.whitelist()
def getQualityDashboardData():
	"""Quality app home: the Intake FTR Overview figures for one day, in one read-only call.

	Same definitions as the desk Quality Dashboard (fetchIntakeFtrOverview Server
	Script) with from_date = to_date = the day: Intake Quality Reporting rows that
	are not cancelled, dated by creation, and one physical batch counted once.
	A submit writes one report per (variety, action) and a re-submit repeats the
	batch, so rows sharing farm + greenhouse + variety + day + stems_received are
	one batch and its stems are taken as the MAX across those rows.

	Farm scope: see _quality_farm_scope; every figure is limited to it."""
	day = frappe.utils.getdate(frappe.form_dict.get("date") or frappe.utils.nowdate())
	farms, all_farms, farm = _quality_farm_scope(
		(frappe.form_dict.get("farm") or "").strip(),
		(frappe.form_dict.get("station_farm") or "").strip(),
		(frappe.form_dict.get("company") or "").strip(),
	)
	# None = every farm (all-farm rights, nothing picked).
	scope = [farm] if farm else (None if all_farms else farms)

	day_start = frappe.utils.get_datetime(day)
	values = {"day": day, "start": day_start, "end": frappe.utils.add_days(day_start, 1), "farms": scope}
	where = (
		"qr.docstatus < 2 AND qr.control_point = 'Intake'"
		" AND qr.creation >= %(start)s AND qr.creation < %(end)s"
		+ (" AND qr.farm IN %(farms)s" if scope else "")
	)
	batches = (
		"SELECT qr.farm, qr.variety,"
		" MAX(qr.stems_received) AS stems_received,"
		" MAX(qr.stems_checked) AS stems_checked,"
		" MAX(qr.quarantined_stems) AS quarantined_stems"
		" FROM `tabQuality Reporting` qr WHERE "
		+ where
		+ " GROUP BY qr.farm, qr.ghouse, qr.variety, DATE(qr.creation), qr.stems_received"
	)

	def _ftr(received, quarantined):
		return round((received - quarantined) / received * 100, 2) if received > 0 else None

	reports_query = "SELECT COUNT(*) FROM `tabQuality Reporting` qr WHERE " + where
	total_reports = frappe.db.sql(reports_query, values)[0][0]
	totals = frappe.db.sql(
		"SELECT IFNULL(SUM(stems_received), 0), IFNULL(SUM(stems_checked), 0),"
		" IFNULL(SUM(quarantined_stems), 0) FROM (" + batches + ") AS b",
		values,
	)[0]
	received, checked, quarantined = (frappe.utils.flt(v) for v in totals)

	ftr_by_farm = [
		{
			"farm": r.farm or "",
			"stems_received": frappe.utils.flt(r.stems_received),
			"quarantined": frappe.utils.flt(r.quarantined_stems),
			"ftr": _ftr(frappe.utils.flt(r.stems_received), frappe.utils.flt(r.quarantined_stems)),
		}
		for r in frappe.db.sql(
			"SELECT farm, SUM(stems_received) AS stems_received, SUM(quarantined_stems) AS quarantined_stems"
			" FROM (" + batches + ") AS b GROUP BY farm ORDER BY farm",
			values,
			as_dict=True,
		)
	]

	quarantined_by_variety = [
		{"variety": r.variety or "", "stems": frappe.utils.flt(r.stems)}
		for r in frappe.db.sql(
			"SELECT variety, SUM(quarantined_stems) AS stems FROM (" + batches + ") AS b"
			" GROUP BY variety HAVING stems > 0 ORDER BY stems DESC LIMIT 8",
			values,
			as_dict=True,
		)
	]

	# Issue counts per batch, MAX per parameter like the stems above. The desk
	# script instead keeps only the earliest report of farm + greenhouse + day +
	# stems_received, which drops the issues recorded on a batch's later
	# (e.g. Quarantined) report and on other varieties of the same size.
	quarantined_by_issue = [
		{"issue": r.issue or "", "stems": frappe.utils.flt(r.stems)}
		for r in frappe.db.sql(
			"SELECT issue, SUM(cnt) AS stems FROM ("
			" SELECT qp.parameter_name AS issue, MAX(IFNULL(qp.`count`, 0)) AS cnt"
			" FROM `tabQuality Parameter` qp"
			" INNER JOIN `tabQuality Reporting` qr ON qp.parent = qr.name"
			" WHERE " + where + " AND qp.parenttype = 'Quality Reporting' AND IFNULL(qp.`count`, 0) > 0"
			" GROUP BY qr.farm, qr.ghouse, qr.variety, DATE(qr.creation), qr.stems_received,"
			" qp.parameter_name"
			") AS i GROUP BY issue ORDER BY stems DESC LIMIT 8",
			values,
			as_dict=True,
		)
	]

	not_received = _not_received_buckets(day, scope)
	not_shelved = _received_not_shelved_buckets(day, scope)

	scoped = {"farm": ["in", scope]} if scope else {}
	pending_reshelving = frappe.db.count(
		"Stock Entry", {"custom_pending_reshelving": 1, "stock_entry_type": "Grading", **scoped}
	)
	# Bucket Replacement ships with upande_packhouse, which not every site has.
	open_replacements = (
		frappe.db.count("Bucket Replacement", {"status": "Open", **scoped})
		if frappe.db.table_exists("Bucket Replacement")
		else 0
	)

	return {
		"date": str(day),
		"farm": farm or "",
		"farms": farms,
		"all_farms": all_farms,
		"kpi": {
			"total_reports": int(total_reports or 0),
			"total_stems_received": received,
			"total_stems_checked": checked,
			"total_quarantined": quarantined,
			"overall_ftr": _ftr(received, quarantined),
			"overall_sampled": round(checked / received * 100, 2) if received > 0 else None,
			"not_received_buckets": len(not_received),
			"not_received_stems": sum(b["stems"] for b in not_received),
			"received_not_shelved_buckets": len(not_shelved),
			"received_not_shelved_stems": sum(b["stems"] for b in not_shelved),
			"pending_reshelving": pending_reshelving,
			"open_replacements": open_replacements,
		},
		"ftr_by_farm": ftr_by_farm,
		"quarantined_by_issue": quarantined_by_issue,
		"quarantined_by_variety": quarantined_by_variety,
	}

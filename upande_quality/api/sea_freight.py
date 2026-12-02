# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
#
# Sea freight at farm receiving, for the quality app: the open sea freight orders planned to a farm's greenhouses,
# with the buckets harvested for them there. Each bucket is received with the ordinary receive
# (upande_quality.mobile.api.createReceivingStockEntry), which carries the order and line onto the Receiving entry.

import frappe

SEA_FREIGHT = "Sea Freight"
CLOSED = ("Completed", "Closed", "Cancelled")


def _ready():
	return frappe.db.table_exists("Sea Freight Greenhouse Plan") and frappe.db.has_column(
		"Stock Entry", "custom_sea_freight_item"
	)


def _plans(farm):
	"""Plan rows of open sea freight orders, at this farm when one is given."""
	cond = " AND r.farm = %(farm)s" if farm else ""
	# nosemgrep: frappe-sql-format-injection -- `cond` is fixed SQL; every value is bound
	return frappe.db.sql(
		f"""SELECT p.sales_order, p.sales_order_item AS so_item, p.variety, p.stem_length,
		       p.ordered_stems, SUM(r.stems) AS planned
		FROM `tabSea Freight Greenhouse Plan` p
		JOIN `tabSea Freight Greenhouse Plan Row` r
		  ON r.parent = p.name AND r.parenttype = 'Sea Freight Greenhouse Plan' AND r.stems > 0
		JOIN `tabSales Order` so ON so.name = p.sales_order
		WHERE so.docstatus = 1 AND so.custom_mode_of_transport = %(sf)s AND so.status NOT IN %(closed)s
		  AND so.per_delivered < 100{cond}
		GROUP BY p.sales_order, p.sales_order_item, p.variety, p.stem_length, p.ordered_stems""",
		{"sf": SEA_FREIGHT, "closed": CLOSED, "farm": farm},
		as_dict=True,
	)


def _harvests(so_items, farm):
	"""One row per bucket and line: the Harvesting entries tagged to these lines, at this farm when given."""
	if not so_items:
		return []
	cond = " AND se.farm = %(farm)s" if farm else ""
	received = (
		"MAX(IFNULL(se.custom_receiving_entry, ''))"
		if frappe.db.has_column("Stock Entry", "custom_receiving_entry")
		else "''"
	)
	# nosemgrep: frappe-sql-format-injection -- `cond` and `received` are fixed SQL; every value is bound
	return frappe.db.sql(
		f"""SELECT se.custom_sea_freight_item AS so_item, se.custom_bucket_id AS bucket, se.farm,
		       MAX(se.custom_greenhouse) AS greenhouse, MAX(se.custom_stem_length) AS stem_length,
		       MAX(se.posting_date) AS harvest_date, sed.item_code, SUM(sed.qty) AS stems,
		       {received} AS receiving_entry
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.stock_entry_type = 'Harvesting'
		  AND se.custom_sea_freight_item IN %(items)s{cond}
		GROUP BY se.custom_sea_freight_item, se.custom_bucket_id, se.farm, sed.item_code
		ORDER BY harvest_date, se.custom_bucket_id""",
		{"items": tuple(so_items), "farm": farm},
		as_dict=True,
	)


def _qc_state(entries):
	"""{receipt entry: farm QC decision} from upande_packhouse's Sea Freight QC."""
	try:
		from upande_packhouse.api.sea_freight import _qc_of
	except ImportError:
		return {}
	return _qc_of(entries)


@frappe.whitelist(methods=["GET"])
def qc_bucket(bucket_id):
	"""A received sea freight bucket scanned for farm intake QC."""
	from upande_packhouse.api.sea_freight import qc_bucket as lookup

	return lookup(bucket_id)


@frappe.whitelist(methods=["POST"])
def qc(bucket_id, decision, reason=None, farm=None):
	"""Farm intake QC of a received sea freight bucket: Accepted or Rejected."""
	from upande_packhouse.api.sea_freight import qc as decide

	return decide(bucket_id, decision, reason, farm)


def _transfer_state(sales_orders):
	"""({sales order: its sales farm}, {(bucket, sales order): its Sea Freight Transfer}) from upande_packhouse."""
	try:
		from upande_packhouse.api.sea_freight import _hubs, _transfers
	except ImportError:  # an upande_packhouse without sea freight transfers
		return {}, {}
	return _hubs(sales_orders), _transfers(sales_orders)


@frappe.whitelist(methods=["POST"])
def load(bucket_id, farm=None):
	"""A received sea freight bucket scanned onto the truck to its order's sales farm (never shelved)."""
	from upande_packhouse.api.sea_freight import load as load_bucket

	return load_bucket(bucket_id, farm)


@frappe.whitelist(methods=["POST"])
def arrive(bucket_id, farm=None):
	"""A sea freight bucket off the truck, scanned in at its sales farm: its stems move there, never shelved."""
	from upande_packhouse.api.sea_freight import arrive as arrive_bucket

	return arrive_bucket(bucket_id, farm)


@frappe.whitelist(methods=["GET"])
def buckets(farm=None):
	"""Open sea freight orders planned to the farm, soonest delivery first: per line the stems planned here,
	harvested and received, and the buckets harvested for them, each marked received or not. At the sales farm
	an order's buckets go to, every farm's buckets of that order, so they are scanned in as they arrive."""
	farm = (farm or "").strip() or None
	if not _ready():
		return {"orders": []}
	plans = _plans(farm)
	hub_orders = set()
	if farm:
		every = _plans(None)
		hubs_all, _t = _transfer_state(sorted({p.sales_order for p in every}))
		hub_orders = {so for so, hub in hubs_all.items() if (hub or "").lower() == farm.lower()}
		plans = [p for p in plans if p.sales_order not in hub_orders] + [
			p for p in every if p.sales_order in hub_orders
		]
	if not plans:
		return {"orders": []}
	names = sorted({p.sales_order for p in plans})
	extra = [f for f in ("custom_order_name",) if frappe.db.has_column("Sales Order", f)]
	heads = {
		s.name: s
		for s in frappe.get_all(
			"Sales Order",
			filters={"name": ["in", names]},
			fields=["name", "customer", "customer_name", "delivery_date", *extra],
		)
	}
	harvests = list(_harvests([p.so_item for p in plans if p.sales_order not in hub_orders], farm))
	if hub_orders:
		harvests += _harvests([p.so_item for p in plans if p.sales_order in hub_orders], None)
	hubs, transfers = _transfer_state(names)

	lines, by_order = {}, {}
	for p in plans:
		lines[p.so_item] = {
			"soItem": p.so_item,
			"variety": p.variety or "",
			"stemLength": p.stem_length or "",
			"orderedStems": int(p.ordered_stems or 0),
			"plannedStems": int(p.planned or 0),
			"harvestedStems": 0,
			"receivedStems": 0,
		}
		by_order.setdefault(p.sales_order, {"lines": [], "buckets": {}})["lines"].append(lines[p.so_item])
	order_of = {p.so_item: p.sales_order for p in plans}
	qcs = _qc_state([h.receiving_entry for h in harvests])
	for h in harvests:
		stems = int(h.stems or 0)
		line = lines[h.so_item]
		qc = qcs.get(h.receiving_entry, "") if h.receiving_entry else ""
		# a bucket rejected at QC no longer counts for the order
		if qc != "Rejected":
			line["harvestedStems"] += stems
			if h.receiving_entry:
				line["receivedStems"] += stems
		b = by_order[order_of[h.so_item]]["buckets"].setdefault(
			h.bucket,
			{
				"bucket": h.bucket,
				"farm": h.farm or "",
				"greenhouse": h.greenhouse or "",
				"stemLength": h.stem_length or "",
				"harvestDate": str(h.harvest_date or ""),
				"varieties": [],
				"stems": 0,
				"received": bool(h.receiving_entry),
				"qc": qc,
				"hub": hubs.get(order_of[h.so_item]) or "",
				"remote": bool(
					h.farm
					and hubs.get(order_of[h.so_item])
					and h.farm.lower() != hubs[order_of[h.so_item]].lower()
				),
				"loaded": bool(transfers.get((h.bucket, order_of[h.so_item]))),
				"arrived": (transfers.get((h.bucket, order_of[h.so_item])) or {}).get("status") == "Arrived",
			},
		)
		b["stems"] += stems
		if h.item_code and h.item_code not in b["varieties"]:
			b["varieties"].append(h.item_code)
		b["received"] = b["received"] and bool(h.receiving_entry)

	out = []
	for name in names:
		so = heads.get(name)
		if not so:
			continue
		o = by_order[name]
		bs = list(o["buckets"].values())
		out.append(
			{
				"name": name,
				"orderName": so.get("custom_order_name") or "",
				"customer": so.customer_name or so.customer,
				"deliveryDate": str(so.delivery_date or ""),
				"plannedStems": sum(ln["plannedStems"] for ln in o["lines"]),
				"harvestedStems": sum(ln["harvestedStems"] for ln in o["lines"]),
				"receivedStems": sum(ln["receivedStems"] for ln in o["lines"]),
				"hub": hubs.get(name) or "",
				"lines": o["lines"],
				"buckets": bs,
			}
		)
	out.sort(key=lambda o: (o["deliveryDate"], o["name"]))
	return {"orders": out}

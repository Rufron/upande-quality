# Copyright (c) 2026, Upande and contributors
# For license information, please see license.txt
"""Receiving control points: the cold room a greenhouse's buckets are received into when it is not the
greenhouse's own farm's (Production Settings > Receiving Control Points). Kapkolia's tunnel grows chrysanthemums
and fillers that are QC'd at Kapkolia but kept in Chepsito's cold room: the QC scan receives them straight into
Chepsito Receiving Cold Store, and Shelving Performance counts them there."""

import frappe


def _points():
	ps = frappe.get_cached_doc("Production Settings")
	return [r for r in ps.get("receiving_control_points") or [] if r.greenhouse and r.receiving_farm]


def _groups_up(item_group):
	"""The item group and every group above it."""
	out, seen = [], set()
	while item_group and item_group not in seen:
		seen.add(item_group)
		out.append(item_group)
		item_group = frappe.get_cached_value("Item Group", item_group, "parent_item_group")
	return out


def receiving_farm(greenhouse, item_code=None, points=None):
	"""The farm whose cold room receives `greenhouse`'s buckets (of `item_code`), or None for the greenhouse's own:
	a row for the variety's item group (or the nearest group above it) first, then the greenhouse's row with no
	item group."""
	points = _points() if points is None else points
	rows = [r for r in points if r.greenhouse == greenhouse]
	if not rows:
		return None
	if item_code:
		groups = _groups_up(frappe.get_cached_value("Item", item_code, "item_group"))
		for g in groups:
			hit = next((r for r in rows if r.item_group == g), None)
			if hit:
				return hit.receiving_farm
	plain = next((r for r in rows if not r.item_group), None)
	return plain.receiving_farm if plain else None

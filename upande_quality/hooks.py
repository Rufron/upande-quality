app_name = "upande_quality"
app_title = "Upande Quality"
app_publisher = "Adminstrator"
app_description = "Upande Quality"
app_email = "dev@upande.com"
app_license = "mit"

# Apps
# ------------------

# Quality Reporting / Corrective Action Report link to Farm, which is now
# provided by upande_core (previously upande_kaitet, since retired).
# required_apps = ["upande_core"]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "upande_quality",
# 		"logo": "/assets/upande_quality/logo.png",
# 		"title": "Upande Quality",
# 		"route": "/upande_quality",
# 		"has_permission": "upande_quality.api.permission.has_app_permission"
# 	}
# ]

# Fixtures
# ------------------
# The Upande Quality workspace renders the "QC" Custom HTML Block; that block
# lives only in the DB unless exported here, so ship it so the workspace is not
# blank on deployed sites.
fixtures = [
	{"doctype": "Custom HTML Block", "filters": [["name", "in", ["QC", "Upande Quality"]]]},
	# Workspace Sidebar (new-style left nav tree; standard=0 so it does NOT ship
	# with the workspace's module JSON). Carries the dashboard URL links + grouped
	# DocType/Report links. Child rows (Workspace Sidebar Item) export with it.
	{"doctype": "Workspace Sidebar", "filters": [["name", "in", ["Upande Quality"]]]},
	# QC Control Point master (seeded control points: Intake, Packhouse) — the
	# control_point Link on Quality Reporting / CAR resolves against these.
	{"doctype": "QC Control Point"},
	# Field-visibility gating (eval depends_on) for the QC intake stages on the
	# shared Stock Entry doctype. Filtered to property in (depends_on, reqd) so
	# ONLY our customizations ship, not other apps' Stock Entry property setters.
	# NOTE: Quality Reporting's own fields (incl. the former custom_* packhouse
	# fields) and their depends_on/field_order now live directly in the doctype
	# JSON — nothing to ship here for it.
	{
		"doctype": "Property Setter",
		"filters": [
			["doc_type", "in", ["Stock Entry"]],
			["property", "in", ["depends_on", "reqd"]],
		],
	},
	# API Server Scripts backing the www/ dashboards (fetchIntakeFtrOverview,
	# fetchSolutionMixingOverview, etc.). They live only in the DB, so ship them
	# as fixtures — all carry module "Upande Quality", so this filter grabs exactly
	# them. Requires `server_script_enabled: true` in common_site_config.json.
	{"doctype": "Server Script", "filters": [["module", "=", "Upande Quality"]]},
	# Farm Distance.via_farms — filled by transfer_events.compute_farm_distance_via_farms
	# (the field exists on kaitet-group live; Farm Distance itself is upande_packhouse's).
	{"doctype": "Custom Field", "filters": [["name", "in", ["Farm Distance-via_farms"]]]},
	# Bucket Count's fixed location master list (Packhouse, Washing Area,
	# Greenhouse, Coldroom) — seeded so every site gets them on migrate; a new
	# location can still be added later from the Desk without a code change.
	{"doctype": "Bucket Count Location"},
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/upande_quality/css/upande_quality.css"
# app_include_js = "/assets/upande_quality/js/upande_quality.js"

# include js, css files in header of web template
# web_include_css = "/assets/upande_quality/css/upande_quality.css"
# web_include_js = "/assets/upande_quality/js/upande_quality.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "upande_quality/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# Client Script "Bucket Logistics Route Vehicle Filter" from kaitet-group live.
doctype_js = {"Bucket Logistics Route": "public/js/bucket_logistics_route.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "upande_quality/public/icons.svg"

# Home Pages
# ----------

website_route_rules = [
	# Quality v2 pages: /quality-dashboard-v2/<page>-v2 (www/<page>-v2.html).
	{"from_route": "/quality-dashboard-v2/intake-ftr-overview-v2", "to_route": "intake-ftr-overview-v2"},
	{"from_route": "/quality-dashboard-v2/coldroom-overview-v2", "to_route": "coldroom-overview-v2"},
	{"from_route": "/quality-dashboard-v2/packhouse-overview-v2", "to_route": "packhouse-overview-v2"},
	{"from_route": "/quality-dashboard-v2/shelving-report-v2", "to_route": "shelving-report-v2"},
	{"from_route": "/quality-dashboard-v2/transit-time-v2", "to_route": "transit-time-v2"},
	{
		"from_route": "/quality-dashboard-v2/solution-mixing-overview-v2",
		"to_route": "solution-mixing-overview-v2",
	},
	{"from_route": "/quality-dashboard-v2/quality-trends-v2", "to_route": "quality-trends-v2"},
	{"from_route": "/quality-dashboard-v2/quality-raw-data-v2", "to_route": "quality-raw-data-v2"},
	{"from_route": "/quality-dashboard-v2/rejects-v2", "to_route": "rejects-v2"},
	{"from_route": "/quality-dashboard-v2/discard-requests-v2", "to_route": "discard-requests-v2"},
]

website_redirects = [
	{"source": "/quality-dashboard-v2", "target": "/quality-dashboard-v2/intake-ftr-overview-v2"},
]

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "upande_quality.utils.jinja_methods",
# 	"filters": "upande_quality.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "upande_quality.install.before_install"
# after_install = "upande_quality.install.after_install"
after_install = "upande_quality.install.after_install"
# Seeds the Mobile App records of the device register (never overwrites).
after_migrate = "upande_quality.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "upande_quality.uninstall.before_uninstall"
# after_uninstall = "upande_quality.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "upande_quality.utils.before_app_install"
# after_app_install = "upande_quality.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "upande_quality.utils.before_app_uninstall"
# after_app_uninstall = "upande_quality.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "upande_quality.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "upande_quality.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# DocType-event Server Scripts ported from kaitet-group live (see transfer_events.py).
doc_events = {
	"Discard Request": {"on_submit": "upande_quality.grade_b.move_to_grade_b"},
	"Farm Distance": {"before_save": "upande_quality.transfer_events.compute_farm_distance_via_farms"},
	"Stock Entry": {
		"on_submit": [
			"upande_quality.transfer_events.material_transfer_transit_notification",
			"upande_quality.grade_b.on_stock_entry_submit",
		]
	},
	# a bucket's Grade B stems leave the Grade B warehouse with it
	"Shelf Item": {"on_trash": "upande_quality.grade_b.on_shelf_item_trash"},
	# only empty buckets are dispatched back to the farms, and they are free to harvest into again
	"Bucket Return": {
		"validate": "upande_quality.bucket_return.validate",
		"after_insert": "upande_quality.bucket_return.after_insert",
	},
}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"cron": {
		"0 0 * * *": ["upande_quality.tasks.auto_discard_request"],
		"5 0 * * *": ["upande_quality.grade_b.refresh_flags"],
		"30 0 * * *": ["upande_quality.grade_b.close_all_leftovers"],
		# Latest published OTA / APK of every enabled Mobile App, for the
		# Mobile App Installs register (who is behind, and what to update to).
		"0 * * * *": ["upande_quality.mobile.mobile_app.refresh_latest"],
	},
}

# Testing
# -------

# before_tests = "upande_quality.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "upande_quality.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "upande_quality.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "upande_quality.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["upande_quality.utils.before_request"]
# after_request = ["upande_quality.utils.after_request"]

# Job Events
# ----------
# before_job = ["upande_quality.utils.before_job"]
# after_job = ["upande_quality.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"upande_quality.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

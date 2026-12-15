from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from upande_quality.mobile import api

# A shelving scan that loses a deadlock before anything was committed runs again, up to 3 times.


class UnitTestShelvingDeadlockRetry(UnitTestCase):
	def _run(self, outcomes):
		calls = []

		def once(last_try=True):
			calls.append(last_try)
			out = outcomes[len(calls) - 1]
			if out == "deadlock":
				raise api._ShelvingDeadlock()
			return out

		with (
			patch.object(api, "_create_shelving_entry_once", side_effect=once),
			patch.object(api.time, "sleep"),
		):
			result = api.createShelvingEntry()
		return result, calls

	def test_a_lost_deadlock_is_run_again(self):
		result, calls = self._run(["deadlock", "ok"])
		self.assertEqual(result, "ok")
		self.assertEqual(calls, [False, False])

	def test_the_third_try_is_the_last(self):
		_result, calls = self._run(["deadlock", "deadlock", "ok"])
		self.assertEqual(calls, [False, False, True])

	def test_no_deadlock_runs_once(self):
		result, calls = self._run(["ok"])
		self.assertEqual((result, calls), ("ok", [False]))

	def test_the_handler_retries_only_before_a_commit(self):
		def raises(*a, **k):
			raise frappe.QueryDeadlockError("1213")

		frappe.flags.shelving_committed = True
		with (
			patch.object(api.frappe, "request", frappe._dict(get_json=raises), create=True),
			patch.object(api.frappe.db, "rollback"),
			patch.object(api.frappe, "log_error"),
		):
			try:
				api._create_shelving_entry_once(last_try=False)
				retried = False
			except api._ShelvingDeadlock:
				retried = True
		self.assertFalse(retried)


class TestRefusedShelvingLogged(UnitTestCase):
	"""Every refused shelving scan goes on the bucket's journey, not only a transfer bucket's."""

	def _run(self, reply):
		from upande_packhouse.api import transfer_control as tc

		class _Req:
			def get_json(self):
				return {"bucket_id": "K6RWXR", "shelf_id": "SMT-B10B", "farm": "Simotwo"}

		frappe.local.request = _Req()
		frappe.response["data"] = reply
		try:
			with (
				patch.object(tc, "open_transfer_opls", return_value=[]),
				patch.object(tc, "log_transfer_event") as log,
			):
				api._log_refused_shelving()
		finally:
			frappe.response.pop("data", None)
			frappe.local.request = None
		return log

	def test_a_refusal_without_a_transfer_is_logged(self):
		log = self._run({"status": "failed", "reason": "not_received", "message": "No receiving."})
		log.assert_called_once()
		self.assertEqual(log.call_args.args[:2], ("K6RWXR", "Shelving refused"))
		self.assertEqual(log.call_args.kwargs["shelf"], "SMT-B10B")
		self.assertEqual(log.call_args.kwargs["details"], "No receiving.")

	def test_a_shelved_bucket_is_not(self):
		self._run({"status": "success"}).assert_not_called()

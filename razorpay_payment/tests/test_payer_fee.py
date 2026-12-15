"""Payments where the payer pays Razorpay's transaction charge on top of the amount due."""

import json
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch

import frappe

from razorpay_payment.gateway import fees
from razorpay_payment.gateway.reconciliation import route_event
from razorpay_payment.razorpay.doctype.razorpay_settings.razorpay_settings import (
	UNBALANCED_CAPTURE,
	RazorpaySettings,
	capture_payment,
)
from razorpay_payment.tests.test_collect_now import CollectNowTestCase

CONTROLLER = "razorpay_payment.razorpay.doctype.razorpay_settings.razorpay_settings"
ERPNEXT_INSTALLED = "erpnext" in frappe.get_installed_apps()

ON = frappe._dict({fees.SETTING: 1})
OFF = frappe._dict({fees.SETTING: 0})


def charge(account, on):
	"""Set the account's payer_pays_charge on a mocked account."""
	account.get.side_effect = lambda key, default=None: on if key == fees.SETTING else default
	return account


class TestCoveredAmount(TestCase):
	def test_the_exact_amount_always_matches(self):
		for settings in (ON, OFF):
			self.assertEqual(fees.covered_amount(settings, {"amount": 25000, "fee": 590}, 25000), 25000)

	def test_the_charge_is_accepted_only_with_the_setting_on(self):
		payment = {"amount": 25590, "fee": 590, "status": "captured"}
		self.assertEqual(fees.covered_amount(ON, payment, 25000), 25000)
		self.assertIsNone(fees.covered_amount(OFF, payment, 25000))
		self.assertIsNone(fees.covered_amount(frappe._dict(), payment, 25000))

	def test_a_captured_payment_must_balance(self):
		for payment in (
			{"amount": 25590, "fee": 100, "status": "captured"},
			{"amount": 25590, "fee": None, "status": "captured"},
			{"amount": 24000, "fee": 590, "status": "captured"},
		):
			with self.subTest(payment=payment):
				self.assertIsNone(fees.covered_amount(ON, payment, 25000))

	def test_an_uncaptured_payment_without_its_fee_is_accepted(self):
		for status in ("created", "authorized", "failed"):
			with self.subTest(status=status):
				payment = {"amount": 25590, "fee": None, "status": status}
				self.assertEqual(fees.covered_amount(ON, payment, 25000), 25000)
				self.assertIsNone(fees.covered_amount(OFF, payment, 25000))
				self.assertIsNone(fees.covered_amount(ON, {**payment, "amount": 24000}, 25000))
		self.assertIsNone(
			fees.covered_amount(ON, {"amount": 25590, "fee": None, "status": "refunded"}, 25000)
		)

	def test_amounts_from_razorpay_must_be_integers(self):
		for amount in ("25000", 25000.0, True, None):
			with self.subTest(amount=amount):
				self.assertIsNone(fees.covered_amount(ON, {"amount": amount}, 25000))
		# the site's own stored amount due may be text on older records
		self.assertEqual(fees.covered_amount(OFF, {"amount": 25000}, "25000"), 25000)
		self.assertIsNone(fees.covered_amount(ON, {"amount": 25000}, None))


class TestCollectNowCharge(CollectNowTestCase):
	def setUp(self):
		super().setUp()
		charge(self.settings, 1)
		self.charged = {**self.payment, "amount": 25590, "fee": 590}

	def test_a_payment_with_the_charge_settles_the_amount_due(self):
		self.fetch.return_value = self.charged
		self.assertEqual(self._verify(payment_id="pay_1"), "completed")
		self.settings.settle_payment_request.assert_called_once_with(
			self.frappe.get_doc.return_value, payment_id="pay_1", amount_due=25000
		)

	def test_the_charge_is_rejected_with_the_setting_off(self):
		charge(self.settings, 0)
		self.fetch.return_value = self.charged
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.settings.settle_payment_request.assert_not_called()

	def test_a_charge_that_does_not_balance_is_rejected(self):
		self.fetch.return_value = {**self.charged, "fee": 100}
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.settings.settle_payment_request.assert_not_called()

	def test_the_authorized_amount_is_captured(self):
		authorized = {**self.charged, "status": "authorized", "fee": None}
		self.fetch.side_effect = [authorized, self.charged]
		self.assertEqual(self._verify(payment_id="pay_1", allow_capture=True), "completed")
		self.assertEqual(self.capture.call_args.kwargs["json"], {"amount": 25590})
		self.settings.settle_payment_request.assert_called_once()

	def test_a_capture_that_does_not_balance_does_not_settle(self):
		authorized = {**self.charged, "status": "authorized", "fee": None}
		self.fetch.side_effect = [authorized, {**self.charged, "fee": 100}]
		self.assertEqual(self._verify(payment_id="pay_1", allow_capture=True), "invalid")
		self.settings.settle_payment_request.assert_not_called()

	def test_a_failed_payment_with_the_charge_is_recorded_as_failed(self):
		failed = {**self.charged, "status": "failed", "fee": None}
		self.fetch.return_value = failed
		self.assertEqual(self._verify(payment_id="pay_1"), "failed")
		self.assertEqual(self.row.status, "Failed")
		self.assertEqual(self._evidence()[-1]["outcome"], "verified")

		self.row.status = "Queued"
		self.fetch.return_value = self._orders(failed)
		self.assertEqual(self._verify(allow_capture=True), "failed")
		self.assertEqual(self.row.status, "Failed")
		self.settings.settle_payment_request.assert_not_called()

	def test_a_captured_payment_that_does_not_balance_is_reported_once(self):
		split = {**self.charged, "fee": 100}
		self.fetch.return_value = split
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.frappe.log_error.assert_called_once()
		self.assertEqual(
			self.frappe.log_error.call_args.kwargs["title"],
			"Razorpay captured payment does not match checkout",
		)
		self.settings.settle_payment_request.assert_not_called()

	def test_the_retry_reports_a_captured_payment_that_does_not_balance(self):
		self.fetch.return_value = self._orders({**self.charged, "fee": 100})
		self.assertEqual(self._verify(allow_capture=True), "invalid")
		self.assertEqual(self.row.status, "Failed")
		self.frappe.log_error.assert_called_once()
		self.settings.settle_payment_request.assert_not_called()

	def test_a_payment_of_another_order_is_not_reported(self):
		self.fetch.return_value = {**self.charged, "order_id": "order_2"}
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.frappe.log_error.assert_not_called()

	def test_a_payment_seen_authorized_then_captured_is_reported(self):
		charge(self.settings, 0)
		self.fetch.return_value = {**self.charged, "status": "authorized"}
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.frappe.log_error.assert_not_called()

		self.fetch.return_value = self.charged
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
		self.frappe.log_error.assert_called_once()
		self.assertEqual(self._evidence()[-1]["provider_status"], "captured")
		self.settings.settle_payment_request.assert_not_called()

	def test_a_malformed_payment_is_recorded_as_a_mismatch(self):
		for payment in ([], {**self.charged, "status": ["captured"]}):
			with self.subTest(payment=payment):
				self.fetch.return_value = payment
				self.assertEqual(self._verify(payment_id="pay_1"), "invalid")
				self.assertEqual(self._evidence()[-1]["outcome"], "mismatch")
				self.assertIsNone(self._evidence()[-1]["provider_status"])
		self.frappe.log_error.assert_not_called()

	def test_the_attempt_records_razorpays_fee(self):
		self.fetch.return_value = self._orders(self.charged)
		self.assertEqual(self._verify(allow_capture=True), "completed")
		self.assertEqual(self.attempts["pay_1"]["amount"], 255.9)
		self.assertEqual(self.attempts["pay_1"]["fee"], 5.9)


class TestBookedAmount(TestCase):
	def _settings(self, **flags):
		settings = object.__new__(RazorpaySettings)
		settings.payer_pays_charge = 1
		settings.flags = frappe._dict(flags)
		return settings

	def test_only_the_amount_due_is_booked(self):
		payment = {"amount": 25590, "fee": 590, "currency": "INR", "status": "captured"}
		settings = self._settings(collect_now_verified_payment=payment, razorpay_amount_due=25000)
		self.assertEqual(settings.get_charged_amount(None), 250.0)

		settings = self._settings(razorpay_payment_id="pay_1", razorpay_amount_due=25000)
		with (
			patch(f"{CONTROLLER}.get_razorpay_auth", return_value=("k", "s")),
			patch(f"{CONTROLLER}.make_get_request", return_value=payment),
		):
			self.assertEqual(settings.get_charged_amount(None), 250.0)

	def test_without_the_setting_the_charged_amount_is_unchanged(self):
		payment = {"amount": 12500, "fee": 300, "currency": "INR", "status": "captured"}
		settings = self._settings(collect_now_verified_payment=payment, razorpay_amount_due=12500)
		settings.payer_pays_charge = 0
		self.assertEqual(settings.get_charged_amount(None), 125.0)

	def test_a_ledger_transaction_is_settled_with_the_charge(self):
		settings = self._settings()
		settings.name = "Razorpay"
		row = frappe._dict(
			provider_transaction_id="pay_1",
			reference_doctype="Sales Order",
			reference_docname="SO-1",
			amount=250.0,
			currency="INR",
		)
		payment = {"id": "pay_1", "amount": 25590, "fee": 590, "currency": "INR", "status": "captured"}
		get_value = frappe.db.get_value
		with (
			patch(f"{CONTROLLER}.frappe.db.table_exists", return_value=True),
			patch(
				f"{CONTROLLER}.frappe.db.get_value",
				side_effect=lambda doctype, *args, **kwargs: (
					row if doctype == "Payment Transaction" else get_value(doctype, *args, **kwargs)
				),
			),
			patch(f"{CONTROLLER}.get_razorpay_auth", return_value=("k", "s")),
			patch(f"{CONTROLLER}.make_get_request", return_value=payment),
			patch(f"{CONTROLLER}.ledger.sync_payment_transaction") as sync,
		):
			self.assertEqual(settings.reconcile_transaction("PT-1"), {"status": "Paid"})
		sync.assert_called_once()


class TestCaptureJobCharge(TestCase):
	def test_the_job_captures_the_authorized_amount(self):
		row = frappe._dict(name="IR-1", data=json.dumps({"razorpay_payment_id": "pay_1", "amount": 25000}))
		controller = charge(MagicMock(), 1)
		controller.flags = frappe._dict()
		controller.get_settings.return_value = MagicMock(api_key="k", api_secret="s")
		query = MagicMock()
		query.set.return_value = query
		query.where.return_value = query
		with (
			patch(f"{CONTROLLER}.accounts.get_checkout_account", return_value=controller),
			patch(f"{CONTROLLER}.frappe.get_doc"),
			patch(f"{CONTROLLER}.frappe.db.count", return_value=1),
			patch(f"{CONTROLLER}.frappe.get_all", return_value=[row]),
			patch(
				f"{CONTROLLER}.make_get_request",
				return_value={"status": "authorized", "amount": 25590, "fee": None},
			),
			patch(
				f"{CONTROLLER}.make_post_request",
				return_value={"status": "captured", "amount": 25590, "fee": 590},
			) as capture,
			patch(f"{CONTROLLER}.ledger.sync_payment_transaction"),
			patch(f"{CONTROLLER}.frappe.qb.update", return_value=query),
			patch(f"{CONTROLLER}.frappe.db.savepoint"),
			patch(f"{CONTROLLER}.frappe.db.release_savepoint"),
			patch(f"{CONTROLLER}.frappe.db.rollback"),
			patch(f"{CONTROLLER}.frappe.log_error") as log_error,
		):
			capture_payment()
		self.assertEqual(capture.call_args.kwargs["json"], {"amount": 25590})
		log_error.assert_not_called()

	def test_the_job_does_not_capture_a_payment_that_does_not_match(self):
		row = frappe._dict(name="IR-1", data=json.dumps({"razorpay_payment_id": "pay_1", "amount": 25000}))
		controller = charge(MagicMock(), 0)
		controller.flags = frappe._dict()
		controller.get_settings.return_value = MagicMock(api_key="k", api_secret="s")
		query = MagicMock()
		query.set.return_value = query
		query.where.return_value = query
		with (
			patch(f"{CONTROLLER}.accounts.get_checkout_account", return_value=controller),
			patch(f"{CONTROLLER}.frappe.db.count", return_value=1),
			patch(f"{CONTROLLER}.frappe.get_all", return_value=[row]),
			patch(f"{CONTROLLER}.make_get_request", return_value={"status": "authorized", "amount": 25590}),
			patch(f"{CONTROLLER}.make_post_request") as capture,
			patch(f"{CONTROLLER}.frappe.qb.update", return_value=query),
			patch(f"{CONTROLLER}.frappe.db.savepoint"),
			patch(f"{CONTROLLER}.frappe.db.release_savepoint"),
			patch(f"{CONTROLLER}.frappe.db.rollback"),
			patch(f"{CONTROLLER}.frappe.log_error"),
		):
			capture_payment()
		capture.assert_not_called()
		controller.authorize_reference.assert_not_called()

	def _run_unbalanced_capture(self, charge_on, error=None):
		row = frappe._dict(
			name="IR-1", data=json.dumps({"razorpay_payment_id": "pay_1", "amount": 25000}), error=error
		)
		controller = charge(MagicMock(), charge_on)
		controller.flags = frappe._dict()
		controller.get_settings.return_value = MagicMock(api_key="k", api_secret="s")
		query = MagicMock()
		query.set.return_value = query
		query.where.return_value = query
		# Razorpay added a charge of 590, but its fee is 590 only if the payer paid all of it
		captured = {"id": "pay_1", "status": "captured", "amount": 25590, "fee": 590}
		with (
			patch(f"{CONTROLLER}.accounts.get_checkout_account", return_value=controller),
			patch(f"{CONTROLLER}.frappe.get_doc"),
			patch(f"{CONTROLLER}.frappe.db.count", return_value=1),
			patch(f"{CONTROLLER}.frappe.get_all", return_value=[row]),
			patch(f"{CONTROLLER}.make_get_request", return_value=captured),
			patch(f"{CONTROLLER}.make_post_request") as capture,
			patch(f"{CONTROLLER}.ledger.sync_payment_transaction") as sync,
			patch(f"{CONTROLLER}.frappe.qb.update", return_value=query),
			patch(f"{CONTROLLER}.frappe.db.set_value") as set_value,
			patch(f"{CONTROLLER}.frappe.db.savepoint"),
			patch(f"{CONTROLLER}.frappe.db.release_savepoint"),
			patch(f"{CONTROLLER}.frappe.db.rollback"),
			patch(f"{CONTROLLER}.frappe.log_error") as log_error,
		):
			capture_payment()
		capture.assert_not_called()
		statuses = [arg for call in query.set.call_args_list for arg in call.args]
		return frappe._dict(
			controller=controller, sync=sync, set_value=set_value, log_error=log_error, statuses=statuses
		)

	def test_the_job_reports_a_capture_that_does_not_balance_once(self):
		first = self._run_unbalanced_capture(0)
		first.controller.authorize_reference.assert_not_called()
		first.sync.assert_not_called()
		first.log_error.assert_called_once()
		first.set_value.assert_called_once_with(
			"Integration Request", "IR-1", "error", UNBALANCED_CAPTURE, update_modified=False
		)
		# the provider capture cannot be undone, so the row is neither Failed nor Completed
		self.assertEqual(first.statuses, [])

		again = self._run_unbalanced_capture(0, error=UNBALANCED_CAPTURE)
		again.controller.authorize_reference.assert_not_called()
		again.log_error.assert_not_called()
		again.set_value.assert_not_called()
		self.assertEqual(again.statuses, [])

	def test_the_job_settles_it_once_the_account_is_corrected(self):
		run = self._run_unbalanced_capture(1, error=UNBALANCED_CAPTURE)
		run.controller.authorize_reference.assert_called_once()
		run.sync.assert_called_once()
		run.log_error.assert_not_called()
		self.assertIn("Completed", run.statuses)


@skipUnless(ERPNEXT_INSTALLED, "the Payment Entry settlement branch needs ERPNext")
class TestWebhookCharge(TestCase):
	def _event(self):
		return {
			"event": "payment.captured",
			"payload": {
				"payment": {
					"entity": {
						"id": "pay_001",
						"status": "captured",
						"order_id": "order_001",
						"amount": 10236,
						"fee": 236,
						"currency": "INR",
					}
				}
			},
		}

	def _route(self, settings):
		order = {
			"id": "order_001",
			"amount": 10000,
			"notes": {"reference_doctype": "Payment Request", "reference_docname": "PR-001"},
		}
		with (
			patch("razorpay_payment.gateway.reconciliation.make_get_request", return_value=order),
			patch("razorpay_payment.gateway.reconciliation.get_razorpay_auth", return_value=("k", "s")),
			patch("razorpay_payment.gateway.reconciliation.frappe.db.exists", side_effect=[False, True]),
			patch("razorpay_payment.gateway.reconciliation.frappe.get_doc") as get_doc,
		):
			get_doc.return_value = MagicMock(doctype="Payment Request")
			return route_event(self._event(), settings), get_doc.return_value

	def test_a_captured_payment_with_the_charge_settles_the_amount_due(self):
		settings = charge(MagicMock(), 1)
		result, pr = self._route(settings)
		self.assertEqual(result["status_label"], "Processed")
		settings.settle_payment_request.assert_called_once_with(pr, payment_id="pay_001", amount_due=10000)

	def test_the_charge_is_rejected_with_the_setting_off(self):
		settings = charge(MagicMock(), 0)
		with self.assertRaises(frappe.ValidationError):
			self._route(settings)
		settings.settle_payment_request.assert_not_called()

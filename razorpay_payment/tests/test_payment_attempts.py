import json
from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase
from frappe.utils import get_system_timezone
from payment_core.payment_receipt import _add_hook_details
from payment_core.payment_status import resolve_status, verify_params

from razorpay_payment.gateway import collect_now
from razorpay_payment.tests.test_collect_now import CollectNowTestCase, status_query

CREATED_AT = 1764000000


class TestPaymentAttempts(CollectNowTestCase):
	def _payment(self, payment_id, status, **fields):
		return {**self.payment, "id": payment_id, "status": status, "created_at": CREATED_AT, **fields}

	def test_every_attempt_on_the_order_is_kept(self):
		failed = self._payment(
			"pay_0",
			"failed",
			method="netbanking",
			error_code="BAD_REQUEST_ERROR",
			error_reason="payment_failed",
		)
		other_order = self._payment("pay_9", "failed", order_id="order_other")
		self.fetch.return_value = self._orders(failed, self._payment("pay_1", "captured"), other_order)
		self.assertEqual(self._verify(), "completed")

		self.assertEqual(set(self.attempts), {"pay_0", "pay_1"})
		self.assertEqual(self.attempts["pay_0"]["status"], "Failed")
		self.assertEqual(self.attempts["pay_0"]["error_code"], "BAD_REQUEST_ERROR")
		self.assertEqual(self.attempts["pay_0"]["method"], "netbanking")
		self.assertEqual(self.attempts["pay_1"]["status"], "Captured")
		self.assertEqual(self.attempts["pay_1"]["amount"], 250.0)
		self.assertEqual(
			(self.attempts["pay_1"]["reference_doctype"], self.attempts["pay_1"]["reference_docname"]),
			("Payment Request", "PR-1"),
		)
		self.assertEqual(self.attempts["pay_1"]["integration_request"], "IR-1")
		expected = datetime.fromtimestamp(CREATED_AT, UTC).astimezone(ZoneInfo(get_system_timezone()))
		self.assertEqual(self.attempts["pay_1"]["attempted_at"], expected.replace(tzinfo=None))

	def test_repeat_checks_update_the_same_row(self):
		self.fetch.return_value = self._payment("pay_1", "authorized")
		self.assertEqual(self._verify(payment_id="pay_1"), "pending")
		self.fetch.return_value = self._payment("pay_1", "captured")
		self.assertEqual(self._verify(payment_id="pay_1"), "completed")
		self.assertEqual(list(self.attempts), ["pay_1"])
		self.assertEqual(self.attempts["pay_1"]["status"], "Captured")

	def test_browser_reports_only_add_to_razorpay_rows(self):
		report = {"code": "BAD_REQUEST_ERROR", "metadata": {"payment_id": "pay_1", "order_id": "order_1"}}
		# unsigned, so a report alone never creates a row
		collect_now.record_client_failure("IR-1", report)
		self.assertEqual(self.attempts, {})

		self.fetch.return_value = self._payment("pay_1", "failed", error_code="GATEWAY_ERROR")
		self.assertEqual(self._verify(payment_id="pay_1"), "failed")
		collect_now.record_client_failure("IR-1", {**report, "description": "Declined"})
		self.assertEqual(self.attempts["pay_1"]["status"], "Failed")
		# Razorpay's error stays; the report only fills what Razorpay left empty
		self.assertEqual(self.attempts["pay_1"]["error_code"], "GATEWAY_ERROR")
		self.assertEqual(self.attempts["pay_1"]["error_description"], "Declined")
		self.assertEqual(len(self.attempts), 1)

	def test_a_report_with_an_unknown_payment_adds_no_row(self):
		for metadata in ({"payment_id": "pay_9", "order_id": "order_1"}, {"order_id": "order_other"}):
			collect_now.record_client_failure("IR-1", {"code": "X", "metadata": metadata})
		self.assertEqual(self.attempts, {})

	def test_a_report_never_touches_another_checkouts_row(self):
		self.attempts["pay_1"] = {"integration_request": "IR-2", "status": "Failed"}
		report = {"description": "Declined", "metadata": {"payment_id": "pay_1", "order_id": "order_1"}}
		collect_now.record_client_failure("IR-1", report)
		self.assertEqual(self.attempts["pay_1"], {"integration_request": "IR-2", "status": "Failed"})

	def test_razorpay_data_rebinds_an_existing_row(self):
		self.attempts["pay_1"] = {
			"integration_request": "IR-old",
			"order_id": "order_old",
			"reference_doctype": "Payment Request",
			"reference_docname": "PR-old",
		}
		self.assertEqual(self._verify(payment_id="pay_1"), "completed")
		self.assertEqual(
			(
				self.attempts["pay_1"]["integration_request"],
				self.attempts["pay_1"]["order_id"],
				self.attempts["pay_1"]["reference_docname"],
				self.attempts["pay_1"]["status"],
			),
			("IR-1", "order_1", "PR-1", "Captured"),
		)

	def test_the_bank_reference_comes_from_razorpay(self):
		cases = (
			("netbanking", {"bank_transaction_id": "6463584"}, "6463584"),
			("upi", {"rrn": "412345678901", "upi_transaction_id": "AXL1"}, "412345678901"),
			("upi", {"rrn": None, "upi_transaction_id": "AXL1"}, "AXL1"),
			("card", {"auth_code": "828553", "authentication_reference_number": "x"}, "828553"),
			("wallet", {}, None),
			("emi", None, None),
		)
		for method, acquirer_data, expected in cases:
			with self.subTest(method=method, acquirer_data=acquirer_data):
				self.attempts.clear()
				self.row.update(status="Queued", output="")
				self.fetch.return_value = self._payment(
					"pay_1", "captured", method=method, acquirer_data=acquirer_data
				)
				self.assertEqual(self._verify(payment_id="pay_1"), "completed")
				self.assertEqual(self.attempts["pay_1"].get("bank_reference"), expected)

	def test_only_bank_references_are_kept_as_evidence(self):
		acquirer_data = {"rrn": "412345678901", "authentication_reference_number": "secret"}
		self.fetch.return_value = self._payment("pay_1", "captured", acquirer_data=acquirer_data)
		self.assertEqual(self._verify(payment_id="pay_1"), "completed")
		responses = [call["response"] for entry in self._evidence() for call in entry.get("calls", [])]
		self.assertIn({"rrn": "412345678901"}, [response.get("acquirer_data") for response in responses])

	def test_a_later_check_without_acquirer_data_keeps_the_reference(self):
		self.fetch.return_value = self._payment(
			"pay_1", "captured", acquirer_data={"bank_transaction_id": "6463584"}
		)
		self.assertEqual(self._verify(payment_id="pay_1"), "completed")
		self.row.status = "Queued"
		self.fetch.return_value = self._payment("pay_1", "captured")
		self.assertEqual(self._verify(payment_id="pay_1"), "completed")
		self.assertEqual(self.fetch.call_count, 2)
		self.assertEqual(self.attempts["pay_1"]["bank_reference"], "6463584")


class TestPaymentStatusProvider(CollectNowTestCase):
	def setUp(self):
		super().setUp()
		self.ir = _dict(
			integration_request_service="Razorpay",
			reference_doctype="Payment Request",
			reference_docname="PR-1",
			status="Completed",
			data=json.dumps({**self.checkout, "razorpay_payment_id": "pay_1"}),
			output="",
			modified=datetime(2026, 11, 25, 10, 0),
		)
		self.attempt = _dict(attempted_at=datetime(2026, 11, 25, 9, 59), method="netbanking")
		self.frappe.db.get_value.side_effect = lambda doctype, name, fields, **kwargs: (
			self.ir if doctype == "Integration Request" else self.attempt
		)
		self.payable = self.enterContext(patch.object(collect_now, "is_payable", return_value=True))

	def _status(self, reference=("Payment Request", "PR-1"), transaction="IR-1"):
		return collect_now.payment_status(*reference, transaction)

	def test_status_shows_the_saved_order(self):
		status = self._status()
		self.assertEqual(status["state"], "success")
		self.assertEqual(
			(status["reference"], status["order_id"], status["payment_id"], status["method"]),
			("PR-1", "order_1", "pay_1", "netbanking"),
		)
		# minor units in the checkout, major units on the page
		self.assertEqual((status["amount"], status["currency"]), (250, "INR"))
		self.assertEqual(status["paid_at"], self.attempt.attempted_at)
		self.assertIsNone(status["retry_url"])

	def test_state_follows_the_saved_status(self):
		for ir_status, state in (
			("Failed", "failed"),
			("Cancelled", "not_applied"),
			("Queued", "pending"),
			("Authorized", "pending"),
		):
			self.ir.status = ir_status
			self.assertEqual(self._status()["state"], state)

		self.ir.status = "Failed"
		self.assertEqual(self._status()["retry_url"], "/razorpay_checkout?token=IR-1")
		self.payable.return_value = False
		self.assertIsNone(self._status()["retry_url"])

	def test_a_reported_failure_offers_a_retry_while_nothing_is_authorized(self):
		self.ir.update(
			status="Queued",
			output=json.dumps([{"source": "browser", "outcome": "client_reported_failure"}]),
		)
		status = self._status()
		# unsigned, so still pending, but the payer may try again
		self.assertEqual(status["state"], "pending")
		self.assertEqual(status["retry_url"], "/razorpay_checkout?token=IR-1")
		self.assertTrue(status["message"])

		self.ir.status = "Authorized"
		self.assertIsNone(self._status()["retry_url"])
		self.ir.status = "Queued"
		self.payable.return_value = False
		self.assertIsNone(self._status()["retry_url"])

		self.payable.return_value = True
		self.ir.output = ""
		self.assertEqual((self._status()["retry_url"], self._status()["message"]), (None, None))

	def test_only_a_bound_status_verified_checkout_answers(self):
		self.assertIsNone(self._status(transaction=None))
		self.assertIsNone(self._status(reference=("Payment Request", "PR-2")))
		for row in (
			None,
			_dict(self.ir, integration_request_service="Stripe"),
			_dict(self.ir, data=json.dumps({"order_id": "order_1"})),
		):
			self.frappe.db.get_value.side_effect = lambda *args, row=row, **kwargs: row
			self.assertIsNone(self._status())

	def test_payment_core_uses_the_provider(self):
		self.ir.status = "Failed"
		status = resolve_status("Payment Request", "PR-1", "IR-1")
		self.assertEqual((status["state"], status["retry_url"]), ("failed", "/razorpay_checkout?token=IR-1"))

	def test_result_link_is_signed_for_the_checkout(self):
		self.frappe.db.get_value.side_effect = lambda *args, **kwargs: _dict(
			reference_doctype="Payment Request",
			reference_docname="PR-1",
			data=json.dumps({**self.checkout, "redirect_to": "/fees"}),
		)
		self.assertEqual(
			verify_params(status_query(collect_now.result_url("IR-1"))),
			{"doctype": "Payment Request", "docname": "PR-1", "transaction": "IR-1", "redirect_to": "/fees"},
		)


class TestAttemptRecord(IntegrationTestCase):
	def test_a_guest_callback_inserts_a_real_attempt(self):
		reference = frappe.get_doc({"doctype": "Note", "title": frappe.generate_hash(length=8)}).insert()
		checkout = (
			frappe.get_doc(
				{
					"doctype": "Integration Request",
					"integration_request_service": "Razorpay",
					"reference_doctype": "Note",
					"reference_docname": reference.name,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		data = {"order_id": "order_site", "reference_doctype": "Note", "reference_docname": reference.name}
		user = frappe.session.user
		self.addCleanup(frappe.set_user, user)
		frappe.set_user("Guest")

		collect_now._insert_attempt(checkout, data, "pay_site1", {"status": "Failed", "currency": "INR"})

		row = frappe.db.get_value(
			collect_now.ATTEMPT,
			"pay_site1",
			["name", "integration_request", "order_id", "reference_docname", "status"],
			as_dict=True,
		)
		self.assertEqual(
			(row.name, row.integration_request, row.order_id, row.reference_docname, row.status),
			("pay_site1", checkout, "order_site", reference.name, "Failed"),
		)


class TestReceiptBankReference(IntegrationTestCase):
	def _attempt(self, status, bank_reference):
		payment_id = f"pay_{frappe.generate_hash(length=10)}"
		frappe.get_doc(
			{
				"doctype": collect_now.ATTEMPT,
				"payment_id": payment_id,
				"status": status,
				"currency": "INR",
				"bank_reference": bank_reference,
			}
		).insert()
		return payment_id

	def _details(self, reference_no):
		context = _dict(details=[])
		_add_hook_details(_dict(reference_no=reference_no), context)
		return [(row.label, row.value) for row in context.details]

	def test_the_receipt_shows_the_bank_reference(self):
		payment_id = self._attempt("Captured", "6463584")
		self.assertEqual(self._details(payment_id), [("Bank Reference No", "6463584")])

	def test_the_receipt_has_no_row_without_a_captured_reference(self):
		cases = (
			("not captured", self._attempt("Failed", "6463584")),
			("no reference", self._attempt("Captured", None)),
			("no attempt", "pay_unknown123"),
			("not a Razorpay payment", "NEFT-123"),
			("no reference no", None),
		)
		for case, reference_no in cases:
			with self.subTest(case=case):
				self.assertEqual(self._details(reference_no), [])

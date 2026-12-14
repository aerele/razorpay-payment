import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

from frappe import _dict

from razorpay_payment.gateway import collect_now
from razorpay_payment.razorpay.doctype.razorpay_settings import razorpay_settings
from razorpay_payment.templates.pages import razorpay_checkout
from razorpay_payment.tests.test_collect_now import CollectNowTestCase, status_link

SIGNATURE = hmac.new(b"secret", b"order_1|pay_1", hashlib.sha256).hexdigest()


class TestEmbeddedCheckout(CollectNowTestCase):
	def setUp(self):
		super().setUp()
		self.checkout[collect_now.CHECKOUT_MODE] = collect_now.EMBEDDED
		self.checkout.update(
			title="Fees", description="Term 1", payer_name="Asha", payer_email="asha@example.com"
		)
		self.row.data = json.dumps(self.checkout)
		self.service = "Razorpay"

	def _page(self, **form):
		"""Patch the checkout page module; the verifier keeps the shared collect_now mocks."""
		page = self.enterContext(patch.object(razorpay_checkout, "frappe"))
		page.form_dict = _dict(form)
		page.local.response = {}
		self.enterContext(patch.object(razorpay_checkout, "get_checkout_account", return_value=self.settings))
		page.db.get_value.side_effect = lambda doctype, name, fields, **kwargs: _dict(
			integration_request_service=self.service, data=self.row.data
		)
		page.redirect_to_message.side_effect = self._message
		self.enterContext(patch.object(razorpay_checkout, "get_url", side_effect=lambda path: path))
		return page

	def _message(self, title, html, **kwargs):
		self.page.local.response["location"] = f"/message?title={title}"

	def _callback(self, token="IR-1", **form):
		self.page = self._page(token=token, **form)
		razorpay_checkout.embedded_callback(token)
		return self.page.local.response

	def test_mode_is_bound_when_the_link_is_created(self):
		with (
			patch.object(razorpay_settings, "frappe") as frappe,
			patch.object(razorpay_settings, "guard_payment_reference"),
			patch.object(razorpay_settings, "assert_reference_payable"),
			patch.object(razorpay_settings, "is_subscription_reference", return_value=False),
			patch.object(razorpay_settings, "get_url", side_effect=lambda url: url),
			patch.object(razorpay_settings.ledger, "ensure_payment_transaction"),
			patch.object(razorpay_settings.ledger, "sync_payment_transaction"),
		):
			frappe.get_meta.return_value.has_field.return_value = False
			frappe.db.table_exists.return_value = False
			self.settings.create_order.return_value = {"id": "order_1", "integration_request": "IR-1"}
			for verified, embedded, expected in ((1, 1, True), (1, 0, False), (0, 1, False)):
				values = {collect_now.POLICY: verified, collect_now.EMBEDDED_SETTING: embedded}
				self.settings.get.side_effect = values.get
				razorpay_settings.RazorpaySettings.get_payment_url(
					self.settings,
					reference_doctype="Payment Request",
					reference_docname="PR-1",
					**{collect_now.CHECKOUT_MODE: collect_now.EMBEDDED},
				)
				order = self.settings.create_order.call_args.kwargs
				self.assertEqual(order.get(collect_now.CHECKOUT_MODE) == collect_now.EMBEDDED, expected)

	def test_embedded_mode_requires_status_verification(self):
		self.settings.get.side_effect = {collect_now.EMBEDDED_SETTING: 1, collect_now.POLICY: 0}.get
		with patch.object(razorpay_settings, "frappe") as frappe:
			frappe.throw.side_effect = ValueError
			with self.assertRaises(ValueError):
				razorpay_settings.RazorpaySettings.validate(self.settings)

	def test_form_uses_only_the_stored_checkout(self):
		page = self._page(token="IR-1", amount="1", order_id="order_evil")
		page.db.get_value.side_effect = lambda *args, **kwargs: self.row.data
		self.settings.get_settings.return_value.api_key = "rzp_test_key"
		self.enterContext(patch.object(razorpay_checkout, "validate_integration_request"))
		self.enterContext(patch.object(razorpay_checkout, "guard_payment_reference"))
		self.enterContext(patch.object(razorpay_checkout, "is_payable", return_value=True))
		context = _dict()
		razorpay_checkout.get_context(context)

		fields = dict(context.embedded_fields)
		self.assertTrue(context.embedded)
		self.assertEqual(context.embedded_checkout_url, "https://api.razorpay.com/v1/checkout/embedded")
		self.assertEqual(fields["key_id"], "rzp_test_key")
		self.assertEqual(fields["order_id"], "order_1")
		self.assertEqual(fields["amount"], 25000)
		self.assertEqual(fields["prefill[email]"], "asha@example.com")
		self.assertEqual(fields["notes[reference_docname]"], "PR-1")
		self.assertEqual(
			fields["callback_url"], f"/api/method/{razorpay_checkout.EMBEDDED_CALLBACK}?token=IR-1"
		)
		self.assertEqual(fields["cancel_url"], "/razorpay_checkout?token=IR-1&cancelled=1")
		self.assertFalse(context.embedded_cancelled)

		# Razorpay's hosted page cannot be completed with an invalid prefilled email, so none is sent.
		self.row.data = json.dumps({**self.checkout, "payer_email": "Administrator"})
		context = _dict()
		razorpay_checkout.get_context(context)
		self.assertNotIn("prefill[email]", dict(context.embedded_fields))

		self.row.data = json.dumps({**self.checkout, collect_now.CHECKOUT_MODE: None})
		context = _dict()
		razorpay_checkout.get_context(context)
		self.assertFalse(context.embedded)
		self.assertNotIn("embedded_fields", context)

	def test_verified_payment_settles_once_and_redirects(self):
		form = {
			"razorpay_payment_id": "pay_1",
			"razorpay_order_id": "order_1",
			"razorpay_signature": SIGNATURE,
		}
		for _attempt in range(2):
			response = self._callback(**form)
			self.assertEqual(response["type"], "redirect")
			self.assertEqual(response["location"], status_link())
		self.settings.settle_payment_request.assert_called_once()
		self.assertEqual(self.row.status, "Completed")

	def test_untrusted_callbacks_settle_nothing(self):
		bad_signature = {
			"razorpay_payment_id": "pay_1",
			"razorpay_order_id": "order_1",
			"razorpay_signature": "x",
		}
		other_order = {**bad_signature, "razorpay_order_id": "order_2", "razorpay_signature": SIGNATURE}
		for form in (bad_signature, other_order):
			self.assertEqual(self._callback(**form)["location"], "/payment-failed")

		signed = {**bad_signature, "razorpay_signature": SIGNATURE}
		self.service = "Stripe"
		self.assertEqual(self._callback(**signed)["location"], "/payment-failed")
		self.service = "Razorpay"
		self.row.data = json.dumps({**self.checkout, collect_now.CHECKOUT_MODE: None})
		self.assertEqual(self._callback(**signed)["location"], "/payment-failed")

		self.fetch.assert_not_called()
		self.settings.settle_payment_request.assert_not_called()

	def test_reported_failure_is_confirmed_with_razorpay(self):
		self.fetch.return_value = {
			**self.payment,
			"id": "pay_2",
			"status": "failed",
			"error_code": "BAD_REQUEST_ERROR",
			"error_reason": "payment_failed",
		}
		response = self._callback(
			**{
				"error[code]": "BAD_REQUEST_ERROR",
				"error[description]": "Payment failed",
				"error[reason]": "payment_failed",
				"error[metadata]": json.dumps({"payment_id": "pay_2", "order_id": "order_1"}),
			}
		)
		self.assertEqual(response["location"], status_link())
		# Razorpay's data is read first; the browser report only adds to it
		check, browser = self._evidence()
		self.assertEqual((browser["source"], browser["payment_id"]), ("browser", "pay_2"))
		self.assertEqual((check["outcome"], check["provider_status"]), ("verified", "failed"))
		self.fetch.assert_called_once_with(
			f"{collect_now.RAZORPAY_API_BASE}/payments/pay_2",
			auth=("sandbox", "secret"),
			timeout=collect_now.STATUS_API_TIMEOUT,
		)
		self.assertEqual(self.row.status, "Failed")
		self.assertEqual(self.attempts["pay_2"]["status"], "Failed")
		self.assertEqual(self.attempts["pay_2"]["error_code"], "BAD_REQUEST_ERROR")
		# Razorpay gave no description, so the browser's fills the gap
		self.assertEqual(self.attempts["pay_2"]["error_description"], "Payment failed")
		self.settings.settle_payment_request.assert_not_called()

	def test_unconfirmed_failure_report_settles_nothing(self):
		response = self._callback(**{"error[code]": "BAD_REQUEST_ERROR", "error[metadata]": "{}"})
		self.assertEqual(response["location"], status_link())
		self.assertEqual(self._evidence()[-1]["source"], "browser")
		self.assertEqual(self.row.status, "Queued")
		self.fetch.assert_not_called()

	def test_verifier_error_shows_pending_and_rolls_back(self):
		with patch.object(collect_now, "verify_and_settle", side_effect=RuntimeError):
			response = self._callback(
				razorpay_payment_id="pay_1", razorpay_order_id="order_1", razorpay_signature=SIGNATURE
			)
		self.assertEqual(response["location"], status_link())
		self.page.db.savepoint.assert_called_once_with("embedded_callback")
		self.page.db.rollback.assert_called_once_with(save_point="embedded_callback")
		self.page.log_error.assert_called_once()

	def test_form_errors_are_read_in_either_layout(self):
		flat = {
			"error[code]": "X",
			"error[metadata][payment_id]": "pay_2",
			"error[metadata][order_id]": "order_1",
		}
		self.assertEqual(
			collect_now.parse_form_error(flat),
			{"code": "X", "metadata": {"payment_id": "pay_2", "order_id": "order_1"}},
		)
		self.assertEqual(
			collect_now.parse_form_error({"error[code]": "X", "error[metadata]": "{not json"}),
			{"code": "X", "metadata": {}},
		)
		self.assertIsNone(collect_now.parse_form_error({"token": "IR-1"}))
		self.assertIsNone(collect_now.parse_form_error(MagicMock(items=lambda: [])))

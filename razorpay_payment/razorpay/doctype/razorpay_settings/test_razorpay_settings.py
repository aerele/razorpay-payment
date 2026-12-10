# Copyright (c) 2024, Frappe Technologies and contributors
# License: MIT. See LICENSE

import frappe
from frappe.tests import IntegrationTestCase
from payment_core.api.gateway import GatewayControllerMixin
from payment_core.utils import guard_payment_reference

from razorpay_payment.razorpay.doctype.razorpay_settings.razorpay_settings import RazorpaySettings
from razorpay_payment.tests.utils import make_account


class TestRazorpaySettings(IntegrationTestCase):
	def test_controller_implements_v1_contract(self):
		self.assertTrue(issubclass(RazorpaySettings, GatewayControllerMixin))
		self.assertTrue(hasattr(RazorpaySettings, "get_payment_url"))
		self.assertTrue(hasattr(RazorpaySettings, "validate_transaction_currency"))

	def test_guard_rejects_unknown_reference(self):
		with self.assertRaises(frappe.PermissionError):
			guard_payment_reference("Payment Request", "does-not-exist-xyz")

	def test_gateway_registered(self):
		account = make_account()
		self.assertTrue(frappe.db.exists("Payment Gateway", account.payment_gateway))
		self.assertEqual(
			frappe.db.get_value("Payment Gateway", account.payment_gateway, "gateway_controller"),
			account.name,
		)

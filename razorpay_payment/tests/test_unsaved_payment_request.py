# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT

from unittest import skipUnless
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from razorpay_payment.razorpay.doctype.razorpay_settings.razorpay_settings import RazorpaySettings
from razorpay_payment.tests.utils import make_account

ERPNEXT_INSTALLED = "erpnext" in frappe.get_installed_apps()
NAME = "_Test Unsaved Payment Request"


class OrderCreated(Exception):
	"""Stops get_payment_url once it reaches order creation."""


@skipUnless(ERPNEXT_INSTALLED, "Payment Request is ERPNext's")
class TestUnsavedPaymentRequest(IntegrationTestCase):
	def setUp(self):
		self.account = make_account()
		self._payment_request(docstatus=0)

	def _payment_request(self, docstatus):
		frappe.db.delete("Payment Request", NAME)
		# only the stored row matters here, so ERPNext's validation is not run
		doc = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"payment_request_type": "Inward",
				"grand_total": 3000,
				"currency": "INR",
				"docstatus": docstatus,
			}
		)
		doc.name = NAME
		doc.db_insert()

	def _get_payment_url(self, **kwargs):
		"""Call it as ERPNext does from the Payment Request's before_submit."""
		with patch.object(RazorpaySettings, "create_order", side_effect=OrderCreated) as create_order:
			try:
				self.account.get_payment_url(
					reference_doctype="Payment Request", reference_docname=NAME, currency="INR", **kwargs
				)
			except OrderCreated:
				pass
		return create_order

	def test_a_draft_submitted_with_an_unsaved_amount_creates_no_order(self):
		before = frappe.db.count("Integration Request")
		with self.assertRaisesRegex(frappe.ValidationError, "Save Payment Request"):
			self._get_payment_url(amount=1000)
		self.assertEqual(frappe.db.count("Integration Request"), before)

	def test_a_saved_amount_creates_the_order(self):
		for amount in (3000, 3000.0, "3000", 3000.001, None):
			with self.subTest(amount=amount):
				create_order = self._get_payment_url(amount=amount)
				self.assertEqual(create_order.call_args.kwargs["amount"], 3000)

	def test_a_submitted_payment_request_uses_its_saved_amount(self):
		self._payment_request(docstatus=1)
		create_order = self._get_payment_url(amount=1000)
		self.assertEqual(create_order.call_args.kwargs["amount"], 3000)

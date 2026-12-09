# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT. See LICENSE
#
# Unit tests for Razorpay subscription reconciliation (no live API calls).

import json
from unittest import skipUnless
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from payment_core.tests.gateway_account_utils import make_gateway_account

from razorpay_payment.gateway.reconciliation import (
	_find_linked_subscription,
	route_event,
	sweep_pending,
)
from razorpay_payment.gateway.subscriptions import get_plan_payment_gateway, sync_razorpay_plan


def _build_subscription_event(
	event_id="evt_sub_001",
	event_type="subscription.charged",
	subscription_id="sub_001",
	payment_id="pay_001",
	erpnext_subscription="SUB-001",
	amount=50000,
	currency="INR",
	current_start=1722729600,
	current_end=1725408000,
):
	"""Build a mock Razorpay subscription webhook payload.

	amount is in minor units (50000 paise = ₹500).
	current_start/current_end are Unix timestamps for the billing period.
	"""
	return {
		"entity": "event",
		"event": event_type,
		"id": event_id,
		"payload": {
			"payment": {
				"entity": {
					"id": payment_id,
					"status": "captured",
					"subscription_id": subscription_id,
					"amount": amount,
					"currency": currency,
				}
			},
			"subscription": {
				"entity": {
					"id": subscription_id,
					"status": "active",
					"customer_id": "cust_001",
					"current_start": current_start,
					"current_end": current_end,
					"notes": {"erpnext_subscription": erpnext_subscription},
				}
			},
		},
	}


ERPNEXT_INSTALLED = "erpnext" in frappe.get_installed_apps()

if ERPNEXT_INSTALLED:
	from erpnext.tests.utils import BootStrapTestData


class TestRazorpaySubscriptions(IntegrationTestCase):
	def test_subscription_charged_settles_sales_invoice(self):
		"""subscription.charged creates a PE against the period SI."""
		settings = MagicMock(name="RS")
		event = _build_subscription_event()

		with (
			patch("razorpay_payment.gateway.reconciliation.frappe.db.exists", return_value=False),
			patch(
				"razorpay_payment.gateway.reconciliation._find_linked_subscription",
				return_value="SUB-001",
			),
			patch(
				"razorpay_payment.gateway.reconciliation._find_unpaid_sales_invoice",
				return_value="SI-001",
			),
			patch("razorpay_payment.gateway.reconciliation.frappe.db.get_value", return_value=500.0),
			patch("erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry") as get_pe,
		):
			result = route_event(event, settings)

		get_pe.assert_called_once_with("Sales Invoice", "SI-001", party_amount=500.0)
		self.assertEqual(get_pe.return_value.reference_no, "pay_001")
		self.assertEqual(result["status_label"], "Processed")
		self.assertEqual(result["reference_doctype"], "Sales Invoice")

	def test_subscription_charged_skips_duplicate_payment_id(self):
		"""Second webhook for same payment_id → Ignored (ledger dedupe)."""
		settings = MagicMock(name="RS")
		event = _build_subscription_event()

		with patch("razorpay_payment.gateway.reconciliation.frappe.db.exists", return_value=True):
			result = route_event(event, settings)

		self.assertEqual(result["status_label"], "Ignored")

	def test_subscription_charged_self_heals_missing_link(self):
		"""When the custom field is empty, _find_linked_subscription fetches the
		subscription from Razorpay and re-stamps the link from its notes."""
		settings = MagicMock(name="RS")

		# Custom-field lookup misses (returns None); the Razorpay GET then returns
		# the subscription with notes.erpnext_subscription, which is re-stamped.
		heal_resp = {
			"id": "sub_001",
			"customer_id": "cust_001",
			"notes": {"erpnext_subscription": "SUB-001"},
		}

		with (
			patch(
				"razorpay_payment.gateway.reconciliation._subscription_from_razorpay_id",
				return_value=None,
			),
			patch(
				"razorpay_payment.gateway.reconciliation.make_get_request",
				return_value=heal_resp,
			),
			patch("razorpay_payment.gateway.reconciliation.frappe.db.exists", return_value=True),
			patch("razorpay_payment.gateway.reconciliation.link_razorpay_subscription") as link_fn,
		):
			result = _find_linked_subscription("sub_001", settings)

		# Self-heal re-stamped the link before returning the resolved name.
		link_fn.assert_called_once_with("SUB-001", "sub_001")
		self.assertEqual(result, "SUB-001")

	def test_subscription_charged_generates_si_if_missing(self):
		"""If no unpaid SI exists, force-generate one via Subscription.process()."""
		settings = MagicMock(name="RS")
		event = _build_subscription_event()

		call_count = {"find": 0}

		def mock_find(erpnext_sub, *args):
			call_count["find"] += 1
			return None if call_count["find"] == 1 else "SI-002"

		sub_doc = MagicMock(name="Subscription")
		sub_doc.next_billing_period_start = "2026-01-01"  # past date — passes the future guard

		with (
			patch("razorpay_payment.gateway.reconciliation.frappe.db.exists", return_value=False),
			patch(
				"razorpay_payment.gateway.reconciliation._find_linked_subscription",
				return_value="SUB-001",
			),
			patch(
				"razorpay_payment.gateway.reconciliation._find_unpaid_sales_invoice",
				side_effect=mock_find,
			),
			patch("razorpay_payment.gateway.reconciliation.frappe.get_doc", return_value=sub_doc),
			patch("razorpay_payment.gateway.reconciliation.frappe.db.get_value", return_value=500.0),
			patch("erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry") as get_pe,
		):
			route_event(event, settings)

		sub_doc.process.assert_called_once()
		get_pe.assert_called_once_with("Sales Invoice", "SI-002", party_amount=500.0)

	def test_subscription_activated_stamps_link(self):
		"""subscription.activated stamps razorpay_subscription_id from notes."""
		settings = MagicMock(name="RS")
		event = _build_subscription_event(event_type="subscription.activated")
		# activated has no payment entity for settlement, only the subscription.
		del event["payload"]["payment"]

		with (
			patch("razorpay_payment.gateway.reconciliation.frappe.db.exists", return_value=True),
			patch("razorpay_payment.gateway.reconciliation.link_razorpay_subscription") as link_fn,
		):
			result = route_event(event, settings)

		link_fn.assert_called_once_with("SUB-001", "sub_001")
		self.assertEqual(result["status_label"], "Processed")
		self.assertEqual(result["reference_doctype"], "Subscription")

	def test_payment_captured_skips_subscription_payments(self):
		"""payment.captured with subscription_id → Ignored (owned by subscription.charged)."""
		settings = MagicMock(name="RS")
		event = {
			"event": "payment.captured",
			"payload": {
				"payment": {
					"entity": {
						"id": "pay_auth_001",
						"status": "captured",
						"subscription_id": "sub_001",
						"notes": {
							"reference_doctype": "Payment Request",
							"reference_docname": "PR-001",
						},
					}
				}
			},
		}

		result = route_event(event, settings)
		self.assertEqual(result["status_label"], "Ignored")

	def test_subscription_cancelled_adds_comment_only(self):
		"""subscription.cancelled adds a comment, does NOT cancel the ERPNext Subscription."""
		settings = MagicMock(name="RS")
		event = _build_subscription_event(event_type="subscription.cancelled")
		del event["payload"]["payment"]

		sub_doc = MagicMock(name="Sub")
		with (
			patch("razorpay_payment.gateway.reconciliation.frappe.get_doc", return_value=sub_doc),
			patch("razorpay_payment.gateway.reconciliation.frappe.db.exists", return_value=True),
		):
			result = route_event(event, settings)

		sub_doc.add_comment.assert_called_once()
		args, _ = sub_doc.add_comment.call_args
		self.assertIn("subscription.cancelled", args[1])
		self.assertEqual(result["status_label"], "Processed")

	def test_sweep_retries_failed_subscription_event(self):
		"""sweep_pending retries a Failed subscription.charged event."""
		# a real _dict: the sweep reads row.get("error") and parses it
		failed_row = frappe._dict(
			name="PWL-SUB-1",
			payload=json.dumps(_build_subscription_event()),
			event_type="subscription.charged",
			error=None,
		)

		settings = MagicMock(name="RS")

		with (
			patch(
				"razorpay_payment.gateway.reconciliation.frappe.get_all",
				return_value=[failed_row],
			),
			patch("razorpay_payment.gateway.reconciliation.frappe.get_doc", return_value=settings),
			patch(
				"razorpay_payment.gateway.reconciliation.route_event",
				side_effect=Exception("DB down"),
			),
			patch("razorpay_payment.gateway.reconciliation.frappe.db.savepoint"),
			patch("razorpay_payment.gateway.reconciliation.frappe.db.rollback"),
			patch("razorpay_payment.gateway.reconciliation.frappe.log_error"),
			patch("razorpay_payment.gateway.reconciliation.mark_failed") as mark,
		):
			sweep_pending()

		mark.assert_called_once()
		self.assertIn("sweep attempt 1", mark.call_args[0][1])


@skipUnless(ERPNEXT_INSTALLED, "Subscription Plan and gateway accounts ship with ERPNext")
class TestPlanPaymentGateway(IntegrationTestCase):
	"""A Subscription Plan's `payment_gateway` holds the Payment Gateway on ERPNext
	develop and a Payment Gateway Account row on version-16."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# a new CI site has no company to hold the gateway account
		if not frappe.db.get_value("Company", {}):
			BootStrapTestData()
		cls.company = frappe.db.get_value("Company", {}, "name")
		abbr = frappe.db.get_value("Company", cls.company, "abbr")
		cls.cash = f"Cash - {abbr}"

	def _gateway(self):
		gateway = f"_Test Razorpay Plan {frappe.generate_hash(length=6)}"
		frappe.get_doc({"doctype": "Payment Gateway", "gateway": gateway}).insert()
		account_row = make_gateway_account(gateway, self.company, self.cash)
		# set after the account: saving the gateway would validate this dynamic link,
		# and no real Razorpay Settings is needed
		frappe.db.set_value(
			"Payment Gateway",
			gateway,
			{"gateway_settings": "Razorpay Settings", "gateway_controller": "_Test Razorpay Account"},
		)
		return gateway, account_row

	def test_plan_gateway_resolves_on_either_layout(self):
		gateway, account_row = self._gateway()
		self.assertEqual(get_plan_payment_gateway(gateway), gateway)
		self.assertEqual(get_plan_payment_gateway(account_row), gateway)
		self.assertIsNone(get_plan_payment_gateway("_Test missing account"))
		self.assertIsNone(get_plan_payment_gateway(None))

	def test_plan_sync_finds_the_razorpay_settings(self):
		gateway, _account_row = self._gateway()
		# no cost, so the sync stops right after resolving the settings
		plan = frappe._dict(price_determination="Fixed Rate", payment_gateway=gateway, cost=0)
		with patch(
			"razorpay_payment.gateway.subscriptions.frappe.get_doc", return_value=frappe._dict()
		) as get_doc:
			sync_razorpay_plan(plan)
		get_doc.assert_called_once_with("Razorpay Settings", "_Test Razorpay Account")

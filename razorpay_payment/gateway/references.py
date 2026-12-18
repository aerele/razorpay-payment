# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT
#
# Razorpay-specific reference helpers. The gateway-agnostic ones (subscription
# flag, success redirect, Payment Request settlement) live in payment_core and
# are re-exported here for callers inside this app.

import json

import frappe
from frappe import _
from frappe.utils import flt, fmt_money
from payment_core.utils import (
	authorize_reference,
	is_subscription_reference,
	settle_payment_request,
	success_redirect,
)

from razorpay_payment.gateway.collect_now import POLICY

__all__ = [
	"CHECKOUT_TRUSTED_FIELDS",
	"assert_reference_payable",
	"authorize_reference",
	"get_razorpay_notes",
	"is_subscription_reference",
	"merge_checkout_params",
	"settle_payment_request",
	"success_redirect",
]

# The checkout binding: what the buyer is paying, and how much. These values
# are minted by get_payment_url into the Integration Request and are the only
# source of truth for settlement — request params with these keys are never
# merged over them.
CHECKOUT_TRUSTED_FIELDS = (
	"order_id",
	"subscription_id",
	"amount",
	"currency",
	"reference_doctype",
	"reference_docname",
	"payment_transaction",
	POLICY,
)


def merge_checkout_params(stored_data, params):
	"""Merge client params over the stored checkout data, trusted fields aside.

	``stored_data`` is the Integration Request's data (the server-minted
	 binding); ``params`` come from the browser. Client values for
	 :data:`CHECKOUT_TRUSTED_FIELDS` are always dropped — no exception for
	 empty stored values, since a token minted before a field existed must
	 not let the request supply it.
	"""
	params = dict(params or {})
	for key in CHECKOUT_TRUSTED_FIELDS:
		params.pop(key, None)
	merged = dict(stored_data or {})
	merged.update(params)
	return merged


def get_razorpay_notes(data=None, integration_request=None):
	"""String notes map for Razorpay Orders / Payments (string → string)."""
	data = data or {}
	notes = {
		"reference_doctype": data.get("reference_doctype"),
		"reference_docname": data.get("reference_docname"),
		"integration_request": integration_request,
		"payment_transaction": data.get("payment_transaction"),
	}
	return {k: str(v) for k, v in notes.items() if v is not None}


def assert_reference_payable(reference_doctype, reference_docname):
	"""Block checkout when the reference is cancelled or already paid."""
	if not (reference_doctype and reference_docname):
		return
	if not frappe.db.exists(reference_doctype, reference_docname):
		frappe.throw(_("Invalid payment reference."), frappe.ValidationError)

	fields = ["docstatus"]
	meta = frappe.get_meta(reference_doctype)
	if meta.has_field("status"):
		fields.append("status")

	row = frappe.db.get_value(reference_doctype, reference_docname, fields, as_dict=True)
	if not row:
		frappe.throw(
			_("Payment reference {0} no longer exists.").format(reference_docname),
			frappe.ValidationError,
		)

	if row.docstatus == 2 or row.get("status") == "Cancelled":
		frappe.throw(
			_("The {0} {1} has been cancelled and cannot be paid.").format(
				_(reference_doctype), frappe.bold(reference_docname)
			)
		)

	if row.get("status") == "Paid":
		if reference_doctype == "Payment Request":
			frappe.throw(
				_("The Payment Request {0} is already paid, cannot process payment twice").format(
					frappe.bold(reference_docname)
				)
			)
		frappe.throw(_("This payment has already been paid."))


def assert_amount_saved(reference_docname, requested, saved, currency=None):
	"""Block a checkout for a draft Payment Request whose amount was changed but not saved.

	ERPNext creates the payment link in the Payment Request's before_submit, before the
	submitted values are written. The order amount is read from the database, so a
	draft submitted with an unsaved amount change would charge the old amount while
	ERPNext records the new one.
	"""
	if requested in (None, "") or saved is None:
		return
	if frappe.db.get_value("Payment Request", reference_docname, "docstatus") != 0:
		return
	precision = frappe.get_precision("Payment Request", "grand_total")
	if flt(requested, precision) == flt(saved, precision):
		return
	frappe.throw(
		_("Save Payment Request {0} before submitting it: its saved amount {1} differs from {2}.").format(
			frappe.bold(reference_docname),
			fmt_money(saved, currency=currency),
			fmt_money(requested, currency=currency),
		)
	)

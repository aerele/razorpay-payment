# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
import json

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, flt, get_url, validate_email_address
from payment_core.utils import guard_payment_reference, validate_integration_request

from razorpay_payment.gateway import collect_now
from razorpay_payment.gateway.accounts import get_checkout_account
from razorpay_payment.gateway.collect_now import POLICY, is_payable, record_client_failure
from razorpay_payment.gateway.references import assert_reference_payable, get_razorpay_notes

no_cache = 1
EMBEDDED_CALLBACK = "razorpay_payment.templates.pages.razorpay_checkout.embedded_callback"

expected_keys = (
	"amount",
	"title",
	"description",
	"reference_doctype",
	"reference_docname",
	"payer_name",
	"payer_email",
	"currency",
)


def get_context(context):
	context.no_cache = 1
	payable = True

	try:
		validate_integration_request(frappe.form_dict["token"])

		# Only the data field is consumed — read it directly (no full-doc load).
		data_json = frappe.db.get_value("Integration Request", frappe.form_dict["token"], "data")
		payment_details = json.loads(data_json)
		account = get_checkout_account(payment_details)
		context.collect_now = cint(payment_details.get(POLICY))
		if context.collect_now:
			# Collect Now skips the payable check at payment time, so a stale link must not open checkout.
			payable = is_payable(payment_details)
			context.api_key = account.get_settings(payment_details).api_key
		else:
			context.api_key = get_api_key(account)
		context.embedded = collect_now.is_embedded(payment_details)

		for key in expected_keys:
			context[key] = payment_details[key]

		# order_id is optional — absent for subscription auth payments (which use
		# subscription_id as the checkout anchor instead).
		context["order_id"] = payment_details.get("order_id") or ""

		context["token"] = frappe.form_dict["token"]
		guard_payment_reference(context["reference_doctype"], context["reference_docname"])
		context["amount"] = flt(context["amount"])
		context["subscription_id"] = (
			payment_details["subscription_id"] if payment_details.get("subscription_id") else ""
		)
		if context.embedded:
			context.embedded_checkout_url = collect_now.EMBEDDED_CHECKOUT_URL
			context.embedded_fields = get_embedded_fields(context.api_key, context["token"], payment_details)
			# After a cancel, wait for the payer instead of sending them straight back.
			context.embedded_cancelled = cint(frappe.form_dict.get("cancelled"))

	except Exception:
		frappe.redirect_to_message(
			_("Invalid Token"),
			_("Seems token you are using is invalid!"),
			http_status_code=400,
			indicator_color="red",
		)

		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect

	if not payable:
		frappe.redirect_to_message(
			_("Payment Not Required"),
			_("This payment request is already paid or is no longer open."),
			http_status_code=400,
			indicator_color="orange",
		)
		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect


def get_embedded_fields(api_key, token, data):
	"""Form fields for Razorpay's hosted page, taken only from the stored checkout data."""
	fields = [
		("key_id", api_key),
		("order_id", data["order_id"]),
		("amount", cint(data["amount"])),
		("currency", data["currency"]),
		("name", data.get("title") or ""),
		("description", data.get("description") or ""),
		("prefill[name]", data.get("payer_name") or ""),
		# An invalid prefilled email blocks the hosted page without letting the payer correct it.
		("prefill[email]", validate_email_address(data.get("payer_email") or "")),
		("callback_url", get_url(f"/api/method/{EMBEDDED_CALLBACK}?token={token}")),
		("cancel_url", get_url(f"/razorpay_checkout?token={token}&cancelled=1")),
	]
	fields += [
		(f"notes[{key}]", value) for key, value in get_razorpay_notes(data, integration_request=token).items()
	]
	return [(name, value) for name, value in fields if value not in (None, "")]


def get_api_key(account):
	api_key = account.api_key
	if cint(frappe.form_dict.get("use_sandbox")):
		api_key = frappe.conf.sandbox_api_key

	return api_key


@frappe.whitelist(  # nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
	allow_guest=True, methods=["POST"]
)
# the payer has already paid: many payers can share one IP (an office or a campus), and the
# token and signature checks inside already protect it
@rate_limit(limit=1000, seconds=60)
def make_payment(
	razorpay_payment_id: str,
	options: str,
	reference_doctype: str,
	reference_docname: str,
	token: str,
	razorpay_order_id: str | None = None,
	razorpay_signature: str | None = None,
):
	# The checkout binding (what is paid, against which reference) is the
	# Integration Request's stored data — minted by get_payment_url when the
	# token was issued. Request-supplied reference names are never trusted:
	# they name what the SERVER must settle, so only the stored values are.
	stored = json.loads(frappe.db.get_value("Integration Request", token, "data") or "{}")
	reference_doctype = stored.get("reference_doctype")
	reference_docname = stored.get("reference_docname")
	if not (reference_doctype and reference_docname):
		frappe.throw(_("Invalid payment token."), frappe.ValidationError)

	# Reject payment endpoints pointed at an arbitrary or non-existent reference.
	# Authenticated callers must also own it; the guest checkout flow is allowed
	# because the Integration Request token (minted by get_payment_url) is the auth.
	guard_payment_reference(reference_doctype, reference_docname)
	if frappe.session.user != "Guest":
		frappe.has_permission(reference_doctype, "read", reference_docname, throw=True)
	if not stored.get(POLICY):
		assert_reference_payable(reference_doctype, reference_docname)

	data = {}

	if isinstance(options, str):
		data = json.loads(options)

	data.update(
		{
			"razorpay_payment_id": razorpay_payment_id,
			"razorpay_order_id": razorpay_order_id,
			"razorpay_signature": razorpay_signature,
			"reference_docname": reference_docname,
			"reference_doctype": reference_doctype,
			"token": token,
		}
	)

	# Frappe commits at request end, before the response reaches the browser.
	return get_checkout_account(stored).create_request(data)


@frappe.whitelist(  # nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
	allow_guest=True, methods=["POST"]
)
@rate_limit(limit=30, seconds=60 * 60)
def record_payment_failure(token: str, error: str):
	"""Store the failure Razorpay Checkout reported to the payer's browser.

	The Integration Request token authorizes the guest call, as in make_payment. The report is
	evidence only: it cannot change the checkout status, which the Status API check decides.
	"""
	if frappe.db.get_value("Integration Request", token, "integration_request_service") != "Razorpay":
		return
	try:
		payload = json.loads(error)
	except ValueError:
		return
	record_client_failure(token, payload)


@frappe.whitelist(  # nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
	allow_guest=True, methods=["POST"]
)
# the payer has already paid: many payers can share one IP (an office or a campus), and the
# token and signature checks inside already protect it
@rate_limit(limit=1000, seconds=60)
def embedded_callback(token: str):
	"""Receive the result Razorpay's hosted page posts back, then redirect the payer.

	The Integration Request token authorizes the guest call, as in make_payment. A success is
	settled only after the signature and Status API checks; a failure is stored as evidence.
	"""
	location = _embedded_result(token, frappe.form_dict)
	# Answer with a redirect so a browser refresh does not post the result again.
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = _site_path(location or frappe.local.response.get("location"))


def _embedded_result(token, form):
	row = frappe.db.get_value(
		"Integration Request", token, ["integration_request_service", "data"], as_dict=True
	)
	stored = json.loads(row.data or "{}") if row and row.integration_request_service == "Razorpay" else {}
	if not collect_now.is_embedded(stored):
		return "/payment-failed"

	if form.get("razorpay_payment_id"):
		params = {
			key: form.get(key) for key in ("razorpay_payment_id", "razorpay_order_id", "razorpay_signature")
		}
		return _verify_embedded(
			token, stored, lambda settings: collect_now.handle_callback(settings, token, stored, params)
		)

	error = collect_now.parse_form_error(form)
	if error is None:
		return collect_now.result_url(token)
	if payment_id := collect_now.reported_payment_id(stored, error):
		# Razorpay's data creates the attempt row first; the browser's error fields are added after.
		_verify_embedded(
			token,
			stored,
			lambda settings: collect_now.verify_and_settle(settings, token, payment_id=payment_id),
		)
	record_client_failure(token, error)
	return collect_now.result_url(token)


def _verify_embedded(token, stored, verify):
	# Undo only the failed verification, not the rest of the request.
	frappe.db.savepoint("embedded_callback")
	try:
		result = verify(get_checkout_account(stored))
	except Exception:
		frappe.db.rollback(save_point="embedded_callback")
		frappe.log_error(title="Razorpay embedded checkout callback failed")
		return collect_now.result_url(token)
	return result.get("redirect_to") if isinstance(result, dict) else collect_now.result_url(token)


def _site_path(location):
	location = location or "/payment-failed"
	return location if location.startswith(("/", "http://", "https://")) else f"/{location}"

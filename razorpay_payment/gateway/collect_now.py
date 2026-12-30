"""Independent Razorpay payment verification for opted-in ERPNext checkouts."""

import json
from datetime import UTC, datetime

import frappe
from frappe import _
from frappe.integrations.utils import make_get_request, make_post_request
from frappe.utils import add_to_date, convert_utc_to_system_timezone, get_datetime, now_datetime
from payment_core.payment_status import get_payment_status_url

from razorpay_payment.gateway.accounts import belongs_to, get_checkout_account
from razorpay_payment.gateway.client import from_minor_units, verify_payment_signature
from razorpay_payment.gateway.constants import RAZORPAY_API_BASE
from razorpay_payment.gateway.fees import covered_amount

POLICY = "require_collect_now_status_verification"
EMBEDDED_SETTING = "use_embedded_checkout"
# Stored on the Integration Request when the link is created.
CHECKOUT_MODE = "checkout_mode"
EMBEDDED = "embedded"
EMBEDDED_CHECKOUT_URL = f"{RAZORPAY_API_BASE}/checkout/embedded"
STATUS_API_TIMEOUT = 10
# Razorpay keeps asking the bank about an unresolved payment for five days (late authorization).
RETRY_WINDOW_DAYS = 5
# Checks continue for one more day so a stuck payment is recorded and reported exactly once.
EXPIRY_GRACE_DAYS = 1
RETRY_STATUSES = ("Queued", "Authorized", "Failed")
# Poll hourly on the first day, then every few hours: most unresolved checkouts are simply abandoned.
HOURLY_RETRY_DAYS = 1
SLOW_RETRY_HOURS = 6
MAX_EVIDENCE = 100
# Unsigned browser reports get a smaller share so they cannot push Status API evidence out.
MAX_BROWSER_EVIDENCE = 20
# Only these provider fields are kept as evidence; payer contact and instrument details are dropped.
PAYMENT_FIELDS = (
	"id",
	"entity",
	"order_id",
	"amount",
	"fee",
	"currency",
	"status",
	"method",
	"captured",
	"amount_refunded",
	"refund_status",
	"error_code",
	"error_description",
	"error_source",
	"error_step",
	"error_reason",
	"created_at",
)
# acquirer_data keys that carry the bank's reference, most useful first: RRN (UPI, cards),
# UPI transaction ID, netbanking bank transaction ID, card authorization code
BANK_REFERENCE_KEYS = ("rrn", "upi_transaction_id", "bank_transaction_id", "auth_code")
CLIENT_ERROR_FIELDS = ("code", "description", "source", "step", "reason")
CLIENT_ERROR_MAX_LENGTH = 140
BANK_REFERENCE_MAX_LENGTH = 140
DEDUPE_KEYS = ("source", "outcome", "payment_id", "provider_status", "error")
ATTEMPT = "Razorpay Payment Attempt"
ATTEMPT_STATUSES = {
	"created": "Created",
	"authorized": "Authorized",
	"captured": "Captured",
	"failed": "Failed",
	"refunded": "Refunded",
}
ATTEMPT_ERROR_FIELDS = ("code", "description", "reason", "source", "step")
# Integration Request status -> payment_core status-page state; anything else is still pending.
STATUS_PAGE_STATES = {"Completed": "success", "Failed": "failed", "Cancelled": "not_applied"}
# verify_and_settle result for a checkout made on another Razorpay account
OTHER_ACCOUNT = "other_account"


def find_checkout(order_id):
	return frappe.db.get_value(
		"Integration Request",
		{"integration_request_service": "Razorpay", "request_id": order_id},
		["name", "reference_doctype", "reference_docname"],
		as_dict=True,
	)


def handle_callback(settings, checkout, data, params):
	payment_id = params.get("razorpay_payment_id")
	signature = params.get("razorpay_signature")
	auth = settings.get_settings(data)
	if (
		not data.get("order_id")
		or not _is_payment_id(payment_id)
		or params.get("razorpay_order_id") != data["order_id"]
		or not isinstance(signature, str)
		or not verify_payment_signature(data["order_id"], payment_id, signature, auth.api_secret)
	):
		return {"redirect_to": "/payment-failed", "status": 401}

	result = verify_and_settle(settings, checkout, payment_id=payment_id)
	if result in ("invalid", OTHER_ACCOUNT):
		return {"redirect_to": "/payment-failed", "status": 400}
	# The status page reads the saved status, so the payer sees what the database records.
	return {"redirect_to": result_url(checkout), "status": 400 if result == "failed" else 200}


def result_url(checkout):
	"""Signed link to payment_core's status page for this checkout."""
	row = frappe.db.get_value(
		"Integration Request", checkout, ["reference_doctype", "reference_docname", "data"], as_dict=True
	)
	if not row:
		return "/payment-failed"
	return get_payment_status_url(
		row.reference_doctype,
		row.reference_docname,
		transaction=checkout,
		redirect_to=frappe.parse_json(row.data or "{}").get("redirect_to"),
	)


def payment_status(reference_doctype, reference_docname, transaction=None):
	"""payment_core ``payment_status_providers`` hook for status-verified checkouts.

	Answers only for a Collect Now checkout bound to the signed reference; the
	webhook and the retry job settle a pending order, so this only reads.
	"""
	if not transaction:
		return None
	row = frappe.db.get_value(
		"Integration Request",
		transaction,
		[
			"integration_request_service",
			"reference_doctype",
			"reference_docname",
			"status",
			"data",
			"output",
			"modified",
		],
		as_dict=True,
	)
	if (
		not row
		or row.integration_request_service != "Razorpay"
		or (row.reference_doctype, row.reference_docname) != (reference_doctype, reference_docname)
	):
		return None
	data = frappe.parse_json(row.data or "{}")
	if not data.get(POLICY) or not data.get("order_id"):
		return None

	state = STATUS_PAGE_STATES.get(row.status, "pending")
	# An unsigned browser report cannot fail the order, but the payer may still try again while
	# nothing is authorized: the order accepts only one successful payment.
	retry_after_report = (
		row.status == "Queued"
		and any(entry.get("outcome") == "client_reported_failure" for entry in _evidence(row.output))
		and is_payable(data)
	)
	payment_id = data.get("razorpay_payment_id")
	attempt = (
		frappe.db.get_value(ATTEMPT, payment_id, ["attempted_at", "method"], as_dict=True)
		if payment_id
		else None
	) or frappe._dict()
	return {
		"state": state,
		"reference": reference_docname,
		"amount": from_minor_units(data.get("amount"), data.get("currency")),
		"currency": data.get("currency"),
		"order_id": data["order_id"],
		"payment_id": payment_id,
		"method": attempt.method,
		"paid_at": attempt.attempted_at or row.modified,
		"message": _("Your last attempt did not go through. You can try again.")
		if retry_after_report
		else None,
		"retry_url": f"/razorpay_checkout?token={transaction}"
		if retry_after_report or (state == "failed" and is_payable(data))
		else None,
	}


def verify_and_settle(settings, checkout, payment_id=None, *, allow_capture=False):
	"""Serialize verification and accounting for this order across all entry points.

	With a payment ID (browser callback, webhook) that payment is fetched. Without one
	(scheduled retry) every attempt on the order is fetched, so a payment is recovered
	even when neither the browser callback nor the webhook reached the site.
	"""
	row = _lock(checkout)
	if not row:
		return "invalid"

	data = frappe.parse_json(row.data)
	if not data.get(POLICY) or data.get("reference_doctype") != "Payment Request":
		return "invalid"
	if not belongs_to(data, settings):
		return OTHER_ACCOUNT
	if row.status == "Completed":
		return "completed" if not payment_id or payment_id == data.get("razorpay_payment_id") else "invalid"
	if row.status == "Cancelled" or not data.get("order_id"):
		return "invalid"
	if payment_id is not None and not _is_payment_id(payment_id):
		return "invalid"

	auth = settings.get_settings(data)
	credentials = (auth.api_key, auth.api_secret)
	calls = []
	try:
		if payment_id:
			payment = _get(f"/payments/{payment_id}", credentials, calls)
		else:
			payment = _order_payment(settings, data, credentials, calls)
			if payment is None:
				_record(checkout, row, data, calls, "no_attempt", row.status)
				return "pending"
			payment_id = payment["id"]

		if (
			allow_capture
			and _matches_checkout(settings, data, payment_id, payment)
			and payment["status"] == "authorized"
		):
			if not is_payable(data):
				return _close(checkout, row, data, calls, payment_id, "not_payable", "authorized")
			# Razorpay captures the authorized amount: with the payer paying the charge, it includes it
			_post(f"/payments/{payment_id}/capture", credentials, calls, {"amount": payment["amount"]})
			payment = _get(f"/payments/{payment_id}", credentials, calls)
	except Exception:
		_record(checkout, row, data, calls, "provider_unavailable", row.status or "Queued", payment_id)
		return "pending"

	if not _matches_checkout(settings, data, payment_id, payment):
		if _captured_on_order(data, payment_id, payment) and not _reported(row, payment_id):
			# Razorpay holds the money but it does not pay this checkout: staff must review it
			frappe.log_error(
				title="Razorpay captured payment does not match checkout",
				message=_review_message(checkout, data, payment_id, "mismatch")
				+ f"\nAmount: {payment.get('amount')}\nFee: {payment.get('fee')}"
				f"\nAmount due: {data.get('amount')}",
			)
		_record(
			checkout,
			row,
			data,
			calls,
			"mismatch",
			row.status if data.get("razorpay_payment_id") else "Failed",
			payment_id,
			_status(payment),
		)
		return "invalid"

	provider_status = payment["status"]
	if provider_status != "captured":
		status = {"authorized": "Authorized", "failed": "Failed", "refunded": "Failed"}.get(
			provider_status, "Queued"
		)
		_record(checkout, row, data, calls, "verified", status, payment_id, provider_status)
		return "failed" if status == "Failed" else "pending"

	if not is_payable(data):
		return _close(checkout, row, data, calls, payment_id, "refund_required", provider_status)

	frappe.db.savepoint("collect_now_accounting")
	previous_payment = settings.flags.get("collect_now_verified_payment")
	previous_payment_id = settings.flags.get("razorpay_payment_id")
	try:
		settings.flags.collect_now_verified_payment = payment
		pr = frappe.get_doc("Payment Request", data["reference_docname"])
		settled = settings.settle_payment_request(pr, payment_id=payment_id, amount_due=data["amount"])
	except Exception:
		frappe.db.rollback(save_point="collect_now_accounting")
		_record(checkout, row, data, calls, "accounting_pending", "Queued", payment_id, provider_status)
		frappe.log_error(title="Collect Now Payment Entry posting failed", message=f"Checkout: {checkout}")
		return "pending"
	finally:
		settings.flags.collect_now_verified_payment = previous_payment
		settings.flags.razorpay_payment_id = previous_payment_id
		settings.flags.razorpay_amount_due = None

	if not settled:
		# The builder declines deterministically (e.g. the invoice has no outstanding), so retrying cannot help.
		frappe.db.rollback(save_point="collect_now_accounting")
		return _close(checkout, row, data, calls, payment_id, "not_posted", provider_status)

	_record(checkout, row, data, calls, "verified", "Completed", payment_id, provider_status)
	return "completed"


def is_embedded(data):
	return bool(data.get(POLICY)) and data.get(CHECKOUT_MODE) == EMBEDDED


def parse_form_error(form):
	"""Read the failure Razorpay posts to an embedded checkout's callback URL.

	Accepts flat ``error[code]`` fields with ``error[metadata]`` either as a JSON string or as
	``error[metadata][payment_id]`` fields. Returns None when the form carries no error.
	"""
	error, metadata, found = {}, {}, False
	for key, value in form.items():
		if not (isinstance(key, str) and key.startswith("error[") and key.endswith("]")):
			continue
		found = True
		parts = key[len("error[") : -1].split("][")
		if parts[0] != "metadata":
			if len(parts) == 1:
				error[parts[0]] = value
		elif len(parts) == 2:
			metadata[parts[1]] = value
		elif isinstance(value, str):
			try:
				parsed = json.loads(value)
			except ValueError:
				parsed = None
			if isinstance(parsed, dict):
				metadata.update(parsed)
	if not found:
		return None
	error["metadata"] = metadata
	return error


def record_client_failure(checkout, error):
	"""Store a failure reported by the payer's browser and return its payment ID, if valid.

	The report is unsigned, so it never changes the checkout status or bound payment.
	The scheduled Status API check confirms the provider state of the order.
	"""
	row = _lock(checkout)
	if not row:
		return
	data = frappe.parse_json(row.data)
	if not data.get(POLICY):
		return

	error = _client_error(error)
	payment_id = reported_payment_id(data, error)
	reported = {
		key: str(error[key])[:CLIENT_ERROR_MAX_LENGTH]
		for key in CLIENT_ERROR_FIELDS
		if error.get(key) not in (None, "")
	}
	_record(
		checkout,
		row,
		data,
		[],
		"client_reported_failure",
		row.status,
		payment_id,
		source="browser",
		error=reported,
	)
	return payment_id


def reported_payment_id(data, error):
	"""The payment ID a browser failure report names for this checkout's order, if any."""
	error = _client_error(error)
	metadata = error.get("metadata") if isinstance(error.get("metadata"), dict) else {}
	payment_id = metadata.get("payment_id")
	if _is_payment_id(payment_id) and metadata.get("order_id") == data.get("order_id"):
		return payment_id


def _client_error(error):
	error = error if isinstance(error, dict) else {}
	return error["error"] if isinstance(error.get("error"), dict) else error


def retry_pending():
	"""Queue each unresolved order separately so a slow provider call holds only its own lock."""
	request = frappe.qb.DocType("Integration Request")
	since = _retry_since(now_datetime())
	checkouts = (
		frappe.qb.from_(request)
		.select(request.name)
		.where(
			(request.integration_request_service == "Razorpay")
			& request.request_id.isnotnull()
			& (request.request_id != "")
			& (request.status.isin(RETRY_STATUSES))
			& (request.creation >= since)
		)
		.run(pluck=True)
	)
	for checkout in checkouts:
		frappe.enqueue(retry_checkout, checkout=checkout, job_id=f"collect-now:{checkout}", deduplicate=True)


def _retry_since(now):
	"""Oldest creation time polled this hour: the full window every few hours, else only the first day."""
	if now.hour % SLOW_RETRY_HOURS:
		return add_to_date(now, days=-HOURLY_RETRY_DAYS)
	return add_to_date(now, days=-(RETRY_WINDOW_DAYS + EXPIRY_GRACE_DAYS))


def retry_checkout(checkout):
	data = frappe.parse_json(frappe.db.get_value("Integration Request", checkout, "data") or "{}")
	settings = get_checkout_account(data)
	if verify_and_settle(settings, checkout, allow_capture=True) != "pending":
		return
	creation = frappe.db.get_value("Integration Request", checkout, "creation")
	if creation and get_datetime(creation) < add_to_date(now_datetime(), days=-RETRY_WINDOW_DAYS):
		_expire(checkout)


def _expire(checkout):
	row = _lock(checkout)
	if not row:
		return
	if any(entry.get("outcome") == "expired" for entry in _evidence(row.output)):
		return
	data = frappe.parse_json(row.data)
	payment_id = data.get("razorpay_payment_id")
	if payment_id:
		frappe.log_error(
			title="Collect Now payment unresolved",
			message=_review_message(checkout, data, payment_id, "expired"),
		)
	_record(checkout, row, data, [], "expired", row.status, payment_id, source="scheduler")


def _close(checkout, row, data, calls, payment_id, outcome, provider_status):
	"""Stop processing an order that must not post, and leave it for staff review."""
	_record(checkout, row, data, calls, outcome, "Cancelled", payment_id, provider_status)
	# The Integration Request list can be filtered on this field to find orders needing a refund.
	frappe.db.set_value(
		"Integration Request",
		checkout,
		"error",
		_("Collect Now {0}: payment {1} was not posted. Review and refund if needed.").format(
			outcome, payment_id
		),
		update_modified=False,
	)
	frappe.log_error(
		title="Collect Now payment needs review",
		message=_review_message(checkout, data, payment_id, outcome),
	)
	return "failed"


def _review_message(checkout, data, payment_id, outcome):
	return (
		f"Checkout: {checkout}\nPayment Request: {data.get('reference_docname')}\n"
		f"Order: {data.get('order_id')}\nPayment: {payment_id}\nOutcome: {outcome}"
	)


def is_payable(data):
	pr = frappe.db.get_value(
		"Payment Request", data.get("reference_docname"), ["docstatus", "status"], as_dict=True
	)
	return bool(pr) and pr.docstatus == 1 and pr.status not in ("Paid", "Cancelled")


def _order_payment(settings, data, credentials, calls):
	"""Pick the attempt that decides the order: captured, then authorized, then the latest."""
	response = _get(f"/orders/{data['order_id']}/payments", credentials, calls)
	items = response.get("items") if isinstance(response, dict) else None
	attempts = [
		payment
		for payment in items or []
		if isinstance(payment, dict) and _matches_checkout(settings, data, payment.get("id"), payment)
	]
	if not attempts:
		# a captured payment that does not pay the checkout goes on to be reported as a mismatch
		return next(
			(
				payment
				for payment in items or []
				if _captured_on_order(data, payment.get("id") if isinstance(payment, dict) else None, payment)
			),
			None,
		)
	rank = {"captured": 0, "authorized": 1}
	return min(
		attempts, key=lambda payment: (rank.get(payment["status"], 2), -(payment.get("created_at") or 0))
	)


def _get(path, credentials, calls):
	call = {"method": "GET", "path": path}
	calls.append(call)
	try:
		response = make_get_request(
			f"{RAZORPAY_API_BASE}{path}", auth=credentials, timeout=STATUS_API_TIMEOUT
		)
	except Exception as exc:
		call["error"] = _error_name(exc)
		raise
	call["response"] = _redact(response)
	return response


def _post(path, credentials, calls, body):
	call = {"method": "POST", "path": path, "request": body}
	calls.append(call)
	try:
		response = make_post_request(
			f"{RAZORPAY_API_BASE}{path}", auth=credentials, json=body, timeout=STATUS_API_TIMEOUT
		)
	except Exception as exc:
		call["error"] = _error_name(exc)
		raise
	call["response"] = _redact(response)
	return response


def _error_name(exc):
	status_code = getattr(getattr(exc, "response", None), "status_code", None)
	return f"{type(exc).__name__} (HTTP {status_code})" if status_code else type(exc).__name__


def _redact(response):
	if not isinstance(response, dict):
		return None
	if response.get("entity") == "collection":
		items = response.get("items") or []
		return {
			"count": response.get("count"),
			"items": [_redact(item) for item in items if isinstance(item, dict)],
		}
	redacted = {field: response[field] for field in PAYMENT_FIELDS if field in response}
	if isinstance(response.get("acquirer_data"), dict):
		redacted["acquirer_data"] = {
			key: response["acquirer_data"][key]
			for key in BANK_REFERENCE_KEYS
			if key in response["acquirer_data"]
		}
	return redacted


def _is_payment_id(value):
	return isinstance(value, str) and value.startswith("pay_") and len(value) <= 40


def _matches_checkout(settings, data, payment_id, payment):
	return (
		isinstance(payment, dict)
		and _is_payment_id(payment_id)
		and payment.get("id") == payment_id
		and bool(data.get("order_id"))
		and payment.get("order_id") == data["order_id"]
		and covered_amount(settings, payment, data.get("amount")) is not None
		and bool(data.get("currency"))
		and payment.get("currency") == data["currency"]
		and payment.get("status") in ("created", "authorized", "captured", "failed", "refunded")
	)


def _captured_on_order(data, payment_id, payment):
	return (
		isinstance(payment, dict)
		and _is_payment_id(payment_id)
		and payment.get("id") == payment_id
		and bool(data.get("order_id"))
		and payment.get("order_id") == data["order_id"]
		and payment.get("status") == "captured"
	)


def _status(payment):
	"""Razorpay's payment status, or None when the payment is malformed."""
	status = payment.get("status") if isinstance(payment, dict) else None
	return status if isinstance(status, str) else None


def _reported(row, payment_id):
	"""Whether a captured mismatch of this payment was already recorded, and so alerted."""
	return any(
		entry.get("outcome") == "mismatch"
		and entry.get("payment_id") == payment_id
		and entry.get("provider_status") == "captured"
		for entry in _evidence(row.output)
	)


def _lock(checkout):
	request = frappe.qb.DocType("Integration Request")
	rows = (
		frappe.qb.from_(request)
		.select(request.data, request.status, request.output)
		.where((request.name == checkout) & (request.integration_request_service == "Razorpay"))
		.for_update()
		.run(as_dict=True)
	)
	return rows[0] if rows else None


def _evidence(output):
	if not output:
		return []
	try:
		parsed = frappe.parse_json(output)
	except ValueError:
		return []
	if isinstance(parsed, dict):
		return [parsed]
	return parsed if isinstance(parsed, list) else []


def _trim(entries):
	"""Keep the latest entries of each kind, in their original order."""
	browser = [entry for entry in entries if entry.get("source") == "browser"][-MAX_BROWSER_EVIDENCE:]
	checks = [entry for entry in entries if entry.get("source") != "browser"][-MAX_EVIDENCE:]
	kept = {id(entry) for entry in browser + checks}
	return [entry for entry in entries if id(entry) in kept]


def _record(
	checkout,
	row,
	data,
	calls,
	outcome,
	status,
	payment_id=None,
	provider_status=None,
	*,
	source="status_api",
	error=None,
):
	"""Append redacted evidence of one check; repeats of the same result only bump a counter."""
	if source == "browser":
		_save_reported_attempt(checkout, payment_id, error)
	else:
		_save_attempts(checkout, data, calls)
	if payment_id and source == "status_api" and outcome != "mismatch":
		data["razorpay_payment_id"] = payment_id
	checked_at = now_datetime().isoformat()
	entry = {
		"source": source,
		"outcome": outcome,
		"order_id": data.get("order_id"),
		"payment_id": payment_id,
		"provider_status": provider_status,
		"checked_at": checked_at,
		"count": 1,
		"calls": calls,
	}
	if error:
		entry["error"] = error

	entries = _evidence(row.output)
	last = entries[-1] if entries else None
	if last and all(last.get(key) == entry.get(key) for key in DEDUPE_KEYS):
		last.update(calls=calls, last_checked_at=checked_at, count=(last.get("count") or 1) + 1)
	else:
		entries.append(entry)
	output = frappe.as_json(_trim(entries))
	row.update(output=output, status=status)
	frappe.db.set_value(
		"Integration Request",
		checkout,
		{"data": frappe.as_json(data), "status": status, "output": output},
		update_modified=False,
	)


def _save_attempts(checkout, data, calls):
	"""Keep one attempt row per payment Razorpay returned for this order, including failures."""
	for call in calls:
		response = call.get("response")
		if not isinstance(response, dict):
			continue
		for payment in response["items"] if "items" in response else [response]:
			if (
				isinstance(payment, dict)
				and _is_payment_id(payment.get("id"))
				and payment.get("order_id") == data.get("order_id")
			):
				_save_attempt(checkout, data, payment)


def _save_attempt(checkout, data, payment):
	values = {
		"status": ATTEMPT_STATUSES.get(_status(payment), "Created"),
		"amount": from_minor_units(payment.get("amount"), payment.get("currency")),
		# Razorpay's fee with GST; when the payer pays the charge, the amount includes it
		"fee": from_minor_units(payment.get("fee") or 0, payment.get("currency")),
		"currency": payment.get("currency"),
		"method": payment.get("method"),
		"attempted_at": _from_timestamp(payment.get("created_at")),
		"last_checked": now_datetime(),
		**_attempt_errors({key: payment.get(f"error_{key}") for key in ATTEMPT_ERROR_FIELDS}),
	}
	if bank_reference := _bank_reference(payment):
		values["bank_reference"] = bank_reference
	if _attempt_exists(payment["id"]):
		# Razorpay confirmed this payment belongs to the order, so the server's binding wins.
		frappe.db.set_value(ATTEMPT, payment["id"], {**_attempt_binding(checkout, data), **values})
	else:
		_insert_attempt(checkout, data, payment["id"], values)


def _bank_reference(payment):
	acquirer_data = payment.get("acquirer_data")
	if not isinstance(acquirer_data, dict):
		return None
	for key in BANK_REFERENCE_KEYS:
		if acquirer_data.get(key) not in (None, ""):
			return str(acquirer_data[key])[:BANK_REFERENCE_MAX_LENGTH]
	return None


def receipt_details(payment_entry, context):
	"""payment_core receipt hook: the bank's reference for a Razorpay payment."""
	if not _is_payment_id(payment_entry.reference_no):
		return {}
	bank_reference = frappe.db.get_value(
		ATTEMPT, {"name": payment_entry.reference_no, "status": "Captured"}, "bank_reference"
	)
	if not bank_reference:
		return {}
	return {"details": [{"label": _("Bank Reference No"), "value": bank_reference}]}


def _save_reported_attempt(checkout, payment_id, error):
	"""Add a browser-reported error to this checkout's row that Razorpay's data created.

	The report is unsigned, so it never creates a row: rows come only from Razorpay. It only
	fills error fields Razorpay left empty.
	"""
	errors = _attempt_errors(error or {})
	if not payment_id or not errors:
		return
	current = frappe.db.get_value(
		ATTEMPT, payment_id, ["integration_request", *errors], as_dict=True, for_update=True
	)
	if not current or current.integration_request != checkout:
		return
	missing = {field: value for field, value in errors.items() if not current.get(field)}
	if missing:
		frappe.db.set_value(ATTEMPT, payment_id, missing)


def _attempt_exists(payment_id):
	# A locking read sees rows another verifier committed while this request waited for the order lock.
	return bool(frappe.db.get_value(ATTEMPT, payment_id, "name", for_update=True))


def _attempt_binding(checkout, data):
	return {
		"order_id": data.get("order_id"),
		"integration_request": checkout,
		"reference_doctype": data.get("reference_doctype"),
		"reference_docname": data.get("reference_docname"),
	}


def _insert_attempt(checkout, data, payment_id, values):
	# Guest callbacks write these rows; the verifier's row lock serializes them per order.
	frappe.get_doc(
		{"doctype": ATTEMPT, "payment_id": payment_id, **_attempt_binding(checkout, data), **values}
	).insert(ignore_permissions=True)


def _attempt_errors(error):
	return {
		f"error_{key}": str(error[key])[:CLIENT_ERROR_MAX_LENGTH]
		for key in ATTEMPT_ERROR_FIELDS
		if error.get(key) not in (None, "")
	}


def _from_timestamp(value):
	if not isinstance(value, int) or isinstance(value, bool):
		return now_datetime()
	return convert_utc_to_system_timezone(datetime.fromtimestamp(value, UTC)).replace(tzinfo=None)

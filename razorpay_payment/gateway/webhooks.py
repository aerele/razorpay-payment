# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT
#
# Razorpay webhook verification, dedupe and dispatch. The HTTP endpoint stays at
# ...doctype.razorpay_settings.webhooks and delegates here. Dedupe and the
# retryable Failed state live in payment_core's shared Payment Webhook Log —
# the same log the desk shows for every gateway — via get_or_create_log /
# mark_processed / mark_failed.

import json

import frappe
from payment_core.webhooks import DUPLICATE, get_or_create_log, mark_failed, mark_processed

from razorpay_payment.gateway import reconciliation
from razorpay_payment.gateway.accounts import get_webhook_secrets
from razorpay_payment.gateway.client import verify_webhook_signature
from razorpay_payment.gateway.ledger import gateway_string


def construct_event(raw_body, signature):
	"""Verify the Razorpay webhook signature against each account's secret.

	Every account shares one webhook URL; the secret that verifies names the
	account. Returns ``(event, account name)``, or ``(None, None)``.
	"""
	secrets = get_webhook_secrets()
	if not secrets:
		frappe.log_error(
			title="Razorpay Webhook Secret Missing",
			message="Razorpay sent a webhook, but no Webhook Secret is configured in Razorpay Settings. "
			"The webhook was rejected. Please configure the secret to automate settlement.",
		)
		return None, None

	for account, secret in secrets:
		if verify_webhook_signature(raw_body, signature, secret):
			return json.loads(raw_body), account
	return None, None


def handle_event(event, settings, event_id=None):
	"""Dedupe on the Razorpay event id, then route to the reconciler.

	``event_id`` is the ``X-Razorpay-Event-ID`` delivery header — the body
	carries no id. A prior *Failed* attempt is allowed to reprocess (its log
	row is reused); any other prior status is a genuine duplicate and is
	skipped.

	The caller (the webhooks endpoint) is responsible for elevation: it has
	already set_user("Administrator") after verifying the signature, and will
	restore the original user in its own finally block.
	"""
	if not event_id:
		event_id = f"{event.get('event')}:{_provider_reference(event)}"
	obj = _provider_reference(event)
	log, duplicate = get_or_create_log(
		source=gateway_string(settings),
		event_id=event_id,
		event_type=event.get("event"),
		payload=event,
		provider_reference=obj,
	)
	if duplicate:
		return DUPLICATE

	# Run the handler inside a savepoint: a failure rolls back only the handler's
	# partial writes while keeping the log row, and the request transaction is
	# committed by Frappe once we return — no manual commit required.
	frappe.db.savepoint("razorpay_webhook_handler")
	try:
		result = reconciliation.route_event(event, settings) or {}
		mark_processed(
			log.name,
			status=result.get("status_label", "Processed"),
			reference_doctype=result.get("reference_doctype"),
			reference_docname=result.get("reference_name"),
		)
	except Exception:
		frappe.db.rollback(save_point="razorpay_webhook_handler")
		mark_failed(log.name, frappe.get_traceback())
		frappe.log_error(frappe.get_traceback(), "Razorpay webhook processing failed")
		# Transient failure — ask Razorpay to retry; the dedupe above reprocesses the Failed row.
		frappe.local.response["http_status_code"] = 500
		return {"status": "error"}

	return {"status": "ok"}


def _provider_reference(event):
	"""The payment/subscription id the event is about, for the log's reference."""
	return event.get("payload", {}).get("payment", {}).get("entity", {}).get("id") or event.get(
		"payload", {}
	).get("subscription", {}).get("entity", {}).get("id")

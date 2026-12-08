# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT

import json

import frappe
from payment_core.webhooks import get_or_create_log

LEGACY_LOG = "Razorpay Webhook Log"


def execute():
	"""Move Razorpay Webhook Log rows onto payment_core's shared Payment Webhook Log.

	Webhook intake moved to the shared log; existing rows carry history the
	desk still needs, and *Failed* ones are retryable by the hourly sweep.
	The legacy DocType is gone, so rows are read from its table, which is
	kept for audit. Each row migrates in its own savepoint so one bad payload
	cannot stop the migrate.
	"""
	if not frappe.db.table_exists(LEGACY_LOG) or not frappe.db.table_exists("Payment Webhook Log"):
		return

	log = frappe.qb.DocType(LEGACY_LOG)
	rows = (
		frappe.qb.from_(log)
		.select(
			log.name,
			log.razorpay_event_id,
			log.event_type,
			log.razorpay_payment_id,
			log.status,
			log.payload,
			log.error,
			log.retry_count,
		)
		.run(as_dict=True)
	)
	for row in rows:
		_migrate_row(row)


def _migrate_row(row):
	try:
		payload = json.loads(row.payload) if row.payload else None
	except Exception:
		frappe.clear_last_message()
		payload = None
	savepoint = f"rzp_wh_migrate_{frappe.generate_hash(length=8)}"
	frappe.db.savepoint(savepoint)
	try:
		log, duplicate = get_or_create_log(
			source="Razorpay:Razorpay",
			event_id=row.razorpay_event_id,
			event_type=row.event_type,
			payload=payload,
			provider_reference=row.razorpay_payment_id,
		)
		if log and not duplicate:
			status = {
				"Processed": "Processed",
				"Failed": "Failed",
				"Ignored": "Ignored",
			}.get(row.status, "Received")
			values = {"status": status}
			if row.retry_count:
				values["error"] = (f"sweep attempt {row.retry_count}: {row.error or 'migrated retry state'}")[
					:1000
				]
			elif row.error:
				values["error"] = row.error[:1000]
			frappe.db.set_value("Payment Webhook Log", log.name, values, update_modified=False)
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_last_message()
		frappe.log_error(
			title="Razorpay webhook log migration failed",
			message=f"{LEGACY_LOG} {row.name}: {frappe.get_traceback()}",
		)

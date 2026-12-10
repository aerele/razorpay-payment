# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT

import frappe
from frappe.query_builder import DocType
from frappe.utils.password import delete_all_passwords_for, rename_password

from razorpay_payment.gateway.accounts import DEFAULT_GATEWAY, DOCTYPE

FIELDS = (
	"api_key",
	"api_secret",
	"redirect_to",
	"webhook_secret",
	"webhook_endpoint",
	"require_collect_now_status_verification",
	"use_embedded_checkout",
)


def execute():
	"""Move the old single Razorpay Settings into an account named ``Razorpay``.

	The account keeps the ``Razorpay`` Payment Gateway, so existing Payment
	Requests, gateway accounts, checkouts and webhook logs carry on unchanged.
	"""
	values = frappe.db.get_singles_dict(DOCTYPE)
	if not values:
		return
	if not values.get("api_key"):
		# never set up: nothing to move
		delete_all_passwords_for(DOCTYPE, DOCTYPE)
	elif not frappe.db.exists(DOCTYPE, DEFAULT_GATEWAY):
		account = frappe.new_doc(DOCTYPE)
		account.update({field: values.get(field) for field in FIELDS})
		account.update(
			{"name": DEFAULT_GATEWAY, "gateway_name": DEFAULT_GATEWAY, "payment_gateway": DEFAULT_GATEWAY}
		)
		# no save hooks: the gateway exists already and the stored secrets move below
		account.db_insert()
		# the single kept its secrets under the doctype's own name; any under the new name are orphans
		delete_all_passwords_for(DOCTYPE, DEFAULT_GATEWAY)
		rename_password(DOCTYPE, DOCTYPE, DEFAULT_GATEWAY)
		if frappe.db.exists("Payment Gateway", DEFAULT_GATEWAY):
			frappe.db.set_value(
				"Payment Gateway",
				DEFAULT_GATEWAY,
				{"gateway_settings": DOCTYPE, "gateway_controller": DEFAULT_GATEWAY},
				update_modified=False,
			)
	singles = DocType("Singles")
	frappe.qb.from_(singles).delete().where(singles.doctype == DOCTYPE).run()
	frappe.clear_cache(doctype=DOCTYPE)

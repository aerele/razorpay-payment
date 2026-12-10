# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT
"""Razorpay accounts: one Razorpay Settings record per merchant account.

A checkout records the account it was created on (``ACCOUNT_KEY`` in the
Integration Request data), and every later step loads that account. Checkouts
created before accounts existed carry no key and use the default account.
"""

import frappe
from frappe import _
from frappe.utils.password import get_decrypted_password
from payment_core.gateway_accounts import DOCTYPE as GATEWAY_ACCOUNT
from payment_core.gateway_accounts import TABLE_FIELD, uses_child_accounts

DOCTYPE = "Razorpay Settings"
# the Payment Gateway the first account registers; existing Payment Requests use it
DEFAULT_GATEWAY = "Razorpay"
ACCOUNT_KEY = "razorpay_account"
# ERPNext custom field; not "company", which Frappe fills with the user's default company
COMPANY_FIELD = "collection_company"
WEBHOOK_SECRETS_CACHE_KEY = "razorpay_webhook_secrets"


def get_account(name=None):
	"""The named account, else the default one."""
	name = name or get_default_account_name()
	if not name:
		frappe.throw(_("Razorpay is not set up. Create a Razorpay Settings record first."))
	return frappe.get_doc(DOCTYPE, name)


def get_checkout_account(data):
	"""The account a checkout was created on."""
	return get_account((data or {}).get(ACCOUNT_KEY))


def get_default_account_name():
	"""The account behind the ``Razorpay`` gateway, else the oldest account."""
	return frappe.db.get_value(DOCTYPE, {"payment_gateway": DEFAULT_GATEWAY}, "name") or frappe.db.get_value(
		DOCTYPE, {}, "name", order_by="creation asc"
	)


def company_required():
	"""On a site with several companies, each account must name the company it collects for."""
	return frappe.get_meta(DOCTYPE).has_field(COMPANY_FIELD) and frappe.db.count("Company") > 1


def belongs_to(data, settings):
	"""Whether a checkout may be processed with ``settings``; checkouts without an account predate accounts."""
	bound = (data or {}).get(ACCOUNT_KEY)
	return not bound or bound == settings.name


def get_webhook_secrets():
	"""``[(account, secret)]`` for every account with a webhook secret, cached."""

	def load():
		secrets = []
		for name in frappe.get_all(DOCTYPE, pluck="name", order_by="creation asc"):
			# the decrypted secret is read from the password store, never loaded into a document
			secret = get_decrypted_password(DOCTYPE, name, "webhook_secret", raise_exception=False)
			if secret:
				secrets.append((name, secret))
		return secrets

	return frappe.cache().get_value(WEBHOOK_SECRETS_CACHE_KEY, load)


def clear_cache():
	frappe.cache().delete_value(WEBHOOK_SECRETS_CACHE_KEY)


def ensure_gateway_account(gateway, company, payment_account):
	"""Route the company's payments through ``gateway`` into ``payment_account``.

	Creates or updates the company's account on this gateway. It becomes the
	company's default only when the company has none yet.

	The writes skip permission checks, as ERPNext's own
	``create_payment_gateway_account`` does: only a System Manager can save
	Razorpay Settings, and Payment Gateway Account is writable by Accounts
	Manager alone, so the account's own save would otherwise fail for them.
	"""
	if not (company and payment_account):
		return
	child = uses_child_accounts()
	filters = {"company": company}
	filters.update(
		{"parenttype": "Payment Gateway", "parent": gateway} if child else {"payment_gateway": gateway}
	)
	existing = frappe.db.get_value(GATEWAY_ACCOUNT, filters, ["name", "payment_account"], as_dict=True)
	if existing and existing.payment_account == payment_account:
		return
	has_default = frappe.db.exists(
		GATEWAY_ACCOUNT,
		{"company": company, "is_default": 1, **({"parenttype": "Payment Gateway"} if child else {})},
	)
	if child:
		gateway_doc = frappe.get_doc("Payment Gateway", gateway)
		row = next(
			(row for row in gateway_doc.get(TABLE_FIELD) if row.name == (existing or {}).get("name")), None
		)
		if row:
			row.payment_account = payment_account
		else:
			gateway_doc.append(
				TABLE_FIELD,
				{"company": company, "payment_account": payment_account, "is_default": int(not has_default)},
			)
		gateway_doc.save(ignore_permissions=True)
	elif existing:
		account = frappe.get_doc(GATEWAY_ACCOUNT, existing.name)
		account.payment_account = payment_account
		account.save(ignore_permissions=True)
	else:
		frappe.get_doc(
			{
				"doctype": GATEWAY_ACCOUNT,
				"payment_gateway": gateway,
				"company": company,
				"payment_account": payment_account,
				"is_default": int(not has_default),
			}
		).insert(ignore_permissions=True)

# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT

from unittest.mock import patch

import frappe

from razorpay_payment.gateway import accounts
from razorpay_payment.gateway.accounts import DEFAULT_GATEWAY, DOCTYPE, get_default_account_name


def make_account(gateway_name=None, **values):
	"""A saved Razorpay account; without a name, the site's default account (``Razorpay`` on a site without one).

	Saved as on a single-company site, so tests need not set a company.
	"""
	with patch.object(accounts, "company_required", return_value=False):
		return _make_account(gateway_name, **values)


def _make_account(gateway_name, **values):
	gateway_name = gateway_name or get_default_account_name() or DEFAULT_GATEWAY
	if frappe.db.exists(DOCTYPE, gateway_name):
		account = frappe.get_doc(DOCTYPE, gateway_name)
		if values:
			account.update(values)
			account.save()
		return account
	return frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"gateway_name": gateway_name,
			"api_key": "rzp_test_key",
			"api_secret": "test_secret",
			**values,
		}
	).insert()

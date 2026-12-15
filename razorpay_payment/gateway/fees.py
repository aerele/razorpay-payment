"""Payments where the payer pays Razorpay's transaction charge.

With an account's "Payer pays the transaction charge" on, Razorpay adds its charge at
checkout: the order keeps the amount due, and the payment's ``amount`` is that amount plus
the payment's ``fee`` (GST included). Only the amount due belongs to the merchant.
"""

from frappe.utils import cint

SETTING = "payer_pays_charge"
# Razorpay reports the fee only on a captured payment
UNSETTLED = ("created", "authorized", "failed")


def _minor(value):
	return value if isinstance(value, int) and not isinstance(value, bool) else None


def covered_amount(settings, payment, amount_due):
	"""The part of ``payment`` that pays ``amount_due``, in minor units, or None if it does not.

	A payment of exactly the amount due always matches. With the account's setting on, so
	does the amount due plus Razorpay's fee. Razorpay reports the fee only once the payment is
	captured, so a created, authorized or failed payment above the amount due is accepted
	without it. A captured or refunded payment must balance exactly.
	"""
	amount = _minor(payment.get("amount"))
	# the amount due is the site's own stored value; older records may hold it as text
	amount_due = None if amount_due in (None, "") else cint(amount_due)
	if amount is None or amount_due is None:
		return None
	if amount == amount_due:
		return amount
	if not cint(settings.get(SETTING)):
		return None
	fee = _minor(payment.get("fee"))
	if fee:
		return amount_due if amount - fee == amount_due else None
	if payment.get("status") in UNSETTLED and amount > amount_due:
		return amount_due
	return None

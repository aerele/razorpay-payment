# Copyright (c) Frappe Technologies Pvt. Ltd. and contributors
# License: MIT

import hashlib
import hmac
import json
from unittest import skipUnless
from unittest.mock import patch

import frappe
from frappe.query_builder import DocType
from frappe.tests import IntegrationTestCase
from frappe.utils.password import get_decrypted_password, set_encrypted_password
from payment_core.gateway_accounts import get_gateway_account

from razorpay_payment import install
from razorpay_payment.gateway import accounts, collect_now, reconciliation, subscriptions, webhooks
from razorpay_payment.gateway.accounts import ACCOUNT_KEY, DEFAULT_GATEWAY, DOCTYPE
from razorpay_payment.gateway.constants import RAZORPAY_CUSTOM_FIELDS
from razorpay_payment.patches import move_settings_to_accounts
from razorpay_payment.razorpay.doctype.razorpay_settings import razorpay_settings
from razorpay_payment.razorpay.doctype.razorpay_settings.razorpay_settings import RazorpaySettings
from razorpay_payment.templates.pages.razorpay_checkout import make_payment
from razorpay_payment.tests.utils import make_account

ERPNEXT_INSTALLED = "erpnext" in frappe.get_installed_apps()


def _sign(secret, body):
	return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _checkout(account, **data):
	return frappe.get_doc(
		{
			"doctype": "Integration Request",
			"integration_request_service": "Razorpay",
			"request_id": data.get("order_id"),
			"status": "Queued",
			"data": json.dumps({ACCOUNT_KEY: account, **data}),
		}
	).insert()


class AccountsTestCase(IntegrationTestCase):
	def setUp(self):
		accounts.clear_cache()
		self.addCleanup(accounts.clear_cache)
		# the site's default account, or a test one where the site has none
		self.default = make_account()


class TestAccounts(AccountsTestCase):
	def test_only_the_first_account_takes_the_razorpay_gateway(self):
		other = make_account("_Test College B")
		self.assertEqual(self.default.payment_gateway, DEFAULT_GATEWAY)
		self.assertEqual(other.payment_gateway, "Razorpay-_Test College B")
		for account in (self.default, other):
			gateway = frappe.db.get_value(
				"Payment Gateway", account.payment_gateway, ["gateway_settings", "gateway_controller"]
			)
			self.assertEqual(gateway, (DOCTYPE, account.name))
		with patch.object(razorpay_settings.frappe.db, "exists", return_value=None):
			self.assertEqual(other.get_new_gateway_name(), DEFAULT_GATEWAY)

	def test_checkouts_load_the_account_they_were_made_on(self):
		make_account("_Test College B")
		self.assertEqual(
			accounts.get_checkout_account({ACCOUNT_KEY: "_Test College B"}).name, "_Test College B"
		)
		# a checkout from before accounts existed uses the default account
		self.assertEqual(accounts.get_checkout_account({}).name, self.default.name)

	def test_a_payment_is_verified_with_its_checkout_account(self):
		make_account("_Test College B")
		todo = frappe.get_doc({"doctype": "ToDo", "description": "fees"}).insert()
		checkout = _checkout(
			"_Test College B", order_id="order_B", reference_doctype="ToDo", reference_docname=todo.name
		)
		with patch.object(RazorpaySettings, "create_request", autospec=True) as create_request:
			make_payment(
				razorpay_payment_id="pay_B",
				options="{}",
				reference_doctype="ToDo",
				reference_docname=todo.name,
				token=checkout.name,
			)
		self.assertEqual(create_request.call_args.args[0].name, "_Test College B")

	def test_each_account_needs_its_own_webhook_secret(self):
		make_account("_Test College B", webhook_secret="whsec_test_shared")
		with self.assertRaises(frappe.ValidationError):
			make_account("_Test College C", webhook_secret="whsec_test_shared")

	def test_an_account_name_cannot_contain_a_colon(self):
		# the gateway string "Razorpay:<Payment Gateway>" is split at its last colon
		with self.assertRaisesRegex(frappe.ValidationError, "colon"):
			make_account("_Test College:B")

	def test_a_subscription_checkout_records_its_account(self):
		other = make_account("_Test College B")
		data = {"reference_doctype": "Payment Request", "reference_docname": "PR-B"}
		with (
			patch.object(subscriptions, "create_request_log") as log,
			patch.object(subscriptions, "_create_subscription_on_razorpay", return_value="sub_B"),
		):
			log.return_value.data = "{}"
			subscriptions.create_razorpay_subscription(other.name, data)
		self.assertEqual(log.call_args.args[0][ACCOUNT_KEY], other.name)


class TestWebhooks(AccountsTestCase):
	def test_the_signing_secret_picks_the_account(self):
		make_account("_Test College B", webhook_secret="whsec_test_b")
		make_account("_Test College C", webhook_secret="whsec_test_c")
		body = b'{"event": "payment.captured"}'
		self.assertEqual(webhooks.construct_event(body, _sign("whsec_test_c", body))[1], "_Test College C")
		self.assertEqual(webhooks.construct_event(body, _sign("whsec_test_unknown", body)), (None, None))

	def test_another_accounts_event_cannot_settle_a_checkout(self):
		other = make_account("_Test College B")
		checkout = _checkout(
			self.default.name,
			**{collect_now.POLICY: True},
			order_id="order_test_A",
			reference_doctype="Payment Request",
			reference_docname="PR-A",
			amount=10000,
			currency="INR",
		)
		event = {
			"event": "payment.captured",
			"payload": {"payment": {"entity": {"id": "pay_A", "order_id": "order_test_A", "amount": 10000}}},
		}
		with patch.object(collect_now, "make_get_request") as provider:
			result = reconciliation.route_event(event, other)
		provider.assert_not_called()
		self.assertEqual(result["status_label"], "Ignored")
		self.assertEqual(frappe.db.get_value("Integration Request", checkout.name, "status"), "Queued")

	def test_another_accounts_event_is_ignored_without_verification(self):
		other = make_account("_Test College B")
		# a checkout without Status API Verification: no order id is recorded on it
		checkout = _checkout(self.default.name, reference_doctype="Payment Request", reference_docname="PR-A")
		order = {
			"id": "order_test_plain_A",
			"amount": 10000,
			"notes": {
				"reference_doctype": "Payment Request",
				"reference_docname": "PR-A",
				"integration_request": checkout.name,
			},
		}
		entity = {"id": "pay_plain_A", "order_id": "order_test_plain_A", "amount": 10000}
		for name in ("payment.captured", "payment.failed"):
			event = {"event": name, "payload": {"payment": {"entity": entity}}}
			with (
				patch.object(reconciliation, "make_get_request", return_value=order),
				patch.object(reconciliation, "sync_payment_transaction") as sync,
				patch.object(RazorpaySettings, "settle_payment_request") as settle,
			):
				self.assertEqual(reconciliation.route_event(event, other)["status_label"], "Ignored")
			sync.assert_not_called()
			settle.assert_not_called()
		# the checkout's own account still handles it
		with (
			patch.object(reconciliation, "make_get_request", return_value=order),
			patch.object(reconciliation, "sync_payment_transaction") as sync,
		):
			result = reconciliation.route_event(
				{"event": "payment.failed", "payload": {"payment": {"entity": entity}}}, self.default
			)
		self.assertEqual(result["status_label"], "Processed")
		sync.assert_called_once()

	@skipUnless(ERPNEXT_INSTALLED, "Payment Request is ERPNext's")
	def test_an_order_without_the_checkout_note_cannot_settle_another_accounts_request(self):
		other = make_account("_Test College B")
		# an order made outside this site, e.g. with another account's API secret, has no checkout note
		order = {
			"id": "order_test_unbound",
			"amount": 10000,
			"notes": {"reference_doctype": "Payment Request", "reference_docname": "PR-DEFAULT"},
		}
		entity = {"id": "pay_unbound", "order_id": "order_test_unbound", "amount": 10000}
		get_value = frappe.db.get_value

		def request_gateway(doctype, *args, **kwargs):
			# PR-DEFAULT is a Payment Request of the default account
			if doctype == "Payment Request" and args[1:2] == ("payment_gateway",):
				return self.default.payment_gateway
			return get_value(doctype, *args, **kwargs)

		for name in ("payment.captured", "payment.failed"):
			event = {"event": name, "payload": {"payment": {"entity": entity}}}
			with (
				patch.object(reconciliation, "make_get_request", return_value=order),
				patch.object(reconciliation.frappe.db, "get_value", side_effect=request_gateway),
				patch.object(reconciliation, "sync_payment_transaction") as sync,
				patch.object(RazorpaySettings, "settle_payment_request") as settle,
			):
				self.assertEqual(reconciliation.route_event(event, other)["status_label"], "Ignored")
			sync.assert_not_called()
			settle.assert_not_called()
		# the request's own account still handles it
		with (
			patch.object(reconciliation, "make_get_request", return_value=order),
			patch.object(reconciliation.frappe.db, "get_value", side_effect=request_gateway),
			patch.object(reconciliation, "sync_payment_transaction") as sync,
		):
			result = reconciliation.route_event(
				{"event": "payment.failed", "payload": {"payment": {"entity": entity}}}, self.default
			)
		self.assertEqual(result["status_label"], "Processed")
		sync.assert_called_once()

	def test_each_account_logs_its_own_deliveries(self):
		other = make_account("_Test College B")
		event_id = f"evt_{frappe.generate_hash(length=8)}"
		event = {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_1"}}}}
		with patch.object(reconciliation, "route_event", return_value={"status_label": "Processed"}):
			self.assertEqual(webhooks.handle_event(event, self.default, event_id=event_id), {"status": "ok"})
			self.assertEqual(webhooks.handle_event(event, other, event_id=event_id), {"status": "ok"})
			self.assertEqual(webhooks.handle_event(event, other, event_id=event_id), webhooks.DUPLICATE)
		sources = frappe.get_all("Payment Webhook Log", {"event_id": event_id}, pluck="source")
		self.assertEqual(sorted(sources), ["Razorpay:Razorpay", "Razorpay:Razorpay-_Test College B"])

	def test_the_sweep_retries_a_delivery_with_its_account(self):
		make_account("_Test College B")
		log = frappe.get_doc(
			{
				"doctype": "Payment Webhook Log",
				"source": "Razorpay:Razorpay-_Test College B",
				"event_id": f"evt_{frappe.generate_hash(length=8)}",
				"event_type": "payment.failed",
				"status": "Failed",
				"payload": frappe.as_json({"event": "payment.failed"}),
			}
		).insert()
		with (
			# the sweep takes the oldest failed rows first; take them all
			patch.dict(frappe.conf, {"razorpay_webhook_sweep_batch_size": 100_000}),
			patch.object(reconciliation, "route_event", return_value={}) as route,
		):
			reconciliation.sweep_pending()
		retried = [
			call.args[1].name
			for call in route.call_args_list
			if call.args[0] == frappe.parse_json(log.payload)
		]
		self.assertIn("_Test College B", retried)


class TestMigration(IntegrationTestCase):
	# its own account name, so the site's own Razorpay account is never touched
	MIGRATED = "_Test Migrated Razorpay"

	def setUp(self):
		self.enterContext(patch.object(move_settings_to_accounts, "DEFAULT_GATEWAY", self.MIGRATED))
		if not frappe.db.exists("Payment Gateway", self.MIGRATED):
			frappe.get_doc({"doctype": "Payment Gateway", "gateway": self.MIGRATED}).insert()

	def _single(self, **values):
		singles = DocType("Singles")
		for field, value in values.items():
			frappe.qb.into(singles).columns(singles.doctype, singles.field, singles.value).insert(
				DOCTYPE, field, value
			).run()
		set_encrypted_password(DOCTYPE, DOCTYPE, "rzp_secret", "api_secret")
		set_encrypted_password(DOCTYPE, DOCTYPE, "whsec_old", "webhook_secret")

	def test_the_single_settings_become_the_razorpay_account(self):
		self._single(api_key="rzp_live_old", api_secret="**********", use_embedded_checkout=1)

		move_settings_to_accounts.execute()
		move_settings_to_accounts.execute()

		account = frappe.get_doc(DOCTYPE, self.MIGRATED)
		self.assertEqual((account.api_key, account.payment_gateway), ("rzp_live_old", self.MIGRATED))
		self.assertEqual(account.use_embedded_checkout, 1)
		self.assertEqual(account.get_password("api_secret"), "rzp_secret")
		self.assertEqual(get_decrypted_password(DOCTYPE, self.MIGRATED, "webhook_secret"), "whsec_old")
		self.assertEqual(
			frappe.db.get_value("Payment Gateway", self.MIGRATED, "gateway_controller"), self.MIGRATED
		)
		self.assertFalse(frappe.db.exists("Singles", {"doctype": DOCTYPE}))

	def test_unused_single_settings_leave_no_account(self):
		self._single(api_key=None)
		before = frappe.db.count(DOCTYPE)
		move_settings_to_accounts.execute()
		self.assertEqual(frappe.db.count(DOCTYPE), before)
		self.assertFalse(frappe.db.exists("Singles", {"doctype": DOCTYPE}))
		self.assertIsNone(get_decrypted_password(DOCTYPE, DOCTYPE, "api_secret", raise_exception=False))


class TestInstall(IntegrationTestCase):
	def test_erpnext_installed_later_gets_the_company_fields(self):
		with (
			patch.object(install.frappe, "get_installed_apps", return_value=["frappe", "erpnext"]),
			patch.object(install, "create_custom_fields") as create,
		):
			install.after_app_install("hrms")
			create.assert_not_called()
			install.after_app_install("erpnext")
		create.assert_called_once_with(RAZORPAY_CUSTOM_FIELDS)


@skipUnless(ERPNEXT_INSTALLED, "company routing needs ERPNext")
class TestCompanyAccounts(AccountsTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.banks = {company: cls._bank(company) for company in ("_Test Razorpay A", "_Test Razorpay B")}

	@staticmethod
	def _bank(company):
		if not frappe.db.exists("Company", company):
			frappe.get_doc(
				{
					"doctype": "Company",
					"company_name": company,
					"abbr": "".join(word[0] for word in company.split()) + company[-1],
					"default_currency": "INR",
					"country": "India",
					"chart_of_accounts": "Standard",
				}
			).insert()
		parent = frappe.db.get_value(
			"Account", {"company": company, "account_type": "Bank", "is_group": 1}, "name"
		) or frappe.db.get_value("Account", {"company": company, "root_type": "Asset", "is_group": 1}, "name")
		return (
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "Razorpay Collections",
					"company": company,
					"parent_account": parent,
					"account_type": "Bank",
				}
			)
			.insert()
			.name
		)

	def test_each_company_routes_to_its_own_account(self):
		with patch.object(razorpay_settings, "call_hook_method") as hook:
			created = [
				make_account(f"_Test College {index}", collection_company=company, payment_account=bank)
				for index, (company, bank) in enumerate(self.banks.items())
			]
		# ERPNext's hook would add the gateway to the default company
		hook.assert_not_called()
		for account, (company, bank) in zip(created, self.banks.items(), strict=True):
			route = get_gateway_account(company=company, gateway=account.payment_gateway)
			self.assertEqual(route.payment_account, bank)
			# a company without a default gateway account gets this one as its default
			self.assertTrue(get_gateway_account(company=company))

	def test_a_changed_payment_account_moves_the_route(self):
		company, bank = next(iter(self.banks.items()))
		other_bank = frappe.copy_doc(frappe.get_doc("Account", bank))
		other_bank.account_name = "Razorpay Collections 2"
		other_bank.insert()
		account = make_account("_Test College A", collection_company=company, payment_account=bank)
		make_account("_Test College A", payment_account=other_bank.name)
		route = get_gateway_account(company=company, gateway=account.payment_gateway)
		self.assertEqual(route.payment_account, other_bank.name)

	def test_a_multi_company_site_needs_the_company(self):
		self.assertGreater(frappe.db.count("Company"), 1)
		self.assertTrue(accounts.company_required())
		values = {
			"doctype": DOCTYPE,
			"gateway_name": "_Test College D",
			"api_key": "rzp_test_key",
			"api_secret": "x",
		}
		with self.assertRaisesRegex(frappe.ValidationError, "more than one company"):
			frappe.get_doc(values).insert()
		company, bank = next(iter(self.banks.items()))
		frappe.get_doc({**values, accounts.COMPANY_FIELD: company, "payment_account": bank}).insert()
		# clearing credentials is still allowed on an account saved without a company
		with patch.object(accounts, "company_required", return_value=False):
			legacy = make_account("_Test College E")
		legacy.clear()
		self.assertIsNone(frappe.db.get_value(DOCTYPE, legacy.name, "api_key"))

	def test_a_single_company_site_does_not(self):
		with patch.object(accounts.frappe.db, "count", return_value=1):
			self.assertFalse(accounts.company_required())

	def test_the_payment_account_must_belong_to_the_company(self):
		(company, _bank), (_other, other_bank) = self.banks.items()
		with self.assertRaises(frappe.ValidationError):
			make_account("_Test College A", collection_company=company, payment_account=other_bank)
		with self.assertRaises(frappe.ValidationError):
			make_account("_Test College B", collection_company=company)

	def test_the_company_is_set_once(self):
		(company, bank), (other, other_bank) = self.banks.items()
		# an account saved without a company, as the migrated one is, can still be saved
		with patch.object(accounts, "company_required", return_value=False):
			legacy = make_account("_Test College F")
		legacy = frappe.get_doc(DOCTYPE, legacy.name)
		legacy.redirect_to = "/fees"
		legacy.save()
		# and can be given a company later
		legacy.update({accounts.COMPANY_FIELD: company, "payment_account": bank})
		legacy.save()
		self.assertEqual(
			get_gateway_account(company=company, gateway=legacy.payment_gateway).payment_account, bank
		)
		# but not moved to another one: the old company's payment requests keep its route
		legacy.update({accounts.COMPANY_FIELD: other, "payment_account": other_bank})
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be changed"):
			legacy.save()

	def test_a_system_manager_without_accounts_rights_can_save_an_account(self):
		company, bank = next(iter(self.banks.items()))
		email = "_test_razorpay_admin@example.com"
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Razorpay Admin", "send_welcome_email": 0}
			).insert()
		user = frappe.get_doc("User", email)
		user.set("roles", [{"role": "System Manager"}])
		user.save()
		self.assertNotIn("Accounts Manager", frappe.get_roles(email))
		frappe.set_user(email)
		self.addCleanup(frappe.set_user, "Administrator")
		account = make_account("_Test College G", collection_company=company, payment_account=bank)
		frappe.set_user("Administrator")
		route = get_gateway_account(company=company, gateway=account.payment_gateway)
		self.assertEqual(route.payment_account, bank)

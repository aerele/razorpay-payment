// Copyright (c) 2016, Frappe Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on("Razorpay Settings", {
	setup(frm) {
		// only on ERPNext sites, which add the company fields
		if (frm.fields_dict.payment_account) {
			frm.set_query("payment_account", (doc) => ({
				filters: {
					// before a company is picked, list every company's bank ledgers
					...(doc.collection_company && { company: doc.collection_company }),
					is_group: 0,
					account_type: ["in", ["Bank", "Cash"]],
				},
			}));
		}
	},

	require_collect_now_status_verification(frm) {
		if (!frm.doc.require_collect_now_status_verification) {
			frm.set_value("use_embedded_checkout", 0);
		}
	},

	collection_company(frm) {
		frm.set_value("payment_account", null);
	},

	refresh(frm) {
		if (frm.fields_dict.collection_company) {
			// mirrors the server: required for new accounts on a multi-company site
			if (frm.is_new()) {
				frappe.db.count("Company").then((count) => {
					frm.toggle_reqd(["collection_company", "payment_account"], count > 1);
				});
			}
			// a saved Company cannot be changed; refresh runs on the saved document
			frm.toggle_enable("collection_company", frm.is_new() || !frm.doc.collection_company);
		}

		frm.add_custom_button(__("Clear"), () => {
			frm.call({
				doc: frm.doc,
				method: "clear",
				callback(r) {
					if (!r.exc) {
						// Reload the whole doc — clear() nulls api_key/api_secret and
						// redirect_url, which a single refresh_field can't represent.
						frm.reload_doc();
					}
				},
			});
		});

		// Credential validation is on-demand only — never block a save on a
		// live Razorpay round-trip (slow / unreachable / rate-limited).
		frm.add_custom_button(__("Test Credentials"), () => {
			frm.call({
				doc: frm.doc,
				method: "test_credentials",
				freeze: true,
				freeze_message: __("Verifying Razorpay credentials..."),
				callback(r) {
					if (!r.exc) {
						frappe.msgprint(__("Razorpay credentials are valid."));
					}
				},
			});
		});
	},
});

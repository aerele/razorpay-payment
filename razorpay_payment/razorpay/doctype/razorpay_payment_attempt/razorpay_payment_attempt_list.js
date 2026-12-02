frappe.listview_settings["Razorpay Payment Attempt"] = {
	get_indicator(doc) {
		const colors = {
			Captured: "green",
			Authorized: "orange",
			Created: "gray",
			Failed: "red",
			Refunded: "blue",
		};
		return [__(doc.status), colors[doc.status] || "gray", `status,=,${doc.status}`];
	},
};

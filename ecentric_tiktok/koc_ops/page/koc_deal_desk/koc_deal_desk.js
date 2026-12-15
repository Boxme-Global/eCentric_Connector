frappe.pages["koc-deal-desk"].on_page_load = function (wrapper) {
	frappe.ui.make_app_page({ parent: wrapper, title: __("KOC Deal Desk"), single_column: true });
	$(wrapper).find(".layout-main-section").html('<iframe src="/ops/koc-deal-desk" style="width:100%;min-height:84vh;border:0;border-radius:12px;"></iframe>');
};

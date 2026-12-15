frappe.pages["koc-creator-hub"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("KOC Creator Hub"), single_column: true });
	$(wrapper).find(".layout-main-section").html('<iframe src="/ops/koc-creator-hub" style="width:100%;min-height:84vh;border:0;border-radius:12px;"></iframe>');
};

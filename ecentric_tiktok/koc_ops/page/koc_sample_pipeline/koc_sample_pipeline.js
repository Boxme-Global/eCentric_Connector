frappe.pages["koc-sample-pipeline"].on_page_load = function (wrapper) {
	frappe.ui.make_app_page({ parent: wrapper, title: __("KOC Sample Pipeline"), single_column: true });
	$(wrapper).find(".layout-main-section").html('<iframe src="/ops/koc-sample-pipeline" style="width:100%;min-height:84vh;border:0;border-radius:12px;"></iframe>');
};

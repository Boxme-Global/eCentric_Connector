frappe.pages["koc-video-monitor"].on_page_load = function (wrapper) {
	frappe.ui.make_app_page({ parent: wrapper, title: __("KOC Video Monitor"), single_column: true });
	$(wrapper).find(".layout-main-section").html('<iframe src="/ops/koc-video-monitor" style="width:100%;min-height:84vh;border:0;border-radius:12px;"></iframe>');
};

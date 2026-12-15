# ecentric_tiktok

Thin Connector Custom App cho nền tảng **eCentric KOC & Affiliate** trên **Frappe 16** (`https://ecentric-partners.s.frappe.cloud`):
- Kết nối đa `TikTok App` (`HMAC-SHA256`, `probe_app_scopes()`, `Graceful Scope Fallback`).
- Làm mới token an toàn qua khóa Redis phân tán (`SET NX`).
- Fast Webhook receiver (`< 500ms`) đẩy ngay vào `frappe.enqueue(..., queue="short")`.
- Khử trùng đơn hàng 4 nguồn (`TSP_SELLER > TAP > MCN > CREATOR`) theo `KORD-{tiktok_order_id}-{tiktok_sku_id}`.
- Xác thực link video TikTok qua oEmbed + khớp `@handle` (`tiktok/video_verify.py`).
- Tổng hợp doanh số theo 63 tỉnh thành Việt Nam (`koc_ops/region_aggregator.py`, lịch `0 8,14,20 * * *`).
- Bộ bảo vệ chi phí Brand (`assert_no_brand_cost_leak()`), ký token chốt Deal (`deal_token.py`), đọc/xuất Excel (`excel_io.py`) và 5 Desk Page thin shells.

## Cài đặt lên Frappe Cloud Private Bench
1. Frappe Cloud Dashboard → chọn **Bench** → **Apps** → **Add App** → **Add from GitHub**.
2. Chọn repository `Boxme-Global/ecentric_tiktok`, nhánh **`main`** → **Deploy**.
3. Sau khi bench build xong, vào **Site (`ecentric-partners.s.frappe.cloud`)** → **Apps** → **Install App** → chọn `ecentric_tiktok`.

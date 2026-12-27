# eCentric Connector (`ecentric_tiktok`)

App Frappe nối **hệ thống quản lý KOC & Affiliate của eCentric** với **TikTok Shop** và các kênh nhắn tin (Zalo, ZNS).
Nó là "phần máy" chạy phía sau: gọi API, đồng bộ dữ liệu, gửi tin theo đợt. Giao diện và dữ liệu nghiệp vụ
(DocType, trang Ops) nằm ở repo CRM riêng.

```mermaid
flowchart LR
    Ops["Nhân viên Ops / BD"] --> CRM["Trang Ops & DocType KOC<br/>(repo CRM)"]
    CRM --> APP["eCentric Connector<br/>(repo này)"]
    APP <--> TT["TikTok Shop API"]
    APP --> ZL["Zalo OA / ZNS"]
    OMS["Hệ thống vận hành gian hàng<br/>(giữ token, nhận webhook)"] -- "chuyển tiếp webhook" --> APP
    APP --> AI["Nhà cung cấp AI<br/>(có hạn mức chi)"]
```

## App làm được gì

| Việc | Nói đơn giản |
| --- | --- |
| **Tìm KOC** | Tìm creator trên chợ creator của TikTok Shop, lọc, lưu danh sách ngắn vào CRM |
| **Phân nhóm KOC** | Tạo nhóm KOC theo điều kiện (lọc động) hoặc danh sách cố định, chấm điểm độ phù hợp |
| **AI gợi ý KOC** | Nhập brief chiến dịch → AI đề xuất các nhóm KOC, số lượng và dự báo doanh số |
| **Gửi lời mời theo đợt** | Một đợt gửi nhiều kênh: Zalo cá nhân, Zalo OA, ZNS, tin nhắn TikTok, kèm lời mời hợp tác TikTok |
| **Đồng bộ mẫu & đơn** | 30 phút/lần kéo yêu cầu gửi mẫu và đơn affiliate từ TikTok về CRM |
| **Nhận webhook** | Nhận sự kiện TikTok (đổi trạng thái mẫu, tin nhắn mới, huỷ uỷ quyền) và cập nhật ngay |
| **Báo cáo** | Phễu kết quả từng đợt gửi, doanh số theo tỉnh, chỉ số video |
| **Bảo vệ dữ liệu** | Không lộ chi phí nội bộ / thông tin cá nhân KOC cho Brand; không gửi định danh KOC cho AI |

## Nguyên tắc an toàn

- **Chế độ thử (`mock_mode = 1`)**: không gửi gì ra TikTok/Zalo, không ghi giả "Đã gửi".
- **Mặc định chỉ đọc**: client TikTok chặn mọi lệnh ghi nếu không bật rõ ràng.
- **Chỉ làm mới token eCentric tự nhận** (shop và tài khoản TAP uỷ quyền qua eCentric). Token do Omisell giữ thì app chỉ dùng.
- **Không vượt hạn mức API**: giãn cách giữa các lần gọi, tự nghỉ khi TikTok báo quá tải.
- **Không lưu khoá bí mật trong code**: mọi khoá nằm trong Site Config.

## Cài đặt nhanh (Frappe Cloud)

1. Bench → **Apps** → **Add App** → **Add from GitHub** → chọn repo này, nhánh `main` → **Deploy**.
2. Site → **Apps** → **Install App** → `ecentric_tiktok`.
3. Điền khoá vào **Site Config** (xem [tài liệu kỹ thuật §8](docs/ARCHITECTURE.md#8-cấu-hình)).

## Phát hành bản mới

1. Tăng version ở **cả hai** chỗ: `ecentric_tiktok/__init__.py` và `pyproject.toml` (CI chặn nếu lệch).
2. Merge vào `main` → workflow `release` tự tạo tag `v<version>`.
3. Frappe Cloud → Bench → Apps → làm mới → **Deploy**.

## Chạy test

```bash
python3 -m unittest discover -s ecentric_tiktok/tests -p 'test_*.py'
```

Test chạy offline bằng dữ liệu mẫu, không gọi mạng.

## Tài liệu

- [Tài liệu kỹ thuật](docs/ARCHITECTURE.md): kiến trúc, workflow, sequence, ERD, API, lịch chạy.
- [Bàn giao vận hành](docs/HANDOVER.md): cấu hình, deploy, rollback, quy tắc không được phá.
- [Kết nối Omisell](docs/omisell-connection.md).

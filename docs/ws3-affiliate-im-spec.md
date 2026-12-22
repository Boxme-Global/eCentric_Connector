# WS3 — Hội thoại với creator (TikTok Affiliate IM)

Trạng thái: concept + spec + prototype (code chạy trên fixture). Chờ owner duyệt trước khi bật gửi thật.

## 1. Concept (JTBD)

- **Ops**: "Khi cần nhắn creator (nhắc gửi video, báo đã gửi mẫu), tôi muốn nhắn và đọc trả lời ngay trong CRM, không phải mở Seller Center."
- **Hệ thống**: "Một tin trong Outbox chỉ được đánh dấu `Sent` khi TikTok trả về `message_id`." Hiện adapter báo `Sent` giả khi `mock_mode=0`.

Đo được (audit):
1. Gửi 1 tin → có `message_id`, tin hiện trong lịch sử hội thoại đọc lại từ API.
2. 0 tin `Sent` mà không có `message_id` (kiểm bằng test + truy vấn Outbox sau pilot).
3. Bấm gửi 2 lần cùng `client_token` → TikTok chỉ nhận 1 tin.

## 2. Spec

API (offline OAS trong `tts-openapi-guide`), gọi qua `TikTokClient` của WS0, không tự ký:

| Việc | Endpoint | Ghi? |
|---|---|---|
| Danh sách hội thoại | `GET /affiliate_seller/202412/conversations` (202505 bị site trả "Invalid API version") (page_size ≤ 50) | đọc |
| Lấy/tạo hội thoại theo `creator_open_id` | `POST /affiliate_seller/202508/conversations` | ghi |
| Lịch sử tin | `GET /affiliate_seller/202412/conversation/{id}/messages` (page_size ≤ 20) | đọc |
| Gửi tin TEXT | `POST /affiliate_seller/202412/conversations/{id}/messages` | ghi |

Code:
- `ecentric_tiktok/affiliate/im.py`: hàm thuần nhận `client` (`list_conversations`, `list_messages`, `send_text`, `get_or_create_conversation`, `find_conversation_by_im_id`, `resolve_conversation`) + 3 endpoint Frappe (đã gỡ 2026-12-22 vì chưa có màn hình nào gọi; xem lịch sử git khi làm giao diện):
  - `api_conversations(page_token)`, `api_messages(conversation_id, page_token, creator_im_id)`: cần quyền đọc `KOC Creator`.
  - `api_send(creator, text, client_token)`: cần quyền đọc creator đó + tạo `KOC Message Outbox`; khoá Redis theo `client_token` 10 phút (chống bấm 2 lần); ghi Comment vào `KOC Creator` (ai gửi, nội dung 200 ký tự đầu).
- `adapters/tiktok_im.py`: `mock_mode=1` không gọi gì; `mock_mode=0` gửi thật, trả `provider_message_id`. Lỗi → trạng thái Outbox:
  - 429 / 36009002 → `Failed Retryable` `RATE_LIMITED`
  - HTTP 401/403 hoặc message có "access token" → `AUTH_REQUIRED` → Outbox `Paused Auth Required` (không refresh token)
  - mạng / 5xx → `Failed Retryable`; lỗi khác → `Failed Permanent` `TTS_<code>`
  - thiếu biến môi trường → `CLIENT_NOT_CONFIGURED`; không tìm được hội thoại → `CONVERSATION_NOT_FOUND`
  - payload không có `message_text`/`text` → `MISSING_TEXT`, **không bao giờ gửi nguyên JSON payload** (bug cũ của dispatcher).
- Công tắc gửi thật = `KOC Settings.mock_mode` sẵn có (=0 thì client được tạo với `allow_write=True`). Không thêm cấu hình mới.
- Tin đến: đọc theo yêu cầu (khi Ops mở hội thoại). Không polling, không webhook: webhook của app trỏ về Omisell và quota dùng chung với Omisell.

## 3. Prototype (chạy trên fixture, `python3 ecentric_tiktok/tests/test_im.py` → 21 test OK)

`api_conversations` trả mỗi dòng:
```json
{"conversation_id": "7451873679308620001", "creator_im_id": "2368694990397660001",
 "username": "be_linh_review", "avatar": "https://p16.example/a1.webp", "unread_count": 2}
```
`api_messages` (đã sắp cũ → mới, có chiều tin):
```
out TEXT          Chào bạn, shop gửi mẫu son nhé
out PRODUCT_CARD  {"product_id": "1729000000000000001"}
in  TEXT          Dạ em nhận được mẫu rồi ạ
```
Khung giao diện cho WS5 (Brand/Ops):
```
┌ Hội thoại ─────────────┐┌ @be_linh_review ───────────────────┐
│ @be_linh_review    (2) ││            Chào bạn, shop gửi mẫu… │
│ @anh_tuan_unbox        ││            [Thẻ sản phẩm]          │
│ @mai_beauty_vn     (1) ││ Dạ em nhận được mẫu rồi ạ          │
│ [Tải thêm]             ││ [ Nhập tin…              ] [Gửi]   │
└────────────────────────┘└────────────────────────────────────┘
```

## 4. Giới hạn và câu hỏi mở

- `KOC Creator` chưa có trường `creator_open_id`; hiện tìm hội thoại bằng `tiktok_im_uid` (quét tối đa 3 trang × 50 = 3 lần gọi). Trường `tiktok_open_id` (WS1, chờ duyệt Custom Field) được đọc nếu đã tồn tại: 1 lần gọi `POST conversations`; creator cũ vẫn dùng `tiktok_im_uid`.
- Schema đã duyệt (CRM PR #23, chưa áp lên site): `KOC Message Outbox.provider_message_id`, `KOC Creator.tiktok_last_inbound_text/at`. Code chỉ ghi khi trường đã tồn tại. `api_messages(..., creator)` ghi tin creator mới nhất (trang đầu) để trang Brand đọc mà không gọi TikTok.
- Mã lỗi token của TikTok chưa xác minh (fixture `im_token_invalid_synthetic.json` là giả định); phân loại dựa vào HTTP 401/403 và chữ "access token".
- Độ dài tối đa của tin TEXT chưa có trong OAS: chưa chặn.
- Mọi người có quyền đọc `KOC Creator` đọc được mọi hội thoại của shop (phù hợp Ops nội bộ; không mở cho brand/creator portal).
- Chưa gọi sandbox thật: quota đang 429 do dùng chung với Omisell.

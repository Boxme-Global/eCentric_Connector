# Tài liệu kỹ thuật: eCentric Connector (`ecentric_tiktok`)

Tài liệu mô tả app làm gì, chạy thế nào và dữ liệu đi đâu. Mọi tên hàm, đường dẫn API, DocType
lấy từ code trong repo này. Cấu hình bí mật chỉ ghi **tên khoá**, không ghi giá trị.

- Vận hành, deploy, rollback, quy tắc cứng: [`HANDOVER.md`](HANDOVER.md)
- Kết nối Omisell của brand: [`omisell-connection.md`](omisell-connection.md). Spec `ws0` đến `ws8` lúc mới xây nằm trong lịch sử git (trước v0.3.50).
- `outreach/`, `messaging/`, `audiences/` đang chạy từ Server Script của CRM (`bridge.py`, `kernel.py`): sửa ở repo CRM `src/engines/`.
  Bản trong repo này chỉ chạy khi script đó bị tắt.

## Mục lục

1. [Vai trò trong hệ thống](#1-vai-trò-trong-hệ-thống)
2. [Kiến trúc và module](#2-kiến-trúc-và-module)
3. [Workflow nghiệp vụ](#3-workflow-nghiệp-vụ)
4. [Sequence flow](#4-sequence-flow)
5. [ERD](#5-erd)
6. [API (whitelisted)](#6-api-whitelisted)
7. [Tác vụ nền và lịch chạy](#7-tác-vụ-nền-và-lịch-chạy)
8. [Cấu hình](#8-cấu-hình)
9. [An toàn, quyền và quy tắc](#9-an-toàn-quyền-và-quy-tắc)
10. [Test](#10-test)

---

## 1. Vai trò trong hệ thống

eCentric vận hành chiến dịch affiliate với KOC (creator) trên TikTok Shop cho các Brand.
Hệ thống chia làm ba phần:

| Phần | Ở đâu | Trách nhiệm |
| --- | --- | --- |
| **CRM KOC** | Repo CRM riêng (DocType, Server Script, Web Page) | Dữ liệu nghiệp vụ, giao diện Ops, phân quyền |
| **Connector** (repo này) | App Frappe `ecentric_tiktok`, cài trên cùng site | Gọi API TikTok, gửi tin đa kênh, đồng bộ, AI, tác vụ nền |
| **Hệ thống vận hành gian hàng** | Bên ngoài | Sở hữu app TikTok dùng chung: giữ và làm mới token, nhận webhook gốc rồi chuyển tiếp |

Một bridge Zalo cá nhân bên ngoài (gọi trong code là *Deplao bridge*) tự lấy các job kênh `Zalo`
từ `KOC Message Job`; Connector chỉ tự gửi các kênh `Zalo OA`, `Zalo ZNS`, `TikTok`.

```mermaid
flowchart TB
    subgraph Users["Người dùng"]
        OPS["Ops / BD / Manager"]
        BRAND["Brand (chỉ đề xuất, xem báo cáo)"]
    end
    subgraph Site["Site Frappe 16"]
        UI["Trang Ops"]
        DT[("DocType KOC / TikTok")]
        subgraph APP["ecentric_tiktok"]
            API["API whitelisted"]
            JOBS["Scheduler + RQ jobs"]
            CLIENT["TikTokClient<br/>ký HMAC, giãn cách, chặn ghi"]
            ADP["Adapters<br/>ZNS, Zalo OA, TikTok IM"]
            WH["Webhook receiver"]
        end
        REDIS[("Redis<br/>cache, khoá, dedupe")]
    end
    OPS --> UI
    BRAND --> UI
    UI --> API
    API --> DT
    JOBS --> DT
    API --> CLIENT
    JOBS --> CLIENT
    JOBS --> ADP
    CLIENT --> TT["TikTok Shop OpenAPI"]
    ADP --> ZALO["Zalo OA / ZNS"]
    ADP --> CLIENT
    OMS["Hệ thống vận hành gian hàng"] -->|"forward webhook"| WH
    WH --> REDIS
    WH -->|"enqueue short"| JOBS
    CLIENT --> REDIS
    API --> LLM["AI provider"]
    BRIDGE["Zalo bridge ngoài"] -->|"lease job Zalo"| DT
```

## 2. Kiến trúc và module

Nguyên tắc chung: **logic thuần** (không Frappe, không mạng) tách khỏi **lớp DB/HTTP**, để test offline.
Mỗi module có hàm pure + một `FrappeStore`/endpoint mỏng.

| Thư mục | Vai trò | File chính |
| --- | --- | --- |
| `tiktok/` | Hạ tầng TikTok | `client.py` (ký request, giãn cách, cool-down sau 429, chặn ghi), `gateway.py` (ký HMAC), `webhook.py`, `seller_oauth.py` (brand và tài khoản TAP tự uỷ quyền), `seller_refresh.py` (làm mới token eCentric tự nhận), `token_vault.py`, `status_api.py` |
| `affiliate/` | Nghiệp vụ TikTok Shop | `creators.py` (WS1 tìm creator), `collab.py` (WS2 lời mời hợp tác), `im.py` (WS3 tin nhắn), `sync.py` (WS4 mẫu + đơn), `tap.py` (WS6 gọi API TAP), `tap_sync.py` (đơn, sản phẩm, link TAP), `seller.py` (token theo shop) |
| `outreach/` | Đợt gửi đa kênh | `plan.py` (pure: chọn kênh, chọn mẫu tin, loại trừ), `api.py` (endpoint), `dispatch.py` (gửi job), `report.py` (phễu) |
| `adapters/` | Kênh gửi | `zns.py`, `zalo_token.py`, `tiktok_im.py` |
| `audiences/` | Nhóm KOC + AI | `registry.py` (danh mục field), `compiler.py` (điều kiện → SQL có tham số), `scorer.py` (điểm 6 trục), `api.py`, `ai.py` (AI có hạn mức), `planner*.py` + `forecast.py` (AI gợi ý KOC + dự báo), `calibration.py`, `tasks.py` (hook DocType, quyền) |
| `messaging/` | Tin nhắn hành trình | `lifecycle.py`, `lifecycle_api.py`, `sla.py` (nhắc hạn đăng video) |
| `koc_ops/` | Báo cáo | `region_aggregator.py` (doanh số theo tỉnh) |
| `omisell/` | Kết nối Omisell | `connect.py`, `client.py`, `api.py` |
| gốc | Chạy logic từ CRM | `bridge.py`, `kernel*.py`, `ai_client.py` |

### 2.1 TikTokClient

- Ký mọi request (HMAC-SHA256) theo chuẩn TikTok Shop OpenAPI.
- **Chỉ đọc mặc định**: đường dẫn không thuộc nhóm đọc (`/search`, `/query`, `/list`…) bị chặn bằng
  `WriteNotAllowed`, trừ khi tạo client với `allow_write=True`.
- **Giãn cách** tối thiểu giữa các lần gọi (mặc định 1 s, gọi nặng 5 s, chỉnh được trong khoảng 0,2–60 s),
  **cool-down dùng chung** khi TikTok trả mã quá tải; đếm số lần 429 trong ngày trên Redis.
- Không ghi log token, secret, chữ ký.

### 2.2 Danh sách API TikTok đang dùng

| Module | Endpoint | Đọc/Ghi |
| --- | --- | --- |
| creators | `/affiliate_seller/…/marketplace_creators/search`, `/search/filter`, `/{open_id}` | Đọc |
| collab | `/affiliate_seller/…/target_collaborations/conflicts/check`, `/search`, `creator_outreach/records/query` | Đọc |
| collab | `/affiliate_seller/…/target_collaborations`, `/target_collaboration/{id}/link` | **Ghi** |
| im | `/affiliate_seller/…/conversations`, `/conversation/{id}/messages` | Đọc |
| im | `POST …/conversations`, `POST …/conversations/{id}/messages` | **Ghi** |
| sync | `/affiliate_seller/…/sample_applications/search`, `/orders/search` | Đọc |
| tap | `/authorization/…/category_assets`, `/affiliate_partner/…/campaigns`, `/products`, `/orders/search` | Đọc |

## 3. Workflow nghiệp vụ

### 3.1 Vòng đời một chiến dịch KOC

```mermaid
flowchart LR
    A["Brand gửi brief"] --> B["Ops tạo KOC Campaign"]
    B --> C{"Chọn KOC"}
    C -->|"Tìm trên TikTok"| C1["WS1 tìm creator<br/>lưu shortlist"]
    C -->|"Từ dữ liệu có sẵn"| C2["Nhóm KOC<br/>lọc động / danh sách"]
    C -->|"AI gợi ý"| C3["AI KOC planner<br/>nhóm + dự báo"]
    C1 --> D["Danh sách KOC"]
    C2 --> D
    C3 --> D
    D --> E["Tạo đợt gửi<br/>xem trước → bắt đầu"]
    E --> F["Gửi đa kênh<br/>Zalo / OA / ZNS / TikTok IM<br/>+ lời mời hợp tác TikTok"]
    F --> G["KOC đồng ý<br/>xin mẫu trên TikTok"]
    G --> H["Đồng bộ mẫu<br/>poll 30' + webhook"]
    H --> I["KOC đăng video"]
    I --> J["Đồng bộ đơn affiliate<br/>poll 30' / sâu 03:30"]
    J --> K["Báo cáo<br/>phễu, doanh số, tỉnh"]
```

### 3.2 Chọn kênh cho mỗi KOC trong đợt gửi

Thứ tự mặc định: Zalo cá nhân → Zalo OA → ZNS → TikTok IM.
`send_mode = ordered`: mỗi KOC chỉ nhận kênh khả dụng đầu tiên. `all`: mọi kênh khả dụng.

```mermaid
flowchart TD
    S["KOC trong nguồn"] --> X{"Bị loại?<br/>blacklist, đang ở đợt khác,<br/>vừa liên hệ gần đây"}
    X -->|"Có"| SKIP["Loại, ghi lý do"]
    X -->|"Không"| Z1{"Là bạn Zalo<br/>của nick eCentric?"}
    Z1 -->|"Có"| ZP["Kênh Zalo cá nhân<br/>(bridge ngoài gửi)"]
    Z1 -->|"Không"| Z2{"Theo dõi OA?"}
    Z2 -->|"Có"| OA["Kênh Zalo OA"]
    Z2 -->|"Không"| Z3{"Có SĐT + mẫu ZNS<br/>đã duyệt?"}
    Z3 -->|"Có"| ZNS["Kênh ZNS"]
    Z3 -->|"Không"| Z4{"Có định danh<br/>TikTok?"}
    Z4 -->|"Có"| TIM["Kênh TikTok IM"]
    Z4 -->|"Không"| NOC["Không có kênh"]
```

### 3.3 Trạng thái `KOC Message Job` (kênh do Connector gửi)

```mermaid
stateDiagram-v2
    [*] --> WaitingChannel: wave_start tạo job
    WaitingChannel --> Leased: dispatcher claim (UPDATE có điều kiện)
    Leased --> Sent: có provider message id
    Leased --> Skipped: mock_mode = 1
    Leased --> WaitingChannel: kênh chưa cấu hình / lỗi tạm (thử lại ≤ 3 lần)
    Leased --> Failed: lỗi vĩnh viễn / hết lượt thử
    Leased --> Unknown: lỗi giữa chừng (không gửi lại)
    Sent --> [*]
    Skipped --> [*]
    Failed --> [*]
    Unknown --> [*]
```

`Unknown` không bao giờ được gửi lại: ưu tiên **tối đa một lần** (at-most-once) để KOC không nhận tin trùng.
Đợt gửi (`KOC Broadcast Campaign`) chuyển `Completed` khi không còn job mở.

### 3.4 Trạng thái mẫu (TikTok → CRM)

| TikTok | `KOC Sample Request.status` |
| --- | --- |
| `PENDING` | To Review |
| `AWAITING_SHIPMENT` | Ready to Ship |
| `SHIPPED` | Shipped |
| `CONTENT_PENDING` | Content Pending |
| `COMPLETED`, `OPS_COMPLETED` | Completed |
| `UNFULFILL_CANCELLED`, `OVERDUE_CANCELLED` | Overdue |
| Các trạng thái huỷ khác | Canceled |

## 4. Sequence flow

### 4.1 Tìm creator và lưu shortlist (WS1)

```mermaid
sequenceDiagram
    actor Ops
    participant UI as Creator Hub
    participant API as affiliate.creators
    participant C as Redis cache
    participant TC as TikTokClient
    participant TT as TikTok API
    participant DB as DocType

    Ops->>UI: Nhập bộ lọc
    UI->>API: api_search(criteria)
    API->>API: Chỉ Ops nội bộ
    loop Tối đa 3 lần gọi cho trang đầu
        API->>TC: POST marketplace_creators/search
        TC->>TT: Request đã ký (giãn cách)
        TT-->>API: Danh sách creator
        API->>DB: Loại creator trong blacklist
    end
    API->>C: Lưu thẻ creator theo người dùng (30')
    API-->>UI: Tối đa 20 thẻ + page_token
    Ops->>UI: Chọn ≤ 50 creator → Lưu
    UI->>API: api_save_shortlist(open_ids)
    API->>C: Lấy thẻ từ cache server (không tin dữ liệu trình duyệt)
    API->>DB: Upsert KOC Creator + KOC List Member (lưu 2 lần không thêm gì)
    API-->>UI: Số tạo mới / cập nhật
```

### 4.2 Tạo và chạy đợt gửi đa kênh

```mermaid
sequenceDiagram
    actor Ops
    participant UI as Trang chiến dịch
    participant API as outreach.api
    participant P as outreach.plan
    participant CO as affiliate.collab
    participant DB as DocType
    participant D as outreach.dispatch (5')
    participant AD as Adapter (OA/ZNS/IM)
    participant BR as Zalo bridge ngoài

    Ops->>UI: Chọn nguồn KOC, kênh, mẫu tin
    UI->>API: wave_preview
    API->>DB: Đọc KOC, quan hệ Zalo, blacklist, đợt khác
    API->>P: plan_wave (pure)
    P-->>API: Nhóm gửi / loại + plan_key
    opt Có lời mời TikTok
        API->>CO: check_conflicts (đọc)
    end
    API-->>UI: Bản xem trước (đã che SĐT)
    Ops->>UI: Bắt đầu
    UI->>API: wave_start(plan_key, request_id)
    API->>DB: Có request_id rồi? (chống bấm 2 lần)
    API->>P: Lập lại plan, so plan_key
    API->>DB: Tạo KOC Broadcast Campaign (Sending) + KOC Message Job
    opt Lời mời TikTok và mock_mode = 0
        API->>CO: preview → execute (ghi, lô ≤ 50)
        CO-->>API: Link mời
        API->>DB: Ghi KOC Deal Offer
    end
    API-->>UI: Số job, số lời mời
    BR->>DB: Lease job kênh Zalo
    loop Mỗi 5 phút, trong khung giờ gửi
        D->>DB: Claim job Waiting Channel → Leased
        D->>AD: Gửi
        AD-->>D: Sent / Mock / Waiting / Failed
        D->>DB: Cập nhật job + đếm đợt
    end
```

### 4.3 Đồng bộ mẫu và đơn affiliate (WS4)

```mermaid
sequenceDiagram
    participant S as Scheduler
    participant SY as affiliate.sync
    participant R as Redis lock
    participant TC as TikTokClient (chỉ đọc)
    participant TT as TikTok API
    participant DB as DocType

    S->>SY: poll() mỗi 30' / poll_deep() 03:30
    SY->>DB: mock_mode = 1 hoặc thiếu field? → dừng
    SY->>R: Lấy khoá (tránh chạy chồng)
    Note over SY,TT: Từ 0.3.39: lặp các bước dưới cho từng shop đã kết nối, token lấy từ TikTok Token Vault
    SY->>DB: Đọc con trỏ thời gian lần trước của shop
    SY->>TC: orders/search (cửa sổ = con trỏ - 2h → bây giờ)
    TC->>TT: Request đã ký, phân trang
    TT-->>SY: Đơn affiliate
    SY->>DB: Upsert KOC Affiliate Order Item (KORD-order-sku)
    SY->>DB: Lưu con trỏ mới (chỉ khi đọc đủ trang)
    SY->>TC: sample_applications/search (trạng thái đang mở)
    TT-->>SY: Yêu cầu mẫu
    SY->>DB: Upsert KOC Sample Request (không lùi trạng thái)
    SY->>R: Nhả khoá
```

Đơn của shop thuộc chiến dịch nào (từ 0.3.51), dừng ở bước đầu tiên khớp:

1. Mã chương trình TAP của chiến dịch.
2. Mã lời mời hợp tác trong đơn, trùng lời mời đã lưu ở `KOC Deal Offer`.
3. Chiến dịch của khách có đúng sản phẩm, KOC đã chốt (từ bước Agreed) và ngày đơn nằm trong thời gian chạy. Khớp hai chiến dịch thì để trống, không đoán.

Chiến dịch đã có trên đơn không bao giờ bị thay. Dòng KOC trong chiến dịch do Server Script của CRM gắn.

Chạy lại cùng dữ liệu không ghi thêm gì (idempotent). `poll_deep` quét lại 60 ngày, không đổi con trỏ.

### 4.4 Webhook chuyển tiếp

```mermaid
sequenceDiagram
    participant TT as TikTok
    participant OMS as Hệ thống vận hành gian hàng
    participant WH as webhook.receive_tiktok_webhook
    participant R as Redis
    participant Q as RQ short
    participant DB as DocType

    TT->>OMS: Webhook gốc
    OMS-->>TT: 200
    OMS->>WH: Body gốc + header Authorization
    WH->>WH: Body ≤ 256 KB, kiểm chữ ký HMAC
    alt Sai chữ ký
        WH-->>OMS: 403
    else Hợp lệ
        WH->>WH: Loại sự kiện / shop không xử lý → 200
        WH->>R: SET NX tts_notification_id (7 ngày)
        alt Đã nhận rồi
            WH-->>OMS: 200 (bỏ qua)
        else Mới
            WH->>Q: enqueue process_event
            WH-->>OMS: 200
            Q->>DB: Cập nhật mẫu / tin nhắn cuối / ghi Error Log huỷ uỷ quyền
        end
    end
```

| Type | Sự kiện | Tác động |
| --- | --- | --- |
| 56 | Đổi trạng thái mẫu | Cập nhật `KOC Sample Request.status` |
| 33 | Tin nhắn affiliate mới | Cập nhật tin nhắn đến cuối trên `KOC Creator` |
| 6 | Shop huỷ uỷ quyền | Ghi Error Log cho Ops |
| 20 | Creator huỷ uỷ quyền | Ghi Error Log cho Ops |

### 4.5 AI gợi ý KOC (planner)

```mermaid
sequenceDiagram
    actor BD
    participant API as audiences.api
    participant PL as audiences.planner
    participant AI as planner_ai + LLM
    participant F as forecast (pure)
    participant DB as DocType

    BD->>API: koc_plan_start(campaign, brief)
    API->>API: Kiểm quyền + hạn mức AI
    API->>PL: start_plan → tạo bản nháp
    PL->>PL: enqueue run_plan_job (default, 300s)
    API-->>BD: plan_id
    PL->>DB: Ngữ cảnh chiến dịch (đã bỏ định danh)
    PL->>AI: Brief đã làm sạch
    AI-->>PL: Nhóm điều kiện (kiểm hợp lệ, có mẫu dự phòng)
    PL->>DB: Đếm / chấm điểm từng nhóm
    PL->>F: Dự báo + phân bổ
    PL->>DB: Lưu bản nháp
    loop Poll
        BD->>API: koc_plan_status
    end
    BD->>API: koc_plan_save → tạo KOC Segment (danh sách)
```

## 5. ERD

Các DocType nằm ở repo CRM; sơ đồ dưới chỉ gồm bảng app này đọc/ghi và các liên kết chính (`Link`).

```mermaid
erDiagram
    TikTok_App ||--o{ TikTok_Shop : "tiktok_app"
    TikTok_App ||--o{ TikTok_Token_Vault : "tiktok_app"
    TikTok_Shop ||--o{ KOC_Product : "tiktok_shop"
    TikTok_Shop ||--o{ KOC_Campaign : "tiktok_shop"

    KOC_Campaign ||--o{ KOC_Campaign_Member : "campaign"
    KOC_Campaign ||--o{ KOC_Campaign_Product : "campaign"
    KOC_Campaign ||--o{ KOC_Broadcast_Campaign : "campaign"
    KOC_Campaign ||--o{ KOC_Deal_Offer : "campaign"
    KOC_Campaign ||--o{ KOC_Sample_Request : "campaign"
    KOC_Campaign ||--o{ KOC_Affiliate_Order_Item : "campaign"
    KOC_Campaign ||--o{ KOC_Tracked_Video : "campaign"
    KOC_Segment ||--o{ KOC_Campaign : "source_segment"

    KOC_Creator ||--o{ KOC_Campaign_Member : "creator"
    KOC_Creator ||--o{ KOC_List_Member : "creator"
    KOC_Creator ||--o{ KOC_Blacklist : "creator"
    KOC_Creator ||--o{ KOC_Zalo_Relationship : "creator"
    KOC_Creator ||--o{ KOC_Message_Job : "creator"
    KOC_Creator ||--o{ KOC_Sample_Request : "creator"
    KOC_Creator ||--o{ KOC_Affiliate_Order_Item : "creator"
    KOC_Creator ||--o{ KOC_Creator_Region_Metric : "region_metrics (bảng con)"

    KOC_Segment ||--o{ KOC_List_Member : "segment"
    KOC_Segment ||--o{ KOC_Broadcast_Campaign : "source_audience"
    KOC_Broadcast_Campaign ||--o{ KOC_Message_Job : "broadcast"
    KOC_Campaign_Member ||--o{ KOC_Message_Job : "campaign_member"
    KOC_Sender_Account ||--o{ KOC_Message_Job : "sender"
    KOC_Sender_Account ||--o{ KOC_Zalo_Relationship : "sender"
    KOC_Campaign_Member ||--o{ KOC_Deal_Offer : "campaign_member"
    KOC_Campaign_Product ||--o{ KOC_Sample_Request : "campaign_product"
    KOC_Sample_Request ||--o{ KOC_Tracked_Video : "sample_request"
    KOC_Tracked_Video ||--o{ KOC_Affiliate_Order_Item : "tracked_video"

    KOC_Creator {
        string creator_oecuid PK
        string handle_norm
        string tiktok_open_id
        string zalo_oa_uid
        string home_province FK
    }
    KOC_Campaign {
        string name PK
        string tiktok_shop FK
        string tiktok_tap_campaign_id
        string source_segment FK
    }
    KOC_Campaign_Member {
        string name PK "KCM-campaign-creator"
        string campaign FK
        string creator FK
    }
    KOC_Segment {
        string name PK
        string segment_type "lọc động / danh sách"
    }
    KOC_Broadcast_Campaign {
        string name PK
        string campaign FK
        string status "Draft / Sending / Completed"
        string request_id "chống tạo trùng"
        string send_mode "ordered / all"
    }
    KOC_Message_Job {
        string name PK
        string broadcast FK
        string creator FK
        string channel "Zalo / Zalo OA / Zalo ZNS / TikTok"
        string status
        string dedup_key
        string external_msg_id
    }
    KOC_Sample_Request {
        string name PK
        string tiktok_sample_application_id
        string status
        string creator FK
    }
    KOC_Affiliate_Order_Item {
        string name PK "KORD-order-sku"
        string tiktok_order_id
        string tiktok_sku_id
        string campaign FK
        string creator FK
    }
    KOC_Deal_Offer {
        string name PK
        string tiktok_target_collaboration_id
        string tiktok_invite_link
        string tiktok_invite_key
    }
    TikTok_Shop {
        string tiktok_shop_id PK
        string tiktok_app FK
    }
    TikTok_App {
        string app_code PK
    }
```

Bảng phụ trợ (không vẽ): `KOC Settings` (single, chứa `mock_mode`, cờ bật kênh, khung giờ gửi),
`KOC ZNS Template`, `KOC Channel Config`, `KOC Message Outbox`, `KOC TAP Content`, `KOC TAP Monthly Rollup`,
`KOC Province`, `KOC Category`, các bảng dự báo `KOC Forecast *`.

## 6. API (whitelisted)

Gọi qua `POST /api/method/ecentric_tiktok.<module>.<hàm>`. Mọi endpoint kiểm quyền Frappe của người gọi.

| Module | Hàm | Mục đích | Quyền |
| --- | --- | --- | --- |
| `affiliate.creators` | `api_search`, `api_save_shortlist` | Tìm creator TikTok, lưu shortlist (≤ 50) | Ops |
| `outreach.api` | `wave_preview`, `wave_start`, `wave_sources`, `wave_report`, `campaign_automation`, `zns_templates` | Đợt gửi đa kênh | Ghi `KOC Broadcast Campaign` + đọc chiến dịch |
| `audiences.api` | `list_creators`, `get_creator_detail`, `get_field_catalog` | Creator Hub | Theo vai trò KOC |
| `audiences.api` | `list_audiences`, `preview_segment`, `save_audience`, `clone_audience`, `delete_audience`, `toggle_star` | Nhóm KOC | Theo vai trò KOC |
| `audiences.api` | `snapshot_segment_to_list`, `list_static_members`, `add_list_members`, `remove_list_members` | Danh sách cố định | Theo vai trò KOC |
| `audiences.api` | `manage_blacklist` | Blacklist (blacklist hệ thống chỉ Manager) | Manager |
| `audiences.api` | `ai_define_segment`, `ai_analyze_audience`, `smart_match_campaign`, `get_ai_status`, `test_ai_provider_connection` | AI cho nhóm KOC | Theo vai trò + hạn mức |
| `audiences.api` | `koc_plan_access/start/status/more/recount/add_audience/segment_detail/save` | AI gợi ý KOC | Quyền tạo `KOC Segment` |
| `tiktok.status_api` | `api_rate_status` | Giãn cách đang áp dụng + số lần 429 hôm nay | Đọc `KOC Settings` |
| `affiliate.tap_sync` | `programmes`, `programme_rates`, `sync_campaign`, `generate_links`, `last_run` | Chương trình, mức hoa hồng, sản phẩm và link TAP | Quản lý tài khoản TAP |
| `tiktok.seller_oauth` | `start_seller_connect`, `seller_status`, `start_partner_connect`, `partner_status`, `disconnect_partner` | Uỷ quyền shop và tài khoản TAP | Brand / quản lý |
| `omisell.api` | `start_connect`, `get_status`, `save_shops`, `sync_now`, `disconnect` | Kết nối Omisell của brand | Brand của mình |
| `bridge` | `call` (`engine`, `endpoint`, `args`) | Gọi hàm mới trong engine CRM mà không cần bản app mới | Từng hàm tự kiểm quyền |
| `tiktok.webhook` | `receive_tiktok_webhook` | Nhận webhook chuyển tiếp | Guest, xác thực bằng chữ ký |

## 7. Tác vụ nền và lịch chạy

Nguồn: `ecentric_tiktok/hooks.py`. Giờ theo múi giờ site.

| Lịch | Hàm | Việc |
| --- | --- | --- |
| `*/30 * * * *` | `affiliate.sync.poll` | Đơn affiliate + mẫu đang mở |
| `*/5 * * * *` | `outreach.dispatch.dispatch_waiting` | Gửi job Zalo OA / ZNS / TikTok trong khung giờ |
| `20 3 * * *` | `tiktok.seller_refresh.refresh_seller_tokens` | Làm mới token shop và TAP eCentric tự nhận, khi còn dưới 2 ngày |
| `10 */6 * * *` | `adapters.zalo_token.refresh_oa_token` | Làm mới token Zalo OA |
| `*/30 * * * *` | `omisell.api.sync_all` | Shop và số sản phẩm Omisell |
| `*/5 * * * *` | `messaging.lifecycle.emit_lifecycle_events` | Tin theo bước của KOC trong chiến dịch |
| `30 3 * * *` | `affiliate.sync.poll_deep` | Quét lại 60 ngày |
| `15,45 * * * *` | `affiliate.tap_sync.poll` | Đơn TAP mới (bỏ qua khi chưa nối TAP) |
| `50 4 * * *` | `affiliate.tap_sync.rescan` | Sản phẩm TAP, quét lại đơn TAP: 14 ngày gần nhất, rồi ngày 15-60 bằng thời gian còn lại |
| `0 4 * * *` | `audiences.tasks.refresh_segment_counts` | Đếm lại số KOC mỗi nhóm |
| `0 4 * * *` | `koc_ops.region_aggregator.sync_creator_region_metrics` | Doanh số theo tỉnh |
| `0 4 * * *` | `audiences.calibration.refresh_forecast_calibration` | Hiệu chỉnh dự báo theo lịch sử |
| `0 4 * * *` | `audiences.calibration.cleanup_stale_plan_drafts` | Xoá bản nháp AI bỏ dở |

Hook DocType: `KOC Creator` (`before_save`, `after_insert`, `on_update`), `KOC Blacklist`
(`validate`, `after_insert`, `on_update`, `on_trash`). Lọc quyền danh sách: `KOC Creator` qua
`koc_creator_permission_query`.

Hàng đợi RQ: `short` (webhook), `default` (AI planner, snapshot nhóm → danh sách).

## 8. Cấu hình

Khoá đặt trong **Site Config** của site (không trong code, không trong git). Client đọc biến môi trường
`TIKTOK_*` trước, sau đó khoá chữ thường trong Site Config. Danh sách đầy đủ ở [`HANDOVER.md` §2](HANDOVER.md#2-configuration-site-config-never-in-code-or-git).

| Nhóm | Khoá |
| --- | --- |
| TikTok | `tiktok_app_key`, `tiktok_app_secret`, `tiktok_sandbox_access_token`, `tiktok_sandbox_shop_cipher` |
| Giãn cách | `tiktok_min_interval`, `tiktok_heavy_interval` |
| Làm mới token | `tiktok_allow_token_refresh` (**để trống**: chỉ hệ thống vận hành gian hàng được làm mới) |
| AI | `ai_provider`, `gemini_api_key`, `openrouter_api_key`, `ai_kill_switch`, `ai_daily_budget_usd`, `ai_max_calls_per_user_day`, `ai_max_calls_per_site_day` |

Công tắc trong `KOC Settings`:

| Field | Ý nghĩa |
| --- | --- |
| `mock_mode` | `1` = không gửi gì ra ngoài, job đánh `Skipped`, sync dừng sớm. `0` = gọi thật (quyết định của chủ hệ thống) |
| `enable_tiktok_im`, `enable_zalo_api` | Bật kênh TikTok IM / Zalo |
| `msg_send_window_start/end` | Khung giờ gửi mặc định (08:00–21:00 nếu trống) |

## 9. An toàn, quyền và quy tắc

| Rủi ro | Cách app chặn |
| --- | --- |
| Gửi nhầm khi đang thử | `mock_mode = 1` mặc định; job thành `Skipped`, không có "Sent" giả |
| Gọi ghi ngoài ý muốn | Client chặn ghi trừ khi `allow_write=True` |
| Làm hỏng token dùng chung | Chỉ làm mới token eCentric tự nhận qua `/tiktok-callback`; token do Omisell giữ thì không |
| Vượt hạn mức API dùng chung | Giãn cách + cool-down chung sau 429, không lặp khi bị 429 |
| KOC nhận tin trùng | Claim job bằng UPDATE có điều kiện; `Unknown` không gửi lại; `request_id` chống bấm 2 lần; `plan_key` buộc xem lại nếu danh sách đổi |
| Lời mời TikTok trùng | Kiểm xung đột trước, sổ cái theo `tiktok_invite_key` |
| Webhook giả / lặp | Kiểm chữ ký HMAC, giới hạn 256 KB, dedupe SET NX 7 ngày |
| Lộ chi phí / PII cho Brand | Server Script của CRM chỉ trả các trường Brand được xem; app này không có màn nào cho Brand xem số tiền |
| Lộ dữ liệu cho AI | Brief được làm sạch, không gửi định danh KOC; hạn mức chi theo ngày/người/site, có kill switch |
| Truy vấn SQL động | `audiences.compiler` sinh điều kiện có tham số từ danh mục field cho phép |
| Brand tự gửi tin | Endpoint đợt gửi yêu cầu quyền ghi `KOC Broadcast Campaign` (chỉ Ops) |

Quy tắc cứng khi sửa code: xem [`HANDOVER.md` §6](HANDOVER.md#6-token-rules-hard).

## 10. Test

```bash
python3 -m unittest discover -s ecentric_tiktok/tests -p 'test_*.py'
```

- Chạy offline với fixture trong `ecentric_tiktok/tests/fixtures/`, không cần Frappe hay mạng.
- CI (`.github/workflows/test.yml`) chạy toàn bộ test và kiểm version ở `__init__.py` khớp `pyproject.toml`.
- Khi merge vào `main` với version mới, workflow `release` tạo tag `v<version>` để Frappe Cloud thấy bản mới.

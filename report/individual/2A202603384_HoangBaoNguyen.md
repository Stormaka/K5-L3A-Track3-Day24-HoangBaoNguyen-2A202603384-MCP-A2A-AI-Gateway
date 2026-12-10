# Báo cáo Day 26 · Track 3 · Hoang Bao Nguyen · 2A202603384

Fork: https://github.com/Stormaka/K5-L3A-Track3-Day24-HoangBaoNguyen-2A202603384-MCP-A2A-AI-Gateway
Commit cuối: xem commit mới nhất của fork (commit nộp bài chứa chính file này nên không ghi được mã
của chính nó)

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `b57f68c` (2026-12-10T11:12:29+07:00 = 04:12:29Z). Lần chạy thí nghiệm đầu tiên
(`fault=0`) có `at` = 04:12:46Z, sau commit 17 giây. Trước commit có một lần chạy phát triển
(`dev: first full run`, 04:11:26Z, không lỗi tiêm) để kiểm tra `solve_case`; lần đó cho số
`requests` = 416 mà dự đoán dưới đây dùng.

Cơ sở để dự đoán:

- Lần chạy dev (`fault=0`, `workflow_sha` 6f0c932ddaee) cho `requests` = 416 lời gọi logic trên
  100 case (trung bình 4,16 lời gọi/case). Mỗi lời gọi trong một case có `(case_id, tool, args)`
  khác nhau, nên `cache_hits` = 0 và idempotency không giảm số lời gọi.
- Server tiêm lỗi `503` độc lập cho mỗi lời gọi với xác suất `p` (`random.Random()` không seed, nên
  số đo dao động giữa các lần chạy).
- `RetryPolicy` mặc định: tối đa 3 lần thử, backoff 0,5 s rồi 1 s (±25 % jitter). Một lời gọi logic
  chỉ thất bại hẳn khi cả 3 lần đều lỗi, xác suất `p³`; khi đó `gateway.call` raise `GatewayError`,
  CLI ghi fallback `insufficient_evidence` cho cả case.
- Số retry kỳ vọng mỗi lời gọi logic là `p + p²` (retry sau lần lỗi thứ nhất, và sau lần lỗi thứ hai).

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm, không có lỗi `not_found` (entity vắng mặt trả `found=false`, không phải tool error). `server_calls` = `requests` = 416. |
| `fault=0.05` | ≈ 22 (khoảng 12–32) | 0 | 416 × (0,05 + 0,0025) ≈ 21,8 retry. Xác suất một lời gọi lỗi cả 3 lần là 0,05³ = 0,000125, kỳ vọng 416 × 0,000125 ≈ 0,05 lời gọi thất bại, nên gần như chắc không có fallback. `server_calls` ≈ 416 + 22 ≈ 438. |
| `fault=0.2` | ≈ 100 (khoảng 80–120) | ≈ 3 (khoảng 0–7) | 416 × (0,2 + 0,04) ≈ 99,8 retry. Xác suất lỗi cả 3 lần là 0,2³ = 0,008, kỳ vọng 416 × 0,008 ≈ 3,3 lời gọi thất bại, mỗi lời gọi thất bại làm hỏng một case. `requests` sẽ thấp hơn 416 một chút vì case fallback dừng sớm, các lời gọi còn lại của case đó không được gửi. `server_calls` ≈ 500–520. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: đúng hoàn toàn (0 retry, 0 fallback, `server_calls` = `requests` = 416).
- `fault=0.05`: `retries` = 14, thấp hơn giá trị kỳ vọng 22 nhưng vẫn trong khoảng 12–32 đã dự đoán;
  `fallback_cases` = 0 đúng. Số retry là biến ngẫu nhiên gần phân phối nhị thức (416 lần thử,
  p ≈ 0,05, độ lệch chuẩn ≈ √(416 × 0,05 × 0,95) ≈ 4,4), nên 14 thấp hơn kỳ vọng khoảng 1,8 độ lệch
  chuẩn. Đây là dao động của RNG không seed, không phải sai cơ chế.
- `fault=0.2`: `retries` = 105 (dự đoán ≈ 100) đúng; `server_calls` = 514 nằm trong khoảng
  500–520; `requests` = 409 < 416 đúng như dự đoán (case fallback dừng sớm). `fallback_cases` = 5,
  cao hơn kỳ vọng 3,3 nhưng nằm trong khoảng 0–7. Số lời gọi thất bại hẳn theo Poisson(3,3) nên
  P(≥ 5) ≈ 24 %, kết quả này không hiếm. Cơ chế đúng: mỗi lời gọi thất bại 3 lần làm hỏng đúng một
  case (5 lỗi `transient` ↔ 5 case fallback).

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`). Lệnh: `day26 mock-server --fault-rate F` rồi `day26 run --note "fault=F"`.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | 6f0c932ddaee | 416 | 416 | 0 | 0 | 0 |
| `fault=0.05` | 6f0c932ddaee | 416 | 430 | 14 | 0 | 0 |
| `fault=0.2` | 6f0c932ddaee | 409 | 514 | 105 | 5 | 5 |
| `final` (fault=0, lần chạy được chấm) | 6f0c932ddaee | 416 | 416 | 0 | 0 | 0 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Ở `fault=0.05`, 14 lỗi 503 đều được retry che hết:
  0 failure, 0 case fallback, kết quả 100 case giống hệt `fault=0`. Ở `fault=0.2`, retry che được
  105 lỗi, nhưng 5 lời gọi lỗi cả 3 lần nên 5/100 case thành fallback. Ngưỡng bắt đầu có fallback
  nằm giữa 0,05 và 0,2: với 416 lời gọi và 3 lần thử, số lời gọi thất bại kỳ vọng là 416 × p³, bằng
  0,05 ở p = 0,05, bằng 1 ở p ≈ 0,134 và bằng 3,3 ở p = 0,2.
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Mỗi retry là một
  lời gọi thật tới server nhưng không phải lời gọi logic mới, nên `server_calls` = `requests` +
  `retries`. Ở `fault=0.05`: 430 = 416 + 14 (hơn 3,4 %). Ở `fault=0.2`: 514 = 409 + 105 (hơn 25,7 %).
  Ở `fault=0` hai số bằng nhau (416), và `cache_hits` = 0 ở mọi điều kiện vì workflow không gọi lặp
  cùng `(case_id, tool, args)`.
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận?** 5 case:
  `L3A_MOCK_005` (`get_order_items` lỗi 3 lần), `L3A_MOCK_018` (`get_policy`), `L3A_MOCK_065`
  (`get_order`), `L3A_MOCK_083` (`get_policy`), `L3A_MOCK_091` (`get_payments`). Cả 5 case ra
  `insufficient_evidence` / `needs_investigation`, confidence 0,2, tiền hoàn 0, không trích ref nào.
  Ở lần chạy `fault=0` (và `final`), các case này lần lượt là `unavailable_order_paid` (hoàn 245,66),
  `canceled_order_paid` (433,59), `unsupported_claim`, `refund_failed` (516,10) và `refund_failed`
  (38,75). Fallback không đoán bừa nhưng làm mất 4 khoản hoàn tiền đúng, tổng 1.234,10 BRL; nếu
  nộp lần chạy này, 5 case đó gần như chắc mất điểm nghiệp vụ. Vì vậy lần chạy cuối (`final`) chạy
  lại ở `fault=0`.

## 2. Naive so với resilient (`day26 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Trên 11 kịch bản: naive crash 8, resilient crash 0 (OK 7, FALLBACK 4).

Một kịch bản naive crash, một kịch bản naive gọi trùng, và cơ chế sửa:

- **`server_503_twice`**: `get_order` trả 503 hai lần. Naive crash ngay ở lời gọi đầu (1 call).
  Resilient: `classify()` thấy chuỗi `503` / `unavailable` trong `TRANSIENT_MARKERS` nên xếp lỗi là
  `ErrorKind.TRANSIENT`; `_call_with_retry` chờ `RetryPolicy.delay()` (backoff mũ 0,5 s → 1 s có
  jitter) rồi gọi lại, thành công ở lần thử thứ 3: 4 call, 2 retry, case OK.
- **`duplicate_calls`**: 3 agent cùng gọi `get_order` (song song và tuần tự). Naive gửi 5 call tới
  server, mỗi call sinh một `evidence_ref` mới nên audit có các ref trùng nghĩa. Resilient chỉ gửi 2
  call (`get_order` một lần, `get_payments` một lần), 3 lần còn lại được dedup: lời gọi đồng thời
  join chung future trong `_inflight` (`inflight_joins`), lời gọi tuần tự lấy từ cache `_results`
  theo `idempotency_key(case_id, tool, args)` (`cache_hits`).
- `not_found` cho thấy lỗi vĩnh viễn không được retry (1 call) và được cache âm, nên agent không gọi
  lại vô ích.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.
Ref lấy từ lần chạy `final`.

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- Lời khách: "I paid for order 17730abf… and never heard back. What happened?"
- Trace: coordinator `task_assigned` → order-agent (`LOOKUP_ORDER`); order-agent gọi `get_order`,
  nhận `ev_MOCK_4HbT9kRXamdWPUVEJ_g72aVj5l-l7qct` với `data.found = false` và warning "entity not
  found in source system"; `handoff` `ORDER_NOT_FOUND`. Coordinator dừng, không giao việc cho
  payment/shipment vì không có đơn để tra; verifier `PASS`.
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,3, tiền hoàn 0, hành động
  `ESCALATE_TO_MANUAL_REVIEW` + `REQUEST_PROOF_OF_PURCHASE`, trích đúng ref `found=false` làm bằng
  chứng của sự vắng mặt.
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần evidence **có** dữ liệu và nói
  ngược lời khách (ví dụ shipment giao đúng hạn trong khi khách nói trễ). Ở đây hệ thống không có
  dữ liệu nào về đơn, nên không thể nói lời khách sai, chỉ có thể nói chưa đủ bằng chứng. 9 case
  cùng mẫu này (007, 019, 027, 028, 031, 036, 042, 061, 079) đều theo nhánh trên.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_046`

- Lời khách: "Order fe0f1672… arrived 18 days late. I want compensation."
- Trace: order-agent gọi `get_order` (`ev_MOCK_8QqY8g2NfJiyuLoh5MLqV2OpaH-J80hE`) và
  `get_order_items` (`ev_MOCK_tCuoWNBkDhOdKuVj5EHbPhZD1Id3k1Vd`); shipment-agent gọi `get_shipment`
  (`ev_MOCK_1JN8BUHSeiaQzIbQFmnqeei4lhhZqKyp`), `handoff` `LATE_SELLER_HANDOVER` với
  `late_days = 13`, `conflicts = 1`; policy-agent gọi `get_policy("data_sources")`
  (`ev_MOCK_07URw3SWO5qW2xtcUjZx18IHuKvnhOGN`) → `SHIPMENT_AUTHORITATIVE`, rồi
  `get_policy("late_delivery")` (`ev_MOCK_VJQq_vTsJKJVcrmuyY3BiECKmzYhkf32`) → `SELLER_LATE_HANDOVER`.
- Xung đột: order ghi giao ngày 2018-04-17, shipment (carrier tracking) ghi 2018-04-18. Policy
  `data_sources`: "Carrier tracking (shipment) is authoritative over the order record", nên chọn
  shipment. Output ghi `data_conflicts` = `{field: delivery_date, sources: [order, shipment],
  selected_source: shipment, resolution_code: CARRIER_TRACKING_AUTHORITATIVE}`.
- Tính toán: ngày hẹn 2018-04-05, giao 2018-04-18 → trễ 13 ngày lịch (theo order là 12 ngày; khách
  nói 18 ngày, phóng đại). Seller bàn giao lúc 2018-03-19 16:54:30, sau `shipping_limit_date`
  2018-03-19 04:27:59, nên lỗi seller. Hoàn `freight_value` = 18,23 BRL theo policy
  `late_delivery`.
- Kết luận: `late_delivery_seller`, `action_required`, confidence 0,72 (thấp hơn mức 0,92 thường dùng
  vì bàn giao muộn cùng ngày lịch với hạn, xem 3.3). Ở case này xung đột không đổi kết luận (cả hai
  ngày đều sau ngày hẹn), nhưng đổi số ngày trễ từ 12 thành 13.

### 3.3 Một case bạn không chắc: `L3A_MOCK_020`

- Lời khách: "My package for order 556a8546… came way after the promised date."
- Evidence: `get_order` (`ev_MOCK_a-UB8t2RHkaSeeiVj9QNVbMqaJcO4Ssb`), `get_order_items`
  (`ev_MOCK_QG_EkQ9PQzHdVQkwJfTY5LUWDzTtZmrd`), `get_shipment`
  (`ev_MOCK_jQQV7miqfhJDuoGKtOUEmuV-59kcrOTG`), `get_policy("late_delivery")`
  (`ev_MOCK_j3cACRQ8Fl6-oEkULvK5Hz2H1cXYXW6H`). Ngày hẹn 2018-04-13, giao 2018-04-18 → trễ 5 ngày,
  chắc chắn trễ.
- Chỗ không chắc là **ai chịu trách nhiệm**. `shipping_limit_date` = 2018-04-03 02:47:45, seller bàn
  giao cho carrier lúc 2018-04-03 21:32:21: muộn khoảng 18,7 giờ nhưng **cùng ngày lịch**.
  - So theo timestamp (đúng chữ của policy: "handed to the carrier after the latest
    shipping_limit_date") → `late_delivery_seller`, hoàn 13,70 BRL, seller chịu trách nhiệm.
  - So theo ngày lịch (GUIDE nhắc "trễ tính theo ngày lịch", nhưng câu đó nói về ngày giao) →
    `late_delivery_logistics`, logistics provider chịu trách nhiệm.
- Mình chọn timestamp vì policy chỉ ghi "(calendar day)" ở định nghĩa trễ giao, không ghi ở câu về
  trách nhiệm. Một dấu hiệu gián tiếp: với cách này, phân bố kết quả là 9 `late_delivery_seller` /
  9 `late_delivery_logistics`, khớp với 9 case mỗi loại của 10 loại còn lại; nếu so theo ngày lịch
  sẽ thành 6 / 12. Dù vậy đây không phải evidence của case, nên confidence chỉ 0,72 cho 3 case cùng
  dạng (020, 046, 094).
- Nếu scorer dùng ngày lịch, cả 3 case này sai `primary_issue` và bên chịu trách nhiệm (số tiền hoàn
  vẫn đúng vì cả hai nhánh đều hoàn `freight_value`). Cách sửa nếu có phản hồi: đổi một dòng so sánh
  `handed > limit` trong `shipment_agent` thành so `_day(handed) > _day(limit)`.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của mình:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Refund, capture trùng, thu thừa và xung đột ngày giao là dữ liệu sinh, mỗi loại xuất hiện theo một khuôn rất sạch (ví dụ capture trùng luôn đúng 2 lần, cùng `authorization_id`, cùng số tiền; xung đột ngày giao chỉ lệch 1–2 ngày). Luật `duplicate_charge` / `payment_mismatch` đạt phân bố 9/9 ở đây có thể sai với dữ liệu thật, nơi một capture bị huỷ một phần hoặc hoàn một phần sẽ làm tổng tiền không khớp. |
| Lời khiếu nại sinh từ mẫu câu | Bộ nhận chủ đề bằng regex (`detect_topics`) chỉ cần phủ 18 mẫu câu tiếng Anh (sau khi bỏ `order_id`, số tiền, số ngày) là đủ cho cả 100 case. Với tin nhắn thật (nhiều ngôn ngữ, mơ hồ, nhiều đơn, không có `order_id`), bước lập kế hoạch sẽ chọn sai agent; hệ thống hiện chỉ đọc `referenced_order_ids[0]` và bỏ qua đơn thứ hai nếu có. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi 503 độc lập giữa các lời gọi, không có độ trễ mạng, nên số đo retry khớp công thức `p + p²`. Lỗi thật thường theo đợt (outage vài phút), khi đó 3 lần thử trong khoảng 1,5 giây sẽ thất bại liên tiếp và tỉ lệ fallback cao hơn nhiều so với 5/100 ở `fault=0.2`; kết luận "retry che được lỗi tới `fault=0.05`" chỉ đúng với lỗi độc lập. |
| Chấm bằng scorer so với đáp án có sẵn | Đáp án là một cách hiểu policy (ví dụ so trách nhiệm theo timestamp hay ngày lịch, bên chịu trách nhiệm cho `canceled_order_paid` là platform hay seller). Điểm cao chỉ chứng tỏ khớp cách hiểu của người ra đề, không chứng tỏ quyết định đúng với nhân viên chăm sóc khách hàng thật; các lựa chọn như `responsible_parties` cho `payment_mismatch` là mình tự quyết khi policy không nói rõ. |

## 5. Ghi nhận hỗ trợ

- **AI**: dùng Claude Code (Claude Opus 5.5) để đọc repo, khảo sát evidence qua MCP, viết
  `src/student_agent/workflow.py`, `ARCHITECTURE.md` và bản nháp báo cáo này, chạy thí nghiệm và các
  lệnh kiểm tra. Mình đã đọc lại và chịu trách nhiệm giải thích mọi dòng trong `workflow.py`.
- **Tài liệu**: README, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `RUBRIC.md`, `RULES.md`, `contracts/schemas/l3a-output-v2.schema.json`,
  `contracts/scoring/scoring-policy-v2.json`, nội dung `get_policy` của 5 topic.
- **Người đã trao đổi**: không có.

# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case` trong [src/student_agent/workflow.py](src/student_agent/workflow.py).
Tài liệu chỉ ghi các quyết định kiểm chứng được qua code và trace, không ghi prompt hay
chain-of-thought (hệ thống không dùng LLM).

## 1. System overview

```text
inputs/<case_id>.json
      │  (CLI ghi case_received)
      ▼
 Coordinator ── detect_topics(message) ──► kế hoạch: cần agent nào
      │
      ├─► order-agent    ── get_order, get_order_items ──┐
      ├─► refund-agent   ── get_refunds ─────────────────┤
      ├─► payment-agent  ── get_payments ────────────────┤   ResilientGateway
      ├─► shipment-agent ── get_shipment ────────────────┼── (idempotency, retry, timeout)
      └─► policy-agent   ── get_policy(topic) ───────────┘        │ MCP / HTTP
      │                                                         ▼
      │  handoff (decision_code + số liệu đã tính)        MCP Evidence Gateway
      ▼
 Coordinator: luật quyết định primary_issue → bản nháp output
      │
      ▼
 Verifier (không gọi tool): kiểm invariant ── PASS ──► output
                                           └─ FAIL ──► hạ cấp insufficient_evidence
      │  (CLI ghi case_finalized, outputs/<case_id>.json, traces/trace.jsonl)
```

Toàn bộ quyết định là luật (rule-based), không dùng LLM: lời khiếu nại sinh từ mẫu câu nên regex
đủ để nhận chủ đề, và mọi con số đều lấy từ evidence. Kết quả vì vậy lặp lại được (deterministic),
trừ `evidence_ref` do server sinh mới mỗi lần gọi.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (input), handoff của các agent | Nhận chủ đề từ lời khách (`detect_topics`: refund, canceled, unavailable, late, not_received, payment), chọn agent cần gọi, chạy bảng luật quyết định `primary_issue`, ghép output | `task_assigned` cho từng agent, bản nháp output cho verifier |
| Order/item | `order_id` từ `referenced_order_ids` | `get_order`, `get_order_items`; đơn có tồn tại không, trạng thái, tổng tiền hàng + phí ship, tổng `freight_value`, `shipping_limit_date` muộn nhất, seller | `handoff` `ORDER_NOT_FOUND` / `ORDER_<STATUS>` |
| Payment | `order_id`, tổng tiền hàng + ship | `get_payments`; tổng tiền đã capture, capture trùng (cùng `authorization_id` và cùng số tiền), thu thừa, trả nhiều phần hợp lệ | `handoff` `DUPLICATE_CAPTURE` / `OVERCHARGE` / `VALID_SPLIT` / `SINGLE_CAPTURE_OK` / `NO_CAPTURE` |
| Shipment | `order_id`, dữ liệu order và item | `get_shipment`; ngày giao (ưu tiên carrier tracking), số ngày trễ theo ngày lịch, seller bàn giao muộn hay không, xung đột order và shipment | `handoff` `ON_TIME` / `LATE_SELLER_HANDOVER` / `LATE_IN_TRANSIT` / `NOT_DELIVERED` |
| Refund | `order_id`, `received_at` | `get_refunds`; refund failed, pending trong hay quá hạn `expected_by` | `handoff` `REFUND_FAILED` / `REFUND_PENDING_WITHIN_SLA` / `REFUND_PENDING_PAST_SLA` / `NO_REFUND` |
| Policy | topic do coordinator chọn | `get_policy(topic)` cho `refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`; xác nhận luật áp dụng | `policy_decided` + `handoff` với mã luật |
| Verifier | bản nháp output, tập ref đã nhận trong case | Kiểm các invariant ở mục 6, không gọi tool | `verification_completed` (`PASS` hoặc `DOWNGRADED_<lý do>`), `handoff` `FINALIZE` |

Quyền gọi tool: mỗi agent chỉ gọi tool của miền mình như bảng trên. Coordinator và verifier không
gọi tool nào. Code không có `get_seller`, `get_customer`, `get_product`: không luật nào cần dữ liệu
của các tool này. Mọi lời gọi đi qua `CaseRun.fetch(agent, tool, ...)`, hàm ghi
`tool_result_consumed` với đúng `actor` của agent đó.

## 3. Giao tiếp giữa các agent

- **Envelope giao việc**: `task_assigned` (actor `coordinator`, `target` = agent, `decision_code` =
  nhiệm vụ như `LOOKUP_ORDER`, `CHECK_PAYMENTS`, `POLICY_REFUND_SLA`). Dữ liệu truyền vào agent là
  tham số hàm: `order_id` và các giá trị agent trước đã tính (ví dụ `items_total` cho payment-agent).
- **Envelope trả về**: mỗi agent trả một dict có cấu trúc cố định (ví dụ payment-agent trả
  `captures`, `captured`, `duplicates`, `overcharge`, `code`) và ghi `handoff` (target
  `coordinator`, `decision_code` = kết luận của agent, `attributes` là vài con số như `late_days`,
  `captures`).
- **Correlation**: mọi event và mọi lời gọi MCP mang `case_id` của case đang xử lý. `CaseRun` giữ
  evidence của đúng một case; CLI gọi `gateway.forget_case(case_id)` sau mỗi case nên evidence
  không bị dùng lại sang case khác.
- **Điều kiện handoff và lập kế hoạch**:
  - order-agent luôn chạy trước. `ORDER_NOT_FOUND` thì dừng, ra `insufficient_evidence`.
  - refund-agent chạy khi đơn `canceled` / `unavailable` hoặc lời khách nhắc tới refund.
  - payment-agent chạy khi đơn `canceled` / `unavailable`, lời khách nói về tiền, hoặc lời khách
    không nói về giao hàng.
  - shipment-agent chạy khi lời khách nói về trễ hoặc chưa nhận hàng (hoặc khi không agent nào khác
    được chọn).
  - policy-agent chạy sau khi đã biết nhánh, lấy đúng topic của nhánh đó; thêm `data_sources` khi
    shipment-agent báo xung đột.
- **Timeout và chống vòng lặp**: luồng là một DAG cố định, mỗi agent chạy tối đa một lần mỗi case,
  không có vòng lặp. Timeout mỗi lời gọi (60 s) và retry có giới hạn nằm ở `ResilientGateway`.
- Trace chỉ chứa sự kiện, mã quyết định và con số quan sát được, không có prompt, suy luận hay dữ
  liệu cá nhân.

## 4. Evidence lifecycle

1. `EvidenceGateway.call` kiểm envelope theo `mcp-evidence-response-v1` (`Contracts.validate_evidence`).
   Response sai contract thành `GatewayError(invalid_response)`.
2. `CaseRun.fetch` lưu evidence vào `Evidence.items` theo khoá (`get_order`, `policy:refund`...)
   và ghi ngay `tool_result_consumed` với `evidence_ref` của nó.
3. Khi ra kết luận, coordinator chỉ trích các ref thật sự hỗ trợ nhánh đó (`run.ev.refs(...)`).
   Ví dụ `duplicate_charge` trích `get_payments` + `policy:payments`; `late_delivery_*` trích
   `get_order`, `get_order_items`, `get_shipment`, `policy:late_delivery` (và `policy:data_sources`
   nếu có xung đột); `insufficient_evidence` trích evidence `found=false` của `get_order`.
4. Verifier kiểm mọi ref trong output thuộc tập ref đã nhận **trong case này**, rồi ghi lại các ref
   đó trong `verification_completed`.
5. Không bao giờ tự tạo hay sửa `evidence_ref`. Evidence không tái sử dụng giữa các case: cache bị
   xoá theo `case_id`, và `CaseRun` được tạo mới cho mỗi case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict (order và shipment lệch ngày giao hoặc ngày bàn giao) | Không cần retry: dữ liệu đúng như nguồn trả | policy-agent gọi `get_policy("data_sources")`; dùng nguồn được chỉ định (carrier tracking / shipment) để tính trễ; ghi `data_conflicts` với `field`, `sources` = `["order", "shipment"]`, `selected_source`, `resolution_code` | `handoff` của shipment-agent có `conflicts`; `policy_decided` `SHIPMENT_AUTHORITATIVE` |
| Invalid specialist result (output nháp vi phạm invariant) | Không | Verifier hạ cấp thành `insufficient_evidence` / `needs_investigation`, confidence 0,2, tiền hoàn 0, chỉ giữ các ref đã nhận trong case | `verification_completed` `DOWNGRADED_<CHECK>`, `handoff` `FINALIZE_DOWNGRADED` |

Không có nhánh nào biến evidence thiếu thành dữ liệu phỏng đoán. Entity vắng mặt (`found=false`)
được dùng làm bằng chứng của sự vắng mặt.

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

## 6. Verification invariants

Hàm `verify()` chạy trên mọi bản nháp trước khi finalize:

1. **Schema**: output dựng từ khung cố định `_base_output`; CLI kiểm lại bằng JSON Schema.
2. **Money totals**: tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (sai số
   ≤ 0,005 BRL, mọi số làm tròn 2 chữ số).
3. **Status / refund / action**: `no_action` thì không có tiền hoàn; `action_required` phải có ít
   nhất một hành động và tiền hoàn > 0.
4. **Evidence ownership**: mọi `evidence_ref` trong output thuộc tập ref đã nhận trong case này.
5. **Claim linkage**: kết luận khác `insufficient_evidence` phải có ít nhất một evidence.
6. **Insufficient evidence**: không có tiền hoàn và confidence ≤ 0,5.
7. **Confidence bounds**: confidence trong [0, 1].
8. **Entity scope**: `order_ids` chỉ chứa đơn trong `referenced_order_ids` của case.
9. **Responsibility consistency**: bên chịu trách nhiệm loại `seller` có `party_id` thì seller đó
   phải nằm trong `affected_entities.seller_ids`.

Vi phạm bất kỳ invariant nào thì hạ cấp (mục 5), không "sửa" bản nháp cho đẹp.

Bảng luật quyết định `primary_issue` (theo thứ tự ưu tiên, chi tiết trong `coordinate()`):

| Điều kiện từ evidence | `primary_issue` | Tiền hoàn theo policy | Bên chịu trách nhiệm |
| --- | --- | --- | --- |
| `get_order` `found=false` | `insufficient_evidence` | 0 | unknown |
| Có refund `failed` | `refund_failed` | phát lại toàn bộ số tiền refund, entity `refund_id` | payment_provider |
| Có refund `pending`, `received_at` ≤ `expected_by` | `refund_pending` | 0 (báo ngày dự kiến) | platform |
| Đơn `canceled`, có capture | `canceled_order_paid` | toàn bộ tiền đã capture, entity `order_id` | platform |
| Đơn `unavailable`, có capture | `unavailable_order_paid` | toàn bộ tiền đã capture, entity `order_id` | seller |
| Hai capture cùng `authorization_id` và cùng số tiền | `duplicate_charge` | số tiền capture trùng, entity `payment_reference` của lần sau | payment_provider |
| Tổng capture > tiền hàng + ship | `payment_mismatch` | phần chênh lệch | payment_provider |
| Nhiều capture, tổng = tiền hàng + ship | `valid_split_payment` | 0 | customer |
| Ngày giao (ngày lịch, theo shipment) > ngày hẹn, bàn giao sau `shipping_limit_date` muộn nhất | `late_delivery_seller` | tổng `freight_value`, entity `order_id` | seller |
| Như trên nhưng bàn giao đúng hạn | `late_delivery_logistics` | tổng `freight_value` | logistics_provider (`carrier_id`) |
| Khách nói trễ / chưa nhận nhưng shipment giao đúng hạn | `unsupported_claim` | 0 | customer |

## 7. Reproducibility

- Python 3.11.9, cài bằng `pip install -e ".[dev]"`; dependency khoá khoảng phiên bản trong
  `pyproject.toml` (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema>=4.25,<5`).
- Không dùng LLM (`LLM_PROVIDER` để trống); không có random seed trong `solve_case`. Retry jitter
  dùng `random.Random()` của `ResilientGateway`; lỗi tiêm của server không seed.
- Concurrency: CLI xử lý tuần tự 100 case; trong mỗi case các agent chạy tuần tự. Lần chạy `final`:
  9 case dùng 1 lời gọi MCP, 48 case dùng 4, 43 case dùng 5 (tổng 416, trung bình 4,16).
- `RetryPolicy` giữ mặc định: 3 lần thử, backoff 0,5 s → 1 s, tối đa 8 s, jitter ±25 %, timeout
  mỗi lời gọi 60 s.
- Lệnh chạy: `day26 mock-server` (terminal riêng), `day26 run --note "final"`, `day26 validate`,
  `day26 package`, `day26 verify --mssv 2A202603384`. Một lần chạy 100 case mất khoảng 20 giây với
  server local không lỗi.
- Trên Windows đặt `PYTHONUTF8=1` để các file tiếng Việt được đọc bằng UTF-8.
- Không ghi API key; `.env` không được commit.

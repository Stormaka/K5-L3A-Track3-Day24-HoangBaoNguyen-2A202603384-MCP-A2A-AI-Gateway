# Báo cáo Day 26 · Track 3 · Hoang Bao Nguyen · 2A202603384

Fork: https://github.com/Stormaka/K5-L3A-Track3-Day24-HoangBaoNguyen-2A202603384-MCP-A2A-AI-Gateway
Commit cuối: <điền mã commit>

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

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

<điền đối chiếu>

## 1. Thí nghiệm độ bền

<điền sau khi chạy>

## 2. Naive so với resilient (`day26 simulate`)

<điền sau khi chạy>

## 3. Phân tích 3 case

<điền>

## 4. Giới hạn

<điền>

## 5. Ghi nhận hỗ trợ

<điền>

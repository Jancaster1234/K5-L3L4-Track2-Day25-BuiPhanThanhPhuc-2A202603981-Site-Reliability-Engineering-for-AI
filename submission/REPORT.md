# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Bùi Phan Thanh Phúc · MSSV: 2A202603981 · Máy đo: AMD Ryzen 7 PRO 4750U, 8 lõi / 16 luồng, Windows 10, Python 3.12.0.

Số liệu lấy từ các tệp trong `results/`; các kết quả trước khi sửa nằm trong `results/before/`.

## Phần A: SLI, SLO và baseline

**A1.** TTFT là thời gian từ lúc gateway nhận yêu cầu đến token đầu tiên; TPOT là thời gian trung bình giữa các token tiếp theo. Ví dụ ở `baseline.requests.jsonl`, request `000001-608099f6` có `ttft_ms=156.0`, `tpot_ms=9.06`, `total_ms=437.0`. Mình tách hai chỉ số vì TTFT phản ánh lúc người dùng bắt đầu thấy câu trả lời, còn TPOT phản ánh tốc độ stream sau đó. Gộp chúng thành một latency sẽ che mất trải nghiệm chờ token đầu tiên.

**A2.** Mình tính p95 bằng cách sắp xếp các `ttft_ms` thành công và lấy phần tử ở chỉ số `int(0.95 * n)`, giống cách lab tính percentile. Kết quả là **219 ms**, trùng `results/baseline.json` (p95 219 ms).

```python
import json
from pathlib import Path

rows = [json.loads(line) for line in Path("results/baseline.requests.jsonl").read_text().splitlines()]
ttft = sorted(r["ttft_ms"] for r in rows if r["status"] == 200)
print(ttft[int(0.95 * len(ttft))])  # 219.0
```

**A3.** Trong 30 ngày có `30 * 24 * 60 = 43.200` phút. Ngân sách lỗi 1% tương đương `43.200 * 0,01 = 432` phút, tức 7,2 giờ. Ở 300 yêu cầu/phút có `43.200 * 300 = 12.960.000` yêu cầu, nên budget là `12.960.000 * 0,01 = 129.600` yêu cầu lỗi.

## Phần B: Resilience dưới chaos

**B1.** Bảng dưới ghi success rate / p95 TTFT (ms) / amplification. Sau là kết quả với các hook đã bật cùng nhau; các con số trước lấy từ `results/before/chaos.json`.

| Chính sách                               |            `errors` |             `outage` |         `ratelimit` |
| ---------------------------------------- | ------------------: | -------------------: | ------------------: |
| Starter                                  | 0.7681 / 171 / 1.00 | 0.0000 / None / 1.00 | 0.8395 / 203 / 1.00 |
| Retry, breaker, fallback và giới hạn tải | 1.0000 / 203 / 1.29 |  1.0000 / 140 / 1.29 | 0.8519 / 297 / 1.31 |

Retry và fallback cứu được các lỗi 503 và lúc model chính ngừng hoạt động, nhưng làm số lần gọi provider tăng. Ở `ratelimit`, p95 vẫn dưới 800 ms nhưng tăng đáng kể vì có thời gian chờ; các request bị giới hạn tenant/provider vẫn có thể thất bại.

**B2.** Mình retry 429, 503 và 504 vì đó là lỗi giới hạn tạm thời, lỗi provider và timeout có thể phục hồi. Không retry 400/401/403: request sai hoặc không được phép sẽ tiếp tục sai ở lần gọi sau, còn retry chỉ tăng tải và làm chậm phản hồi.

**B3.** Trong `ratelimit`, starter có good rate 0.8395 và p95 203 ms. Sau chính sách, good rate là 0.8519 và p95 297 ms. Mình dùng full jitter, tôn trọng `retry-after` nhưng giới hạn mỗi lần chờ ở 150 ms; giới hạn ngắn này để dành TTFT cho lần thử tiếp theo hoặc fallback. Good rate nhích lên và p95 vẫn dưới SLO. Header dài hơn 150 ms bị cắt, nên có một số yêu cầu vẫn thất bại thay vì chờ quá lâu.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Năng lực đo được của provider khoảng 15 yêu cầu/giây. Mình đặt bucket ở 10 yêu cầu/giây với burst 20: trong fairness, noisy bị giới hạn từ 30 xuống khoảng 10 req/s, còn shop gửi 5 req/s, nên tổng tải duy trì quanh năng lực trong tình huống hai tenant đang phát sinh tải. Burst 20 cho phép đợt tăng ngắn; `max_inflight=10` gồm 6 decode slot và tối đa 4 yêu cầu chờ, đồng thời tránh từ chối nhầm một phần baseline. Nếu cả ba tenant chạy liên tục cùng rate, tổng hạn mức có thể vượt capacity nên cần theo dõi và tinh chỉnh theo phân phối tải thật.

**C2.** Trước thay đổi, `shop` có good rate 0.1111 và p95 TTFT 9.984 ms (giây). Sau thay đổi, `shop` đạt good rate 0.9444, p95 281 ms. Token bucket giới hạn tenant ồn ào riêng; gateway cũng từ chối sớm khi inflight chạm ngưỡng thay vì để yêu cầu xếp hàng quá lâu. Tải tenant `noisy` vẫn bị giới hạn nhiều, đây là đánh đổi để giữ dịch vụ cho tenant còn lại.

**C3.** Bucket trong bộ nhớ chỉ đồng bộ bên trong một tiến trình. Nhiều replica sẽ có nhiều bucket độc lập và tổng hạn mức có thể nhân lên theo số replica. Khi chạy thật, mình dùng Redis với Lua để đọc, refill và trừ token nguyên tử trên bucket dùng chung. Nếu giới hạn theo ngân sách LLM, bucket nên tính input token ước lượng/đã dùng thay vì chỉ đếm request.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước là bậc 16 req/s (good rate giảm dưới 0.99); sau admission control, bậc đầu tiên dưới 0.99 là 12 req/s. Goodput theo `results/ramp.csv`:

| Offered req/s | Goodput trước | Good rate trước | Goodput sau | Good rate sau |
| ------------: | ------------: | --------------: | ----------: | ------------: |
|             4 |          3.50 |          1.0000 |        3.50 |        1.0000 |
|             8 |          6.33 |          1.0000 |        6.33 |        1.0000 |
|            12 |         11.83 |          1.0000 |       11.50 |        0.9718 |
|            16 |         15.83 |          0.9048 |       15.67 |        0.8952 |
|            20 |          6.17 |          0.3190 |       15.33 |        0.7931 |
|            24 |          6.67 |          0.2759 |       15.83 |        0.6552 |
|            28 |          3.00 |          0.1017 |       16.17 |        0.5480 |

Ở 28 req/s, goodput sau là 100% mức tốt nhất đo được (16.17 req/s), vượt mục tiêu 80%. Tỷ lệ yêu cầu tốt giảm vì admission control từ chối phần tải vượt khả năng; goodput cho thấy số yêu cầu tốt mỗi giây vẫn được giữ.

**D2.** `main-large` có 6 decode slot. Theo Little, `L = λ * W`. Dùng goodput cực đại sau sửa `λ = 16.17 req/s` và thời gian hoàn tất trung bình baseline từ log `W = 410.4 ms = 0.4104 s`, ta được `L ≈ 16.17 * 0.4104 = 6.64` yêu cầu đang xử lý, gần 6 slot. Trước sửa, goodput ở bậc 16 là 15.83 req/s, cho `L ≈ 6.50`; dùng W đo từ baseline nên đây là ước lượng, không phải phép đo concurrency chính xác ở tải cao.

**D3.** Với giả định mỗi replica giữ được khoảng 16.17 good req/s và provider/DB phía sau mở rộng tuyến tính, cần `ceil(60 / 16.17) = 4` replica. Thực tế cần cộng headroom và kiểm tra giới hạn chung của provider; phép chia này chưa tính các nút thắt dùng chung.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Lab chỉ kích hoạt rule khi burn rate vượt ngưỡng ở cả cửa sổ dài và ngắn. Với budget 1% trong 30 ngày (`43.200` phút), ngưỡng fast 14.4× trong 60 phút tương ứng `14.4 * 60 / 43.200 = 2%` budget; moderate 6× trong 360 phút là 5%; slow 1.5× trong 4.320 phút là 15%. `results/alerts.json` cho thấy fast burn được page, slow burn được page, chronic được ticket, blip không page và không có noise page. Trong replay, `fast_burn` dùng 4.66% budget, `slow_burn` dùng 2.40%, `chronic` dùng 19.13%; sai khác với phép tính ngưỡng là do lưu lượng và số lỗi mô phỏng thực tế.

**E2. Runbook cho fast-burn page.** Ý nghĩa: lỗi đang tiêu budget nhanh, đồng thời vượt ngưỡng trên cửa sổ 60 phút và 5 phút. Trong 5 phút đầu, xác nhận alert và dashboard; xem success/good rate, TTFT p95, mã 429/503/504, số lần thử, fallback share và phân bố theo tenant/model; đối chiếu thời điểm triển khai và trạng thái provider. Giảm thiểu bằng cách hạn chế retry gây khuếch đại, bật/reroute sang fallback còn khỏe, load shed tenant tải thấp/không khẩn cấp và báo đội provider nếu 429/503 tăng. Escalate cho SRE lead và chủ dịch vụ nếu page còn mở hoặc ảnh hưởng tenant trọng yếu. Xác nhận hồi phục khi cả hai cửa sổ dưới ngưỡng, good rate và TTFT trở lại SLO, rồi theo dõi thêm trước khi đóng incident.

**E3. Postmortem `fast_burn`.** Tóm tắt: replay mô phỏng lỗi 25% trong 60 phút, rule fast-burn page sau 34 phút; incident tiêu thụ 4.66% error budget theo `results/alerts.json`. Tác động là khả dụng giảm mạnh trong thời gian sự cố. Timeline: bắt đầu ở phút 7.800 của replay; đến phút 7.834, cả hai cửa sổ của rule fast-burn vượt ngưỡng và phát page; sau đó lỗi chấm dứt theo timeline mô phỏng. Nguyên nhân gốc ở cấp hệ thống là lỗi provider diện rộng vượt khả năng hấp thụ của gateway, không quy về một cá nhân. Điểm làm tốt: rule bắt được đợt lỗi lớn và replay không phát noise page. Điểm cần cải thiện: cảnh báo mất 34 phút để kích hoạt và runbook cần chỉ rõ cách phân biệt lỗi provider với lỗi theo tenant. Action items: rút ngắn thời gian xác nhận provider health; dashboard hóa burn, 429/503/504 và fallback theo model/tenant; diễn tập chuyển fallback và kiểm tra lại ngưỡng bằng replay.

## Ghi chú dùng AI

Mình triển khai hook, tính toán và biên tập bản nháp. Mình đã chạy lại các lệnh lab để lấy số liệu, đối chiếu `results/*.json` và kiểm tra báo cáo bằng `py -3 -m labkit`.

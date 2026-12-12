# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Bùi Phan Thanh Phúc · MSSV: 2A202603981 · Máy đo: AMD Ryzen 7 PRO 4750U, 8 lõi / 16 luồng, Windows 10, Python 3.12.0.

Số liệu lấy từ các tệp trong `results/`; các kết quả trước khi sửa nằm trong `results/before/`.

## Phần A: SLI, SLO và baseline

**A1.** TTFT là thời gian từ lúc gateway nhận yêu cầu đến token đầu tiên; TPOT là thời gian trung bình giữa các token tiếp theo. Ví dụ ở `baseline.requests.jsonl`, request `000006-03ed3511` có `ttft_ms=156.0`, `tpot_ms=9.06`, `total_ms=437.0`. Mình tách hai chỉ số vì TTFT phản ánh lúc người dùng bắt đầu thấy câu trả lời, còn TPOT phản ánh tốc độ stream sau đó. Gộp chúng thành một latency sẽ che mất trải nghiệm chờ token đầu tiên. TTFT gồm thời gian chờ slot, prefill và retry nên nhạy với tải và policy gateway; đây là phần gateway có thể tác động. TPOT chủ yếu phụ thuộc tốc độ decode của model. Kiểm tra log: `total - ttft = 437 - 156 = 281 ms`; `281 / 9.06 ≈ 31` khoảng giữa token, đúng với `output_tokens - 1 = 32 - 1 = 31`. Vì vậy phần sau token đầu tiên còn phụ thuộc độ dài câu trả lời; nếu gộp lại, câu trả lời dài có thể trông chậm dù TTFT vẫn tốt.

**A2.** Mình tính p95 bằng cách sắp xếp các `ttft_ms` thành công và lấy phần tử ở chỉ số `int(0.95 * n)`, giống cách lab tính percentile. Kết quả là **203 ms**, trùng `results/baseline.json` (p95 203 ms).

```python
import json
from pathlib import Path

rows = [json.loads(line) for line in Path("results/baseline.requests.jsonl").read_text().splitlines()]
ttft = sorted(r["ttft_ms"] for r in rows if r["status"] == 200)
print(ttft[int(0.95 * len(ttft))])  # 203.0
```

**A3.** Trong 30 ngày có `30 * 24 * 60 = 43.200` phút. Ngân sách lỗi 1% tương đương `43.200 * 0,01 = 432` phút, tức 7,2 giờ. Ở 300 yêu cầu/phút có `43.200 * 300 = 12.960.000` yêu cầu, nên budget là `12.960.000 * 0,01 = 129.600` yêu cầu lỗi.

## Phần B: Resilience dưới chaos

**B1.** Bảng ghi success rate / p95 TTFT (ms) / amplification. Mình chạy bản retry và bản breaker từ các bản sao tạm của policy; policy nộp và kết quả cuối không bị thay đổi.

| Chính sách | `errors` | `outage` | `ratelimit` |
|---|---:|---:|---:|
| Starter (`results/before/chaos.json`) | 0.7681 / 171 / 1.000 | 0.0000 / None / 1.000 | 0.8395 / 203 / 1.000 |
| Retry/backoff (`results/b1-retry/chaos.json`) | 0.9420 / 234 / 1.232 | 0.0000 / None / 2.000 | 0.8519 / 297 / 1.235 |
| Retry + breaker (`results/b1-breaker/chaos.json`) | 0.9130 / 188 / 1.188 | 0.0000 / None / 0.290 | 0.8519 / 281 / 1.123 |
| Retry + breaker + fallback (`results/chaos.json`) | 1.0000 / 203 / 1.290 | 1.0000 / 140 / 1.290 | 0.8519 / 297 / 1.309 |

Retry một mình không cứu được outage: success vẫn 0 và amplification lên 2.0 do mỗi request thử lại model đang sập. Thêm breaker hạ amplification ở outage xuống 0.290 vì các request tiếp theo bị chặn sớm; nó giảm tải nhưng vẫn cần fallback để phục vụ request. Bản cuối có fallback đưa success outage lên 1.0, với amplification 1.290. Các phép đo retry/breaker vẫn dùng token bucket và shedding ở cấu hình cuối, nên `errors` và nhất là `ratelimit` cũng chịu ảnh hưởng của hai hook đó.

Ở `errors`, success giảm từ 0.942 xuống 0.913, tương ứng chênh lệch hai request (65 so với 63 thành công). Log không có `breaker_open`; cả 4 và 6 request lỗi đều kết thúc bằng `provider_503` sau hai lần thử. Đây là dao động ngẫu nhiên giữa hai lượt, không phải tác dụng của breaker. Tác dụng của breaker thấy rõ hơn ở `outage`, khi amplification giảm từ 2.0 xuống 0.29.

**B2.** Mình retry 429, 503 và 504 vì đó là lỗi giới hạn tạm thời, lỗi provider và timeout có thể phục hồi. Không retry 400/401/403: request sai hoặc không được phép sẽ tiếp tục sai ở lần gọi sau, còn retry chỉ tăng tải và làm chậm phản hồi. Breaker hiện cũng đếm 429 là lỗi: log `chaos-ratelimit` có 6 request `breaker_open`, cùng 5 `provider_429` và 1 `shed`. Nhưng 429 là hết hạn mức, không nhất thiết model hỏng; mở breaker vì 429 có thể chặn nhầm model vẫn khỏe. Cải tiến đề xuất là chỉ tính 5xx và timeout vào breaker, còn 429 xử lý riêng bằng `retry-after` hoặc fallback; mình chưa đo phương án này.

**B3.** Provider gửi `retry-after` ít nhất 1 giây. Mình chủ ý không chờ đủ thời gian đó: thêm 1 giây vào TTFT vốn khoảng 150–300 ms sẽ vượt ngân sách 800 ms. Code giới hạn mỗi lần chờ ở 150 ms, nên lần retry sớm vẫn có thể nhận 429. Trong `chaos-ratelimit.requests.jsonl`, có 69 thành công, 5 `provider_429`, 6 `breaker_open` (4 kết thúc với 429, 2 với 503) và 1 `shed`; các lỗi dồn lại làm breaker mở. Good rate chỉ tăng nhẹ từ 0.8395 lên 0.8519, còn p95 tăng từ 203 lên 297 ms. Chờ đủ `retry-after` có thể cứu thêm request thành công, nhưng TTFT các request đó sẽ vượt SLO nên cũng không được tính là good.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** `fairness` in ra capacity provider khoảng 15 req/s; con số này khớp với ước lượng Little ở D2: `6 slot / 0.4119 s ≈ 14.57 req/s`. Mình đặt bucket ở 10 yêu cầu/giây với burst 20: trong fairness, noisy bị giới hạn từ 30 xuống khoảng 10 req/s, còn shop gửi 5 req/s, nên tổng tải duy trì quanh năng lực trong tình huống hai tenant đang phát sinh tải. Burst 20 cho phép đợt tăng ngắn; `max_inflight=10` gồm 6 decode slot và tối đa 4 yêu cầu chờ, đồng thời tránh từ chối nhầm một phần baseline. Nếu cả ba tenant chạy liên tục cùng rate, tổng hạn mức có thể vượt capacity nên cần theo dõi và tinh chỉnh theo phân phối tải thật.

**C2.** Trước sửa, `shop` có good rate 0.1111 và p95 9984 ms (xấp xỉ 10 giây); `noisy` có good rate 0.0492 và p95 9938 ms. `noisy` vẫn có 264 request thành công nhưng gần như tất cả trễ SLO; hàng đợi chung cũng kéo chậm `shop`. Sau sửa, `shop` đạt good rate 0.9444, p95 281 ms. `noisy` đạt good rate 0.3443, p95 359 ms, với 105 × 200, 186 × 429 `tenant_rate_limit` và 14 × 503 `shed`. Bucket giới hạn tốc độ riêng theo tenant, còn admission control từ chối sớm khi gateway bận. Nhiều request noisy bị từ chối nhanh, nhưng các request được nhận phản hồi đủ nhanh nên tỷ lệ good của noisy cũng tăng từ 0.0492 lên 0.3443.

**C3.** Bucket trong bộ nhớ chỉ đồng bộ bên trong một tiến trình. Nhiều replica sẽ có nhiều bucket độc lập và tổng hạn mức có thể nhân lên theo số replica. Khi chạy thật, mình dùng Redis với Lua để đọc, refill và trừ token nguyên tử trên bucket dùng chung. Nếu giới hạn theo ngân sách LLM, bucket nên tính input token ước lượng/đã dùng thay vì chỉ đếm request.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước là bậc 16 req/s (good rate giảm dưới 0.99); sau admission control, bậc đầu tiên dưới 0.99 là 12 req/s. Ở bậc 12, `results/ramp.csv` ghi 71 request nhưng `ok=69`. Mình suy ra hai request còn lại bị `should_shed`: ramp không bơm chaos nên provider không trả 429/503, và mỗi tenant nhận `12/3=4 req/s`, thấp hơn bucket rate 10 req/s. Vì ramp không lưu log từng request, đây là suy luận từ cấu hình và kết quả tổng hợp, không phải reason được ghi trực tiếp. Đầu gối lùi sớm là đánh đổi do chủ động shed một ít tải; tại 28 req/s, goodput tăng từ 3.00 lên 16.17 req/s thay vì sụp. Goodput theo `results/ramp.csv`:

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

**D2.** `main-large` có 6 decode slot. Theo Little, `L = λ * W`. Dùng goodput cực đại sau sửa `λ = 16.17 req/s` và thời gian hoàn tất trung bình baseline từ log `W = 411.9 ms = 0.4119 s`, ta được `L ≈ 16.17 * 0.4119 = 6.66` request. L tính cả request đang chờ trong gateway (tối đa khoảng 4 do `max_inflight=10`) cộng với tối đa 6 request đang chiếm slot model. Chỉ xét 6 slot chính thì `λ_max ≈ 6 / 0.4119 = 14.57 req/s`: con số này nên so với đầu gối **trước sửa** là 16 req/s (`results/before/ramp_meta.json`), khi chưa chủ động shed tải. Đầu gối **sau sửa** là 12 req/s (`results/ramp_meta.json`), sớm hơn vì admission control từ chối request, không phải do provider mất capacity. Goodput 16.17 req/s hơi cao hơn 14.57; có thể do W lấy từ baseline, trong khi thời gian request ở tải cao khác đi.

**D3.** Nút thắt chính là decode slot ở provider; gateway chủ yếu định tuyến và kiểm soát tải. **Provider `main-large`:** mỗi replica có 6 slot và đo được khoảng 16.17 good req/s; với headroom 30%, cần `ceil(60 / (16.17 * 0.70)) = 6` replica provider. **Gateway:** mình chọn 2 replica để dự phòng khi một bản sập, không phải để tăng capacity xử lý. Khi có nhiều gateway, token bucket cần dùng chung như Redis + Lua ở C3, nếu không hạn mức tenant sẽ nhân lên theo số gateway. Phép tính provider giả định capacity scale tuyến tính và không bị quota chung giới hạn.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Lab chỉ kích hoạt rule khi burn rate vượt ngưỡng ở cả cửa sổ dài và ngắn. Với budget 1% trong 30 ngày (`43.200` phút), ngưỡng fast 14.4× trong 60 phút tương ứng `14.4 * 60 / 43.200 = 2%` budget; moderate 6× trong 360 phút là 5%. Theo mức 1× trong 3 ngày của SRE Workbook, `1 * 4.320 / 43.200 = 10%` budget. Mình chọn 1.5× cho ticket (15%) để phát hiện lỗi kéo dài nhanh hơn mức SLO nhưng không mở ticket vì dao động quanh 1×; chronic 2× vẫn vượt ngưỡng. `results/alerts.json` cho thấy fast burn được page, slow burn được page, chronic được ticket, blip không page và không có noise page. Fast burn bắt đầu ở phút 7.800, tức 10:00 (`(7800 // 60) % 24 = 10`), lúc tải ngày khoảng 300 req/phút; slow burn bắt đầu ở phút 17.400, tức 02:00, lúc tải đêm khoảng 80 req/phút. Vì slow burn gặp ít request hơn nên dù error ratio 8%, nó tiêu 2.40% budget; fast burn tiêu 4.66%. Chronic tiêu 19.13%.

**E2. Runbook cho fast-burn page.**

1. **Ý nghĩa:** rule `fast-burn` trong `submission/alerts.json` cần burn vượt 14.4× ở cả cửa sổ 60 và 5 phút. Ngưỡng này tiêu `14.4 * 60 / 43.200 = 2%` budget mỗi giờ; nếu giữ nguyên thì toàn budget cạn sau `30 / 14.4 ≈ 2.1` ngày. Sự cố mô phỏng `fast_burn` có burn 25×, tiêu `25 * 60 / 43.200 ≈ 3.5%` budget mỗi giờ và cạn budget sau `30 / 25 = 1.2` ngày. Vì vậy đây là page, không chờ ticket.
2. **5 phút đầu:** xác nhận alert, kiểm tra good rate và TTFT p95, rồi đếm lỗi theo reason:

   ```powershell
   py -3 -c "import json,collections;print(collections.Counter(r['reason'] for r in map(json.loads,open('<log>.requests.jsonl')) if r['status']!=200))"
   ```

   Xem thêm `fallback_share`, `mean_attempts`, `amplification` trong `chaos.json`, và `gen_ai.response.model` trong `.spans.jsonl` để biết model nào thực sự trả lời. So sánh theo tenant/model và kiểm tra deploy gần đây.
3. **Giảm thiểu:**

   | Dấu hiệu | Nguyên nhân | Hành động (núm `CONFIG`) | Bằng chứng đã đo |
   |---|---|---|---|
   | `provider_503` + `breaker_open`, model chính sập | Model chính đang lỗi hoặc quá tải. | Giữ `fallback_model="fallback-small"`; không tăng `max_attempts` khi model đã sập vì sẽ nhân tải lên model chết. Rủi ro: fallback cũng có thể quá tải. | `results/chaos.json`, `outage`: `fallback_share=1.0`, success 1.0. |
   | 503 rải rác | Lỗi provider tạm thời, chưa chắc model đã chết. | Giữ retry có giới hạn và fallback; tăng `max_attempts` có thể cứu thêm request nhưng tăng amplification. | `results/chaos.json`, `errors`: `fallback_share=0.0725`, `mean_attempts=1.29`. |
   | `provider_429` + `breaker_open` | Hết quota/token rate, không nhất thiết model hỏng. | Giữ `max_attempts` thấp, không tăng retry; xử lý quota với provider hoặc dùng fallback nếu quota/model khác áp dụng. Rủi ro: retry ngắn vẫn có thể gặp 429 và breaker có thể chặn nhầm model khỏe. | `results/chaos-ratelimit.requests.jsonl`: 5 `provider_429`, 6 `breaker_open`. |
   | `tenant_rate_limit` tập trung ở một tenant | Tenant đó vượt rate bucket của gateway. | Điều chỉnh `tenant_rate_per_s` phù hợp; đây là núm dùng chung trong lab nên hạ quá thấp sẽ hạn chế cả `shop`. | `results/fairness.json`: noisy có 186 × 429, trong khi shop giữ good rate 0.9444. |
   | `shed` tăng trên nhiều tenant | Tổng tải chạm giới hạn inflight/provider. | Scale provider trước khi tăng `max_inflight`; tăng inflight có thể giảm shed trước mắt nhưng làm hàng đợi và TTFT dài hơn. | `results/ramp.csv`: ở 28 req/s, good rate 0.548 nhưng goodput vẫn 16.17 req/s. |

   **Không làm:** không tăng `max_attempts` khi model sập (`results/b1-retry/chaos.json`, outage amplification 2.0, success 0); không tắt breaker (`results/b1-breaker/chaos.json` cho thấy breaker hạ outage amplification từ 2.0 xuống 0.29); không nới `slo.json` để né cảnh báo.
4. **Escalate:** ở burn 25×, 15 phút tiêu `25 * 15 / 43.200 ≈ 0.87%` budget, 30 phút tiêu khoảng 1.7%. Nếu chưa giảm thiểu sau 15 phút, on-call báo SRE lead vì đã mất gần 1% budget. Khi báo, gửi burn hiện tại, reason chiếm đa số, tenant/model bị ảnh hưởng và các biện pháp đã thử.
5. **Xác nhận hồi phục:** sau giảm thiểu, cửa sổ 5 phút có thể xuống dưới ngưỡng sau vài phút và rule ngừng page khi điều kiện hai cửa sổ không còn cùng đúng. Nếu chỉ dùng cửa sổ 60 phút, lỗi cũ còn nằm trong cửa sổ nên alert có thể kêu gần một giờ dù sự cố đã hết; vì vậy cần xác nhận cả hai cửa sổ, good rate đạt SLO và TTFT p95 dưới 800 ms liên tục 15 phút.
6. **Bàn giao:** ghi timeline và quyết định vào kênh incident, mở postmortem theo mẫu E3, rồi cập nhật runbook nếu gặp dấu hiệu chưa có trong bảng.

**E3. Postmortem `fast_burn`.** Tóm tắt: replay có tỷ lệ lỗi 25% trong 60 phút và dùng 4.66% error budget (`results/alerts.json`). Tác động: khoảng một phần tư request lỗi trong sự cố. Timeline: sự cố bắt đầu phút 7.800 (10:00), page phát ở phút 7.834; sự cố kết thúc phút 7.860, còn 26 phút sau lúc page. Nguyên nhân gốc ở cấp hệ thống là provider lỗi diện rộng, vượt khả năng tự phục hồi của gateway; đây không phải lỗi của một cá nhân. Làm tốt: rule bắt được đợt lỗi lớn, replay không phát noise page. Chưa tốt: fast burn cần 34 phút mới page, còn `slow_burn` chỉ page sau 273/360 phút nên phần lớn sự cố đã trôi qua.

Độ trễ chủ yếu đến từ việc cửa sổ dài cần tích đủ lỗi để mức burn trung bình vượt ngưỡng. Ước lượng là `cửa sổ dài × ngưỡng / burn thực tế`: fast burn `60 × 14.4 / 25 ≈ 34.6 phút`, khớp `page_delay_min=34`; slow burn `360 × 6 / 8 = 270 phút`, gần `page_delay_min=273` trong `results/alerts.json`. Burn thực tế lần lượt là `0.25 / 0.01 = 25×` và `0.08 / 0.01 = 8×`. Rút ngắn cửa sổ dài hoặc hạ ngưỡng có thể page sớm hơn, nhưng dễ page nhầm blip 30% kéo dài 3 phút và các spike 5%; `noise_pages=0` là đánh đổi của bộ cửa sổ/ngưỡng hiện tại.

Action items: (1) SRE on-call bổ sung dashboard burn và cảnh báo provider theo model/tenant trong 7 ngày; (2) gateway owner rà retry, breaker và fallback, diễn tập outage trong sprint kế tiếp; (3) SRE lead chạy lại replay các rule sau mỗi thay đổi alert, trước lần phát hành kế tiếp.

(4) Gateway owner xử lý trong sprint kế tiếp: `should_shed` từ chối tất cả request khi p95 gần đây ≥ 800 ms, trong khi gateway chỉ cập nhật p95 từ request thành công. Nếu mọi request đều bị shed, p95 không được cập nhật và dịch vụ có thể mắc ở trạng thái shed 100%. Hướng sửa là shed theo tỷ lệ, cho probe định kỳ đi qua hoặc làm mẫu latency hết hạn theo thời gian. Lab không kích hoạt tình huống này vì `max_inflight` giữ p95 đo được thấp.

## Ghi chú dùng AI

Mình dùng Claude Code và Codex để giải thích cách lab hoạt động, hỗ trợ soạn hook và câu chữ báo cáo, chạy lệnh đo, rà soát code/báo cáo, đối chiếu số liệu, commit và push. Mình kiểm lại bằng script tính p95 từ request log, so sánh số với `results/*.json`, rồi chạy `py -3 -m labkit`.

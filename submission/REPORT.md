# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Trần Anh Tú · MSSV: 2A202603368 · Máy đo (CPU, số lõi, OS, Python): Intel64 Family 6 Model 140 (GenuineIntel), 8 luồng logic, Windows 11 Pro, Python 3.13.8

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn và lý do tách TTFT/TPOT: Tôi chọn hai SLI: (1) TTFT p95, tức thời gian từ lúc gửi request đến token đầu tiên, với SLO ≤ 800 ms; (2) tỉ lệ request thành công (khả dụng), với SLO ≥ 99% trong 30 ngày. Tôi tách TTFT và TPOT vì chúng đo hai trải nghiệm khác nhau và hỏng theo hai cách khác nhau: TTFT quyết định cảm giác "app có đang đơ không" và tăng mạnh khi hàng đợi đầy hoặc provider quá tải; TPOT quyết định độ mượt khi chữ chạy ra và phụ thuộc tốc độ decode. Một con số "latency" gộp chung sẽ che mất việc hỏng ở đâu. Tôi dùng p95 thay vì trung bình vì trung bình che mất 5% request chậm nhất, đúng nhóm người dùng gặp trải nghiệm tệ. Ở baseline, TTFT p95 là 181,2 ms và TPOT p50 là 8,5 ms (`results/baseline.json`).

**A2.** p95 TTFT tự tính và so với `results/baseline.json`: Tôi sắp xếp cột `ttft_ms` của 137 request trong `results/baseline.requests.jsonl` và lấy phần tử ở vị trí 95% (chỉ số `int(0.95 * 137) = 130`, tính từ 0), được 181,2 ms. Con số này khớp `ttft_ms.p95` = 181,2 ms trong `results/baseline.json`, thấp hơn SLO 800 ms.

**A3.** Error budget 30 ngày (phút, số request lỗi ở 300 req/phút): 30 ngày × 24 giờ × 60 phút = 43.200 phút. SLO khả dụng 99% cho phép hỏng 1%, nên error budget = 43.200 × 0,01 = 432 phút (khoảng 7,2 giờ). Ở tải 300 req/phút, budget tương đương 432 × 300 = 129.600 request lỗi trong 30 ngày.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook (success / p95 TTFT / amplification). Các lượt trong `results/steps/` dùng chính `policy.py` hiện tại, tạm vô hiệu hóa phần C bằng `max_inflight=1000`, `tenant_rate_per_s=1000`, `tenant_burst=1000` để tách tác động của phần B. Lượt retry đặt `fallback_model=None`, `breaker_failure_threshold=999`; lượt breaker hạ ngưỡng về 5; lượt fallback bật `fallback-small`. Cả ba không retry 429. Dòng cuối bật lại cấu hình phần C:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,7681 / 155,1 ms / ×1,0 | 0,0 / không có / ×1,0 | 0,8519 / 183,0 ms / ×1,0 |
| + retry full jitter, `max_attempts=3` (`results/steps/retry/chaos.json`) | 1,0 / 208,3 ms / ×1,29 | 0,0 / không có / ×3,0 | 0,8519 / 169,7 ms / ×1,0 |
| + circuit breaker (`results/steps/breaker/chaos.json`) | 1,0 / 208,7 ms / ×1,29 | 0,0 / không có / ×0,478 | 0,8519 / 181,1 ms / ×1,0 |
| + fallback `fallback-small` (`results/steps/fallback/chaos.json`) | 1,0 / 220,3 ms / ×1,29 | 1,0 / 154,0 ms / ×1,435 | 0,8519 / 167,3 ms / ×1,111 |
| + bucket và shedding, bản cuối (`results/chaos.json`) | 1,0 / 216,7 ms / ×1,29 | 1,0 / 177,4 ms / ×1,478 | 0,8519 / 164,2 ms / ×1,111 |

Retry cứu `errors` (0,7681 lên 1,0). Riêng retry không cứu `outage` mà còn nhân tải lên ×3,0 vào model đã sập (retry storm). Breaker giảm số lời gọi model chết xuống ×0,478 nhưng chưa có model nào trả lời thành công. Fallback chuyển sang `fallback-small`, đưa `outage` lên 1,0 với amplification ×1,435; bản cuối là ×1,478 (≤ 1,6). Chênh lệch nhỏ giữa các lượt đo có thể do đa luồng và thời điểm breaker mở.

**B2.** Status được retry và lý do: Tôi retry 500, 502, 503 và 504 vì đây là lỗi phía server có thể tự hết, như quá tải hoặc timeout. Tôi không retry 400, 401, 403, 404 vì request hoặc quyền sai, gửi lại vẫn lỗi như cũ. Tôi cũng không retry 429 trong policy cuối: provider yêu cầu `retry-after` ít nhất 1 s (`vlab/provider.py`), dài hơn SLO TTFT 800 ms, và retry không tạo thêm quota. Nếu hook `backoff_delay` nhận `retry_after_s`, nó trả về ít nhất khoảng chờ đó; với lỗi server, hook dùng exponential backoff với full jitter (trần 50 ms nhân đôi mỗi lần, chờ ngẫu nhiên trong [0, trần]) để các client không retry đồng loạt. `max_attempts = 3`. Ở `errors`, retry đưa success từ 0,7681 lên 1,0 với amplification ×1,29 (`results/before/chaos.json` so với `results/chaos.json`).

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`: Provider cắt ITPM nên 429 đi kèm `retry-after` ít nhất 1 s. Chờ đủ mới có cơ hội thành công, nhưng riêng thời gian chờ đã vượt SLO TTFT 800 ms. Lượt chỉ bật hook retry, gồm cả retry 429 (`results/exp/retry_only/chaos.json`), tăng success từ 0,8519 lên 0,8765, song p95 TTFT tăng từ 183,0 lên 1122,0 ms và `good_rate` giảm từ 0,8519 xuống 0,8272 (`results/before/chaos.json`). Policy cuối không retry 429: success và good rate đều 0,8519, p95 TTFT 164,2 ms, amplification ×1,111 (`results/chaos.json`). So với lượt có retry 429, lựa chọn này không cứu thêm request nhưng không giữ request chờ quá lâu để rồi trượt SLO. Nó cũng không gửi lại request trước thời hạn provider yêu cầu. Nếu cần ưu tiên success thay vì TTFT, phải thử lại với ngân sách độ trễ khác và đo cả tải tăng thêm; retry không tạo thêm quota. Các lượt chạy đa luồng có dao động, nên chênh lệch vài mili giây không đủ để kết luận độc lập.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cách chọn `tenant_rate_per_s`, `tenant_burst`: `main-large` có 6 slot decode; `total_ms` trung bình ở baseline là 395,7 ms (`results/baseline.requests.jsonl`, 137 request). Lấy số này làm giá trị gần đúng cho thời gian chiếm slot cho ước lượng 6 / 0,3957 ≈ 15,2 req/s; `total_ms` còn gồm thời gian ngoài slot nên đây không phải phép đo capacity chính xác. `shop` ở baseline gửi 8 req/s và ở fairness 5 req/s, nên `tenant_rate_per_s` phải cao hơn tải bình thường để tenant này không bị chặn oan, và đủ thấp để một tenant spam không chiếm hết capacity. Tôi chọn `tenant_rate_per_s = 11`, `tenant_burst = 12` (khoảng 1 giây tải đột biến). Tổng `noisy` (≈ 11 req/s) cộng `shop` (5 req/s) vẫn có thể vượt ước lượng 15 req/s, nên cần thêm lớp shedding theo tổng tải (C2). Kết quả: `shop.good_rate` = 0,9444 (≥ 0,9), baseline vẫn đạt SLO với success 1,0 (`results/fairness.json`, `results/baseline.json`).

**C2.** 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau: Khi tải vượt dung lượng, request vào hàng đợi chờ slot; theo định luật Little, với cùng thông lượng hoàn thành, thời gian trung bình tăng khi số request đang xử lý tăng. Một request chờ vài giây đã trượt SLO 800 ms dù cuối cùng vẫn trả về 200. Trước khi sửa (`results/before/fairness.json`, chưa có bucket và shedding): `shop` success 0,9444 nhưng `good_rate` chỉ 0,1667 với p95 TTFT 9883,1 ms; `noisy` `good_rate` 0,0754. Sau khi sửa (`results/fairness.json`): `shop` `good_rate` 0,9444, p95 TTFT 362,6 ms; `noisy` bị trả 184 lần 429 (token bucket) và 6 lần 503 (shedding), `good_rate` 0,377. `should_shed` trả 503 ngay khi `inflight` ≥ `max_inflight = 12` (gấp đôi số slot). Mốc 12 giới hạn số request được nhận, không bảo đảm thời gian chờ tối đa; nếu thông lượng khoảng 15,2 req/s thì Little cho thời gian trung bình gần 12 / 15,2 ≈ 0,79 s khi hệ thống thực sự giữ đủ 12 request. Số đo p95 của `shop` cho thấy admission control giúp tránh hàng đợi dài trong lượt thử này.

**C3.** Token bucket khi có nhiều replica và bản production: Bucket trong lab nằm trong bộ nhớ của một tiến trình; với N replica gateway, mỗi replica có bucket riêng nên giới hạn thực tế của một tenant thành N lần. Bản production cần một kho dùng chung, ví dụ Redis, với script Lua chạy nguyên tử (đọc số token, bù theo thời gian, trừ, ghi lại trong một thao tác) để không có race giữa các replica, lấy giờ từ Redis `TIME` thay vì đồng hồ máy, và đặt TTL cho khóa. Cũng nên giới hạn theo token chứ không theo request: provider tính giới hạn theo input tokens mỗi phút (ITPM), nên một request có prompt dài tốn nhiều hơn request ngắn; bucket theo request cho phép tenant lách bằng prompt lớn. Cần quyết định fail-open hay fail-closed khi Redis chết, và có thể giữ bucket cục bộ làm lớp dự phòng.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered (`results/before/ramp.csv`, `results/ramp.csv`; req/s offered: goodput trước, sau):

| offered | 4 | 8 | 12 | 16 | 20 | 24 | 28 |
|---|---|---|---|---|---|---|---|
| goodput trước | 3,5 | 6,33 | 11,83 | 17,0 | 7,17 | 7,33 | 3,0 |
| goodput sau | 3,5 | 6,33 | 11,83 | 16,67 | 16,33 | 16,67 | 16,67 |
| p95 TTFT trước (ms) | 161,6 | 206,1 | 674,0 | 781,4 | 1560,2 | 3137,5 | 5121,0 |
| p95 TTFT sau (ms) | 162,1 | 200,8 | 396,5 | 462,4 | 496,3 | 507,0 | 525,2 |

Đầu gối nằm gần 16 req/s trong cả hai lần (`first_step_below_slo_rps` = 16 ở `results/before/ramp_meta.json` và `results/ramp_meta.json`), phù hợp với giới hạn 6 slot. Trước khi sửa, goodput sụp xuống 3,0 req/s ở 28 req/s (hàng đợi dài, p95 5121 ms). Sau khi sửa, goodput giữ khoảng 16,3–16,7 req/s ở các bậc 16–28: ở 28 req/s goodput là 16,67, bằng 100% `max_goodput_rps` của lượt cuối (ngưỡng yêu cầu ≥ 80%). Chính sách không dời đáng kể đầu gối, nhưng ngăn goodput sụp sau đầu gối; p95 TTFT của request thành công tại 28 req/s là 525,2 ms.

**D2.** Kiểm Little's law: L = λ·W, trong đó λ là thông lượng request hoàn thành, không phải tải offered khi đã có shedding. `main-large` có 6 slot decode (`vlab/provider.py`). `total_ms` trung bình baseline là 395,7 ms (`results/baseline.requests.jsonl`), nhưng gồm cả thời gian ngoài slot, nên chỉ dùng làm giá trị gần đúng cho W: 6 / 0,3957 ≈ 15,2 req/s. Đầu gối quan sát ở 16 req/s và `max_goodput_rps` cuối là 16,67 (`results/ramp_meta.json`), chênh khoảng 10% với ước lượng thô; mỗi bậc đo chỉ kéo dài 6 s. Ở 28 req/s offered, nếu nhận tất cả thì lượng đến vượt khả năng phục vụ và hàng đợi phình ra, phù hợp với p95 5121 ms của bản trước (`results/before/ramp.csv`). Policy cuối giới hạn số request trong gateway ở 12; khi hệ thống thực sự giữ đủ 12 request và hoàn thành khoảng 15,2 req/s, Little cho W trung bình gần 0,79 s. Đây không phải giới hạn tối đa hay trực tiếp là TTFT p95.

**D3.** Số replica cho 60 req/s và giả định: Dùng ước lượng 6 slot / 0,3957 s ≈ 15,2 req/s cho một provider. Chạy ở 70% công suất để chừa chỗ cho đỉnh và lỗi: 15,2 × 0,7 ≈ 10,6 req/s mỗi replica, nên 60 / 10,6 ≈ 5,7, tức **6 replica provider**. Với gateway: L ≈ 60 × 0,3957 ≈ 23,7 request đồng thời; mỗi replica giới hạn `max_inflight = 12`, nên cần ít nhất 23,7 / 12 ≈ 2 replica, và với biên 70% là 23,7 / (12 × 0,7) ≈ 2,8, tức **3 replica gateway**. Giả định: tải được cân bằng đều, thời gian phục vụ không đổi theo tải, nút cổ chai là slot decode chứ không phải CPU của gateway (chưa đo trong lab), và không tính fallback. Đây là sizing sơ bộ; `total_ms` chưa phải phép đo trực tiếp thời gian chiếm slot và cần benchmark nhiều replica trước khi triển khai.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule: Burn rate = tỉ lệ lỗi / budget (1%). Phần budget tiêu trong một cửa sổ = burn rate × độ dài cửa sổ / 30 ngày. Ba luật (`submission/alerts.json`), mỗi luật chỉ bắn khi cả cửa sổ dài lẫn ngắn đều vượt ngưỡng:

| Luật | Cửa sổ dài / ngắn | Burn rate | % budget trong cửa sổ dài | Mức |
|---|---|---|---|---|
| `page-fast` | 1 giờ / 5 phút | 14,4 | 14,4 × 1 / 720 = 2% | page |
| `page-slow` | 6 giờ / 30 phút | 6 | 6 × 6 / 720 = 5% | page |
| `ticket-chronic` | 3 ngày / 6 giờ | 1 | 1 × 72 / 720 = 10% | ticket |

Cửa sổ dài lọc nhiễu; cửa sổ ngắn làm cảnh báo tắt sớm sau khi sự cố hết. Kết quả replay 30 ngày (`results/alerts.json`): `fast_burn` page sau 34 phút, `slow_burn` page sau 273 phút, `chronic` ticket sau 2200 phút và không page, `blip` (3 phút, 30% lỗi) không page vì trung bình 1 giờ chỉ khoảng 1,5 lần burn, và `noise_pages` = 0.

**E2.** Runbook cảnh báo page-fast (`page-fast`: burn rate > 14,4 trong 1 giờ và 5 phút):
1. **Ý nghĩa:** gateway đang tiêu hơn 2% error budget 30 ngày mỗi giờ. Cần người xử lý ngay.
2. **Xác nhận (2 phút):** xem tỉ lệ lỗi và p95 TTFT theo từng model và tenant; đọc trường `reason` trong log request (`provider_503`, `breaker_open`, `shed`, `tenant_rate_limit`) để biết lỗi từ đâu.
3. **Chẩn đoán:**
   - Nhiều `provider_503` hoặc `breaker_open` thì provider hoặc model chính đang lỗi. Kiểm tra trang trạng thái provider và `fallback_share`.
   - Nhiều `tenant_rate_limit` từ một tenant thì có noisy neighbour. Xác định tenant và xem bucket có hoạt động không.
   - Nhiều `shed` thì tải vượt dung lượng khoảng 15 req/s mỗi provider. Kiểm tra lưu lượng tăng đột biến.
4. **Giảm thiểu:** bật hoặc xác nhận fallback model; hạ `tenant_rate_per_s` của tenant spam; nếu quá tải, giảm `max_inflight` để fail fast, hoặc thêm replica. Không tăng `max_attempts` (làm amplification tăng).
5. **Xác minh:** cảnh báo tắt khi burn rate cửa sổ 5 phút xuống dưới 14,4 và `good_rate` về trên 0,99.
6. **Leo thang:** sau 15 phút chưa giảm lỗi thì gọi SRE lead; thông báo trạng thái cho các tenant bị ảnh hưởng.
7. **Sau sự cố:** mở postmortem không đổ lỗi trong 48 giờ và ghi % budget đã tiêu.

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi; sự cố mô phỏng trong `results/alerts.json`, chưa đủ dữ liệu để xác định nguyên nhân gốc):
- **Tóm tắt:** từ phút 7800 của replay 30 ngày, trong 60 phút, 25% request lỗi (burn rate khoảng 25). Sự cố tiêu 4,66% error budget tháng (`budget_consumed` = 0,0466).
- **Tác động:** khoảng một phần tư request của tenant trong 1 giờ thất bại; chưa vi phạm SLO tháng vì còn khoảng 95% budget.
- **Dòng thời gian (phút so với lúc bắt đầu):** 0: lỗi bắt đầu. 34: luật `page-fast` page (cửa sổ 1 giờ vượt 14,4 sau khoảng 14,4 / 25 × 60 ≈ 35 phút). 60: sự cố kết thúc.
- **Nguyên nhân:** replay chỉ tiêm tỷ lệ lỗi 25%; không có log provider trong sự cố mô phỏng để kết luận lỗi bắt nguồn từ đâu. Cần đối chiếu status và `reason` trong request log thực tế trước khi quy nguyên nhân cho provider hay gateway.
- **Điều đã làm tốt:** cảnh báo bắn đúng, không page `blip` và không tạo page nhiễu trong replay. Khả năng breaker và fallback được đo riêng ở Phần B, không thể suy ra tác động của chúng chỉ từ replay cảnh báo.
- **Điều chưa tốt:** phát hiện chậm 34 phút vì chỉ có cửa sổ dài 1 giờ.
- **Việc cần làm:** (1) đánh giá thêm luật page cửa sổ 15 phút / 2 phút, burn 14,4. Lượt thử page `fast_burn` sau 8 phút (thay vì 34), vẫn không page `blip` và `noise_pages` = 0 (`results/exp/alerts_fast15/alerts.json`); (2) bổ sung dashboard theo model/tenant và đo tỷ lệ fallback để chẩn đoán nguyên nhân khi có page thật; (3) diễn tập runbook E2 hằng quý. Nguyên tắc: tập trung vào hệ thống và quy trình, không quy lỗi cho cá nhân.

## Ghi chú dùng AI

Dùng Claude Code để được hướng dẫn, giải thích công cụ lab và kiểm tra thiếu file. Kiểm tra lại bằng `py -m labkit` để xác nhận đủ tệp bắt buộc, tệp frozen nguyên vẹn và kết quả khớp `policy.py`/`alerts.json` hiện tại.

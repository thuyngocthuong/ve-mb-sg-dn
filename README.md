# Bot Telegram theo dõi giá vé máy bay Google Flights (1–2 tháng)

Script Python theo dõi giá vé thấp nhất theo ngày trên **Google Flights** (`https://www.google.com/travel/flights/search`) trong khoảng **1–2 tháng tới** (mặc định 60 ngày) cho các tuyến cố định (hỗ trợ cả **một chiều** lẫn **khứ hồi**) và gửi thông báo qua **Telegram** khi giá **giảm** từ ngưỡng cấu hình trở lên.

## Tính năng chính

- Hỗ trợ nhiều tuyến bay trong cùng file `routes.json` (từng tuyến chọn riêng `one_way` hoặc `round_trip`).
- Quét giá thấp nhất theo từng ngày trong 30–60 ngày tới (tối đa 93 ngày).
- Chỉ báo khi giá **giảm** đạt ngưỡng (`min_drop_amount` VNĐ hoặc `min_drop_percent` %), tránh spam khi giá chỉ nhích nhẹ hoặc tăng.
- Hỗ trợ tuỳ chọn `target_price` để báo ngay khi có ngày chạm mức giá mục tiêu.
- Lần chạy đầu tiên cho mỗi tuyến sẽ gửi danh sách Top ngày có giá rẻ nhất để làm mốc so sánh, sau đó tự lưu vào `da_thay_gia_ve.json` và tự động dọn các ngày đã qua.
- Đính kèm sẵn link Google Flights cho từng ngày/cặp ngày để bấm đặt vé ngay.
- Hỗ trợ `--dry-run` để kiểm tra dữ liệu và nội dung tin nhắn trước khi bật gửi thật.

## Cài đặt

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Tạo file `.env` (hoặc đặt biến môi trường hệ thống) dựa theo `.env.example`:

```env
BOT_TOKEN=your_telegram_bot_token
CHAT_ID=your_telegram_chat_id
```

## Cấu hình tuyến bay (`routes.json`)

Ví dụ:

```json
{
  "defaults": {
    "currency": "VND",
    "language": "vi",
    "country": "VN",
    "days_ahead": 60,
    "start_offset_days": 1,
    "adults": 1,
    "seat_type": "economy",
    "stops": "any",
    "min_drop_amount": 100000,
    "min_drop_percent": 5.0,
    "drop_match_mode": "any",
    "init_preview_count": 5
  },
  "routes": [
    {
      "id": "han-sgn-oneway",
      "name": "Hà Nội → TP.HCM (Một chiều)",
      "enabled": true,
      "origin": "HAN",
      "destination": "SGN",
      "trip_type": "one_way",
      "days_ahead": 60,
      "stops": "non_stop",
      "min_drop_amount": 100000,
      "min_drop_percent": 5.0,
      "target_price": null
    },
    {
      "id": "han-dad-roundtrip-4d",
      "name": "Hà Nội ↔ Đà Nẵng (Khứ hồi 4 ngày)",
      "enabled": true,
      "origin": "HAN",
      "destination": "DAD",
      "trip_type": "round_trip",
      "trip_days": 4,
      "days_ahead": 60,
      "stops": "non_stop",
      "min_drop_amount": 150000,
      "min_drop_percent": 5.0,
      "target_price": null
    }
  ]
}
```

### Giải thích các trường cấu hình

- `origin`, `destination`: Mã sân bay IATA 3 ký tự (`HAN`, `SGN`, `DAD`, `CXR`, `PQC`, `NRT`, `ICN`, `BKK`, ...).
- `trip_type`: `"one_way"` (một chiều) hoặc `"round_trip"` (khứ hồi).
- `trip_days`: Số ngày ở lại (bắt buộc khi `trip_type` là `"round_trip"`, ví dụ `4` nghĩa là đi ngày `X`, về ngày `X + 4`).
- `days_ahead`: Số ngày quét tính từ ngày bắt đầu (`1..93`, ví dụ `30` cho 1 tháng hoặc `60` cho 2 tháng).
- `start_offset_days`: Ngày bắt đầu quét tính từ hôm nay (`1` = từ ngày mai, `0` = từ hôm nay).
- `stops`: `"any"`, `"non_stop"` (bay thẳng), `"one_stop_or_fewer"`, `"two_or_fewer_stops"`.
- `seat_type`: `"economy"`, `"premium_economy"`, `"business"`, `"first"`.
- `airlines`: Tuỳ chọn lọc hãng theo mã IATA 2 ký tự, ví dụ `["VN", "VJ", "QH"]`.
- `min_drop_amount`: Mức giảm tối thiểu theo tiền tệ (mặc định `100000` VNĐ).
- `min_drop_percent`: Mức giảm tối thiểu theo phần trăm (mặc định `5.0` %).
- `drop_match_mode`: `"any"` (chỉ cần đạt 1 trong 2 ngưỡng tiền hoặc %) hoặc `"all"` (phải đạt cả 2).
- `target_price`: Tuỳ chọn ngưỡng giá mục tiêu (ví dụ `1200000`), đặt `null` nếu không dùng.
- `enabled`: `true` / `false` để bật tắt nhanh từng tuyến.

## Chạy thử và chạy thật

Test nhanh 10 ngày với `--dry-run` (không cần `BOT_TOKEN`/`CHAT_ID`, không ghi file trạng thái):

```powershell
.\.venv\Scripts\python.exe theo_doi_ve_may_bay.py --dry-run --days 10
```

Chạy đầy đủ 60 ngày và gửi Telegram (nhớ cấu hình `BOT_TOKEN` & `CHAT_ID` trong `.env` hoặc env vars):

```powershell
.\.venv\Scripts\python.exe theo_doi_ve_may_bay.py
```

## Chạy tự động theo lịch

- **Windows Task Scheduler**: Tạo task chạy định kỳ mỗi 3–6 giờ với Program là đường dẫn tới `.venv\Scripts\python.exe` và Arguments là `theo_doi_ve_may_bay.py`.
- **GitHub Actions**: Tạo workflow chạy theo `cron` (ví dụ `0 */4 * * *`), truyền `BOT_TOKEN` và `CHAT_ID` qua GitHub Secrets, sau đó commit lại `da_thay_gia_ve.json` (tương tự bot `theo-doi-2handland`).

## Chạy unit test

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

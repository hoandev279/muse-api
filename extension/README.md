# Muse Session Exporter

Extension Chrome (Manifest V3) làm 2 việc:

1. **Export session** — gói cookie (kể cả `httpOnly`) + `localStorage` + `sessionStorage` của tài khoản Muse đang đăng nhập thành file **ZIP đầy đủ** cho tool Python import trực tiếp qua panel Accounts.
2. **Phân tích request** — bắt request tạo video và tự kết luận cơ chế xác thực, để biết nên viết tool bằng HTTP thuần hay phải dùng browser.

## Cài đặt

1. Mở `chrome://extensions`
2. Bật **Developer mode** (góc trên phải)
3. **Load unpacked** → chọn thư mục `D:\MuseApp-Video\extension`

## Cách dùng

### Bước 1 — Xác định cơ chế auth (làm một lần)

1. Mở tab Muse đã đăng nhập
2. Mở popup extension, bật công tắc **Bắt request**
3. Bấm **Tạo video** trên Muse một lần, đợi ra kết quả
4. Mở lại popup — ô kết luận sẽ hiện 1 trong 4 trạng thái:

| Kết luận | Ý nghĩa | Hướng làm tool |
|---|---|---|
| `COOKIE_ONLY` | Chỉ cần header `Cookie` | `httpx` / `requests` — dễ nhất |
| `BEARER` | Cần thêm `Authorization` | `httpx` + token lấy từ `localStorage` |
| `SIGNED` | Có chữ ký động (`a_bogus`, `msToken`...) | HTTP thuần bị chặn — cần CloakBrowser/Playwright API |
| `NO_AUTH` | Không thấy auth | Chưa bắt đúng request, thử lại |

5. Bấm **Export đã che** → file `muse_requests_safe_*.json`. File này **giữ tên field, xoá giá trị thật** nên chia sẻ để phân tích được an toàn.

> **Export đầy đủ** chứa cookie và token thật — chỉ dùng nội bộ, đừng gửi cho ai.

### Bước 2 — Export cookie cho từng account

Trên mỗi thiết bị / profile Chrome đã đăng nhập sẵn:

1. Mở tab Muse, mở popup
2. Kiểm tra dòng **Account** hiện đúng email
3. Bấm **Export session (.zip cho app)** → file `muse_session_<muse-account-id>_<time>.zip`

Mở app, vào panel **Accounts** và tải lên (hoặc kéo-thả) file ZIP — session vào thẳng cookie pool.

## Cấu trúc gói ZIP session

ZIP chứa 5 file, mỗi file một định dạng phổ biến để công cụ nào cũng đọc được
(app dùng `session_store.load_zip_profile`, quét và tự nhận diện từng dạng):

| File | Định dạng | Dùng cho |
|---|---|---|
| `storage_state.json` | Storage state tương thích Playwright (`cookies` + `origins[].localStorage`) | App import, chạy lại bằng CloakBrowser |
| `cookies.json` | Mảng cookie thuần | Cookie Editor / EditThisCookie |
| `session.json` | Định dạng riêng của extension (kèm `cookie_header`, `sessionStorage`) | Tham chiếu đầy đủ |
| `meta.json` | Thống kê gói (số cookie, Account ID, thời điểm xuất) — không chứa cookie | Kiểm tra nhanh |
| `README.txt` | Ghi chú con người + cảnh báo bảo mật | — |

`session.json` bên trong có dạng:

```json
{
  "schema_version": 2,
  "exported_at": "2026-09-01T14:44:17.000Z",
  "origin": "https://muse.ai",
  "domain": "muse.ai",
  "account": "muse-account-4d91319ce38a",
  "login_identity": "creator@gmail.com",
  "cookie_header": "sid=...; token=...",
  "cookies": [
    { "name": "sid", "value": "...", "domain": ".muse.ai", "httpOnly": true, "secure": true, "expirationDate": 1790000000 }
  ],
  "localStorage": { "...": "..." },
  "sessionStorage": { "...": "..." }
}
```

`cookie_header` là chuỗi dán thẳng vào header `Cookie:` được ngay. `cookies` giữ
đầy đủ metadata (kèm `expirationDate` để tool biết cookie nào sắp hết hạn).
`account` là fingerprint SHA-256 rút gọn, dùng làm ID ổn định; `login_identity` là
email hoặc username mà extension nhìn thấy trên trang Muse để app hiển thị ở cột
riêng. Danh tính này chỉ nằm trong `session.json`, tránh nhân bản thông tin cá nhân
qua nhiều file trong ZIP. Fingerprint không chứa giá trị cookie và giúp app không
ghi đè nhầm session.

> ZIP được tạo bằng `lib/zip.js` (thuần JS, phương thức STORE không nén) — không cần thư viện ngoài. Sinh lại ZIP mẫu để kiểm thử: `node scripts/make_test_zip.mjs`.

## Nếu API nằm ở domain khác

Mặc định extension chỉ có quyền trên `*://*.muse.ai/*`. Nếu request tạo video đi sang domain khác (CDN, API riêng) thì không bắt được. Bấm **Cho phép bắt mọi domain** trong popup rồi tải lại trang Muse.

Ngay cả khi cấp quyền này, extension chỉ ghi request có URL hoặc trang khởi tạo thuộc
`muse.ai`; popup cũng từ chối xuất session khi tab hiện tại không phải Muse. Quyền mở
rộng không được dùng để đọc cookie/request từ website khác.

## Ghi chú kỹ thuật

- Cookie `httpOnly` chỉ đọc được qua `chrome.cookies` — `document.cookie` không thấy. Đây là lý do phải dùng extension thay vì script thường.
- Header `Cookie` chỉ hiện trong `webRequest` khi khai báo `extraHeaders`.
- Request lưu tối đa 60 bản gần nhất trong `chrome.storage.local`, không gửi đi đâu cả.

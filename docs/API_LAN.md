# Muse Media Generator — tích hợp vào project khác

Tài liệu cho chương trình khác (backend, tool, script) gọi vào app Muse để tạo video/ảnh qua
địa chỉ public. Cập nhật 2026-11-15.

| | |
|---|---|
| Địa chỉ API | `https://muse-api.nathamedia.xyz` |
| Tài liệu tương tác (Swagger) | https://muse-api.nathamedia.xyz/docs |
| Đặc tả OpenAPI | https://muse-api.nathamedia.xyz/openapi.json |
| Xác thực | header `X-API-Key: <key>` (hoặc `Authorization: Bearer <key>`) |

- Máy chủ tự tạo hết bằng pool account Muse của nó: phía gọi chỉ cần HTTPS, không cần trình
  duyệt hay máy worker.
- Địa chỉ đi qua Cloudflare Tunnel, luôn là **HTTPS**, gọi được từ bất kỳ máy nào có
  Internet, kể cả máy cùng mạng với máy chủ. Không dùng IP LAN của máy chủ: IP đó do router
  cấp và đổi sau khi khởi động lại.
- Chỉ mở `/api/*`, `/docs` và `/openapi.json`; đường khác trả `404`. Giao diện quản lý
  không nằm trên địa chỉ này.

## 1. Lấy API key

Key nằm ở máy chủ: tab **Cấu hình → API tạo video → Copy key** (hoặc `api_key` trong mục
`[api]` của `config.toml`). Mọi endpoint dưới `/api` đều bắt buộc key, kể cả `GET`.
Sai/thiếu key → `401 {"detail": "Sai hoặc thiếu API key"}`. Đừng ghi key vào code đưa lên
git — để trong biến môi trường hoặc file cấu hình riêng của máy gọi.

Kiểm tra kết nối:

```bash
curl -H "X-API-Key: $MUSE_API_KEY" https://muse-api.nathamedia.xyz/api/status
```

```json
{"client_mode": "real", "accounts": 21,
 "account_states": {"ready": 21, "cooldown": 0, "expired": 0, "blocked": 0},
 "video_blocked": 9,
 "video_quota_estimate": 1200, "batch_running": false, "busy": false,
 "queued": 0, "workers_online": 0}
```

| Trường | Ý nghĩa |
|---|---|
| `accounts` | Số account Muse đang nạp. |
| `account_states` | Đếm theo trạng thái, mỗi account đúng một: `ready` sẵn sàng, `cooldown` hết lượt (Muse báo hoặc đủ hạn mức ngày), `expired` cookie bị đăng xuất, `blocked` bị chặn. |
| `video_blocked` | *(mới 2026-11-15)* Số account Muse **không cho tạo video ở quốc gia/khu vực** của nó (mục 2.1). Đếm chồng lên `account_states`: các account này vẫn `ready` và vẫn nhận job ảnh, nhưng không nhận job video. |
| `video_quota_estimate` | Số video còn tạo được hôm nay theo hạn mức app tự đặt, đã bỏ account `cooldown`/`expired`/`blocked` và account bị khoá video (chưa trừ job đang chạy). |
| `batch_running`, `busy` | Đang có batch chạy (từ giao diện hoặc API). |
| `queued` | Số job API đang chờ tới lượt. |
| `workers_online` | Số máy worker đang nối. |

## 2. Luồng tạo một video / ảnh

```
POST /api/jobs                 → 202, nhận id job (status "pending")
GET  /api/jobs/{id}            → lặp lại mỗi 10–15 giây tới khi status là done / failed / skipped
GET  /api/jobs/{id}/video      → video: tải file .mp4 (và /thumbnail nếu cần ảnh xem trước)
GET  /api/jobs/{id}/images/1   → ảnh: tải ảnh thứ 1
```

Thời gian từ lúc job bắt đầu chạy (đo thật 2026-10-29/30):

| Loại | Thường mất |
|---|---|
| Ảnh | ~40–60 giây |
| Video 5 giây | ~2 phút |
| Clip 30–60 giây | lâu hơn nhiều (Muse tạo nhiều đoạn rồi ghép) |

Thỉnh thoảng Muse nhận tin nhưng tới ~10 phút sau mới bắt đầu làm (gặp 1/30 ảnh), rồi vẫn
ra kết quả đúng. App tự bỏ cuộc sau 30 phút không có kết quả, nên phía gọi **đặt hạn chờ
≥ 35 phút**, đừng tự huỷ sớm rồi gửi lại (tốn lượt hai lần).

### Gửi prompt — `POST /api/jobs`

```bash
curl -X POST https://muse-api.nathamedia.xyz/api/jobs \
  -H "X-API-Key: $MUSE_API_KEY" -H "Content-Type: application/json" \
  -d '{"prompt": "Chú mèo mướp ngáp dài trên bậu cửa sổ lúc trời mưa", "duration": 5, "ratio": "16:9"}'
```

| Trường | Kiểu | Mặc định | Ghi chú |
|---|---|---|---|
| `prompt` | string | — | Một prompt, tối đa 20.000 ký tự. |
| `prompts` | string[] | — | Nhiều prompt cùng thông số, tối đa 50 mỗi request. Gửi **đúng một** trong `prompt`/`prompts`. |
| `kind` | `"video"` \| `"image"` | `"video"` | |
| `model` | string | `muse-video` / `muse-image` | Thường bỏ trống. |
| `duration` | int (giây) | `10` | Chỉ cho video: `5`, `10`, `15`, `30`, `60`. |
| `ratio` | string | `"9:16"` | `9:16`, `16:9`, `1:1`, `2:3`, `4:3`, `3:4`, `21:9`. |
| `project` | string | — | Tên project ảnh tham chiếu (mục 4). Có project thì `@alias` trong prompt gắn ảnh tương ứng; tối đa 8 ảnh mỗi job. |

Trả về `202`, mỗi prompt một job:

```json
{"jobs": [{"id": 12, "status": "pending", "queued": true, "stage": null,
           "prompt": "Chú mèo mướp ngáp dài trên bậu cửa sổ lúc trời mưa",
           "kind": "video", "model": "muse-video", "duration": 5, "ratio": "16:9", "...": "..."}]}
```

Lỗi: `422` (sai tham số, prompt rỗng, project/alias không có — `detail` nói rõ), `503`
(máy chủ chưa nạp account nào), `429` (hàng chờ API đã đủ 500 job), `413` (body quá lớn).

> **Không gửi lại khi request bị timeout phía bạn.** `POST` trả id gần như ngay lập tức;
> nếu không nhận được câu trả lời, gọi `GET /api/jobs?limit=20` xem job đã vào chưa rồi
> mới quyết định gửi lại — gửi trùng là tốn thêm lượt Muse.

### Theo dõi — `GET /api/jobs/{id}`

```json
{
  "id": 11, "status": "done", "queued": false, "stage": null,
  "prompt": "Cánh đồng lúa chín gợn sóng theo gió dưới bầu trời hoàng hôn",
  "kind": "video", "model": "muse-video", "duration": 5, "ratio": "16:9",
  "references": [], "account": "muse-account-b8c4bf9b96ab", "attempts": 1, "error": null,
  "muse_conversation_id": "dea68b57-80f2-4203-9d08-956d9d8b46d4",
  "started_at": "2026-10-20T02:23:22.668858+00:00",
  "finished_at": "2026-10-20T02:27:07.666385+00:00",
  "video_url": "/api/jobs/11/video", "thumbnail_url": "/api/jobs/11/thumbnail", "image_urls": []
}
```

| Trường | Ý nghĩa |
|---|---|
| `status` | `pending` (chờ) → `running` → `done` \| `failed` \| `skipped` (bỏ qua: hết lượt cả pool, bị dừng tay). |
| `queued` | `true` khi job API đang xếp hàng chờ luồng trống (giao diện đang chạy batch khác). |
| `stage` | Lúc `running`: `open_browser` → `enter_prompt` → `submitted` → `generating`. |
| `error` | Lý do khi `failed`/`skipped`, dạng `<loại>: <chi tiết>`. |
| `muse_conversation_id` | Đoạn chat trên muse.ai (`https://muse.ai/thread/<id>`) — dùng để tra lại khi lỗi. |
| `video_url`, `thumbnail_url`, `image_urls` | Đường dẫn tải (ghép sau địa chỉ API), chỉ có khi đã xong. |
| `started_at`, `finished_at` | ISO 8601, giờ UTC. |

Job `404 {"detail": "Không có job N"}` khi id không tồn tại (hoặc đã bị xoá trên giao diện).

`error` có dạng `<loại>: <chi tiết>`. Các loại hay gặp:

| Loại | Nghĩa | Phía gọi nên |
|---|---|---|
| `submitted_unknown` | Muse có thể đã nhận prompt (có thể đã tốn lượt) nhưng app không lấy được kết quả. | **Đừng tự động gửi lại**; kiểm tra đoạn chat `muse_conversation_id` trước. |
| `video_unavailable` | *(mới)* Muse trả lời không cho tạo video ở quốc gia/khu vực của account. App đã tự khoá video account đó và thử các account khác; lỗi này chỉ còn lại khi **không account nào** làm được. | Gửi lại sau khi người vận hành nạp thêm account tạo video được. |
| `quota_exceeded` | Muse báo hết lượt (vd. "hết giới hạn video trong 24 giờ qua"). App đã tự chuyển account; còn lỗi nghĩa là cả pool hết lượt. | Gửi lại hôm sau / khi có account mới. |
| `failed_no_credit` | Muse báo hỏng, không trừ credit; app đã tạo lại tối đa 2 lần bằng account khác. | Có thể gửi lại. |
| `auth_expired`, `blocked` | Cookie bị đăng xuất / account bị chặn; app đã đổi account. | Báo người vận hành nạp cookie mới. |

Job `skipped` với `error` bắt đầu bằng `het quota video tren toan bo pool` nghĩa là không còn
account nào nhận được job video (hết hạn mức, hoặc bị khoá video — khi đó có thêm
`(N account bi Muse khoa video theo khu vuc)`). Các lỗi xảy ra trước khi Muse nhận (mạng,
account hết hạn, hết lượt) app đã tự thử lại bằng account khác.

### 2.1. Muse chặn tạo video theo khu vực (từ 2026-11-13)

Từ khoảng 2026-11-13 15:28 UTC, Muse từ chối tạo **video** trên nhiều account với câu kiểu
"tạo video không khả dụng cho tài khoản này ở quốc gia/khu vực của bạn" (đôi khi agent tự làm
một ảnh tĩnh thay thế). Ảnh vẫn tạo được bình thường. Đây là giới hạn gắn với tài khoản Muse:
đổi IP/proxy, đổi cookie hay gửi lại đều không hết.

App xử lý tự động:

- Nhận ra câu từ chối ở bất kỳ tin nào của agent → dừng ngay (không nhắn thúc), coi như
  **chưa tốn lượt**, gửi lại job **bằng account khác** mà không tính vào số lần thử lại.
- **Khoá video** account đó lâu dài (lưu qua khởi động lại và qua lần nhập cookie mới): không
  nhận job video nữa, vẫn nhận job ảnh. Người vận hành mở khoá tay ở tab **Tài khoản** (thẻ
  "Khoá video (khu vực)", nút **Mở khoá**) khi Muse mở lại khu vực.
- `GET /api/status` → `video_blocked` cho biết còn bao nhiêu account bị khoá.

Phía gọi không cần đổi gì: job vẫn `done` nếu còn account làm được, chỉ có thể lâu hơn một
chút vì phải đổi account.

### Danh sách — `GET /api/jobs?limit=50&status=done`

`limit` 1–200 (mặc định 50), `status` lọc theo trạng thái. Trả `{"jobs": [...]}`, job mới
nhất trước. Gồm cả job tạo từ giao diện.

### Tải kết quả

| Endpoint | Trả về |
|---|---|
| `GET /api/jobs/{id}/video` | File `.mp4` |
| `GET /api/jobs/{id}/thumbnail` | Ảnh xem trước `.png` (khung hình từ video) |
| `GET /api/jobs/{id}/images/{n}` | Ảnh thứ `n` (từ 1) của job ảnh — số ảnh = độ dài `image_urls` |

`404` khi job chưa xong hoặc file đã bị xoá khỏi máy chủ.

Ảnh giữ nguyên định dạng Muse trả về, hiện thường là **`.webp`** (có thể `.png`/`.jpg`).
Response là `application/octet-stream`; lấy đuôi file từ header
`Content-Disposition: attachment; filename="0046_..._01.webp"` hoặc từ cuối `image_urls`.

## 3. Ví dụ đầy đủ

### Python (`pip install requests`)

```python
import os
import time

import requests

BASE = "https://muse-api.nathamedia.xyz"
HEADERS = {"X-API-Key": os.environ["MUSE_API_KEY"]}


def make_video(prompt: str, out_path: str, duration: int = 5, ratio: str = "16:9") -> dict:
    created = requests.post(
        f"{BASE}/api/jobs",
        json={"prompt": prompt, "duration": duration, "ratio": ratio},
        headers=HEADERS,
        timeout=30,
    )
    created.raise_for_status()
    job_id = created.json()["jobs"][0]["id"]

    while True:
        job = requests.get(f"{BASE}/api/jobs/{job_id}", headers=HEADERS, timeout=30).json()
        if job["status"] in {"done", "failed", "skipped"}:
            break
        time.sleep(15)

    if job["status"] != "done":
        raise RuntimeError(f"job {job_id} {job['status']}: {job['error']}")

    with requests.get(f"{BASE}{job['video_url']}", headers=HEADERS, stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(out_path, "wb") as file:
            for chunk in r.iter_content(1 << 20):
                file.write(chunk)
    return job


make_video("Chiếc thuyền giấy trôi trên vũng nước dưới ánh đèn đường", "thuyen.mp4")
```

### Python — tạo ảnh

```python
def make_image(prompt: str, out_stem: str, ratio: str = "1:1") -> list[str]:
    created = requests.post(
        f"{BASE}/api/jobs",
        json={"prompt": prompt, "kind": "image", "ratio": ratio},
        headers=HEADERS,
        timeout=30,
    )
    created.raise_for_status()
    job_id = created.json()["jobs"][0]["id"]

    while True:
        job = requests.get(f"{BASE}/api/jobs/{job_id}", headers=HEADERS, timeout=30).json()
        if job["status"] in {"done", "failed", "skipped"}:
            break
        time.sleep(10)

    if job["status"] != "done":
        raise RuntimeError(f"job {job_id} {job['status']}: {job['error']}")

    saved = []
    for number, url in enumerate(job["image_urls"], start=1):
        r = requests.get(f"{BASE}{url}", headers=HEADERS, timeout=120)
        r.raise_for_status()
        # Tên file máy chủ đặt sẵn đuôi đúng (.webp/.png/.jpg).
        name = r.headers["Content-Disposition"].split('filename="')[-1].rstrip('"')
        path = f"{out_stem}_{number}{name[name.rfind('.'):]}"
        with open(path, "wb") as file:
            file.write(r.content)
        saved.append(path)
    return saved


make_image("Ngọn hải đăng trắng trên vách đá lúc hoàng hôn", "haidang")
```

### PowerShell (máy Windows)

```powershell
$base = "https://muse-api.nathamedia.xyz"
$h = @{ "X-API-Key" = $env:MUSE_API_KEY }
$body = @{ prompt = "Đàn cá koi bơi chậm trong hồ sen"; duration = 5; ratio = "16:9" } | ConvertTo-Json
# Gửi byte UTF-8: Windows PowerShell 5.1 gửi chuỗi theo bảng mã khác, hỏng dấu tiếng Việt.
$job = (Invoke-RestMethod "$base/api/jobs" -Method Post -Headers $h `
        -Body ([Text.Encoding]::UTF8.GetBytes($body)) -ContentType "application/json; charset=utf-8").jobs[0]
do { Start-Sleep 15; $job = Invoke-RestMethod "$base/api/jobs/$($job.id)" -Headers $h }
while ($job.status -in "pending", "running")
if ($job.status -eq "done") { Invoke-WebRequest "$base$($job.video_url)" -Headers $h -OutFile "koi.mp4" }
else { Write-Error "$($job.status): $($job.error)" }
```

### Nhiều prompt một lần

```bash
curl -X POST https://muse-api.nathamedia.xyz/api/jobs \
  -H "X-API-Key: $MUSE_API_KEY" -H "Content-Type: application/json" \
  -d '{"prompts": ["Ngọn hải đăng lúc chạng vạng", "Chú chó đuổi bong bóng xà phòng"], "duration": 5, "ratio": "9:16"}'
```

Máy chủ chia việc như sau:

- Job vào **một hàng chờ chung**, vào trước chạy trước (không chia đều theo người gọi).
- Chạy song song tối đa `min(số luồng, số account sống × số job mỗi account)`. Hiện tại là
  20 luồng, mỗi account tối đa 2 job. Job rải sang account đang rảnh nhất trước.
- Phần còn lại ở `pending` và tự chạy khi có chỗ.
- Thử thật 2026-10-30: 30 ảnh trong một request, 11 account → 20 job chạy ngay, 29 ảnh xong
  trong ~2 phút 15 giây.

Hạn mức ngày (app tự đặt) chỉ tính **video**: 100 video/account/ngày. Ảnh không tính. Hết
lượt video trên cả pool (gồm cả khi các account còn lại bị khoá video theo khu vực) thì job
video lỗi ngay, không chờ sang ngày. Job API và job bấm
trên giao diện dùng chung account, chung hàng chờ và chung hạn mức.

## 4. Ảnh tham chiếu (project)

Ảnh tham chiếu được cất theo project trên máy chủ; prompt nhắc `@alias` để gắn ảnh.

```bash
BASE=https://muse-api.nathamedia.xyz

# Tạo project
curl -X POST "$BASE/api/projects" -H "X-API-Key: $MUSE_API_KEY" -H "Content-Type: application/json" \
  -d '{"name": "Gia dinh Ryan"}'

# Thêm ảnh (JPG/PNG/WebP ≤ 10 MB). alias: chữ, số, _ hoặc -, không khoảng trắng.
curl -X POST "$BASE/api/projects/Gia%20dinh%20Ryan/assets" -H "X-API-Key: $MUSE_API_KEY" \
  -F "alias=ryan" -F "file=@ryan.jpg"

# Dùng trong prompt
curl -X POST "$BASE/api/jobs" -H "X-API-Key: $MUSE_API_KEY" -H "Content-Type: application/json" \
  -d '{"prompt": "@ryan đạp xe trên bãi biển lúc hoàng hôn", "project": "Gia dinh Ryan", "duration": 5}'
```

| Endpoint | Việc |
|---|---|
| `GET /api/projects` | `{"projects": [{"name", "asset_count"}]}` |
| `POST /api/projects` `{"name"}` | Tạo project (1–80 ký tự, không có `/`) → `201` |
| `GET /api/projects/{name}` | `{"name", "asset_count", "assets": [{"alias", "mention", "file_name"}]}` |
| `POST /api/projects/{name}/assets` | multipart `file` + `alias` |
| `DELETE /api/projects/{name}/assets/{alias}` | Xoá một ảnh |
| `DELETE /api/projects/{name}` | Xoá project và mọi ảnh → `204` |

Tên project trong URL phải được mã hoá (khoảng trắng → `%20`). Trùng tên/alias → `409`.

## 5. Nạp account Muse từ máy khác — `POST /api/sessions`

Dành cho công cụ quản lý profile đẩy cookie muse.ai đã đăng nhập vào pool account của máy
chủ (tối đa 50 phiên mỗi request). Cookie dạng Playwright (`context.cookies()`), chỉ cookie
của `muse.ai`, bắt buộc có `hatch_sess`.

```json
{"sessions": [{
  "label": "profile-07",
  "cookies": [{"name": "hatch_sess", "value": "...", "domain": ".muse.ai", "path": "/",
               "expires": 1793000000, "httpOnly": true, "secure": true, "sameSite": "Lax"}],
  "proxy": "socks5://user:pass@host:port",
  "user_agent": "Mozilla/5.0 ..."
}]}
```

Trả `{"ok", "accepted", "rejected", "published", "results": [...]}`; mỗi phần tử
`results` là `{"label", "ok": true, "account", "status": "new"|"updated", "expires_at"}` hoặc
`{"label", "ok": false, "error"}`. Proxy nên là proxy đã dùng lúc đăng nhập (cookie gắn
với IP).

## 6. Máy worker (không bắt buộc)

Chỉ cần khi muốn chia tải sang máy khác; tích hợp bằng API ở trên **không** cần máy worker.
Máy worker (MuseWorker.exe) chạy trình duyệt tạo video thay máy chủ và nối về qua cùng địa
chỉ public:

1. Mở `worker.toml` cạnh `MuseWorker.exe`, sửa:
   ```toml
   master_url = "https://muse-api.nathamedia.xyz"
   name = "XEON-01"   # tên hiện trên máy chủ; để trống = tên máy Windows
   ```
2. Tắt MuseWorker (Task Manager) rồi mở lại. Nó nối tới
   `wss://muse-api.nathamedia.xyz/api/workers/connect` — không dùng API key.
3. Trên máy chủ: tab **Máy worker** → máy mới ở trạng thái chờ duyệt → **Duyệt**, chỉnh số
   job tối đa của máy.

- Account **không có proxy** chỉ chạy trên máy chủ (đổi máy là đổi IP, Muse thấy lạ).
- Chạy nhiều job cùng account trên máy worker cần bản MuseWorker build sau 2026-10-20; bản
  cũ vẫn chạy nhưng chỉ nhận 1 job mỗi account.
- Chỉ duyệt máy bạn tin: cookie và proxy của account được gửi xuống máy worker (giữ trong RAM).
- Nhận ra lỗi chặn video theo khu vực ngay lập tức (mục 2.1) cần bản MuseWorker build sau
  2026-11-15. Bản cũ vẫn chạy: máy chủ chỉ khoá được account khi câu chặn nằm ở tin trả lời
  cuối, và job đó mất thêm ~2 phút nhắn thúc.

## 7. Khi không gọi được

| Hiện tượng | Kiểm tra |
|---|---|
| `502` / `530` / trang lỗi Cloudflare (1033) | App hoặc tunnel trên máy chủ đang tắt (máy chủ khởi động lại, mất mạng). App tự bật lại trong ≤ 5 phút; thử lại sau, vẫn lỗi thì báo người vận hành. Khi chạy lại, hỏi `GET /api/jobs/{id}`: chỉ mất kết nối thì job vẫn chạy tiếp; app khởi động lại thì job dở thành `failed` "Ứng dụng đã khởi động lại trước khi job hoàn tất" — kiểm tra đoạn chat trước khi gửi lại. |
| `404` dạng HTML | Gọi sai đường: địa chỉ public chỉ mở `/api/*`, `/docs`, `/openapi.json`. |
| `401` | Thiếu header hoặc key cũ (key đổi trong tab Cấu hình thì có hiệu lực ngay). |
| `422` | Đọc `detail`: tham số sai, prompt rỗng, project/alias không có. |
| `503` khi gửi | Máy chủ chưa nạp account. |
| Job `pending` lâu | Đang chạy hết luồng hoặc hết hạn mức ngày — xem `GET /api/status`. |
| Job video `failed` `video_unavailable` / `skipped` "khoa video theo khu vuc" | Mọi account còn lại đều bị Muse chặn video theo khu vực (mục 2.1). Job ảnh vẫn chạy. Cần nạp thêm account tạo video được. |

# Muse — quan sát từ phiên thật (2026-10-19)

Ghi lại những gì đã thấy **trên tài khoản thật** (profile `account-muse` của
manager-profile, giao diện tiếng Việt), không phải suy đoán. Mọi giá trị nhạy cảm
đã bỏ.

## Muse là gì

`muse.ai` — "Muse — Your Personal AI Agent" của Meta. Đăng nhập qua tài khoản Meta
(`auth.muse.ai` → `auth.meta.com` OIDC). Mỗi tài khoản có **một máy ảo riêng**
("hatch VM"); agent chạy trên máy ảo đó và tự gọi các công cụ Muse Image / Muse
Video. Không có API công khai, không có form chọn model/thời lượng: muốn video thì
**nhắn yêu cầu vào chat**.

## Phiên đăng nhập

Cookie trên `muse.ai` (tên, không phải giá trị):

| Cookie | Hạn | Ghi chú |
|---|---|---|
| `hatch_sess` | ~30 ngày | phiên đăng nhập |
| `hatch_native_auth_device` | ~30 ngày | gắn với trình duyệt đã đăng nhập |
| `__Host-hatch_one_tap` | ~3 tháng | host-only (`muse.ai`, path `/`, secure) |
| `datr`, `ps_l`, `ps_n` | ~1 năm | cookie thiết bị của Meta |
| `hatch_gw`, `hatch_vml`, `layout_state`, `theme`, `wd`, `dpr` | ngắn/dài | phụ |

Khoá account trong app = fingerprint của `hatch_native_auth_device` (rồi `datr`,
`hatch_sess`): export lại cùng trình duyệt không nhân bản account.

`GET /api/session` trả trạng thái máy ảo (`status: "assigned"`, `vm_id`,
`endpoint_url`, `vm_state: "RUNNING"`), **không** có email/tên người dùng.
`POST /api/hatch/vm/wake` đánh thức máy ảo khi mở trang.

## Giao diện chat (DOM ổn định)

| Thứ | Selector |
|---|---|
| Chat phụ mới | `https://muse.ai/thread/new` (= nút `[data-testid="hatch-chat-compose"]`) |
| Ô soạn tin | `textarea` (aria-label "Nhắn tin" / "Message") |
| Nút gửi | `button[aria-label="Gửi"]` / `"Send"` — Enter cũng gửi (xuống dòng = gửi) |
| Đang làm | `[data-testid="hatch-composer-stop-button"]`, `[data-testid="hatch-chat-typing-indicator"]` |
| Tin nhắn | `[data-message-item="true"][data-message-role=user\|assistant][data-message-id]` |
| Tải file | `button[aria-label="Tải video xuống"]` trong đúng tin nhắn có `<video>` |

**Bẫy:** trang chủ `muse.ai/` hiện ô soạn TRƯỚC nút "+" chat mới. Bấm sớm là gửi
nhầm vào **đoạn chat chính** (dài cả lịch sử). Luôn mở thẳng `/thread/new` và từ
chối gửi nếu URL không phải `/thread/new`.

## Một lượt tạo video (đo thật)

Yêu cầu: *"Tạo 1 video 5 giây, tỉ lệ 16:9: … Làm luôn, không cần hỏi lại, xong gửi
video ngay trong chat."*

1. URL đổi `/thread/new` → `/thread/<uuid>` sau khi gửi; tin của mình có `data-message-id`.
2. Bảng bên phải: "Tạo hình ảnh" → "Tạo video". Nút dừng hiện suốt lúc làm.
3. ~1–3 phút sau Muse gửi 3 tin: lời giải thích (nó tự tạo **2 bản** rồi chọn bản
   tốt hơn), **tin chứa video** + nút tải, rồi gợi ý làm tiếp ("Làm bản dài 15 giây…").
4. Video tải về: MP4 hợp lệ, 1248×704 cho 16:9 (2,4–2,8MB cho 5 giây; có bản 9:16 tới 17,5MB).

Clip dài (30s / 60s) Muse tự tạo nhiều đoạn 10 giây rồi ghép — đã thấy trong lịch sử chat thật.

## Không có link tải

File video **không** có URL https. Nó đi từ máy ảo về trình duyệt qua websocket mã hoá
(`wss://hatch.metaaivm.com/v1/noise?vm_id=…&auth_token=…`, khung tin nhị phân), rồi
trang tự dựng `blob:https://muse.ai/<uuid>`. Cách lấy file duy nhất: bấm nút tải như
người dùng → sự kiện download của trình duyệt → lưu. Link giữ lại được chỉ là link
đoạn chat `muse.ai/thread/<uuid>`.

Hệ quả cho chạy nhiều máy: máy nào chạy job thì **chính máy đó** phải tải (lệnh
`download` của MuseWorker gửi nguyên file về máy chủ).

## Agent có thể hỏi lại

Muse là agent nên đôi khi trả lời bằng câu hỏi/phương án thay vì làm. App nhắn thúc
(`[muse] max_nudges`, mặc định 2): *"Làm luôn theo đúng mô tả ở trên, không cần hỏi lại…"*.
Vẫn không có file thì job lỗi kèm câu trả lời cuối; **không** tự gửi lại bằng account
khác (tránh tạo trùng).

## Chưa xác minh

- Hạn mức tạo video mỗi ngày của Muse và câu Muse nói khi hết lượt (app đang bắt các
  từ khoá chung: limit/quota/credit…).
- Luồng tạo **ảnh** (nhãn nút tải ảnh, số ảnh mỗi lượt) — app hỗ trợ ở mức thử nghiệm.

## Ảnh tham chiếu (dò thật 2026-10-19)

Ô soạn có sẵn một `input[type=file]` ẩn (`multiple`, không giới hạn `accept`) nằm trong khung
ô soạn, cạnh nút "Attach file"/"Đính kèm file". Gắn file thẳng vào input đó (không cần bấm
nút, không mở hộp chọn file của hệ điều hành):

- trong ~1 giây ô soạn hiện ảnh xem trước (`img` có `src` là `blob:https://muse.ai/…`, rộng
  ~117px) + nút "Remove attachment"; nút Send vẫn bấm được;
- KHÔNG thấy thanh tiến trình tải lên — file đi lên máy ảo lúc bấm gửi.

App gắn file, chờ đủ số ảnh xem trước (tối đa 20 giây, thiếu thì báo lỗi và KHÔNG gửi), rồi
mở đầu câu nhắn bằng `[muse] reference_hint` ("Dùng N ảnh đính kèm làm ảnh tham chiếu…").

## Đã chạy thật bằng app (2026-10-19)

- **Chỉ cookie muse.ai** (không thư mục profile) + CloakBrowser Python **chạy ẩn** + proxy
  SOCKS5 có user/pass của account: vào được `/thread/new`, gửi, nhận video, tải về.
- Chạy ẩn giao diện là tiếng Anh ("You:", "Download video") — selector không phụ thuộc ngôn ngữ.
- Bấm "giả người" của CloakBrowser chỉ nhận **một selector CSS** (+ `.nth()` ở cuối), không
  nhận locator lồng nhau (`a >> b`): nút tải được bấm bằng
  `[data-message-id="…"] button[aria-label="…"]` + `.nth(k)`.
- Mở lại một đoạn chat cũ: nút tải hiện TRƯỚC thẻ `<video>` vài giây (file còn đang về từ máy
  ảo) — phải chờ tới khi có cả video lẫn nút.

## Nhiều job cùng lúc trên một account (thử thật 2026-10-19)

Hai tab trong cùng context của một account, gửi cách nhau ~1 giây vào hai `/thread/new` khác nhau
(`scripts/try_parallel.py`): máy ảo **làm song song thật**. Job B xong sau ~2 phút trong lúc job A
vẫn đang chạy; A xong sau ~3,5 phút. Cả hai ra đúng video của prompt mình, tải đúng từ tab mình.
Tổng ~3,6 phút cho 2 video (chạy lần lượt ~5 phút). Client đã tách mỗi job một tab; pool account
vẫn để 1 job/account cho tới khi bật cấu hình chạy song song.

## Gateway RPC — không lái giao diện (áp dụng 2026-10-29, `[muse] transport = "gateway"`)

Trang muse.ai đã đăng nhập giữ kết nối tới máy ảo của account:
`window.__hatchEarlyGatewayRuntimeState.activeRuntime.getSnapshot().sendRequest(method, params)`.
Cách này lấy từ project Muse-AI-API; app tự viết lại trong `src/muse/muse_gateway.py`.

| RPC | Dùng để |
|---|---|
| `chat.stream {message \| items, session_id, timezone}` | Gửi tin. `session_id` mới (uuid) = đoạn chat mới; ảnh tham chiếu là `items` base64 (tên file đặt theo alias, `@wren1` → `wren1.png`), chữ là item cuối. |
| `sessions.list {}` | `status == "running"` = agent đang làm. |
| `chat.history {session_id, limit}` | Kết quả: event assistant `delta.presentation`, `payload.data.videos/images[].path` = `sandbox://…`. |
| `fs.raw {path}` | Blob của file trong máy ảo; app đọc từng mảnh 2MB. |
| `chat.cancel {session_id}` | Dừng agent khi job bỏ dở (quá hạn, hết lượt nhắn thúc). |

- Một tab mỗi account cho mọi job (không mở tab/`/thread/new` riêng); ảnh xem trước của video do
  trình duyệt giải mã khung hình rồi vẽ ra PNG.
- `/api/session` trả 401/403 = cookie không còn đăng nhập (báo AUTH_EXPIRED).
- Trang đăng nhập được mà không có gateway runtime (Muse đổi nội bộ) → tự gửi qua giao diện chat.
- **Chạy thật 2026-10-29** (qua API app, account mới nạp từ profile `account-muse`): gateway nối
  sau 2 giây; video 5s 16:9 tới "đang tạo" sau ~10 giây, xong trong ~2 phút, ảnh xem trước là khung
  hình 1248×704; ảnh 1:1 kèm 1 ảnh tham chiếu (`@ash1`) ra đúng nhân vật, file `.webp` từ máy ảo.
  `sessions.list` lúc rảnh trả `status: "completed"`.
- Cookie bị Muse huỷ phía máy chủ (dù `hatch_sess` còn hạn): `/api/session` trả 401 — app đánh dấu
  account hết hạn và chuyển account khác ngay ở bước mở trang, chưa gửi gì.
- **30 ảnh một request (2026-10-30)**, 11 account, `concurrency = 20`, `per_account = 2`: 20 job chạy
  ngay, 29 ảnh xong trong ~2 phút 15 giây (mỗi ảnh ~40–60 giây sau khi gửi), không lần thử lại nào.
  1 ảnh Muse nhận tin (có reaction 👍, đoạn chat `running`) nhưng **~10 phút sau** agent mới trả lời,
  rồi vẫn ra ảnh đúng; job gửi cùng giây trên cùng account xong sau 67 giây.
- `chat.history` **chỉ lưu tin cuối** (`message.assistant`, `delta.presentation`), không có event nghĩ /
  gọi công cụ: lúc agent đang làm, lịch sử chỉ có tin của mình. Không dùng được "chưa có event agent"
  để kết luận đoạn chat bị kẹt — video dài cũng im nhiều phút rồi mới trả lời. App cứ chờ tới
  `poll_timeout`.

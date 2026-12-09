// Dựng gói ZIP session "đầy đủ" từ dữ liệu cookie + storage của tab Muse.
// Tách khỏi popup.js để script kiểm thử (scripts/make_test_zip.mjs) dùng lại đúng
// logic thật — không phải sao chép.

import { createZip } from './zip.js';

// Chrome dùng "no_restriction"/"lax"/"strict"/"unspecified",
// storage_state của Playwright dùng "None"/"Lax"/"Strict".
const SAME_SITE_PLAYWRIGHT = {
  no_restriction: 'None',
  lax: 'Lax',
  strict: 'Strict',
  unspecified: 'Lax'
};

function toCookieHeader(cookies) {
  return cookies.map((cookie) => `${cookie.name}=${cookie.value}`).join('; ');
}

function toStorageStateCookie(cookie) {
  return {
    name: cookie.name,
    value: cookie.value,
    domain: cookie.domain,
    path: cookie.path || '/',
    // Cookie phiên (không có hạn) Playwright ghi là -1.
    expires: cookie.session ? -1 : Math.floor(cookie.expirationDate ?? -1),
    httpOnly: cookie.httpOnly === true,
    secure: cookie.secure === true,
    sameSite: SAME_SITE_PLAYWRIGHT[cookie.sameSite] ?? 'Lax'
  };
}

function toOriginEntries(storage) {
  return Object.entries(storage ?? {}).map(([name, value]) => ({ name, value: String(value) }));
}

function jsonText(payload) {
  return JSON.stringify(payload, null, 2);
}

/**
 * Gói ZIP cho app import: mỗi file JSON một định dạng phổ biến,
 * app (session_store.load_zip_profile) quét và nhận diện tự động từng dạng.
 *
 * @param {object} input
 * @param {Array<object>} input.cookies  Kết quả chrome.cookies.getAll (đầy đủ metadata).
 * @param {{localStorage?: object, sessionStorage?: object}|null} input.storage
 * @param {string} input.origin   Ví dụ "https://muse.ai".
 * @param {string} input.domain   Root domain, ví dụ "muse.ai".
 * @param {string|null} input.account Email account đã dò được (có thể null).
 * @param {string} input.exportedAt ISO timestamp.
 * @returns {Blob} ZIP sẵn sàng tải xuống.
 */
export function buildSessionZip({
  cookies, storage, origin, domain, account, loginIdentity = null, exportedAt
}) {
  const localStorage = storage?.localStorage ?? {};
  const sessionStorage = storage?.sessionStorage ?? {};

  // 1. Chuẩn Playwright — app và Playwright đều đọc được trực tiếp.
  const storageState = {
    cookies: cookies.map(toStorageStateCookie),
    origins: [{ origin, localStorage: toOriginEntries(localStorage) }],
    // Trường mở rộng: app dùng để đặt tên account, Playwright bỏ qua.
    account: account ?? domain,
    exported_at: exportedAt
  };

  // 2. Mảng cookie thuần — dùng được cho Cookie Editor / EditThisCookie.
  const cookieList = cookies.map((cookie) => ({
    ...cookie,
    // Cookie phiên không có expirationDate — thêm -1 cho công cụ ngoài hiểu là phiên.
    expirationDate: cookie.session ? -1 : cookie.expirationDate ?? -1
  }));

  // 3. Định dạng riêng của extension — giữ nguyên mọi metadata.
  const session = {
    schema_version: 2,
    exported_at: exportedAt,
    origin,
    domain,
    account,
    login_identity: loginIdentity,
    cookie_header: toCookieHeader(cookies),
    cookies,
    localStorage,
    sessionStorage
  };

  // 4. Thông tin gói — app đọc để kiểm tra, không chứa cookie.
  const meta = {
    tool: 'Muse Session Exporter',
    schema_version: 2,
    exported_at: exportedAt,
    origin,
    domain,
    account,
    cookie_count: cookies.length,
    http_only_count: cookies.filter((cookie) => cookie.httpOnly).length,
    localStorage_keys: Object.keys(localStorage).length,
    sessionStorage_keys: Object.keys(sessionStorage).length,
    files: ['storage_state.json', 'cookies.json', 'session.json']
  };

  const readme = [
    'Gói session Muse xuất bằng extension Muse Session Exporter.',
    '',
    `Account : ${account ?? 'khong xac dinh'}`,
    `Domain  : ${domain}`,
    `Xuất lúc: ${exportedAt}`,
    `Số cookie: ${cookies.length} (${meta.http_only_count} httpOnly)`,
    '',
    'Nội dung:',
    '- storage_state.json : chuẩn Playwright (cookies + origins[].localStorage) — app import được ngay.',
    '- cookies.json       : mảng cookie thuần (Cookie Editor / EditThisCookie).',
    '- session.json       : định dạng đầy đủ của extension (kèm cookie_header, sessionStorage).',
    '- meta.json          : thông tin gói, không chứa cookie.',
    '',
    'Cách import vào app: mở panel Accounts, tải file ZIP này lên (hoặc kéo-thả).',
    '',
    'CẢNH BÁO: file chứa cookie đăng nhập thật — đừng gửi cho ai.',
    ''
  ].join('\n');

  return createZip([
    { name: 'storage_state.json', content: jsonText(storageState) },
    { name: 'cookies.json', content: jsonText(cookieList) },
    { name: 'session.json', content: jsonText(session) },
    { name: 'meta.json', content: jsonText(meta) },
    { name: 'README.txt', content: readme }
  ]);
}

/** Tên file ZIP: muse_session_<account|domain>_<timestamp>.zip */
export function sessionZipFilename(account, domain, exportedAt) {
  const safe = (value) => (value ?? 'unknown').replace(/[^a-zA-Z0-9._@-]/g, '_');
  const stamp = exportedAt.replace(/[:.]/g, '-').slice(0, 19);
  return `muse_session_${safe(account ?? domain)}_${stamp}.zip`;
}

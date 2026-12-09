/**
 * Phan tich co che xac thuc cua request bat duoc, va che gia tri nhay cam truoc khi chia se.
 * Module nay khong dung chrome.* de chay duoc o ca service worker lan popup.
 */

// Tham so chu ky dong (kieu ByteDance/Douyin). Co mat => khong replay bang HTTP thuan duoc.
export const SIGNATURE_KEYS = [
  'a_bogus', 'x-bogus', 'x_bogus', '_signature', 'signature', 'sign', '_sign', 'x-sign',
  'mstoken', 'ms_token', 'x-ms-token', 'verifyfp', 'x-argus', 'x-gorgon',
  'x-ladon', 'x-khronos', 'x-helios'
];

// Dinh danh thiet bi/phien: khong phai chu ky nhung thuong phai gui kem cho khop.
export const DEVICE_KEYS = [
  'device_id', 'deviceid', 'x-device-id', 'webid', 'web_id', 's_v_web_id',
  'install_id', 'iid', 'odin_id', 'device_platform', 'fp', 'fingerprint'
];

export const AUTH_HEADER_KEYS = [
  'authorization', 'x-auth-token', 'x-access-token', 'x-token',
  'x-session-token', 'x-tt-token', 'x-api-key'
];

export const CSRF_KEYS = [
  'x-csrf-token', 'x-xsrf-token', 'csrf-token', 'x-csrftoken'
];

export const RECOMMENDATION = {
  COOKIE_ONLY: 'Chi can header Cookie. Replay bang httpx/requests duoc — huong de nhat.',
  BEARER: 'Can them token o header Authorization (thuong nam trong localStorage). Replay van duoc.',
  SIGNED: 'Co chu ky dong. Replay HTTP thuan se bi chan — can Playwright de trang tu ky.',
  NO_AUTH: 'Khong thay dau hieu auth. Co the la endpoint public, hoac chua bat dung request.'
};

// SIGNED la rang buoc nang nhat nen dung sau cung khi tong hop nhieu request.
const VERDICT_SEVERITY = ['NO_AUTH', 'COOKIE_ONLY', 'BEARER', 'SIGNED'];

const MAX_JSON_DEPTH = 5;
const MAX_ARRAY_SAMPLE = 3;
const REDACT_KEEP_CHARS = 4;
const REDACT_MIN_LENGTH = 8;

// Header khong chua bi mat, giu nguyen de doc duoc cau truc request.
const PLAIN_HEADERS = new Set(['content-type', 'accept', 'accept-language', 'origin']);

function collectJsonKeys(node, out, depth = 0) {
  if (depth > MAX_JSON_DEPTH || node === null || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const item of node) collectJsonKeys(item, out, depth + 1);
    return;
  }
  for (const [key, value] of Object.entries(node)) {
    out.add(key.toLowerCase());
    collectJsonKeys(value, out, depth + 1);
  }
}

function parseBodyKeys(body, out) {
  if (body?.type === 'formData') {
    for (const key of Object.keys(body.data ?? {})) out.add(key.toLowerCase());
    return;
  }
  if (body?.type !== 'raw' || typeof body.data !== 'string') return;
  try {
    collectJsonKeys(JSON.parse(body.data), out);
    return;
  } catch {
    // Khong phai JSON, thu doc theo dang urlencoded.
  }
  try {
    for (const key of new URLSearchParams(body.data).keys()) out.add(key.toLowerCase());
  } catch {
    // Body dang khac (multipart, binary) — bo qua phan key.
  }
}

export function collectKeys(entry) {
  const queryKeys = new Set();
  const headerKeys = new Set();
  const bodyKeys = new Set();

  try {
    for (const key of new URL(entry.url).searchParams.keys()) queryKeys.add(key.toLowerCase());
  } catch {
    // URL khong parse duoc — bo qua phan query.
  }

  for (const name of Object.keys(entry.headers ?? {})) headerKeys.add(name.toLowerCase());
  parseBodyKeys(entry.body, bodyKeys);

  return { queryKeys, headerKeys, bodyKeys };
}

export function analyzeRequest(entry) {
  const { queryKeys, headerKeys, bodyKeys } = collectKeys(entry);
  const allKeys = new Set([...queryKeys, ...headerKeys, ...bodyKeys]);

  const signature = SIGNATURE_KEYS.filter((key) => allKeys.has(key));
  const device = DEVICE_KEYS.filter((key) => allKeys.has(key));
  const auth = AUTH_HEADER_KEYS.filter((key) => headerKeys.has(key));
  const csrf = CSRF_KEYS.filter((key) => headerKeys.has(key));
  const hasCookie = headerKeys.has('cookie');

  let verdict = 'NO_AUTH';
  if (signature.length > 0) verdict = 'SIGNED';
  else if (auth.length > 0) verdict = 'BEARER';
  else if (hasCookie) verdict = 'COOKIE_ONLY';

  return {
    verdict,
    recommendation: RECOMMENDATION[verdict],
    signature,
    device,
    auth,
    csrf,
    hasCookie
  };
}

export function summarize(entries) {
  let worst = null;
  for (const entry of entries) {
    const verdict = entry.analysis?.verdict;
    if (!verdict) continue;
    if (worst === null || VERDICT_SEVERITY.indexOf(verdict) > VERDICT_SEVERITY.indexOf(worst)) {
      worst = verdict;
    }
  }
  return worst;
}

export function redactString(value) {
  if (typeof value !== 'string') return value;
  if (value.length === 0) return '';
  if (value.length < REDACT_MIN_LENGTH) return `<len:${value.length}>`;
  return `${value.slice(0, REDACT_KEEP_CHARS)}...<len:${value.length}>`;
}

function redactUrl(raw) {
  try {
    const url = new URL(raw);
    const params = [...url.searchParams.entries()]
      .map(([key, value]) => `${key}=${redactString(value)}`);
    const query = params.length > 0 ? `?${params.join('&')}` : '';
    return `${url.origin}${url.pathname}${query}`;
  } catch {
    return '<invalid-url>';
  }
}

// Giu nguyen so va boolean de nhin ra kieu du lieu; chuoi thi che.
function redactJson(node, depth = 0) {
  if (depth > MAX_JSON_DEPTH) return '<deep>';
  if (Array.isArray(node)) return node.slice(0, MAX_ARRAY_SAMPLE).map((item) => redactJson(item, depth + 1));
  if (node !== null && typeof node === 'object') {
    const out = {};
    for (const [key, value] of Object.entries(node)) out[key] = redactJson(value, depth + 1);
    return out;
  }
  if (typeof node === 'string') return redactString(node);
  return node;
}

function redactBody(body) {
  if (!body) return null;
  if (body.type === 'formData') {
    const out = {};
    for (const [key, value] of Object.entries(body.data ?? {})) out[key] = redactJson(value);
    return { type: 'formData', data: out };
  }
  if (body.type !== 'raw' || typeof body.data !== 'string') return { type: body.type, data: '<binary>' };
  try {
    return { type: 'json', data: redactJson(JSON.parse(body.data)) };
  } catch {
    return { type: 'raw', data: redactString(body.data) };
  }
}

export function redactEntry(entry) {
  const headers = {};
  for (const [name, value] of Object.entries(entry.headers ?? {})) {
    headers[name] = PLAIN_HEADERS.has(name.toLowerCase()) ? value : redactString(value);
  }
  return {
    at: entry.at,
    method: entry.method,
    url: redactUrl(entry.url),
    headers,
    body: redactBody(entry.body),
    analysis: entry.analysis
  };
}

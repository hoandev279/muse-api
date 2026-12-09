import { analyzeRequest } from './lib/analyze.js';
import { STATE_KEY, STORE_KEY } from './lib/constants.js';
import { isMuseRequest } from './lib/scope.js';

const MAX_STORED = 60;
const STATIC_ASSET_RE = /\.(png|jpe?g|gif|webp|svg|css|js|mjs|woff2?|ttf|eot|ico|mp3|mp4|m4s|m3u8|ts)(\?|$)/i;

// onBeforeRequest co body nhung khong co header; onBeforeSendHeaders thi nguoc lai.
// Ghep hai su kien lai theo requestId.
const pendingBodies = new Map();

// chrome.storage khong atomic — noi tiep cac lan ghi de tranh mat ban ghi khi nhieu request ve cung luc.
let writeChain = Promise.resolve();

function enqueueWrite(task) {
  writeChain = writeChain.then(task).catch((error) => console.error('[muse-exporter]', error));
  return writeChain;
}

function decodeRequestBody(requestBody) {
  if (!requestBody) return null;
  if (requestBody.formData) return { type: 'formData', data: requestBody.formData };
  if (!Array.isArray(requestBody.raw) || requestBody.raw.length === 0) return null;

  const decoder = new TextDecoder('utf-8');
  try {
    const text = requestBody.raw
      .map((part) => (part.bytes ? decoder.decode(part.bytes) : ''))
      .join('');
    return text ? { type: 'raw', data: text } : null;
  } catch {
    return { type: 'raw', data: '<undecodable>' };
  }
}

function headersToObject(requestHeaders) {
  const out = {};
  for (const header of requestHeaders ?? []) out[header.name] = header.value ?? '';
  return out;
}

async function isCaptureEnabled() {
  const stored = await chrome.storage.local.get(STATE_KEY);
  return stored[STATE_KEY] === true;
}

async function updateBadge(count) {
  await chrome.action.setBadgeBackgroundColor({ color: '#2563eb' });
  await chrome.action.setBadgeText({ text: count > 0 ? String(count) : '' });
}

function isInteresting(details) {
  return isMuseRequest(details) && !STATIC_ASSET_RE.test(details.url);
}

async function storeEntry(details) {
  const body = pendingBodies.get(details.requestId) ?? null;
  pendingBodies.delete(details.requestId);

  const entry = {
    at: new Date(details.timeStamp).toISOString(),
    method: details.method,
    url: details.url,
    headers: headersToObject(details.requestHeaders),
    body
  };
  entry.analysis = analyzeRequest(entry);

  const stored = await chrome.storage.local.get(STORE_KEY);
  const list = stored[STORE_KEY] ?? [];
  list.push(entry);
  while (list.length > MAX_STORED) list.shift();

  await chrome.storage.local.set({ [STORE_KEY]: list });
  await updateBadge(list.length);
}

chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    if (!isInteresting(details)) return;
    const body = decodeRequestBody(details.requestBody);
    if (body) pendingBodies.set(details.requestId, body);
  },
  { urls: ['<all_urls>'] },
  ['requestBody']
);

// 'extraHeaders' bat buoc de doc duoc header Cookie.
chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (!isInteresting(details)) return;
    enqueueWrite(async () => {
      if (!(await isCaptureEnabled())) {
        pendingBodies.delete(details.requestId);
        return;
      }
      await storeEntry(details);
    });
  },
  { urls: ['<all_urls>'] },
  ['requestHeaders', 'extraHeaders']
);

chrome.webRequest.onErrorOccurred.addListener(
  (details) => pendingBodies.delete(details.requestId),
  { urls: ['<all_urls>'] }
);

chrome.runtime.onStartup.addListener(() => {
  enqueueWrite(async () => {
    const stored = await chrome.storage.local.get(STORE_KEY);
    await updateBadge((stored[STORE_KEY] ?? []).length);
  });
});

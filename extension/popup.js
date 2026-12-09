import { redactEntry, summarize, RECOMMENDATION } from './lib/analyze.js';
import { accountFingerprint, detectAccount } from './lib/account.js';
import { STATE_KEY, STORE_KEY } from './lib/constants.js';
import { buildSessionZip, sessionZipFilename } from './lib/session_zip.js';
import { isMuseUrl } from './lib/scope.js';

const TWO_LEVEL_TLDS = new Set(['com.vn', 'net.vn', 'org.vn', 'co.uk', 'com.au', 'co.jp', 'com.br']);

const VERDICT_STYLE = {
  COOKIE_ONLY: 'ok',
  BEARER: 'warn',
  SIGNED: 'danger',
  NO_AUTH: 'unknown'
};

const els = {
  origin: document.getElementById('origin'),
  account: document.getElementById('account'),
  cookieCount: document.getElementById('cookieCount'),
  btnExport: document.getElementById('btnExport'),
  captureToggle: document.getElementById('captureToggle'),
  capturedCount: document.getElementById('capturedCount'),
  verdict: document.getElementById('verdict'),
  verdictHint: document.getElementById('verdictHint'),
  btnExportSafe: document.getElementById('btnExportSafe'),
  btnExportRaw: document.getElementById('btnExportRaw'),
  btnClear: document.getElementById('btnClear'),
  btnGrantAll: document.getElementById('btnGrantAll'),
  status: document.getElementById('status')
};

let activeTab = null;

function setStatus(message) {
  els.status.textContent = message;
}

function rootDomain(hostname) {
  const parts = hostname.split('.');
  if (parts.length <= 2) return hostname;
  const lastTwo = parts.slice(-2).join('.');
  return TWO_LEVEL_TLDS.has(lastTwo) ? parts.slice(-3).join('.') : lastTwo;
}

function timestamp() {
  return new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
}

function downloadBlob(filename, blob) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

async function getActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab ?? null;
}

async function readPageStorage(tabId) {
  try {
    const [injection] = await chrome.scripting.executeScript({
      target: { tabId },
      func: () => {
        const dump = (store) => {
          const out = {};
          try {
            for (let i = 0; i < store.length; i += 1) {
              const key = store.key(i);
              if (key !== null) out[key] = store.getItem(key);
            }
          } catch {
            // Storage bi chan (vd: cookie bi tat) — tra ve rong.
          }
          return out;
        };
        return {
          localStorage: dump(window.localStorage),
          sessionStorage: dump(window.sessionStorage),
          text: (document.body?.innerText ?? '').slice(0, 4000)
        };
      }
    });
    return injection?.result ?? null;
  } catch {
    return null;
  }
}

function toCookieHeader(cookies) {
  return cookies.map((cookie) => `${cookie.name}=${cookie.value}`).join('; ');
}

async function exportSession() {
  if (!activeTab || !isMuseUrl(activeTab.url)) {
    setStatus('Chi xuat session tren tab muse.ai.');
    return;
  }
  setStatus('Dang goi ZIP...');

  const { hostname, origin } = new URL(activeTab.url);
  const domain = rootDomain(hostname);
  const cookies = await chrome.cookies.getAll({ domain });
  if (cookies.length === 0) {
    setStatus('Khong co cookie nao — hay dang nhap Muse truoc.');
    return;
  }
  const storage = await readPageStorage(activeTab.id);
  const loginIdentity = detectAccount(storage);
  const account = await accountFingerprint(cookies);
  const exportedAt = new Date().toISOString();

  const zip = buildSessionZip({
    cookies, storage, origin, domain, account, loginIdentity, exportedAt
  });
  downloadBlob(sessionZipFilename(account, domain, exportedAt), zip);

  setStatus(
    `Da xuat ${cookies.length} cookie${loginIdentity ? ` cua ${loginIdentity}` : ''} vao ZIP.`
  );
}

async function loadSessionInfo() {
  activeTab = await getActiveTab();
  if (!activeTab?.url || !isMuseUrl(activeTab.url)) {
    els.origin.textContent = 'Mo tab Muse da dang nhap truoc da';
    els.btnExport.disabled = true;
    return;
  }

  const { hostname, origin } = new URL(activeTab.url);
  els.origin.textContent = origin;

  const cookies = await chrome.cookies.getAll({ domain: rootDomain(hostname) });
  els.cookieCount.textContent = `${cookies.length} (${cookies.filter((c) => c.httpOnly).length} httpOnly)`;

  const storage = await readPageStorage(activeTab.id);
  const displayAccount = detectAccount(storage);
  const account = await accountFingerprint(cookies);
  els.account.textContent = [displayAccount, account].filter(Boolean).join(' • ') || 'chua phat hien';
}

async function getCaptured() {
  const stored = await chrome.storage.local.get(STORE_KEY);
  return stored[STORE_KEY] ?? [];
}

function renderVerdict(entries) {
  els.capturedCount.textContent = String(entries.length);
  const verdict = summarize(entries);

  if (verdict === null) {
    els.verdict.textContent = 'Chua co du lieu';
    els.verdict.className = 'verdict unknown';
    els.verdictHint.textContent = 'Bat cong tac, bam "Tao video" tren Muse mot lan, roi quay lai day.';
    return;
  }

  els.verdict.textContent = verdict;
  els.verdict.className = `verdict ${VERDICT_STYLE[verdict]}`;
  els.verdictHint.textContent = RECOMMENDATION[verdict];
}

async function refreshCapture() {
  const stored = await chrome.storage.local.get(STATE_KEY);
  els.captureToggle.checked = stored[STATE_KEY] === true;
  renderVerdict(await getCaptured());
}

async function exportCaptured({ redacted }) {
  const entries = await getCaptured();
  if (entries.length === 0) {
    setStatus('Chua bat duoc request nao.');
    return;
  }

  const payload = {
    schema_version: 1,
    exported_at: new Date().toISOString(),
    redacted,
    verdict: summarize(entries),
    request_count: entries.length,
    requests: redacted ? entries.map(redactEntry) : entries
  };

  const suffix = redacted ? 'safe' : 'raw';
  downloadBlob(
    `muse_requests_${suffix}_${timestamp()}.json`,
    new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
  );
  setStatus(`Da xuat ${entries.length} request (${suffix}).`);
}

els.btnExport.addEventListener('click', () => void exportSession());

els.captureToggle.addEventListener('change', async () => {
  await chrome.storage.local.set({ [STATE_KEY]: els.captureToggle.checked });
  setStatus(els.captureToggle.checked ? 'Dang bat request...' : 'Da tam dung.');
});

els.btnExportSafe.addEventListener('click', () => void exportCaptured({ redacted: true }));
els.btnExportRaw.addEventListener('click', () => void exportCaptured({ redacted: false }));

els.btnClear.addEventListener('click', async () => {
  await chrome.storage.local.set({ [STORE_KEY]: [] });
  await chrome.action.setBadgeText({ text: '' });
  renderVerdict([]);
  setStatus('Da xoa.');
});

els.btnGrantAll.addEventListener('click', async () => {
  const granted = await chrome.permissions.request({ origins: ['<all_urls>'] });
  setStatus(granted ? 'Da cho phep. Tai lai trang Muse.' : 'Bi tu choi.');
});

void loadSessionInfo();
void refreshCapture();

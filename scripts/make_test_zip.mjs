// Chạy: node scripts/make_test_zip.mjs
// Dựng ZIP session mẫu bằng ĐÚNG logic của extension (lib/session_zip.js) rồi ghi
// ra output/ — dùng để kiểm chứng app import được (muse.session_store.load_session).
import { mkdirSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { buildSessionZip, sessionZipFilename } from '../extension/lib/session_zip.js';

const workspace = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

// Dữ liệu mẫu giống chrome.cookies.getAll + storage của một tab Muse đăng nhập.
const cookies = [
  {
    name: 'sessionid',
    value: 'abc123-real-value',
    domain: '.muse.ai',
    path: '/',
    secure: true,
    httpOnly: true,
    sameSite: 'no_restriction',
    session: false,
    expirationDate: 1790000000.123,
    hostOnly: false,
    storeId: '0'
  },
  {
    name: 'csrf_token',
    value: 'tok-456',
    domain: 'muse.ai',
    path: '/',
    secure: true,
    httpOnly: false,
    sameSite: 'lax',
    session: true,
    hostOnly: true,
    storeId: '0'
  }
];

const storage = {
  localStorage: {
    'user/email': 'biendv@b-media.vn',
    'user/settings': '{"theme":"dark"}'
  },
  sessionStorage: {
    'nav/state': 'video-editor'
  }
};

const exportedAt = new Date().toISOString();
const blob = buildSessionZip({
  cookies,
  storage,
  origin: 'https://muse.ai',
  domain: 'muse.ai',
  account: 'biendv@b-media.vn',
  exportedAt
});

const bytes = Buffer.from(await blob.arrayBuffer());
const outDir = path.join(workspace, 'output');
mkdirSync(outDir, { recursive: true });
const outPath = path.join(outDir, sessionZipFilename('biendv@b-media.vn', 'muse.ai', exportedAt));
writeFileSync(outPath, bytes);

console.log(`OK ${outPath} (${bytes.length} bytes)`);

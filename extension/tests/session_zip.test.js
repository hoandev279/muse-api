import test from 'node:test';
import assert from 'node:assert/strict';

import { buildSessionZip } from '../lib/session_zip.js';


test('session ZIP carries login identity separately from stable account id', async () => {
  const zip = buildSessionZip({
    cookies: [{ name: 'uid_tt', value: 'secret', domain: '.muse.ai', path: '/' }],
    storage: { localStorage: {}, sessionStorage: {} },
    origin: 'https://muse.ai',
    domain: 'muse.ai',
    account: 'muse-account-abc123',
    loginIdentity: 'creator@gmail.com',
    exportedAt: '2026-09-02T00:00:00.000Z',
  });

  // The extension intentionally writes STORE ZIP entries, so their JSON text is
  // directly inspectable without adding a ZIP dependency to the extension tests.
  const raw = new TextDecoder().decode(await zip.arrayBuffer());

  assert.match(raw, /"account": "muse-account-abc123"/);
  assert.match(raw, /"login_identity": "creator@gmail.com"/);
  assert.equal(raw.match(/creator@gmail\.com/g)?.length, 1);
});

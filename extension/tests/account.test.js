import test from 'node:test';
import assert from 'node:assert/strict';

import { accountFingerprint, detectAccount } from '../lib/account.js';

test('uses a real visible email but ignores Muse service addresses', () => {
  assert.equal(
    detectAccount({ text: 'Signed in as creator.two@gmail.com\nprivacy@mail.muse.ai' }),
    'creator.two@gmail.com',
  );
  assert.equal(
    detectAccount({
      text: 'Settings',
      localStorage: {
        'text.locale.web.vi': 'privacy@mail.muse.ai notify@facebook.com',
      },
    }),
    null,
  );
});

test('reads email only from account-related storage keys', () => {
  assert.equal(
    detectAccount({
      text: 'Settings',
      localStorage: {
        profile: JSON.stringify({ email: 'real.user@gmail.com' }),
        'text.locale.web.vi': 'unrelated.person@gmail.com',
      },
    }),
    'real.user@gmail.com',
  );
});

test('does not mistake an email in chat text for the signed-in account', () => {
  assert.equal(
    detectAccount({ text: 'Write a video about customer@example.net', localStorage: {} }),
    null,
  );
});

test('prefers structured account storage over unrelated visible text', () => {
  assert.equal(
    detectAccount({
      text: 'Conversation with customer@example.net',
      localStorage: { profile: '{"email":"owner@gmail.com"}' },
    }),
    'owner@gmail.com',
  );
});

test('fingerprint is stable for one auth identity and distinct for another', async () => {
  const first = await accountFingerprint([
    { name: 'hatch_native_auth_device', value: 'uid-account-a' },
    { name: 'csrf', value: 'rotating-one' },
  ]);
  const sameAccount = await accountFingerprint([
    { name: 'hatch_native_auth_device', value: 'uid-account-a' },
    { name: 'csrf', value: 'rotating-two' },
  ]);
  const otherAccount = await accountFingerprint([
    { name: 'hatch_native_auth_device', value: 'uid-account-b' },
    { name: 'csrf', value: 'rotating-one' },
  ]);

  assert.equal(first, sameAccount);
  assert.notEqual(first, otherAccount);
  assert.match(first, /^muse-account-[a-f0-9]{12}$/);
});

test('cookies without a Muse account cookie get a session fingerprint', async () => {
  const id = await accountFingerprint([{ name: 'wd', value: '1440x1000' }]);
  assert.match(id, /^muse-session-[a-f0-9]{12}$/);
});

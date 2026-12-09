import test from 'node:test';
import assert from 'node:assert/strict';

import { isMuseHostname, isMuseRequest, isMuseUrl } from '../lib/scope.js';

test('accepts only muse.ai and its real subdomains', () => {
  assert.equal(isMuseHostname('muse.ai'), true);
  assert.equal(isMuseHostname('AUTH.MUSE.AI.'), true);
  assert.equal(isMuseHostname('api.muse.ai'), true);
  assert.equal(isMuseHostname('muse.ai.evil.example'), false);
  assert.equal(isMuseHostname('notmuse.ai'), false);
});

test('rejects malformed and deceptive URLs', () => {
  assert.equal(isMuseUrl('https://muse.ai/chat'), true);
  assert.equal(isMuseUrl('https://muse.ai.evil.example/?next=https://muse.ai'), false);
  assert.equal(isMuseUrl('javascript:https://muse.ai'), false);
  assert.equal(isMuseUrl('not a url'), false);
});

test('captures cross-domain APIs only when initiated from Muse', () => {
  assert.equal(isMuseRequest({
    type: 'xmlhttprequest',
    url: 'https://video-api.example/jobs',
    initiator: 'https://muse.ai',
  }), true);
  assert.equal(isMuseRequest({
    type: 'xmlhttprequest',
    url: 'https://video-api.example/jobs',
    initiator: 'https://mail.example',
  }), false);
  assert.equal(isMuseRequest({
    type: 'image',
    url: 'https://muse.ai/image.png',
    initiator: 'https://muse.ai',
  }), false);
});

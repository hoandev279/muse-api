const EMAIL_RE = /[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/g;
const ACCOUNT_CONTEXT_RE = /(?:signed\s+in|logged\s+in|account|email|profile|tài\s+khoản|đăng\s+nhập)/i;
const ACCOUNT_STORAGE_KEY_RE = /(?:^|[._:-])(account|auth|email|profile|user)(?:$|[._:-])/i;
const TRANSLATION_STORAGE_KEY_RE = /^(?:text|i18n|locale|translation)[._:-]/i;
// Cookie Muse: hatch_native_auth_device / datr gắn với trình duyệt đã đăng nhập (không đổi
// khi phiên hatch_sess được gia hạn) — giữ khớp ACCOUNT_ID_COOKIE_NAMES bên Python.
const ACCOUNT_ID_COOKIE_NAMES = ['hatch_native_auth_device', 'datr', 'hatch_sess'];

const IGNORED_EMAIL_DOMAINS = [
  'example.com', 'sentry.io', 'w3.org', 'schema.org',
  'googleapis.com', 'gstatic.com', 'jsdelivr.net',
  'muse.ai', 'meta.com', 'facebook.com',
];

function ignoredEmail(email) {
  const domain = email.split('@')[1] ?? '';
  return IGNORED_EMAIL_DOMAINS.some(
    (ignored) => domain === ignored || domain.endsWith(`.${ignored}`),
  );
}

function mostFrequent(matches) {
  const counts = new Map();
  for (const value of matches) {
    const normalized = value.toLowerCase();
    counts.set(normalized, (counts.get(normalized) ?? 0) + 1);
  }
  if (counts.size === 0) return null;
  return [...counts.entries()].sort((a, b) => b[1] - a[1])[0][0];
}

function emailsFrom(text) {
  return [...String(text ?? '').matchAll(EMAIL_RE)]
    .map((match) => match[0].toLowerCase())
    .filter((email) => !ignoredEmail(email));
}

function contextualEmails(text) {
  const source = String(text ?? '');
  return [...source.matchAll(EMAIL_RE)]
    .filter((match) => {
      const start = match.index ?? 0;
      return ACCOUNT_CONTEXT_RE.test(source.slice(Math.max(0, start - 80), start));
    })
    .map((match) => match[0].toLowerCase())
    .filter((email) => !ignoredEmail(email));
}

/**
 * Detect a stable account identity without mistaking Muse's translation/support
 * strings for the signed-in user.
 */
export function detectAccount(storage) {
  if (!storage) return null;

  const visibleText = storage.text ?? '';

  const trustedStorageValues = [];
  for (const store of [storage.localStorage, storage.sessionStorage]) {
    for (const [key, value] of Object.entries(store ?? {})) {
      if (TRANSLATION_STORAGE_KEY_RE.test(key)) continue;
      if (ACCOUNT_STORAGE_KEY_RE.test(key)) trustedStorageValues.push(value);
    }
  }
  const trustedEmail = mostFrequent(emailsFrom(trustedStorageValues.join('\n')));
  if (trustedEmail) return trustedEmail;

  return mostFrequent(contextualEmails(visibleText));
}

/** Build a stable, non-secret identifier from the account-scoped auth cookie. */
export async function accountFingerprint(cookies) {
  if (!Array.isArray(cookies) || cookies.length === 0) return null;
  const byName = new Map(cookies.map((cookie) => [cookie.name, cookie.value ?? '']));
  const selectedName = ACCOUNT_ID_COOKIE_NAMES.find((name) => byName.get(name));
  const selected = selectedName
    ? [[selectedName, byName.get(selectedName)]]
    : [...byName.entries()].sort(([left], [right]) => left.localeCompare(right));
  const source = selected.map(([name, value]) => `${name}\0${value}\0`).join('');
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(source));
  const hex = [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('');
  return `${selectedName ? 'muse-account' : 'muse-session'}-${hex.slice(0, 12)}`;
}

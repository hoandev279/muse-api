export function isMuseHostname(hostname) {
  const normalized = String(hostname ?? '').toLowerCase().replace(/\.$/, '');
  return normalized === 'muse.ai' || normalized.endsWith('.muse.ai');
}

export function isMuseUrl(value) {
  if (typeof value !== 'string' || value.length === 0) return false;
  try {
    const url = new URL(value);
    return (url.protocol === 'https:' || url.protocol === 'http:') && isMuseHostname(url.hostname);
  } catch {
    return false;
  }
}

export function isMuseRequest(details) {
  if (details?.type !== 'xmlhttprequest') return false;
  return [details.url, details.initiator, details.documentUrl].some(isMuseUrl);
}

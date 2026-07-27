export const CLOUD_API_URL_PREFIX = 'https://';

export function cloudApiHostValue(rawUrl?: string | null) {
  return String(rawUrl || '')
    .trim()
    .replace(/^https?:\/\//i, '')
    .replace(/\/.*$/, '');
}

function isLocalDevelopmentHost(rawHost: string) {
  const host = rawHost.replace(/^\[|\]$/g, '').toLowerCase();
  if (host === 'localhost' || host === '::1') return true;
  const ipv4Parts = host.split('.');
  return ipv4Parts.length === 4
    && ipv4Parts[0] === '127'
    && ipv4Parts.every((part) => /^\d{1,3}$/.test(part) && Number(part) <= 255);
}

function isIpv4Literal(rawHost: string) {
  const ipv4Parts = rawHost.split('.');
  return ipv4Parts.length === 4
    && ipv4Parts.every((part) => /^\d{1,3}$/.test(part) && Number(part) <= 255);
}

function normalizedSafeBasePath(rawPath: string) {
  if (!rawPath || rawPath === '/') return '';
  if (rawPath.includes('//')) return '';
  const segments = rawPath.split('/').filter(Boolean);
  for (const segment of segments) {
    let decoded = '';
    try {
      decoded = decodeURIComponent(segment);
    } catch {
      return '';
    }
    if (
      decoded === '.'
      || decoded === '..'
      || decoded.includes('/')
      || decoded.includes('\\')
      || decoded.includes('%')
      || /[\s\u0000-\u001f\u007f]/u.test(decoded)
    ) {
      return '';
    }
  }
  return rawPath.replace(/\/+$/, '');
}

function normalizedHttpBaseUrl(rawUrl: string) {
  try {
    const parsed = new URL(rawUrl);
    if (
      (parsed.protocol !== 'http:' && parsed.protocol !== 'https:')
      || parsed.username
      || parsed.password
      || !parsed.hostname
      || rawUrl.includes('?')
      || rawUrl.includes('#')
    ) {
      return '';
    }
    const authorityOffset = rawUrl.indexOf('://') + 3;
    const pathOffset = rawUrl.indexOf('/', authorityOffset);
    const rawPath = pathOffset >= 0 ? rawUrl.slice(pathOffset) : '';
    const safePath = normalizedSafeBasePath(rawPath);
    if (rawPath && rawPath !== '/' && !safePath) return '';
    return `${parsed.origin}${safePath}`;
  } catch {
    return '';
  }
}

export function cloudApiUrlFromHost(
  rawHost?: string | null,
  options: { allowInsecurePublicHttpForTests?: boolean } = {},
) {
  const rawInput = String(rawHost || '');
  if (/[\u0000-\u0020\u007f]/.test(rawInput) || rawInput.includes('@') || rawInput.includes('\\')) {
    return '';
  }
  const rawValue = rawInput.trim();
  if (/^https?:\/\//i.test(rawValue)) {
    const baseUrl = normalizedHttpBaseUrl(rawValue);
    if (!baseUrl) return '';
    const parsed = new URL(baseUrl);
    // The isolated lab deliberately supports a legacy HTTP cloud endpoint by
    // IP. A pasted/defaulted https://IP reaches that server but fails TLS
    // hostname verification before login. Keep this downgrade behind the
    // explicit test capability and limited to IPv4 literals; named hosts and
    // every production build continue to use the caller's HTTPS URL.
    if (
      parsed.protocol === 'https:'
      && isIpv4Literal(parsed.hostname)
      && options.allowInsecurePublicHttpForTests
    ) {
      return normalizedHttpBaseUrl(`http://${parsed.host}${parsed.pathname}`);
    }
    if (
      parsed.protocol === 'http:'
      && !isLocalDevelopmentHost(parsed.hostname)
      && !options.allowInsecurePublicHttpForTests
    ) return '';
    return baseUrl;
  }
  const hasUnsupportedScheme = /^[a-z][a-z\d+.-]*:/i.test(rawValue)
    && !/^(?:localhost|(?:\d{1,3}\.){3}\d{1,3}|(?:[a-z\d-]+\.)+[a-z\d-]+):\d+(?:[/?#]|$)/i.test(rawValue);
  if (hasUnsupportedScheme) return '';
  if (!rawValue) return '';
  const httpsBaseUrl = normalizedHttpBaseUrl(`${CLOUD_API_URL_PREFIX}${rawValue}`);
  if (!httpsBaseUrl) return '';
  const parsed = new URL(httpsBaseUrl);
  const scheme = (
    isLocalDevelopmentHost(parsed.hostname)
    || options.allowInsecurePublicHttpForTests
  )
    ? 'http://'
    : CLOUD_API_URL_PREFIX;
  return normalizedHttpBaseUrl(`${scheme}${rawValue}`);
}

export function hasInvalidCloudApiUrlInput(
  rawUrl?: string | null,
  options: { allowInsecurePublicHttpForTests?: boolean } = {},
) {
  const value = String(rawUrl || '');
  return Boolean(value.trim()) && !cloudApiUrlFromHost(value, options);
}

import http from 'node:http';
import https from 'node:https';

export function buildCloudBackendHealthUrl(rawBaseUrl: string): URL {
  const target = new URL(rawBaseUrl);
  if (target.protocol !== 'http:' && target.protocol !== 'https:') {
    throw new Error(`unsupported_cloud_backend_protocol:${target.protocol}`);
  }
  if (target.username || target.password || target.search || target.hash) {
    throw new Error('invalid_cloud_backend_health_url');
  }

  const basePath = target.pathname.replace(/\/+$/, '');
  target.pathname = `${basePath}/health`;
  return target;
}

export function cloudBackendHealthRequestGetter(target: URL): typeof http.get {
  if (target.protocol === 'http:') return http.get;
  if (target.protocol === 'https:') return https.get;
  throw new Error(`unsupported_cloud_backend_protocol:${target.protocol}`);
}

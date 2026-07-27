#!/usr/bin/env node

import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { verifyLabBuildIdentity } from './lab-build-identity.mjs';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(scriptDir, '..');
const rendererRoot = path.join(projectRoot, 'dist', 'renderer');
const expectedReceiptDigest = String(process.env.YIYU_LAB_BUILD_RECEIPT_DIGEST || '').trim();
const port = Number(String(process.env.YIYU_RENDERER_PORT || '').trim());

function fail(message) {
  console.error(`[isolated-lab-renderer] ${message}`);
  process.exit(1);
}

if (!expectedReceiptDigest) fail('缺少已冻结的构建身份编号');
if (!Number.isInteger(port) || port < 1024 || port > 65535) fail('前台端口无效');
try {
  verifyLabBuildIdentity(projectRoot, { expectedReceiptDigest });
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}

const contentTypes = new Map([
  ['.css', 'text/css; charset=utf-8'],
  ['.html', 'text/html; charset=utf-8'],
  ['.ico', 'image/x-icon'],
  ['.jpeg', 'image/jpeg'],
  ['.jpg', 'image/jpeg'],
  ['.js', 'text/javascript; charset=utf-8'],
  ['.json', 'application/json; charset=utf-8'],
  ['.png', 'image/png'],
  ['.svg', 'image/svg+xml'],
  ['.webp', 'image/webp'],
  ['.woff', 'font/woff'],
  ['.woff2', 'font/woff2'],
]);

function resolveRequestPath(rawUrl) {
  let pathname;
  try {
    pathname = decodeURIComponent(new URL(rawUrl || '/', 'http://127.0.0.1').pathname);
  } catch {
    return null;
  }
  const relativePath = pathname === '/' ? 'index.html' : pathname.replace(/^\/+/, '');
  const targetPath = path.resolve(rendererRoot, relativePath);
  if (targetPath !== rendererRoot && !targetPath.startsWith(`${rendererRoot}${path.sep}`)) return null;
  return targetPath;
}

const server = http.createServer((request, response) => {
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    response.writeHead(405, { Allow: 'GET, HEAD' });
    response.end();
    return;
  }
  const requestedPath = resolveRequestPath(request.url);
  const candidatePath = requestedPath && fs.existsSync(requestedPath)
    ? requestedPath
    : path.join(rendererRoot, 'index.html');
  let stat;
  try {
    stat = fs.lstatSync(candidatePath);
  } catch {
    response.writeHead(404);
    response.end();
    return;
  }
  if (!stat.isFile() || stat.isSymbolicLink()) {
    response.writeHead(404);
    response.end();
    return;
  }
  response.writeHead(200, {
    'Cache-Control': 'no-store',
    'Content-Length': stat.size,
    'Content-Type': contentTypes.get(path.extname(candidatePath).toLowerCase()) || 'application/octet-stream',
    'X-Content-Type-Options': 'nosniff',
  });
  if (request.method === 'HEAD') {
    response.end();
    return;
  }
  fs.createReadStream(candidatePath).pipe(response);
});

server.on('error', (error) => fail(`前台静态服务启动失败：${error.message}`));
server.listen(port, '127.0.0.1', () => {
  console.log(`[isolated-lab-renderer] signed static renderer listening on 127.0.0.1:${port}`);
});

const identityMonitor = setInterval(() => {
  try {
    verifyLabBuildIdentity(projectRoot, { expectedReceiptDigest });
  } catch (error) {
    console.error(`[isolated-lab-renderer] 构建身份漂移，立即关闭前台：${error instanceof Error ? error.message : String(error)}`);
    server.close(() => process.exit(1));
  }
}, 1_000);

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.once(signal, () => {
    clearInterval(identityMonitor);
    server.close(() => process.exit(0));
  });
}

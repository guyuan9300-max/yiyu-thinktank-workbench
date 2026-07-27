import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { resolve } from 'node:path';

const rawRendererPort = String(process.env.YIYU_RENDERER_PORT || '').trim();
const rendererPort = rawRendererPort ? Number(rawRendererPort) : 4173;
const rendererBackendProxyTarget = String(
  process.env.YIYU_RENDERER_BACKEND_PROXY_TARGET || '',
).trim();
if (!Number.isInteger(rendererPort) || rendererPort < 1024 || rendererPort > 65535) {
  throw new Error('YIYU_RENDERER_PORT 必须是 1024 到 65535 之间的整数');
}
if (
  rendererBackendProxyTarget
  && !/^http:\/\/(127\.0\.0\.1|localhost):\d+$/.test(rendererBackendProxyTarget)
) {
  throw new Error('YIYU_RENDERER_BACKEND_PROXY_TARGET 只能指向本机 HTTP 端口');
}
if (process.env.YIYU_LAB_MODE === '1') {
  if (!rawRendererPort) {
    throw new Error('隔离实验室必须显式设置 YIYU_RENDERER_PORT');
  }
  if (new Set([4173, 4174, 47829, 47830, 47831, 47832]).has(rendererPort)) {
    throw new Error(`YIYU_RENDERER_PORT=${rendererPort} 属于共享 DEV 禁用端口`);
  }
}

export default defineConfig({
  base: './',
  plugins: [react()],
  build: {
    outDir: 'dist/renderer',
    emptyOutDir: true,
    rollupOptions: {
      input: {
        main: resolve(__dirname, 'index.html'),
      },
    },
  },
  server: {
    host: '127.0.0.1',
    port: rendererPort,
    strictPort: true,
    hmr: process.env.VITE_NO_HMR === '1' ? false : undefined,
    // Browser-preview tests can opt into a same-origin bridge when the
    // automation browser is allowed to reach the renderer port but not a
    // second localhost port. Installed/Electron builds never use this server.
    proxy: rendererBackendProxyTarget
      ? {
          '/api': {
            target: rendererBackendProxyTarget,
            changeOrigin: false,
          },
        }
      : undefined,
  }
});

import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

import { SystemStatusPanel } from './SystemStatusPanel';

test('本机模型实测可用时不被组织配置同步失败误报为未就绪', () => {
  const markup = renderToStaticMarkup(
    <SystemStatusPanel
      health={{
        ai: {
          provider: 'openai_compatible',
          providerLabel: '豆包火山方舟',
          model: 'doubao-seed-2-0-pro-260215',
          ready: true,
          detail: '凭证已配置',
        },
      } as never}
      aiRuntimeStatus={{
        state: 'not_ready',
        source: 'organization_direct',
        sandboxId: 'sandbox-a',
        organizationId: 'org-a',
        provider: 'openai_compatible',
        providerLabel: '豆包火山方舟',
        model: 'doubao-seed-2-0-pro-260215',
        configVersion: 'v1',
        lastError: '当前组织尚未建立有效登录会话。',
        usingCachedConfig: false,
      }}
      aiSyncing={false}
      backendOnline
      collapsed={false}
      canSyncOrganizationAi
      onSelectSection={() => undefined}
      onRetryAi={() => undefined}
    />,
  );

  assert.match(markup, /豆包 Seed 2\.0/);
  assert.match(markup, /当前本机模型可用/);
  assert.doesNotMatch(markup, />未就绪</);
});

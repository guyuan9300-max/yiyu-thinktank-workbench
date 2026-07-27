export const LAB_CLOUD_BACKEND_DISABLED_BY_CONTRACT = 'disabled_by_contract' as const;

const CLOUD_TARGET_ENV_KEYS = [
  'YIYU_CLOUD_API_URL',
  'YIYU_REMOTE_CLOUD_API_URL',
  'YIYU_PACKAGED_REMOTE_CLOUD_API_URL',
] as const;

export function requireDisabledLabCloudBackend(input: {
  labMode: boolean;
  remoteWritesEnabled: boolean;
  externalModelsEnabled: boolean;
}) {
  if (!input.labMode) {
    return { mode: 'legacy_runtime_policy' as const, shouldStart: true, url: null };
  }
  if (input.remoteWritesEnabled || input.externalModelsEnabled) {
    throw new Error('隔离实验合同禁止外部模型或远端写入，不能启用协作云后端');
  }
  return {
    mode: LAB_CLOUD_BACKEND_DISABLED_BY_CONTRACT,
    shouldStart: false,
    url: null,
  };
}

export function clearLabCloudBackendTargets(env: NodeJS.ProcessEnv) {
  for (const key of CLOUD_TARGET_ENV_KEYS) delete env[key];
  env.YIYU_LAB_CLOUD_BACKEND_MODE = LAB_CLOUD_BACKEND_DISABLED_BY_CONTRACT;
  return env;
}

import crypto from 'node:crypto';

export type ExpectedLabBackendAuthority = {
  experimentId: string;
  runNamespace: string;
  runtimeRunId: string;
  bindingSha256: string;
};

export type LabBackendAuthorityHealth = {
  labExperimentId?: unknown;
  labRunNamespace?: unknown;
  labRuntimeRunId?: unknown;
  labRuntimeBindingSha256?: unknown;
  labServerPid?: unknown;
  labSpawnGenerationId?: unknown;
  labProofChallenge?: unknown;
  labProcessProof?: unknown;
  labBackendPort?: unknown;
  labFeatureSetSha256?: unknown;
  dataDir?: unknown;
  backendSchemaVersion?: unknown;
  featureFlags?: unknown;
};

export type ExpectedManagedLabBackend = {
  challenge: string;
  spawnGenerationId: string;
  serverPid: number;
  backendPort: number;
  dataDir: string;
  schemaVersion: number;
  requiredFeatures: string[];
  secretHex: string;
};

const SHA256 = /^[0-9a-f]{64}$/;

/**
 * A listening port is not proof that the process belongs to this lab run.
 * Accept only the backend that re-verifies the immutable Electron binding and
 * echoes the exact run-scoped authority receipt from its server-side state.
 */
export function backendHealthBelongsToLabRun(
  health: LabBackendAuthorityHealth,
  expected: ExpectedLabBackendAuthority | null,
): boolean {
  if (!expected || !SHA256.test(expected.bindingSha256)) return false;
  return (
    health.labExperimentId === expected.experimentId
    && health.labRunNamespace === expected.runNamespace
    && health.labRuntimeRunId === expected.runtimeRunId
    && health.labRuntimeBindingSha256 === expected.bindingSha256
  );
}

export function labBackendFeatureSetSha256(features: string[]): string {
  return crypto.createHash('sha256').update([...features].sort().join('\n'), 'utf8').digest('hex');
}

export function buildLabBackendProofMessage(
  expectedAuthority: ExpectedLabBackendAuthority,
  expectedProcess: Omit<ExpectedManagedLabBackend, 'secretHex' | 'requiredFeatures'>,
  featureSetSha256: string,
): string {
  return [
    'yiyu.lab-backend-proof.v1',
    expectedProcess.challenge,
    expectedAuthority.experimentId,
    expectedAuthority.runNamespace,
    expectedAuthority.runtimeRunId,
    expectedAuthority.bindingSha256,
    expectedProcess.spawnGenerationId,
    String(expectedProcess.serverPid),
    String(expectedProcess.backendPort),
    expectedProcess.dataDir,
    String(expectedProcess.schemaVersion),
    featureSetSha256,
  ].join('\n');
}

/**
 * Final LAB readiness proof.  The four public binding fields identify a run;
 * the fresh pipe-secret HMAC proves that the process answering this challenge
 * is the exact child spawned and still supervised by Electron.
 */
export function backendHealthProvesManagedLabProcess(
  health: LabBackendAuthorityHealth,
  expectedAuthority: ExpectedLabBackendAuthority | null,
  expectedProcess: ExpectedManagedLabBackend | null,
): boolean {
  if (!expectedAuthority || !expectedProcess) return false;
  if (!backendHealthBelongsToLabRun(health, expectedAuthority)) return false;
  if (!SHA256.test(expectedProcess.secretHex) || !SHA256.test(expectedProcess.challenge)) return false;
  if (!/^[0-9a-f-]{36}$/.test(expectedProcess.spawnGenerationId)) return false;
  if (!Number.isInteger(expectedProcess.serverPid) || expectedProcess.serverPid <= 1) return false;
  if (!Number.isInteger(expectedProcess.backendPort) || expectedProcess.backendPort < 1024) return false;
  if (!Number.isInteger(expectedProcess.schemaVersion) || expectedProcess.schemaVersion <= 0) return false;
  if (!Array.isArray(health.featureFlags) || health.featureFlags.some((item) => typeof item !== 'string')) return false;
  const actualFeatures = health.featureFlags as string[];
  if (expectedProcess.requiredFeatures.some((feature) => !actualFeatures.includes(feature))) return false;
  const featureSetSha256 = labBackendFeatureSetSha256(actualFeatures);
  if (
    health.labProofChallenge !== expectedProcess.challenge
    || health.labSpawnGenerationId !== expectedProcess.spawnGenerationId
    || health.labServerPid !== expectedProcess.serverPid
    || health.labBackendPort !== expectedProcess.backendPort
    || health.dataDir !== expectedProcess.dataDir
    || health.backendSchemaVersion !== expectedProcess.schemaVersion
    || health.labFeatureSetSha256 !== featureSetSha256
    || typeof health.labProcessProof !== 'string'
    || !SHA256.test(health.labProcessProof)
  ) return false;
  const message = buildLabBackendProofMessage(expectedAuthority, expectedProcess, featureSetSha256);
  const expectedProof = crypto
    .createHmac('sha256', Buffer.from(expectedProcess.secretHex, 'hex'))
    .update(message, 'utf8')
    .digest();
  const actualProof = Buffer.from(health.labProcessProof, 'hex');
  return actualProof.length === expectedProof.length
    && crypto.timingSafeEqual(actualProof, expectedProof);
}

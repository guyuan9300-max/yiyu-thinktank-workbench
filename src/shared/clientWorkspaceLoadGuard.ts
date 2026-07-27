export type ClientWorkspaceLoadGuardInput = {
  requestId: number;
  latestRequestId: number;
  requestedClientId: string;
  currentClientId: string;
  responseClientId: string;
};

export type ClientScopedLoadGuardInput = {
  requestId: number;
  latestRequestId: number;
  requestedClientId: string;
  currentClientId: string;
};

const normalized = (value: string | null | undefined) => String(value || '').trim();

export function canApplyClientWorkspaceResponse(input: ClientWorkspaceLoadGuardInput): boolean {
  const requestedClientId = normalized(input.requestedClientId);
  const currentClientId = normalized(input.currentClientId);
  const responseClientId = normalized(input.responseClientId);
  return Boolean(
    requestedClientId
      && requestIdIsCurrent(input.requestId, input.latestRequestId)
      && currentClientId === requestedClientId
      && responseClientId === requestedClientId,
  );
}

export function canApplyClientScopedResponse(input: ClientScopedLoadGuardInput): boolean {
  return Boolean(
    requestIdIsCurrent(input.requestId, input.latestRequestId)
      && normalized(input.currentClientId) === normalized(input.requestedClientId),
  );
}

function requestIdIsCurrent(requestId: number, latestRequestId: number): boolean {
  return Number.isInteger(requestId) && requestId > 0 && requestId === latestRequestId;
}

export interface Connector {
  connector_id: string;
  title: string;
  supported_major: number;
  instance_registration: boolean;
  enabled: boolean;
}

export interface Instance {
  instance_id: string;
  connector_id: string;
  alias: string;
  label: string;
  base_url: string;
  enabled: boolean;
}

export type ProwlarrSyncStatus = 'linked' | 'already_linked' | 'skipped' | 'failed';

export interface AuditEvent extends Record<string, unknown> {
  event_id: string;
  event_type: string;
  request_id: string | null;
  target_type: string;
  target_id: string;
  outcome: string;
  safe_details: Record<string, unknown>;
  created_at: string;
}

export interface RuntimeLogEntry extends Record<string, unknown> {
  timestamp: string;
  level: string;
  logger: string;
  message: string;
}

export type HealthState =
  | 'UNKNOWN'
  | 'ONLINE'
  | 'OFFLINE'
  | 'UNAUTHORIZED'
  | 'INCOMPATIBLE'
  | 'DISABLED';

export interface InstanceCheck {
  instance_id: string;
  state: HealthState;
  checked_at: string;
}

export interface CreateInstanceInput {
  connector_id: string;
  alias: string;
  base_url: string;
  api_key: string;
  enabled: boolean;
}

export interface UpdateInstanceInput {
  alias?: string;
  base_url?: string;
  api_key?: string;
  enabled?: boolean;
}

export interface ProwlarrConfiguration {
  configured: boolean;
  connector_enabled: boolean;
  base_url: string | null;
  api_key_configured: boolean;
  health_state: HealthState;
}

export interface ProwlarrCheck {
  state: HealthState;
  checked_at: string;
}

export interface ProwlarrApplication {
  application_id: number;
  name: string;
  implementation: string;
  sync_level: 'disabled' | 'addOnly' | 'fullSync';
  instance_id: string | null;
  instance_label: string | null;
}

export interface ReleaseCandidate extends Record<string, unknown> {
  candidate_id: string;
  title: string;
  indexer: string;
  protocol: 'unknown' | 'usenet' | 'torrent';
  size: number;
  publish_time: string;
  seeders: number | null;
  leechers: number | null;
}

export interface MetadataMatch extends Record<string, unknown> {
  canonical_id: string;
  title: string;
  year: number | null;
  detail: string;
}

export interface RegistrationSettings {
  root_folders: {id: number; path: string}[];
  quality_profiles: {id: number; name: string}[];
  metadata_profiles?: {id: number; name: string}[];
}

export interface ManagedSubmissionInput {
  request_id: string;
  candidate_id: string;
  canonical_id: string;
  root_folder_id: number;
  quality_profile_id: number;
  metadata_profile_id?: number;
}

export interface RegistrationInput {
  candidate_id: string;
  canonical_id: string;
  root_folder_id: number;
  quality_profile_id: number;
  metadata_profile_id?: number;
  search_on_add: boolean;
}

export type SubmissionRoute = 'managed' | 'direct' | 'fallback';

export type SubmissionState =
  | 'READY'
  | 'LEASED'
  | 'SUBMITTING'
  | 'RETRY_WAIT'
  | 'SUBMISSION_UNKNOWN'
  | 'SUBMITTED'
  | 'FAILED'
  | 'CANCELLED';

export interface Submission extends Record<string, unknown> {
  request_id: string;
  route: SubmissionRoute;
  state: SubmissionState;
  stage: string;
  instance_id: string | null;
  candidate_title: string;
  attempt_count: number;
  last_error_code: string | null;
  created_at: string;
  updated_at: string;
}

export type ManagedSubmission = Submission;

export interface Session {
  authenticated: true;
  csrf_token: string;
}

export interface PasskeyCredential {
  id: string;
  name: string;
  aaguid: string;
  credential_device_type: 'singleDevice' | 'multiDevice';
  credential_backed_up: boolean;
  transports: string[];
  created_at: string;
  last_used_at: string | null;
}

export interface PasskeyListResponse {
  rp_id: string | null;
  user_id: string;
  user_name: string;
  user_display_name: string;
  supported: boolean;
  unsupported_reason: string | null;
  credentials: PasskeyCredential[];
}

export interface PasskeyChallengeResponse {
  challenge_id: string;
  public_key: Record<string, unknown>;
}

interface ErrorEnvelope {
  code?: string;
  message?: string;
}

export class ApiError extends Error {
  readonly code: string;
  readonly status?: number;

  constructor(code: string, message: string, status?: number) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

export function getConnectors(): Promise<Connector[]> {
  return request('/api/v1/connectors');
}

let csrfToken = '';

export async function getSession(): Promise<Session> {
  const session = await request<Session>('/api/v1/auth/session');
  csrfToken = session.csrf_token;
  return session;
}

export async function login(password: string): Promise<Session> {
  const session = await request<Session>('/api/v1/auth/login', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({password}),
  }, false);
  csrfToken = session.csrf_token;
  return session;
}

export async function logout(): Promise<void> {
  await request<void>('/api/v1/auth/logout', {method: 'POST'});
  csrfToken = '';
}

export async function changePassword(
  currentPassword: string,
  newPassword: string,
  confirmPassword: string,
): Promise<Session> {
  const session = await request<Session>('/api/v1/auth/password', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      current_password: currentPassword,
      new_password: newPassword,
      confirm_password: confirmPassword,
    }),
  });
  csrfToken = session.csrf_token;
  return session;
}

export function beginPasskeyLogin(): Promise<PasskeyChallengeResponse> {
  return request<PasskeyChallengeResponse>(
    '/api/v1/auth/passkeys/login/options',
    {method: 'POST'},
    false,
  );
}

export async function verifyPasskeyLogin(
  challengeId: string,
  credential: unknown,
): Promise<Session> {
  const session = await request<Session>(
    '/api/v1/auth/passkeys/login/verify',
    {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({challenge_id: challengeId, credential}),
    },
    false,
  );
  csrfToken = session.csrf_token;
  return session;
}

export function getPasskeys(): Promise<PasskeyListResponse> {
  return request<PasskeyListResponse>('/api/v1/auth/passkeys');
}

export function beginPasskeyRegistration(): Promise<PasskeyChallengeResponse> {
  return request<PasskeyChallengeResponse>('/api/v1/auth/passkeys/register/options', {
    method: 'POST',
  });
}

export function verifyPasskeyRegistration(
  challengeId: string,
  credential: unknown,
  name?: string,
): Promise<PasskeyCredential> {
  const trimmedName = name?.trim();
  return request<PasskeyCredential>('/api/v1/auth/passkeys/register/verify', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      challenge_id: challengeId,
      credential,
      ...(trimmedName ? {name: trimmedName} : {}),
    }),
  });
}

export function renamePasskey(
  credentialId: string,
  name: string,
): Promise<PasskeyCredential> {
  return request<PasskeyCredential>(
    `/api/v1/auth/passkeys/${encodeURIComponent(credentialId)}`,
    {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name}),
    },
  );
}

export function deletePasskey(credentialId: string): Promise<void> {
  return request<void>(`/api/v1/auth/passkeys/${encodeURIComponent(credentialId)}`, {
    method: 'DELETE',
  });
}

export function getInstances(): Promise<Instance[]> {
  return request('/api/v1/instances');
}

const PROWLARR_SYNC_STATUSES: ReadonlySet<string> = new Set<ProwlarrSyncStatus>([
  'linked',
  'already_linked',
  'skipped',
  'failed',
]);

export async function createInstance(
  input: CreateInstanceInput,
): Promise<Instance & {prowlarr_sync_status?: ProwlarrSyncStatus}> {
  const {data, response} = await requestWithResponse<Instance>('/api/v1/instances', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(input),
  });
  const syncHeader = response.headers.get('X-Prowlarr-Sync');
  const prowlarrSyncStatus =
    syncHeader && PROWLARR_SYNC_STATUSES.has(syncHeader)
      ? (syncHeader as ProwlarrSyncStatus)
      : undefined;
  return prowlarrSyncStatus !== undefined
    ? {...data, prowlarr_sync_status: prowlarrSyncStatus}
    : data;
}

export function updateConnector(connectorId: string, enabled: boolean): Promise<Connector> {
  return request(`/api/v1/connectors/${connectorId}`, {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({enabled}),
  });
}

export function updateInstance(
  instanceId: string,
  input: UpdateInstanceInput,
): Promise<Instance> {
  return request(`/api/v1/instances/${instanceId}`, {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(input),
  });
}

export function checkInstance(instanceId: string): Promise<InstanceCheck> {
  return request(`/api/v1/instances/${instanceId}/check`, {method: 'POST'});
}

export function deleteInstance(instanceId: string): Promise<void> {
  return request(`/api/v1/instances/${instanceId}`, {method: 'DELETE'});
}

export function getProwlarr(): Promise<ProwlarrConfiguration> {
  return request('/api/v1/prowlarr');
}

export function putProwlarr(
  baseUrl: string,
  apiKey?: string,
): Promise<ProwlarrConfiguration> {
  return request('/api/v1/prowlarr', {
    method: 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({base_url: baseUrl, ...(apiKey ? {api_key: apiKey} : {})}),
  });
}

export function checkProwlarr(): Promise<ProwlarrCheck> {
  return request('/api/v1/prowlarr/check', {method: 'POST'});
}

export function getProwlarrApplications(): Promise<ProwlarrApplication[]> {
  return request('/api/v1/prowlarr/applications');
}

export function createProwlarrApplication(
  instanceId: string,
  syncLevel: 'addOnly' | 'fullSync',
  fullSyncConfirmed: boolean,
): Promise<ProwlarrApplication> {
  return request('/api/v1/prowlarr/applications', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      instance_id: instanceId,
      sync_level: syncLevel,
      full_sync_confirmed: fullSyncConfirmed,
    }),
  });
}

export function deleteProwlarrApplication(applicationId: number): Promise<void> {
  return request(`/api/v1/prowlarr/applications/${applicationId}`, {method: 'DELETE'});
}

export function searchManaged(
  instanceId: string,
  query: string,
  indexerIds: number[] = [],
): Promise<ReleaseCandidate[]> {
  return request('/api/v1/search/managed', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({instance_id: instanceId, query, indexer_ids: indexerIds}),
  });
}

export function searchDirect(
  query: string,
  categoryIds: number[] = [],
  indexerIds: number[] = [],
): Promise<ReleaseCandidate[]> {
  return request('/api/v1/search/direct', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({query, category_ids: categoryIds, indexer_ids: indexerIds}),
  });
}

export function getCandidateMatches(candidateId: string): Promise<MetadataMatch[]> {
  return request(`/api/v1/candidates/${candidateId}/matches`, {method: 'POST'});
}

export function rejectCandidateMatches(
  candidateId: string,
): Promise<{candidate_id: string; fallback_allowed: true}> {
  return request(`/api/v1/candidates/${candidateId}/reject`, {method: 'POST'});
}

export function getRegistrationSettings(instanceId: string): Promise<RegistrationSettings> {
  return request(`/api/v1/instances/${instanceId}/registration-settings`);
}

export function submitManaged(input: ManagedSubmissionInput): Promise<ManagedSubmission> {
  return request('/api/v1/submissions/managed', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(input),
  });
}

export function registerContent(input: RegistrationInput): Promise<void> {
  return request('/api/v1/registrations', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(input),
  });
}

export function submitDirect(input: {
  request_id: string;
  candidate_id: string;
}): Promise<Submission> {
  return request('/api/v1/submissions/direct', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(input),
  });
}

export function submitFallback(input: {
  request_id: string;
  candidate_id?: string;
  parent_request_id?: string;
}): Promise<Submission> {
  return request('/api/v1/submissions/fallback', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(input),
  });
}

export function getSubmissions(): Promise<Submission[]> {
  return request('/api/v1/submissions');
}

export function cancelSubmission(requestId: string): Promise<Submission> {
  return request(`/api/v1/submissions/${requestId}/cancel`, {method: 'POST'});
}

export function markSubmissionSubmitted(requestId: string): Promise<Submission> {
  return request(`/api/v1/submissions/${requestId}/mark-submitted`, {method: 'POST'});
}

export function resubmitSubmission(requestId: string, retryRequestId: string): Promise<Submission> {
  return request(`/api/v1/submissions/${requestId}/resubmit`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({request_id: retryRequestId, duplicate_risk_confirmed: true}),
  });
}

export function reconcileSubmission(requestId: string): Promise<Submission> {
  return request(`/api/v1/submissions/${requestId}/reconcile`, {method: 'POST'});
}

export function getAuditEvents(limit = 100): Promise<AuditEvent[]> {
  return request(`/api/v1/audit-events?limit=${limit}`);
}

export function getRuntimeLogs(limit = 100): Promise<RuntimeLogEntry[]> {
  return request(`/api/v1/logs?limit=${limit}`);
}

async function request<T>(path: string, init: RequestInit = {}, useCsrf = true): Promise<T> {
  const {data} = await requestWithResponse<T>(path, init, useCsrf);
  return data;
}

async function requestWithResponse<T>(
  path: string,
  init: RequestInit = {},
  useCsrf = true,
): Promise<{data: T; response: Response}> {
  const headers = new Headers(init.headers);
  const method = init.method ?? 'GET';
  if (useCsrf && !['GET', 'HEAD', 'OPTIONS'].includes(method) && csrfToken) {
    headers.set('X-CSRF-Token', csrfToken);
  }
  const response = await fetch(path, {...init, headers, credentials: 'include'});
  if (!response.ok) {
    const body = (await response.json().catch(() => ({}))) as ErrorEnvelope;
    throw new ApiError(
      body.code ?? 'REQUEST_FAILED',
      body.message ?? '요청이 실패했습니다.',
      response.status,
    );
  }
  if (response.status === 204) return {data: undefined as T, response};
  return {data: (await response.json()) as T, response};
}

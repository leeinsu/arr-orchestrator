import {
  ApiError,
  HealthState,
  MetadataMatch,
  ProwlarrSyncStatus,
  ReleaseCandidate,
  SubmissionState,
} from './api';

export type ThemeMode = 'system' | 'light' | 'dark';

export type QueueTab = 'queued' | 'downloading' | 'completed';

export const SUBMISSION_QUEUE_TAB: Record<SubmissionState, QueueTab> = {
  READY: 'queued',
  RETRY_WAIT: 'queued',
  LEASED: 'downloading',
  SUBMITTING: 'downloading',
  SUBMISSION_UNKNOWN: 'downloading',
  SUBMITTED: 'completed',
  FAILED: 'completed',
  CANCELLED: 'completed',
};

export interface StatusBadgeSpec {
  variant: 'success' | 'info' | 'warning' | 'error' | 'neutral';
  label: string;
}

export function generateRequestId(): string {
  const cryptoApi = globalThis.crypto;
  if (typeof cryptoApi?.randomUUID === 'function') {
    return cryptoApi.randomUUID();
  }
  if (typeof cryptoApi?.getRandomValues === 'function') {
    const bytes = new Uint8Array(16);
    cryptoApi.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0'));
    return `${hex.slice(0, 4).join('')}-${hex.slice(4, 6).join('')}-${hex.slice(6, 8).join('')}-${hex.slice(8, 10).join('')}-${hex.slice(10, 16).join('')}`;
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, char => {
    const random = Math.floor(Math.random() * 16);
    const value = char === 'x' ? random : (random & 0x3) | 0x8;
    return value.toString(16);
  });
}

export function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let size = value;
  let unit = -1;
  do {
    size /= 1024;
    unit += 1;
  } while (size >= 1024 && unit < units.length - 1);
  return `${new Intl.NumberFormat('ko-KR', {maximumFractionDigits: 1}).format(size)} ${units[unit]}`;
}

export function formatTimestamp(value: string): string {
  if (!value) return '-';
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) return value;
  const date = new Date(parsed);
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  const hours = String(date.getHours()).padStart(2, '0');
  const minutes = String(date.getMinutes()).padStart(2, '0');
  return `${year}-${month}-${day} ${hours}:${minutes}`;
}

export function pickBestMetadataMatch(
  releaseTitle: string,
  matches: MetadataMatch[],
): MetadataMatch {
  if (matches.length <= 1) return matches[0];

  const releaseYearMatch = releaseTitle.match(/\b(19\d{2}|20\d{2})\b/);
  const releaseYear = releaseYearMatch ? Number(releaseYearMatch[1]) : null;
  const releaseTokens = new Set(tokenizeTitle(releaseTitle));

  let bestMatch = matches[0];
  let bestScore = -1;

  for (const match of matches) {
    let score = 0;
    if (releaseYear !== null && match.year !== null) {
      if (match.year === releaseYear) {
        score += 100;
      } else if (Math.abs(match.year - releaseYear) === 1) {
        score += 25;
      }
    }
    const matchTokens = tokenizeTitle(match.title);
    let overlap = 0;
    for (const token of matchTokens) {
      if (releaseTokens.has(token)) overlap += 1;
    }
    if (matchTokens.length > 0 && overlap === matchTokens.length) {
      score += 50;
    }
    score += overlap * 10;

    if (score > bestScore) {
      bestScore = score;
      bestMatch = match;
    }
  }
  return bestMatch;
}

function tokenizeTitle(value: string): string[] {
  return value
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, ' ')
    .trim()
    .split(/\s+/)
    .filter(token => token.length > 0);
}

export function healthStateLabel(state: HealthState): string {
  if (state === 'ONLINE') return '온라인';
  if (state === 'OFFLINE') return '오프라인';
  if (state === 'UNAUTHORIZED') return '인증 필요';
  if (state === 'INCOMPATIBLE') return '호환되지 않음';
  if (state === 'DISABLED') return '비활성';
  return '확인되지 않음';
}

export function healthDotVariant(
  state: HealthState,
): 'success' | 'warning' | 'error' | 'neutral' {
  if (state === 'ONLINE') return 'success';
  if (state === 'OFFLINE' || state === 'UNAUTHORIZED' || state === 'INCOMPATIBLE') {
    return 'error';
  }
  if (state === 'DISABLED') return 'neutral';
  return 'warning';
}

export function protocolLabel(protocol: ReleaseCandidate['protocol']): string {
  if (protocol === 'torrent') return '토렌트';
  if (protocol === 'usenet') return '유즈넷';
  return '알 수 없음';
}

export function routeLabel(route: string): string {
  if (route === 'managed') return 'ARR 관리';
  if (route === 'direct') return 'Prowlarr 직접';
  if (route === 'fallback') return '직접 전환';
  return route;
}

export function stageLabel(stage: string): string {
  const labels: Record<string, string> = {
    ENSURE_CONTENT: 'ARR 등록',
    PUSH_RELEASE: '클라이언트 전송',
    ADD_TO_DOWNLOAD_CLIENT: '다운로드 등록',
    VERIFY_SUBMISSION: '등록 확인',
    DONE: '완료',
  };
  return labels[stage] ?? stage;
}

export function queueStateBadge(state: SubmissionState): StatusBadgeSpec {
  if (state === 'READY') return {variant: 'neutral', label: '대기 중'};
  if (state === 'RETRY_WAIT') return {variant: 'warning', label: '재시도 대기'};
  if (state === 'SUBMITTED') return {variant: 'success', label: 'OK'};
  if (state === 'FAILED') return {variant: 'error', label: '실패'};
  if (state === 'SUBMISSION_UNKNOWN') return {variant: 'warning', label: '확인 필요'};
  if (state === 'CANCELLED') return {variant: 'neutral', label: '취소됨'};
  return {variant: 'info', label: '진행 중'};
}

export function auditOutcomeVariant(
  outcome: string,
): 'success' | 'error' | 'warning' | 'info' {
  const normalized = outcome.toUpperCase();
  if (normalized === 'SUCCEEDED' || normalized === 'OK') return 'success';
  if (normalized === 'FAILED' || normalized === 'ERROR' || normalized === 'REJECTED') {
    return 'error';
  }
  if (normalized === 'WARNING' || normalized === 'UNKNOWN') return 'warning';
  return 'info';
}

export function logLevelVariant(
  level: string,
): 'error' | 'warning' | 'info' | 'neutral' {
  const normalized = level.toUpperCase();
  if (normalized === 'ERROR' || normalized === 'CRITICAL') return 'error';
  if (normalized === 'WARNING' || normalized === 'WARN') return 'warning';
  if (normalized === 'INFO') return 'info';
  return 'neutral';
}

export function formatSafeDetails(
  details: Record<string, unknown>,
  outcome: string,
): string {
  const entries = Object.entries(details ?? {});
  if (entries.length === 0) return outcome || '-';
  return entries
    .map(([key, value]) => `${key}=${typeof value === 'string' ? value : JSON.stringify(value)}`)
    .join(', ');
}

export function describeProwlarrSync(status?: ProwlarrSyncStatus): {
  status: 'success' | 'warning';
  title: string;
} {
  if (status === 'linked') {
    return {
      status: 'success',
      title: 'ARR 연결을 저장하고 Prowlarr에 자동 연동했습니다.',
    };
  }
  if (status === 'already_linked') {
    return {
      status: 'success',
      title: 'ARR 연결을 저장했습니다. 이미 Prowlarr에 연동되어 있습니다.',
    };
  }
  if (status === 'failed') {
    return {
      status: 'warning',
      title:
        'ARR 연결은 저장했지만 Prowlarr 자동 연동에 실패했습니다. 아래 Prowlarr 애플리케이션에서 다시 시도하세요.',
    };
  }
  return {
    status: 'success',
    title: 'ARR 연결을 저장했습니다.',
  };
}

export function readLoginError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return (
      {
        INVALID_CREDENTIALS: '관리자 비밀번호가 올바르지 않습니다.',
        LOGIN_THROTTLED: '로그인 시도가 너무 많습니다. 잠시 후 다시 시도하세요.',
        PASSKEY_NOT_FOUND: '등록되지 않았거나 삭제된 패스키입니다.',
        WEBAUTHN_UNAVAILABLE: '현재 접속 주소에서는 패스키를 사용할 수 없습니다.',
      }[reason.code] ?? '로그인하지 못했습니다.'
    );
  }
  return '로그인하지 못했습니다.';
}

export function readPasskeyError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return (
      {
        INVALID_CREDENTIALS: '패스키 인증을 확인하지 못했습니다.',
        LOGIN_THROTTLED: '인증 시도가 너무 많습니다. 잠시 후 다시 시도하세요.',
        NOT_FOUND: '선택한 패스키를 찾을 수 없습니다.',
        PASSKEY_NOT_FOUND: '등록되지 않았거나 삭제된 패스키입니다.',
        STATE_CONFLICT: '이미 등록된 패스키이거나 요청 시간이 만료되었습니다.',
        VALIDATION_ERROR: '패스키 응답 또는 이름을 확인하세요.',
        WEBAUTHN_UNAVAILABLE: '패스키는 HTTPS 도메인 또는 localhost에서 사용할 수 있습니다.',
      }[reason.code] ?? '패스키 요청을 완료하지 못했습니다.'
    );
  }
  return '패스키 요청을 완료하지 못했습니다.';
}

export function readPasswordChangeError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return (
      {
        INVALID_CREDENTIALS: '현재 비밀번호가 올바르지 않습니다.',
        LOGIN_THROTTLED: '비밀번호 변경 시도가 너무 많습니다. 잠시 후 다시 시도하세요.',
        VALIDATION_ERROR: '입력한 비밀번호 형식을 확인하세요.',
      }[reason.code] ?? '비밀번호를 변경하지 못했습니다.'
    );
  }
  return '비밀번호를 변경하지 못했습니다.';
}

export function readError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return (
      {
        API_INCOMPATIBLE: 'ARR 서비스와 지원 버전을 확인하세요.',
        INSTANCE_DISABLED: '선택한 ARR 서비스가 비활성 상태입니다.',
        NOT_FOUND: '선택한 연결을 찾을 수 없습니다.',
        STATE_CONFLICT: '같은 설정이 이미 있거나 등록할 수 없습니다.',
        VALIDATION_ERROR: '입력 내용을 확인하세요.',
      }[reason.code] ?? '요청을 완료하지 못했습니다.'
    );
  }
  return '요청을 완료하지 못했습니다.';
}

export function readProwlarrError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return (
      {
        API_INCOMPATIBLE: 'Prowlarr 서비스와 지원 버전을 확인하세요.',
        AUTH_FAILED: 'Prowlarr API 키를 확인하세요.',
        INSTANCE_DISABLED: 'Prowlarr와 선택한 ARR 연결을 활성화하세요.',
        NOT_FOUND: 'Prowlarr 애플리케이션을 찾을 수 없습니다.',
        STATE_CONFLICT: '먼저 Prowlarr 설정을 저장하세요.',
        UPSTREAM_TIMEOUT: 'Prowlarr 응답 시간이 초과되었습니다.',
        UPSTREAM_UNAVAILABLE: 'Prowlarr에 연결할 수 없습니다.',
        VALIDATION_ERROR: 'Prowlarr 입력 내용을 확인하세요.',
      }[reason.code] ?? 'Prowlarr 요청을 완료하지 못했습니다.'
    );
  }
  return 'Prowlarr 요청을 완료하지 못했습니다.';
}

export function readSearchError(reason: unknown): string {
  if (!(reason instanceof ApiError)) return '검색 요청에 실패했습니다.';
  if (reason.code === 'CONNECTOR_DISABLED') return '필요한 커넥터가 비활성 상태입니다.';
  if (reason.code === 'INSTANCE_DISABLED') return '선택한 ARR 연결이 비활성 상태입니다.';
  if (reason.code === 'NOT_FOUND') return '선택한 ARR 연결을 찾을 수 없습니다.';
  if (reason.code === 'UPSTREAM_UNAVAILABLE') return 'Prowlarr 응답을 확인할 수 없습니다.';
  if (reason.code === 'ALREADY_REGISTERED') return '이미 ARR에서 관리 중인 항목입니다.';
  if (reason.code === 'SUBMISSION_UNKNOWN') {
    return 'ARR 등록 결과를 확인할 수 없습니다. ARR에서 항목 상태를 확인하세요.';
  }
  if (reason.code === 'AUTH_FAILED') return 'ARR 인증에 실패했습니다.';
  if (reason.code === 'API_INCOMPATIBLE') return 'ARR 등록 API가 호환되지 않습니다.';
  if (reason.code === 'DIRECT_CLIENT_UNAVAILABLE') {
    return '직접 다운로드에 사용할 수 있는 Prowlarr 다운로드 클라이언트가 없습니다.';
  }
  if (reason.code === 'DIRECT_CATEGORY_CONFLICT') {
    return '직접 다운로드 카테고리가 ARR 관리 카테고리와 충돌합니다.';
  }
  if (reason.code === 'NO_METADATA_MATCH') {
    return 'ARR 메타데이터 후보가 없습니다. Prowlarr 직접 다운로드로 바로 진행할 수 있습니다.';
  }
  if (reason.code === 'CANDIDATE_EXPIRED') return '검색 결과가 만료되었습니다. 다시 검색하세요.';
  return reason.message;
}

export interface PasskeyCapabilities {
  conditionalGet?: boolean;
  passkeyPlatformAuthenticator?: boolean;
}

interface PublicKeyCredentialStaticApi {
  getClientCapabilities?: () => Promise<PasskeyCapabilities>;
  parseRequestOptionsFromJSON?: (
    options: Record<string, unknown>,
  ) => PublicKeyCredentialRequestOptions;
  parseCreationOptionsFromJSON?: (
    options: Record<string, unknown>,
  ) => PublicKeyCredentialCreationOptions;
  signalUnknownCredential?: (options: {
    rpId: string;
    credentialId: string;
  }) => Promise<void>;
  signalAllAcceptedCredentials?: (options: {
    rpId: string;
    userId: string;
    allAcceptedCredentialIds: string[];
  }) => Promise<void>;
}

interface SerializableCredential extends Credential {
  toJSON?: () => Record<string, unknown>;
}

export function isPasskeyApiAvailable(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof window.PublicKeyCredential !== 'undefined' &&
    typeof navigator !== 'undefined' &&
    typeof navigator.credentials !== 'undefined'
  );
}

export function isValidBase64Url(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    value.length > 0 &&
    value.length % 4 !== 1 &&
    /^[A-Za-z0-9_-]+$/.test(value)
  );
}

export async function getPasskeyCapabilities(): Promise<PasskeyCapabilities> {
  if (!isPasskeyApiAvailable()) return {};
  const pkc = window.PublicKeyCredential as unknown as PublicKeyCredentialStaticApi;
  if (typeof pkc.getClientCapabilities !== 'function') {
    return {};
  }
  try {
    return (await pkc.getClientCapabilities()) ?? {};
  } catch {
    return {};
  }
}

export function parseRequestOptions(
  options: Record<string, unknown>,
): PublicKeyCredentialRequestOptions {
  const pkc = window.PublicKeyCredential as unknown as PublicKeyCredentialStaticApi;
  if (typeof pkc.parseRequestOptionsFromJSON !== 'function') {
    throw new Error('이 브라우저는 패스키 요청 직렬화를 지원하지 않습니다.');
  }
  return pkc.parseRequestOptionsFromJSON(options);
}

export function parseCreationOptions(
  options: Record<string, unknown>,
): PublicKeyCredentialCreationOptions {
  const pkc = window.PublicKeyCredential as unknown as PublicKeyCredentialStaticApi;
  if (typeof pkc.parseCreationOptionsFromJSON !== 'function') {
    throw new Error('이 브라우저는 패스키 생성 직렬화를 지원하지 않습니다.');
  }
  return pkc.parseCreationOptionsFromJSON(options);
}

export function serializePasskeyCredential(
  credential: Credential | null,
): Record<string, unknown> {
  if (!credential) {
    throw new Error('패스키 응답을 받지 못했습니다.');
  }
  const serializable = credential as SerializableCredential;
  if (typeof serializable.toJSON !== 'function') {
    throw new Error('이 브라우저는 패스키 JSON 직렬화를 지원하지 않습니다.');
  }
  return serializable.toJSON();
}

export async function signalUnknownCredentialSafe(
  rpId: unknown,
  credentialId: unknown,
): Promise<void> {
  if (typeof window === 'undefined' || !window.PublicKeyCredential) return;
  const pkc = window.PublicKeyCredential as unknown as PublicKeyCredentialStaticApi;
  if (typeof pkc.signalUnknownCredential !== 'function') return;
  if (typeof rpId !== 'string' || !rpId || !isValidBase64Url(credentialId)) {
    console.warn(
      'SignalUnknownCredential skipped: server rpId and valid unpadded Base64URL credentialId are required.',
    );
    return;
  }
  try {
    await pkc.signalUnknownCredential({rpId, credentialId});
  } catch (error) {
    console.warn('SignalUnknownCredential sync warning:', error);
  }
}

export async function syncAcceptedCredentials(
  rpId: string | null | undefined,
  userId: string,
  credentialIds: string[],
): Promise<void> {
  if (typeof window === 'undefined' || !window.PublicKeyCredential) return;
  const pkc = window.PublicKeyCredential as unknown as PublicKeyCredentialStaticApi;
  if (typeof pkc.signalAllAcceptedCredentials !== 'function') return;
  if (!rpId || !isValidBase64Url(userId) || !credentialIds.every(isValidBase64Url)) {
    console.warn(
      'SignalAllAcceptedCredentials skipped: server rpId and valid unpadded Base64URL userId and credential IDs are required.',
    );
    return;
  }
  try {
    await pkc.signalAllAcceptedCredentials({
      rpId,
      userId,
      allAcceptedCredentialIds: credentialIds,
    });
  } catch (error) {
    console.warn('SignalAllAcceptedCredentials sync warning:', error);
  }
}

import {FormEvent, useCallback, useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Center} from '@astryxdesign/core/Center';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {useMediaQuery} from '@astryxdesign/core/hooks';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutHeader,
  VStack,
} from '@astryxdesign/core/Layout';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {Theme} from '@astryxdesign/core/theme';
import {neutralTheme} from '@astryxdesign/theme-neutral/built';
import {
  ApiError,
  AuditEvent,
  Connector,
  Instance,
  ProwlarrApplication,
  ProwlarrConfiguration,
  RuntimeLogEntry,
  beginPasskeyLogin,
  getAuditEvents,
  getConnectors,
  getInstances,
  getProwlarr,
  getProwlarrApplications,
  getRuntimeLogs,
  getSession,
  login,
  logout,
  verifyPasskeyLogin,
} from './api';
import SearchPage from './SearchPage';
import SettingsPage from './SettingsPage';
import {
  ThemeMode,
  healthDotVariant,
  healthStateLabel,
  readError,
  readLoginError,
} from './format';
import {
  getPasskeyCapabilities,
  isPasskeyApiAvailable,
  parseRequestOptions,
  serializePasskeyCredential,
  signalUnknownCredentialSafe,
} from './passkey';

const NAV_ITEMS = ['검색', '설정'] as const;
const THEME_MODE_STORAGE_KEY = 'arr-orchestrator-theme-mode';

const EMPTY_PROWLARR: ProwlarrConfiguration = {
  configured: false,
  connector_enabled: true,
  base_url: null,
  api_key_configured: false,
  health_state: 'UNKNOWN',
};

export default function App() {
  const isNarrow = useMediaQuery('(max-width: 768px)');
  const [activeNav, setActiveNav] = useState<'검색' | '설정'>('설정');
  const [themeMode, setThemeMode] = useState<ThemeMode>(readStoredThemeMode);
  const [connectors, setConnectors] = useState<Connector[]>([]);
  const [instances, setInstances] = useState<Instance[]>([]);
  const [connectorId, setConnectorId] = useState('');
  const [isLoading, setIsLoading] = useState(true);
  const [authState, setAuthState] = useState<'checking' | 'signed-out' | 'signed-in'>(
    'checking',
  );
  const [password, setPassword] = useState('');
  const [loginError, setLoginError] = useState<string | null>(null);
  const [isSigningIn, setIsSigningIn] = useState(false);
  const [logoutError, setLogoutError] = useState<string | null>(null);
  const [prowlarr, setProwlarr] = useState<ProwlarrConfiguration>(EMPTY_PROWLARR);
  const [prowlarrUrl, setProwlarrUrl] = useState('');
  const [applications, setApplications] = useState<ProwlarrApplication[]>([]);
  const [auditEvents, setAuditEvents] = useState<AuditEvent[]>([]);
  const [runtimeLogs, setRuntimeLogs] = useState<RuntimeLogEntry[]>([]);
  const conditionalAbortRef = useRef<AbortController | null>(null);

  const applyLoadedConnections = useCallback(
    ([
      loadedConnectors,
      loadedInstances,
      loadedProwlarr,
      loadedApplications,
    ]: [Connector[], Instance[], ProwlarrConfiguration, ProwlarrApplication[]]) => {
      setConnectors(loadedConnectors);
      setInstances(loadedInstances);
      setProwlarr(loadedProwlarr);
      setApplications(loadedApplications);
      setProwlarrUrl(loadedProwlarr.base_url ?? '');
      const firstChoice = loadedConnectors.find(
        connector => connector.enabled && connector.instance_registration,
      );
      setConnectorId(firstChoice?.connector_id ?? '');
      setActiveNav(loadedProwlarr.configured ? '검색' : '설정');
      setPassword('');
      setAuthState('signed-in');
    },
    [],
  );

  useEffect(() => {
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute('content', themeMode === 'system' ? 'light dark' : themeMode);
    }
  }, [themeMode]);

  useEffect(() => {
    function handleStorage(event: StorageEvent) {
      if (event.key !== THEME_MODE_STORAGE_KEY) return;
      if (event.newValue === 'light' || event.newValue === 'dark') {
        setThemeMode(event.newValue);
      } else {
        setThemeMode('system');
      }
    }
    window.addEventListener('storage', handleStorage);
    return () => window.removeEventListener('storage', handleStorage);
  }, []);

  useEffect(() => {
    let isCurrent = true;
    getSession()
      .then(() => loadConnections())
      .then(loaded => {
        if (!isCurrent) return;
        applyLoadedConnections(loaded);
      })
      .catch(reason => {
        if (!isCurrent) return;
        if (reason instanceof ApiError && reason.code === 'AUTH_REQUIRED') {
          setAuthState('signed-out');
        } else {
          setLoginError(readError(reason));
          setAuthState('signed-out');
        }
      })
      .finally(() => {
        if (isCurrent) setIsLoading(false);
      });
    return () => {
      isCurrent = false;
    };
  }, [applyLoadedConnections]);

  const startConditionalAutofill = useCallback(async () => {
    if (authState !== 'signed-out' || !isPasskeyApiAvailable()) return;
    const capabilities = await getPasskeyCapabilities();
    if (capabilities.conditionalGet !== true) return;
    conditionalAbortRef.current?.abort();
    const controller = new AbortController();
    conditionalAbortRef.current = controller;

    let publicKey: PublicKeyCredentialRequestOptions;
    let challengeId: string;
    try {
      const options = await beginPasskeyLogin();
      challengeId = options.challenge_id;
      publicKey = parseRequestOptions(options.public_key);
    } catch {
      return;
    }

    let credential: Credential | null;
    try {
      credential = await navigator.credentials.get({
        publicKey,
        signal: controller.signal,
        mediation: 'conditional',
      } as CredentialRequestOptions);
    } catch (reason) {
      if (
        reason instanceof Error &&
        (reason.name === 'NotAllowedError' || reason.name === 'AbortError')
      ) {
        return;
      }
      return;
    }

    let encoded: Record<string, unknown>;
    try {
      encoded = serializePasskeyCredential(credential);
    } catch {
      return;
    }

    try {
      await verifyPasskeyLogin(challengeId, encoded);
      const loaded = await loadConnections();
      applyLoadedConnections(loaded);
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 404) {
        await signalUnknownCredentialSafe(publicKey.rpId, encoded.id);
      }
      setLoginError(readLoginError(reason));
    }
  }, [applyLoadedConnections, authState]);

  useEffect(() => {
    if (authState !== 'signed-out') {
      conditionalAbortRef.current?.abort();
      conditionalAbortRef.current = null;
      return;
    }
    void startConditionalAutofill();
    return () => {
      conditionalAbortRef.current?.abort();
      conditionalAbortRef.current = null;
    };
  }, [authState, startConditionalAutofill]);

  useEffect(() => {
    if (authState !== 'signed-in') return;
    let isCurrent = true;
    void (async () => {
      const [auditResult, runtimeResult] = await Promise.allSettled([
        getAuditEvents(),
        getRuntimeLogs(),
      ]);
      if (!isCurrent) return;
      if (auditResult.status === 'fulfilled' && Array.isArray(auditResult.value)) {
        setAuditEvents(auditResult.value);
      }
      if (runtimeResult.status === 'fulfilled' && Array.isArray(runtimeResult.value)) {
        setRuntimeLogs(runtimeResult.value);
      }
    })();
    return () => {
      isCurrent = false;
    };
  }, [authState]);

  function handleThemeModeChange(value: string) {
    const nextMode: ThemeMode =
      value === 'light' || value === 'dark' || value === 'system' ? value : 'system';
    setThemeMode(nextMode);
    try {
      if (nextMode === 'system') {
        window.localStorage.removeItem(THEME_MODE_STORAGE_KEY);
      } else {
        window.localStorage.setItem(THEME_MODE_STORAGE_KEY, nextMode);
      }
    } catch {
      // Ignore storage access errors
    }
  }

  async function handleLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setLoginError(null);
    setIsSigningIn(true);
    try {
      await login(password);
      applyLoadedConnections(await loadConnections());
    } catch (reason) {
      setLoginError(readLoginError(reason));
    } finally {
      setIsSigningIn(false);
    }
  }

  async function handlePasskeyLogin() {
    if (!isPasskeyApiAvailable()) return;
    conditionalAbortRef.current?.abort();
    const controller = new AbortController();
    conditionalAbortRef.current = controller;
    setLoginError(null);
    setIsSigningIn(true);

    try {
      const {challenge_id, public_key} = await beginPasskeyLogin();
      const publicKey = parseRequestOptions(public_key);

      let credential: Credential | null;
      try {
        credential = await navigator.credentials.get({
          publicKey,
          signal: controller.signal,
        });
      } catch (reason) {
        if (
          reason instanceof Error &&
          (reason.name === 'NotAllowedError' || reason.name === 'AbortError')
        ) {
          void startConditionalAutofill();
          return;
        }
        setLoginError('패스키 인증을 시작하지 못했습니다.');
        return;
      }

      const encoded = serializePasskeyCredential(credential);
      try {
        await verifyPasskeyLogin(challenge_id, encoded);
        applyLoadedConnections(await loadConnections());
      } catch (reason) {
        if (reason instanceof ApiError && reason.status === 404) {
          await signalUnknownCredentialSafe(publicKey.rpId, encoded.id);
        }
        setLoginError(readLoginError(reason));
      }
    } catch (reason) {
      setLoginError(readLoginError(reason));
    } finally {
      setIsSigningIn(false);
    }
  }

  async function handleLogout() {
    setLogoutError(null);
    try {
      await logout();
      setInstances([]);
      setConnectors([]);
      setProwlarr(EMPTY_PROWLARR);
      setApplications([]);
      setProwlarrUrl('');
      setAuditEvents([]);
      setRuntimeLogs([]);
      setAuthState('signed-out');
    } catch (reason) {
      setLogoutError(readError(reason));
    }
  }

  if (authState === 'checking') {
    return (
      <Theme theme={neutralTheme} mode={themeMode}>
        <Center axis="both" padding={6} minHeight="100dvh">
          <Text color="secondary">로그인 상태를 확인하는 중입니다.</Text>
        </Center>
      </Theme>
    );
  }

  if (authState === 'signed-out') {
    return (
      <Theme theme={neutralTheme} mode={themeMode}>
        <Center axis="both" padding={6} minHeight="100dvh">
          <VStack gap={5} hAlign="center" width="100%" maxWidth={420}>
            <VStack gap={1} hAlign="center">
              <Heading level={1}>ARR 오케스트레이터</Heading>
              <Text color="secondary">관리자 로그인이 필요합니다.</Text>
            </VStack>
            <Card padding={6} width="100%">
              <form onSubmit={handleLogin}>
                <FormLayout>
                  <VStack gap={1}>
                    <Heading level={2}>관리자 로그인</Heading>
                    <Text type="supporting" color="secondary">
                      초기 설정에서 지정한 비밀번호를 입력하세요.
                    </Text>
                  </VStack>
                  {loginError && <Banner status="error" title={loginError} container="card" />}
                  <TextInput
                    label="관리자 비밀번호"
                    value={password}
                    onChange={setPassword}
                    type="password"
                    size="lg"
                    autoComplete="current-password webauthn"
                    isRequired
                  />
                  <Button
                    label="로그인"
                    type="submit"
                    variant="primary"
                    size="lg"
                    isLoading={isSigningIn}
                    isDisabled={!password}
                  />
                  {isPasskeyApiAvailable() && (
                    <Button
                      label="패스키로 로그인"
                      type="button"
                      variant="secondary"
                      size="lg"
                      isDisabled={isSigningIn}
                      onClick={() => void handlePasskeyLogin()}
                    />
                  )}
                </FormLayout>
              </form>
            </Card>
          </VStack>
        </Center>
      </Theme>
    );
  }

  const prowlarrBadgeText = prowlarr.configured
    ? `Prowlarr ${healthStateLabel(prowlarr.health_state)}`
    : 'Prowlarr 미설정';
  const prowlarrDot = prowlarr.configured ? healthDotVariant(prowlarr.health_state) : 'warning';

  return (
    <Theme theme={neutralTheme} mode={themeMode}>
      <Layout
        height="fill"
        contentWidth={1280}
        header={
          <LayoutHeader hasDivider>
            {isNarrow ? (
              <VStack gap={2}>
                <HStack vAlign="center" hAlign="between" gap={2}>
                  <Heading level={1}>ARR 오케스트레이터</Heading>
                  <Button
                    label="로그아웃"
                    variant="ghost"
                    size="sm"
                    onClick={handleLogout}
                  />
                </HStack>
                <TabList
                  value={activeNav}
                  onChange={value => setActiveNav(value as '검색' | '설정')}
                  layout="fill"
                  isFullBleed
                >
                  {NAV_ITEMS.map(item => (
                    <Tab key={item} value={item} label={item} />
                  ))}
                </TabList>
              </VStack>
            ) : (
              <HStack vAlign="center" hAlign="between" gap={4}>
                <HStack vAlign="center" gap={6}>
                  <Heading level={1}>ARR 오케스트레이터</Heading>
                  <TabList
                    value={activeNav}
                    onChange={value => setActiveNav(value as '검색' | '설정')}
                  >
                    {NAV_ITEMS.map(item => (
                      <Tab key={item} value={item} label={item} />
                    ))}
                  </TabList>
                </HStack>
                <HStack vAlign="center" gap={3}>
                  <HStack vAlign="center" gap={2}>
                    <StatusDot variant={prowlarrDot} label={prowlarrBadgeText} />
                    <Text type="supporting" color="secondary">
                      {prowlarrBadgeText} · ARR {instances.filter(item => item.enabled).length}
                    </Text>
                  </HStack>
                  <Button
                    label="로그아웃"
                    variant="ghost"
                    size="sm"
                    onClick={handleLogout}
                  />
                </HStack>
              </HStack>
            )}
          </LayoutHeader>
        }
        content={
          <LayoutContent padding={isNarrow ? 3 : 6}>
            <VStack gap={4}>
              {logoutError && <Banner status="error" title={logoutError} container="card" />}
              {activeNav === '검색' ? (
                <SearchPage
                  connectors={connectors}
                  instances={instances}
                  prowlarr={prowlarr}
                  onOpenSettings={() => setActiveNav('설정')}
                />
              ) : (
                <SettingsPage
                  connectors={connectors}
                  setConnectors={setConnectors}
                  instances={instances}
                  setInstances={setInstances}
                  prowlarr={prowlarr}
                  setProwlarr={setProwlarr}
                  prowlarrUrl={prowlarrUrl}
                  setProwlarrUrl={setProwlarrUrl}
                  applications={applications}
                  setApplications={setApplications}
                  connectorId={connectorId}
                  setConnectorId={setConnectorId}
                  isLoading={isLoading}
                  themeMode={themeMode}
                  onThemeModeChange={handleThemeModeChange}
                  auditEvents={auditEvents}
                  setAuditEvents={setAuditEvents}
                  runtimeLogs={runtimeLogs}
                  setRuntimeLogs={setRuntimeLogs}
                />
              )}
            </VStack>
          </LayoutContent>
        }
      />
    </Theme>
  );
}

function readStoredThemeMode(): ThemeMode {
  try {
    const stored = window.localStorage.getItem(THEME_MODE_STORAGE_KEY);
    if (stored === 'system' || stored === 'light' || stored === 'dark') {
      return stored;
    }
  } catch {
    // Ignore storage access errors
  }
  return 'system';
}

async function loadConnections(): Promise<
  [Connector[], Instance[], ProwlarrConfiguration, ProwlarrApplication[]]
> {
  const [connectors, instances, prowlarr] = await Promise.all([
    getConnectors(),
    getInstances(),
    getProwlarr(),
  ]);
  const applications = prowlarr.configured ? await getProwlarrApplications() : [];
  return [connectors, instances, prowlarr, applications];
}

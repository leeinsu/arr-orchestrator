import {FormEvent, useEffect, useMemo, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Banner} from '@astryxdesign/core/Banner';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Card} from '@astryxdesign/core/Card';
import {Center} from '@astryxdesign/core/Center';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Grid} from '@astryxdesign/core/Grid';
import {Dialog, DialogHeader} from '@astryxdesign/core/Dialog';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutFooter,
  LayoutHeader,
  LayoutPanel,
  StackItem,
  VStack,
} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {Switch} from '@astryxdesign/core/Switch';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Text, Heading} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useMediaQuery} from '@astryxdesign/core/hooks';
import {
  ApiError,
  Connector,
  HealthState,
  Instance,
  ProwlarrApplication,
  ProwlarrConfiguration,
  checkProwlarr,
  createInstance,
  createProwlarrApplication,
  deleteInstance,
  deleteProwlarrApplication,
  getConnectors,
  getInstances,
  getProwlarr,
  getProwlarrApplications,
  getSession,
  login,
  logout,
  putProwlarr,
  updateConnector,
  updateInstance,
} from './api';
import SearchPage from './SearchPage';

const NAV_ITEMS = ['연결 관리', '검색'] as const;

const EMPTY_PROWLARR: ProwlarrConfiguration = {
  configured: false,
  connector_enabled: true,
  base_url: null,
  api_key_configured: false,
  health_state: 'UNKNOWN',
};

export default function App() {
  const isNarrow = useMediaQuery('(max-width: 768px)');
  const [activeNav, setActiveNav] = useState('연결 관리');
  const [connectors, setConnectors] = useState<Connector[]>([]);
  const [instances, setInstances] = useState<Instance[]>([]);
  const [connectorId, setConnectorId] = useState('');
  const [alias, setAlias] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [authState, setAuthState] = useState<'checking' | 'signed-out' | 'signed-in'>(
    'checking',
  );
  const [password, setPassword] = useState('');
  const [loginError, setLoginError] = useState<string | null>(null);
  const [isSigningIn, setIsSigningIn] = useState(false);
  const [editing, setEditing] = useState<Instance | null>(null);
  const [editAlias, setEditAlias] = useState('');
  const [editBaseUrl, setEditBaseUrl] = useState('');
  const [editApiKey, setEditApiKey] = useState('');
  const [editEnabled, setEditEnabled] = useState(true);
  const [editError, setEditError] = useState<string | null>(null);
  const [isEditing, setIsEditing] = useState(false);
  const [deleting, setDeleting] = useState<Instance | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [prowlarr, setProwlarr] = useState<ProwlarrConfiguration>(EMPTY_PROWLARR);
  const [prowlarrUrl, setProwlarrUrl] = useState('');
  const [prowlarrKey, setProwlarrKey] = useState('');
  const [prowlarrMessage, setProwlarrMessage] = useState<string | null>(null);
  const [prowlarrError, setProwlarrError] = useState<string | null>(null);
  const [isSavingProwlarr, setIsSavingProwlarr] = useState(false);
  const [isCheckingProwlarr, setIsCheckingProwlarr] = useState(false);
  const [applications, setApplications] = useState<ProwlarrApplication[]>([]);
  const [applicationInstanceId, setApplicationInstanceId] = useState('');
  const [applicationSyncLevel, setApplicationSyncLevel] = useState<
    'addOnly' | 'fullSync'
  >('addOnly');
  const [fullSyncConfirmed, setFullSyncConfirmed] = useState(false);
  const [applicationError, setApplicationError] = useState<string | null>(null);
  const [isLoadingApplications, setIsLoadingApplications] = useState(false);
  const [isCreatingApplication, setIsCreatingApplication] = useState(false);
  const [deletingApplication, setDeletingApplication] =
    useState<ProwlarrApplication | null>(null);
  const [isDeletingApplication, setIsDeletingApplication] = useState(false);
  const [applicationStateUncertain, setApplicationStateUncertain] = useState(false);

  const registrationChoices = useMemo(
    () =>
      connectors
        .filter(connector => connector.enabled && connector.instance_registration)
        .map(connector => ({
          value: connector.connector_id,
          label: `${connector.title} v${connector.supported_major}`,
        })),
    [connectors],
  );

  const applicationInstanceChoices = useMemo(
    () =>
      instances
        .filter(
          instance =>
            instance.enabled &&
            connectors.some(
              connector =>
                connector.connector_id === instance.connector_id && connector.enabled,
            ) &&
            !applications.some(application => application.instance_id === instance.instance_id),
        )
        .map(instance => ({value: instance.instance_id, label: instance.label})),
    [applications, connectors, instances],
  );

  useEffect(() => {
    let isCurrent = true;
    getSession()
      .then(() => loadConnections())
      .then(([loadedConnectors, loadedInstances, loadedProwlarr, loadedApplications]) => {
        if (!isCurrent) return;
        setConnectors(loadedConnectors);
        setInstances(loadedInstances);
        setProwlarr(loadedProwlarr);
        setApplications(loadedApplications);
        setProwlarrUrl(loadedProwlarr.base_url ?? '');
        const firstChoice = loadedConnectors.find(
          connector => connector.enabled && connector.instance_registration,
        );
        setConnectorId(firstChoice?.connector_id ?? '');
        setAuthState('signed-in');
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
  }, []);

  async function handleLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setLoginError(null);
    setIsSigningIn(true);
    try {
      await login(password);
      const [loadedConnectors, loadedInstances, loadedProwlarr, loadedApplications] =
        await loadConnections();
      setConnectors(loadedConnectors);
      setInstances(loadedInstances);
      setProwlarr(loadedProwlarr);
      setApplications(loadedApplications);
      setProwlarrUrl(loadedProwlarr.base_url ?? '');
      const firstChoice = loadedConnectors.find(
        connector => connector.enabled && connector.instance_registration,
      );
      setConnectorId(firstChoice?.connector_id ?? '');
      setPassword('');
      setAuthState('signed-in');
    } catch (reason) {
      setLoginError(readLoginError(reason));
    } finally {
      setIsSigningIn(false);
    }
  }

  async function handleLogout() {
    setError(null);
    try {
      await logout();
      setInstances([]);
      setConnectors([]);
      setProwlarr(EMPTY_PROWLARR);
      setApplications([]);
      setProwlarrUrl('');
      setAuthState('signed-out');
    } catch (reason) {
      setError(readError(reason));
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setIsSubmitting(true);
    try {
      await createInstance({
        connector_id: connectorId,
        alias,
        base_url: baseUrl,
        api_key: apiKey,
        enabled,
      });
      setInstances(await getInstances());
      setAlias('');
      setBaseUrl('');
    } catch (reason) {
      setError(readError(reason));
    } finally {
      setApiKey('');
      setIsSubmitting(false);
    }
  }

  async function handleConnectorChange(targetConnectorId: string, nextEnabled: boolean) {
    setError(null);
    const previous = connectors;
    setConnectors(current =>
      current.map(connector =>
        connector.connector_id === targetConnectorId
          ? {...connector, enabled: nextEnabled}
          : connector,
      ),
    );
    try {
      const updated = await updateConnector(targetConnectorId, nextEnabled);
      const nextConnectors = previous.map(connector =>
        connector.connector_id === targetConnectorId ? updated : connector,
      );
      setConnectors(nextConnectors);
      if (targetConnectorId === 'prowlarr') {
        setProwlarr(current => ({
          ...current,
          connector_enabled: nextEnabled,
          health_state: nextEnabled ? 'UNKNOWN' : 'DISABLED',
        }));
      }
      if (!nextEnabled && targetConnectorId === connectorId) {
        const firstChoice = nextConnectors.find(
          connector => connector.enabled && connector.instance_registration,
        );
        setConnectorId(firstChoice?.connector_id ?? '');
      }
    } catch (reason) {
      setConnectors(previous);
      setError(readError(reason));
    }
  }

  function openEdit(instance: Instance) {
    setEditing(instance);
    setEditAlias(instance.alias);
    setEditBaseUrl(instance.base_url);
    setEditApiKey('');
    setEditEnabled(instance.enabled);
    setEditError(null);
  }

  function closeEdit() {
    if (isEditing) return;
    setEditing(null);
    setEditApiKey('');
    setEditError(null);
  }

  async function handleEdit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editing) return;
    const changes = {
      ...(editAlias !== editing.alias ? {alias: editAlias} : {}),
      ...(editBaseUrl !== editing.base_url ? {base_url: editBaseUrl} : {}),
      ...(editApiKey.trim() ? {api_key: editApiKey} : {}),
      ...(editEnabled !== editing.enabled ? {enabled: editEnabled} : {}),
    };
    if (Object.keys(changes).length === 0) {
      closeEdit();
      return;
    }
    setEditError(null);
    setIsEditing(true);
    try {
      const updated = await updateInstance(editing.instance_id, changes);
      setInstances(current =>
        current.map(instance =>
          instance.instance_id === updated.instance_id ? updated : instance,
        ),
      );
      setEditing(null);
    } catch (reason) {
      setEditError(readError(reason));
    } finally {
      setEditApiKey('');
      setIsEditing(false);
    }
  }

  async function handleDelete() {
    if (!deleting) return;
    setError(null);
    setIsDeleting(true);
    try {
      await deleteInstance(deleting.instance_id);
      setInstances(current =>
        current.filter(instance => instance.instance_id !== deleting.instance_id),
      );
      setDeleting(null);
    } catch (reason) {
      setError(readError(reason));
    } finally {
      setIsDeleting(false);
    }
  }

  async function handleProwlarrSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setProwlarrError(null);
    setProwlarrMessage(null);
    setIsSavingProwlarr(true);
    try {
      const updated = await putProwlarr(
        prowlarrUrl,
        prowlarrKey.trim() ? prowlarrKey : undefined,
      );
      setProwlarr(updated);
      setProwlarrUrl(updated.base_url ?? '');
      setProwlarrMessage('Prowlarr 설정을 확인하고 저장했습니다.');
      if (!prowlarr.configured) setApplications(await getProwlarrApplications());
    } catch (reason) {
      setProwlarrError(readProwlarrError(reason));
    } finally {
      setProwlarrKey('');
      setIsSavingProwlarr(false);
    }
  }

  async function handleProwlarrCheck() {
    setProwlarrError(null);
    setProwlarrMessage(null);
    setIsCheckingProwlarr(true);
    try {
      const result = await checkProwlarr();
      setProwlarr(current => ({...current, health_state: result.state}));
      setProwlarrMessage(`Prowlarr 상태를 확인했습니다: ${healthStateLabel(result.state)}`);
    } catch (reason) {
      setProwlarrError(readProwlarrError(reason));
    } finally {
      setIsCheckingProwlarr(false);
    }
  }

  async function refreshApplications() {
    setApplicationError(null);
    setIsLoadingApplications(true);
    try {
      setApplications(await getProwlarrApplications());
      setApplicationStateUncertain(false);
    } catch (reason) {
      setApplicationError(readProwlarrError(reason));
    } finally {
      setIsLoadingApplications(false);
    }
  }

  async function handleCreateApplication(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setApplicationError(null);
    setIsCreatingApplication(true);
    try {
      await createProwlarrApplication(
        applicationInstanceId,
        applicationSyncLevel,
        fullSyncConfirmed,
      );
      setApplications(await getProwlarrApplications());
      setApplicationInstanceId('');
      setApplicationSyncLevel('addOnly');
      setFullSyncConfirmed(false);
    } catch (reason) {
      if (isUncertainMutation(reason)) setApplicationStateUncertain(true);
      setApplicationError(readProwlarrError(reason));
    } finally {
      setIsCreatingApplication(false);
    }
  }

  async function handleDeleteApplication() {
    if (!deletingApplication) return;
    setApplicationError(null);
    setIsDeletingApplication(true);
    try {
      await deleteProwlarrApplication(deletingApplication.application_id);
      setApplications(await getProwlarrApplications());
      setDeletingApplication(null);
    } catch (reason) {
      if (isUncertainMutation(reason)) setApplicationStateUncertain(true);
      setApplicationError(readProwlarrError(reason));
    } finally {
      setIsDeletingApplication(false);
    }
  }

  if (authState === 'checking') {
    return (
      <Center axis="both" padding={6} minHeight="100%">
        <Text>로그인 상태를 확인하는 중입니다.</Text>
      </Center>
    );
  }

  if (authState === 'signed-out') {
    return (
      <Center axis="both" padding={6} minHeight="100%">
        <VStack gap={4} hAlign="center" width="100%" maxWidth={400}>
          <VStack gap={1} hAlign="center">
            <Heading level={1}>ARR 오케스트레이터</Heading>
            <Text color="secondary">관리자 로그인이 필요합니다.</Text>
          </VStack>
          <Card padding={8} width="100%">
            <form onSubmit={handleLogin}>
              <VStack gap={4} hAlign="stretch">
                <VStack gap={1} hAlign="center">
                  <Heading level={2}>관리자 로그인</Heading>
                  <Text type="body" color="secondary" size="sm">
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
                  autoComplete="current-password"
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
              </VStack>
            </form>
          </Card>
        </VStack>
      </Center>
    );
  }

  return (
    <>
      <Layout
      height="fill"
      contentWidth={1440}
      header={
        <LayoutHeader hasDivider>
          <HStack vAlign="center">
            <StackItem size="fill">
              <Heading level={1}>ARR 오케스트레이터</Heading>
            </StackItem>
            <Button label="로그아웃" variant="ghost" onClick={handleLogout} />
          </HStack>
        </LayoutHeader>
      }
      start={
        isNarrow ? undefined : (
          <LayoutPanel hasDivider={false} width={260} padding={2}>
            <List density="balanced">
              {NAV_ITEMS.map(item => (
                <ListItem
                  key={item}
                  label={item}
                  isSelected={activeNav === item}
                  onClick={() => setActiveNav(item)}
                />
              ))}
            </List>
          </LayoutPanel>
        )
      }
      content={
        <LayoutContent padding={4}>
          <VStack gap={4}>
            {isNarrow && (
              <VStack hAlign="center">
                <TabList value={activeNav} onChange={setActiveNav}>
                  {NAV_ITEMS.map(item => (
                    <Tab key={item} value={item} label={item} />
                  ))}
                </TabList>
              </VStack>
            )}
            {activeNav === '검색' ? (
              <SearchPage
                connectors={connectors}
                instances={instances}
                prowlarr={prowlarr}
              />
            ) : (
              <>
                {error && <Text>오류: {error}</Text>}
                <Grid columns={{minWidth: 320}} gap={10}>
              <VStack gap={1}>
                <Heading level={3}>내장 커넥터</Heading>
                <Text type="supporting" color="secondary">
                  사용할 ARR 서비스 유형을 활성화합니다.
                </Text>
              </VStack>
              <List density="balanced">
                {connectors.map(connector => (
                  <ListItem
                    key={connector.connector_id}
                    label={connector.title}
                    description={`지원 버전 ${connector.supported_major}`}
                    endContent={
                      <Switch
                        label={`${connector.title} 활성화`}
                        isLabelHidden
                        value={connector.enabled}
                        changeAction={value =>
                          handleConnectorChange(connector.connector_id, value)
                        }
                      />
                    }
                  />
                ))}
              </List>
            </Grid>
            <Grid columns={{minWidth: 320}} gap={10}>
              <VStack gap={1}>
                <Heading level={3}>Prowlarr 설정</Heading>
                <Text type="supporting" color="secondary">
                  저장된 설정으로 Prowlarr 연결을 확인합니다.
                </Text>
              </VStack>
              <form onSubmit={handleProwlarrSave}>
                <VStack gap={4}>
                  {!prowlarr.connector_enabled && (
                    <Banner
                      status="info"
                      title="Prowlarr 커넥터가 비활성 상태입니다. 설정 유지보수는 계속할 수 있습니다."
                      container="card"
                    />
                  )}
                  {prowlarrError && (
                    <Banner status="error" title={prowlarrError} container="card" />
                  )}
                  {prowlarrMessage && (
                    <Banner status="success" title={prowlarrMessage} container="card" />
                  )}
                  <TextInput
                    label="Prowlarr 주소"
                    description="허용된 IP 주소의 HTTP 또는 HTTPS origin을 입력하세요."
                    placeholder="http://127.0.0.1:9696"
                    value={prowlarrUrl}
                    onChange={setProwlarrUrl}
                    isRequired
                  />
                  <TextInput
                    label={prowlarr.configured ? '새 Prowlarr API 키' : 'Prowlarr API 키'}
                    description={
                      prowlarr.configured ? '비워 두면 현재 API 키를 유지합니다.' : undefined
                    }
                    type="password"
                    value={prowlarrKey}
                    onChange={setProwlarrKey}
                    isRequired={!prowlarr.configured}
                  />
                  <HStack gap={2}>
                    <Button
                      label="Prowlarr 연결 확인 및 저장"
                      type="submit"
                      variant="primary"
                      isLoading={isSavingProwlarr}
                      isDisabled={
                        !prowlarrUrl ||
                        (!prowlarr.configured && !prowlarrKey) ||
                        isSavingProwlarr
                      }
                    />
                    <Button
                      label="저장된 Prowlarr 연결 확인"
                      variant="secondary"
                      onClick={handleProwlarrCheck}
                      isLoading={isCheckingProwlarr}
                      isDisabled={!prowlarr.configured || isCheckingProwlarr}
                    />
                  </HStack>
                  <Text type="supporting" color="secondary">
                    상태: {healthStateLabel(prowlarr.health_state)}
                  </Text>
                </VStack>
              </form>
            </Grid>
            <Grid columns={{minWidth: 320}} gap={10}>
              <VStack gap={1}>
                <Heading level={3}>새 ARR 연결</Heading>
                <Text type="supporting" color="secondary">
                  서비스 주소와 API 키를 확인한 후 연결을 저장합니다.
                </Text>
              </VStack>
              <form onSubmit={handleSubmit}>
                <VStack gap={4}>
                  <Selector
                    label="ARR 서비스"
                    options={registrationChoices}
                    value={connectorId}
                    onChange={setConnectorId}
                    isDisabled={registrationChoices.length === 0}
                  />
                  <TextInput label="별명" value={alias} onChange={setAlias} isRequired />
                  <TextInput
                    label="서비스 주소"
                    description="허용된 IP 주소의 HTTP 또는 HTTPS origin을 입력하세요."
                    placeholder="http://127.0.0.1:7878"
                    value={baseUrl}
                    onChange={setBaseUrl}
                    isRequired
                  />
                  <TextInput
                    label="API 키"
                    type="password"
                    value={apiKey}
                    onChange={setApiKey}
                    isRequired
                  />
                  <CheckboxInput label="연결 활성화" value={enabled} onChange={setEnabled} />
                  <HStack>
                    <Button
                      label="연결 확인 및 저장"
                      type="submit"
                      variant="primary"
                      isLoading={isSubmitting}
                      isDisabled={!connectorId || isSubmitting}
                    />
                  </HStack>
                </VStack>
              </form>
            </Grid>
            <Grid columns={{minWidth: 320}} gap={10}>
              <VStack gap={1}>
                <Heading level={3}>등록된 연결</Heading>
                <Text type="supporting" color="secondary">
                  서비스 이름과 별명으로 연결 대상을 구분합니다.
                </Text>
              </VStack>
              <List density="balanced">
                {isLoading && <ListItem label="연결을 불러오는 중입니다." />}
                {!isLoading && instances.length === 0 && (
                  <ListItem label="등록된 연결이 없습니다." />
                )}
                {instances.map(instance => (
                  <ListItem
                    key={instance.instance_id}
                    label={instance.label}
                    description={`${instance.base_url} · ${instance.enabled ? '활성' : '비활성'}`}
                    endContent={
                      <HStack gap={1}>
                        <Button
                          label={`${instance.label} 수정`}
                          variant="ghost"
                          size="sm"
                          onClick={() => openEdit(instance)}
                        >
                          수정
                        </Button>
                        <Button
                          label={`${instance.label} 삭제`}
                          variant="ghost"
                          size="sm"
                          onClick={() => setDeleting(instance)}
                        >
                          삭제
                        </Button>
                      </HStack>
                    }
                  />
                ))}
              </List>
            </Grid>
                {prowlarr.configured && (
                  <Grid columns={{minWidth: 320}} gap={10}>
                <VStack gap={1}>
                  <Heading level={3}>Prowlarr 애플리케이션</Heading>
                  <Text type="supporting" color="secondary">
                    Prowlarr가 ARR 유형과 기본 카테고리로 적합한 인덱서를 동기화합니다.
                  </Text>
                </VStack>
                <VStack gap={4}>
                  {applicationError && (
                    <Banner status="error" title={applicationError} container="card" />
                  )}
                  {applicationStateUncertain && (
                    <Banner
                      status="warning"
                      title="변경 결과를 확인할 수 없습니다. 새 변경 전에 목록을 새로고침하세요."
                      container="card"
                    />
                  )}
                  <form onSubmit={handleCreateApplication}>
                    <VStack gap={4}>
                      <Selector
                        label="ARR 연결"
                        options={applicationInstanceChoices}
                        value={applicationInstanceId}
                        onChange={setApplicationInstanceId}
                        isDisabled={
                          applicationInstanceChoices.length === 0 ||
                          !prowlarr.connector_enabled ||
                          applicationStateUncertain
                        }
                      />
                      <Selector
                        label="동기화 수준"
                        options={[
                          {value: 'addOnly', label: '추가 및 삭제만'},
                          {value: 'fullSync', label: '전체 동기화'},
                        ]}
                        value={applicationSyncLevel}
                        onChange={value => {
                          setApplicationSyncLevel(value as 'addOnly' | 'fullSync');
                          if (value !== 'fullSync') setFullSyncConfirmed(false);
                        }}
                        isDisabled={applicationStateUncertain}
                      />
                      {applicationSyncLevel === 'fullSync' && (
                        <VStack gap={2}>
                          <Banner
                            status="warning"
                            title="전체 동기화는 ARR의 인덱서 설정을 덮어쓸 수 있습니다."
                            container="card"
                          />
                          <CheckboxInput
                            label="덮어쓰기 위험을 이해했습니다."
                            value={fullSyncConfirmed}
                            onChange={setFullSyncConfirmed}
                          />
                        </VStack>
                      )}
                      <HStack gap={2}>
                        <Button
                          label="애플리케이션 추가"
                          type="submit"
                          variant="primary"
                          isLoading={isCreatingApplication}
                          isDisabled={
                            !applicationInstanceId ||
                            !prowlarr.connector_enabled ||
                            applicationStateUncertain ||
                            (applicationSyncLevel === 'fullSync' && !fullSyncConfirmed) ||
                            isCreatingApplication
                          }
                        />
                        <Button
                          label="애플리케이션 목록 새로고침"
                          variant="secondary"
                          onClick={refreshApplications}
                          isLoading={isLoadingApplications}
                          isDisabled={isLoadingApplications}
                        />
                      </HStack>
                    </VStack>
                  </form>
                  <List density="balanced">
                    {applications.length === 0 && (
                      <ListItem label="등록된 Prowlarr 애플리케이션이 없습니다." />
                    )}
                    {applications.map(application => (
                      <ListItem
                        key={application.application_id}
                        label={application.name}
                        description={`${application.instance_label ?? '연결 미확인'} · ${
                          application.sync_level === 'fullSync'
                            ? '전체 동기화'
                            : application.sync_level === 'addOnly'
                              ? '추가 및 삭제만'
                              : '동기화 안 함'
                        }`}
                        endContent={
                          <Button
                            label={`${application.name} 삭제`}
                            variant="ghost"
                            size="sm"
                            onClick={() => setDeletingApplication(application)}
                            isDisabled={applicationStateUncertain}
                          >
                            삭제
                          </Button>
                        }
                      />
                    ))}
                  </List>
                </VStack>
                  </Grid>
                )}
              </>
            )}
          </VStack>
        </LayoutContent>
      }
      />
      <Dialog
        isOpen={editing !== null}
        onOpenChange={open => !open && closeEdit()}
        purpose="form"
      >
        <form onSubmit={handleEdit}>
          <Layout
            header={
              <DialogHeader
                title="ARR 연결 수정"
                subtitle={editing?.label}
                onOpenChange={open => !open && closeEdit()}
              />
            }
            content={
              <LayoutContent>
                <VStack gap={4}>
                  {editError && <Banner status="error" title={editError} container="card" />}
                  <TextInput label="별명" value={editAlias} onChange={setEditAlias} isRequired />
                  <TextInput
                    label="서비스 주소"
                    value={editBaseUrl}
                    onChange={setEditBaseUrl}
                    isRequired
                  />
                  <TextInput
                    label="새 API 키"
                    description="비워 두면 현재 API 키를 유지합니다."
                    type="password"
                    value={editApiKey}
                    onChange={setEditApiKey}
                  />
                  <CheckboxInput
                    label="연결 활성화"
                    value={editEnabled}
                    onChange={setEditEnabled}
                  />
                </VStack>
              </LayoutContent>
            }
            footer={
              <LayoutFooter>
                <HStack gap={2} hAlign="end">
                  <Button label="취소" variant="secondary" onClick={closeEdit} />
                  <Button
                    label="변경 저장"
                    type="submit"
                    variant="primary"
                    isLoading={isEditing}
                  />
                </HStack>
              </LayoutFooter>
            }
          />
        </form>
      </Dialog>
      <AlertDialog
        isOpen={deleting !== null}
        onOpenChange={open => !open && !isDeleting && setDeleting(null)}
        title={`${deleting?.label ?? 'ARR 연결'} 삭제`}
        description="저장된 연결만 삭제합니다. 외부 ARR 서비스와 미디어는 변경하지 않습니다."
        actionLabel="연결 삭제"
        cancelLabel="취소"
        onAction={handleDelete}
        isActionLoading={isDeleting}
      />
      <AlertDialog
        isOpen={deletingApplication !== null}
        onOpenChange={open =>
          !open && !isDeletingApplication && setDeletingApplication(null)
        }
        title={`${deletingApplication?.name ?? 'Prowlarr 애플리케이션'} 삭제`}
        description={`${
          deletingApplication?.instance_label ?? '연결된 ARR'
        }의 Prowlarr 애플리케이션만 삭제합니다. ARR 연결은 유지합니다.`}
        actionLabel="애플리케이션 삭제"
        cancelLabel="취소"
        onAction={handleDeleteApplication}
        isActionLoading={isDeletingApplication}
      />
    </>
  );
}

function healthStateLabel(state: HealthState): string {
  if (state === 'ONLINE') return '온라인';
  if (state === 'OFFLINE') return '오프라인';
  if (state === 'UNAUTHORIZED') return '인증 필요';
  if (state === 'INCOMPATIBLE') return '호환되지 않음';
  if (state === 'DISABLED') return '비활성';
  return '확인되지 않음';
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

function readLoginError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return {
      INVALID_CREDENTIALS: '관리자 비밀번호가 올바르지 않습니다.',
      LOGIN_THROTTLED: '로그인 시도가 너무 많습니다. 잠시 후 다시 시도하세요.',
    }[reason.code] ?? '로그인하지 못했습니다.';
  }
  return '로그인하지 못했습니다.';
}

function readError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return {
      API_INCOMPATIBLE: 'ARR 서비스와 지원 버전을 확인하세요.',
      INSTANCE_DISABLED: '선택한 ARR 서비스가 비활성 상태입니다.',
      NOT_FOUND: '선택한 연결을 찾을 수 없습니다.',
      STATE_CONFLICT: '같은 설정이 이미 있거나 등록할 수 없습니다.',
      VALIDATION_ERROR: '입력 내용을 확인하세요.',
    }[reason.code] ?? '요청을 완료하지 못했습니다.';
  }
  return '요청을 완료하지 못했습니다.';
}

function readProwlarrError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return {
      API_INCOMPATIBLE: 'Prowlarr 서비스와 지원 버전을 확인하세요.',
      AUTH_FAILED: 'Prowlarr API 키를 확인하세요.',
      INSTANCE_DISABLED: 'Prowlarr와 선택한 ARR 연결을 활성화하세요.',
      NOT_FOUND: 'Prowlarr 애플리케이션을 찾을 수 없습니다.',
      STATE_CONFLICT: '먼저 Prowlarr 설정을 저장하세요.',
      UPSTREAM_TIMEOUT: 'Prowlarr 응답 시간이 초과되었습니다.',
      UPSTREAM_UNAVAILABLE: 'Prowlarr에 연결할 수 없습니다.',
      VALIDATION_ERROR: 'Prowlarr 입력 내용을 확인하세요.',
    }[reason.code] ?? 'Prowlarr 요청을 완료하지 못했습니다.';
  }
  return 'Prowlarr 요청을 완료하지 못했습니다.';
}

function isUncertainMutation(reason: unknown): boolean {
  return (
    reason instanceof ApiError &&
    ['UPSTREAM_TIMEOUT', 'UPSTREAM_UNAVAILABLE'].includes(reason.code)
  );
}

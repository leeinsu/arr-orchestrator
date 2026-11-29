import {FormEvent, useCallback, useEffect, useMemo, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Dialog, DialogHeader} from '@astryxdesign/core/Dialog';
import {Divider} from '@astryxdesign/core/Divider';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Grid} from '@astryxdesign/core/Grid';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutFooter,
  VStack,
} from '@astryxdesign/core/Layout';
import {Link} from '@astryxdesign/core/Link';
import {List, ListItem} from '@astryxdesign/core/List';
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@astryxdesign/core/SegmentedControl';
import {Selector} from '@astryxdesign/core/Selector';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Switch} from '@astryxdesign/core/Switch';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Table, TableColumn} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {Toolbar} from '@astryxdesign/core/Toolbar';
import {
  ApiError,
  AuditEvent,
  Connector,
  Instance,
  PasskeyCredential,
  PasskeyListResponse,
  ProwlarrApplication,
  ProwlarrConfiguration,
  RuntimeLogEntry,
  beginPasskeyRegistration,
  changePassword,
  checkProwlarr,
  createInstance,
  createProwlarrApplication,
  deleteInstance,
  deletePasskey,
  deleteProwlarrApplication,
  getAuditEvents,
  getInstances,
  getPasskeys,
  getProwlarrApplications,
  getRuntimeLogs,
  putProwlarr,
  renamePasskey,
  updateConnector,
  updateInstance,
  verifyPasskeyRegistration,
} from './api';
import {
  ThemeMode,
  auditOutcomeVariant,
  describeProwlarrSync,
  formatSafeDetails,
  formatTimestamp,
  healthDotVariant,
  healthStateLabel,
  logLevelVariant,
  readError,
  readPasskeyError,
  readPasswordChangeError,
  readProwlarrError,
} from './format';
import {
  getPasskeyCapabilities,
  isPasskeyApiAvailable,
  parseCreationOptions,
  serializePasskeyCredential,
  signalUnknownCredentialSafe,
  syncAcceptedCredentials,
} from './passkey';

type SettingsTab = 'connections' | 'general' | 'logs';

interface RuntimeLogRow extends RuntimeLogEntry {
  row_id: string;
}

const AUDIT_COLUMNS: TableColumn<AuditEvent>[] = [
  {
    key: 'created_at',
    header: '시각',
    renderCell: item => formatTimestamp(item.created_at),
  },
  {
    key: 'event_type',
    header: '이벤트',
    renderCell: item => (
      <Badge variant={auditOutcomeVariant(item.outcome)} label={item.event_type} />
    ),
  },
  {
    key: 'target_id',
    header: '대상',
    renderCell: item => `${item.target_type}:${item.target_id}`,
  },
  {
    key: 'safe_details',
    header: '상세',
    renderCell: item => formatSafeDetails(item.safe_details, item.outcome),
  },
];

const RUNTIME_LOG_COLUMNS: TableColumn<RuntimeLogRow>[] = [
  {
    key: 'timestamp',
    header: '시각',
    renderCell: item => formatTimestamp(item.timestamp),
  },
  {
    key: 'level',
    header: '레벨',
    renderCell: item => <Badge variant={logLevelVariant(item.level)} label={item.level} />,
  },
  {key: 'logger', header: '로거'},
  {key: 'message', header: '메시지'},
];

export interface SettingsPageProps {
  connectors: Connector[];
  setConnectors: React.Dispatch<React.SetStateAction<Connector[]>>;
  instances: Instance[];
  setInstances: React.Dispatch<React.SetStateAction<Instance[]>>;
  prowlarr: ProwlarrConfiguration;
  setProwlarr: React.Dispatch<React.SetStateAction<ProwlarrConfiguration>>;
  prowlarrUrl: string;
  setProwlarrUrl: React.Dispatch<React.SetStateAction<string>>;
  applications: ProwlarrApplication[];
  setApplications: React.Dispatch<React.SetStateAction<ProwlarrApplication[]>>;
  connectorId: string;
  setConnectorId: React.Dispatch<React.SetStateAction<string>>;
  isLoading: boolean;
  themeMode: ThemeMode;
  onThemeModeChange: (value: string) => void;
  auditEvents: AuditEvent[];
  setAuditEvents: React.Dispatch<React.SetStateAction<AuditEvent[]>>;
  runtimeLogs: RuntimeLogEntry[];
  setRuntimeLogs: React.Dispatch<React.SetStateAction<RuntimeLogEntry[]>>;
}

export default function SettingsPage({
  connectors,
  setConnectors,
  instances,
  setInstances,
  prowlarr,
  setProwlarr,
  prowlarrUrl,
  setProwlarrUrl,
  applications,
  setApplications,
  connectorId,
  setConnectorId,
  isLoading,
  themeMode,
  onThemeModeChange,
  auditEvents,
  setAuditEvents,
  runtimeLogs,
  setRuntimeLogs,
}: SettingsPageProps) {
  const [settingsTab, setSettingsTab] = useState<SettingsTab>('connections');
  const [alias, setAlias] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const [editing, setEditing] = useState<Instance | null>(null);
  const [editAlias, setEditAlias] = useState('');
  const [editBaseUrl, setEditBaseUrl] = useState('');
  const [editApiKey, setEditApiKey] = useState('');
  const [editEnabled, setEditEnabled] = useState(true);
  const [editError, setEditError] = useState<string | null>(null);
  const [isEditing, setIsEditing] = useState(false);
  const [deleting, setDeleting] = useState<Instance | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);

  const [prowlarrKey, setProwlarrKey] = useState('');
  const [prowlarrMessage, setProwlarrMessage] = useState<string | null>(null);
  const [prowlarrError, setProwlarrError] = useState<string | null>(null);
  const [isSavingProwlarr, setIsSavingProwlarr] = useState(false);
  const [isCheckingProwlarr, setIsCheckingProwlarr] = useState(false);

  const [applicationInstanceId, setApplicationInstanceId] = useState('');
  const [applicationSyncLevel, setApplicationSyncLevel] = useState<'addOnly' | 'fullSync'>(
    'addOnly',
  );
  const [fullSyncConfirmed, setFullSyncConfirmed] = useState(false);
  const [applicationError, setApplicationError] = useState<string | null>(null);
  const [isLoadingApplications, setIsLoadingApplications] = useState(false);
  const [isCreatingApplication, setIsCreatingApplication] = useState(false);
  const [deletingApplication, setDeletingApplication] =
    useState<ProwlarrApplication | null>(null);
  const [isDeletingApplication, setIsDeletingApplication] = useState(false);
  const [applicationStateUncertain, setApplicationStateUncertain] = useState(false);
  const [instanceFeedback, setInstanceFeedback] = useState<{
    status: 'success' | 'warning';
    title: string;
  } | null>(null);

  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [passwordMessage, setPasswordMessage] = useState<string | null>(null);
  const [isChangingPassword, setIsChangingPassword] = useState(false);

  const [logTab, setLogTab] = useState<'audit' | 'runtime'>('audit');
  const [logError, setLogError] = useState<string | null>(null);
  const [isLoadingLogs, setIsLoadingLogs] = useState(false);

  const [systemIsDark, setSystemIsDark] = useState<boolean>(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return false;
    }
    return window.matchMedia('(prefers-color-scheme: dark)').matches;
  });

  const [passkeyData, setPasskeyData] = useState<PasskeyListResponse | null>(null);
  const [isLoadingPasskeys, setIsLoadingPasskeys] = useState(false);
  const [passkeyCapabilitySupported, setPasskeyCapabilitySupported] = useState<boolean | null>(
    null,
  );
  const [passkeyName, setPasskeyName] = useState('');
  const [passkeyError, setPasskeyError] = useState<string | null>(null);
  const [passkeyMessage, setPasskeyMessage] = useState<string | null>(null);
  const [isRegisteringPasskey, setIsRegisteringPasskey] = useState(false);
  const [renamingPasskey, setRenamingPasskey] = useState<PasskeyCredential | null>(null);
  const [renamePasskeyValue, setRenamePasskeyValue] = useState('');
  const [renamePasskeyError, setRenamePasskeyError] = useState<string | null>(null);
  const [isRenamingPasskey, setIsRenamingPasskey] = useState(false);
  const [deletingPasskey, setDeletingPasskey] = useState<PasskeyCredential | null>(null);
  const [isDeletingPasskey, setIsDeletingPasskey] = useState(false);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)');
    setSystemIsDark(mediaQuery.matches);
    const handleChange = (event: MediaQueryListEvent) => {
      setSystemIsDark(event.matches);
    };
    mediaQuery.addEventListener('change', handleChange);
    return () => mediaQuery.removeEventListener('change', handleChange);
  }, []);

  const loadPasskeys = useCallback(async () => {
    setPasskeyError(null);
    setIsLoadingPasskeys(true);
    try {
      const data = await getPasskeys();
      setPasskeyData(data);
      await syncAcceptedCredentials(
        data.rp_id,
        data.user_id,
        data.credentials.map(item => item.id),
      );
    } catch (reason) {
      setPasskeyError(readPasskeyError(reason));
    } finally {
      setIsLoadingPasskeys(false);
    }
  }, []);

  useEffect(() => {
    if (settingsTab !== 'general') return;
    let active = true;
    void (async () => {
      const capabilities = await getPasskeyCapabilities();
      if (active) {
        setPasskeyCapabilitySupported(
          isPasskeyApiAvailable() && capabilities.passkeyPlatformAuthenticator !== false,
        );
      }
    })();
    void loadPasskeys();
    return () => {
      active = false;
    };
  }, [loadPasskeys, settingsTab]);

  const runtimeLogRows = useMemo<RuntimeLogRow[]>(
    () =>
      runtimeLogs.map((entry, index) => ({
        ...entry,
        row_id: `${index}-${entry.timestamp}`,
      })),
    [runtimeLogs],
  );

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

  async function refreshLogs() {
    setLogError(null);
    setIsLoadingLogs(true);
    try {
      const [auditResult, runtimeResult] = await Promise.allSettled([
        getAuditEvents(),
        getRuntimeLogs(),
      ]);
      if (auditResult.status === 'fulfilled' && Array.isArray(auditResult.value)) {
        setAuditEvents(auditResult.value);
      }
      if (runtimeResult.status === 'fulfilled' && Array.isArray(runtimeResult.value)) {
        setRuntimeLogs(runtimeResult.value);
      }
      if (auditResult.status === 'rejected' && runtimeResult.status === 'rejected') {
        setLogError('로그를 불러오지 못했습니다.');
      } else if (auditResult.status === 'rejected') {
        setLogError('감사 로그를 불러오지 못했습니다.');
      } else if (runtimeResult.status === 'rejected') {
        setLogError('애플리케이션 로그를 불러오지 못했습니다.');
      }
    } finally {
      setIsLoadingLogs(false);
    }
  }

  async function handlePasswordChange(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setPasswordError(null);
    setPasswordMessage(null);
    if (newPassword.length < 8) {
      setPasswordError('새 비밀번호는 8자 이상이어야 합니다.');
      return;
    }
    if (newPassword !== confirmPassword) {
      setPasswordError('새 비밀번호와 비밀번호 확인이 일치하지 않습니다.');
      return;
    }
    setIsChangingPassword(true);
    try {
      await changePassword(currentPassword, newPassword, confirmPassword);
      setPasswordMessage('관리자 비밀번호를 변경했습니다.');
    } catch (reason) {
      setPasswordError(readPasswordChangeError(reason));
    } finally {
      setCurrentPassword('');
      setNewPassword('');
      setConfirmPassword('');
      setIsChangingPassword(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setInstanceFeedback(null);
    setIsSubmitting(true);
    try {
      const created = await createInstance({
        connector_id: connectorId,
        alias,
        base_url: baseUrl,
        api_key: apiKey,
        enabled,
      });
      setInstances(await getInstances());
      if (prowlarr.configured) {
        try {
          setApplications(await getProwlarrApplications());
        } catch (reason) {
          setApplicationError(readProwlarrError(reason));
        }
      }
      setInstanceFeedback(describeProwlarrSync(created.prowlarr_sync_status));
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

  async function handleRegisterPasskey(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!isPasskeyApiAvailable()) {
      setPasskeyError('현재 브라우저는 패스키를 지원하지 않습니다.');
      return;
    }
    setPasskeyError(null);
    setPasskeyMessage(null);
    setIsRegisteringPasskey(true);
    try {
      const {challenge_id, public_key} = await beginPasskeyRegistration();
      const publicKey = parseCreationOptions(public_key);

      let credential: Credential | null;
      try {
        credential = await navigator.credentials.create({publicKey});
      } catch (reason) {
        if (reason instanceof Error) {
          if (reason.name === 'InvalidStateError') {
            setPasskeyError('이 기기 또는 계정의 패스키가 이미 등록되어 있습니다.');
          } else if (reason.name === 'SecurityError') {
            setPasskeyError('패스키 도메인 또는 HTTPS 설정이 올바르지 않습니다.');
          } else if (reason.name === 'NotAllowedError' || reason.name === 'AbortError') {
            setPasskeyError('패스키 등록이 취소되었습니다.');
          } else {
            setPasskeyError('패스키를 생성하지 못했습니다.');
          }
        }
        return;
      }

      const encoded = serializePasskeyCredential(credential);
      try {
        await verifyPasskeyRegistration(challenge_id, encoded, passkeyName);
        setPasskeyName('');
        setPasskeyMessage('새 패스키를 등록했습니다.');
        await loadPasskeys();
      } catch (reason) {
        await signalUnknownCredentialSafe(publicKey.rp.id, encoded.id);
        setPasskeyError(readPasskeyError(reason));
      }
    } catch (reason) {
      setPasskeyError(readPasskeyError(reason));
    } finally {
      setIsRegisteringPasskey(false);
    }
  }

  function openRenamePasskey(credential: PasskeyCredential) {
    setRenamingPasskey(credential);
    setRenamePasskeyValue(credential.name);
    setRenamePasskeyError(null);
  }

  function closeRenamePasskey() {
    if (isRenamingPasskey) return;
    setRenamingPasskey(null);
    setRenamePasskeyError(null);
  }

  async function handleRenamePasskey(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!renamingPasskey) return;
    const trimmed = renamePasskeyValue.trim();
    if (!trimmed) {
      setRenamePasskeyError('패스키 이름을 입력하세요.');
      return;
    }
    setRenamePasskeyError(null);
    setIsRenamingPasskey(true);
    try {
      await renamePasskey(renamingPasskey.id, trimmed);
      setRenamingPasskey(null);
      setPasskeyMessage('패스키 이름을 변경했습니다.');
      const updated = await getPasskeys();
      setPasskeyData(updated);
    } catch (reason) {
      setRenamePasskeyError(readPasskeyError(reason));
    } finally {
      setIsRenamingPasskey(false);
    }
  }

  async function handleDeletePasskey() {
    if (!deletingPasskey) return;
    setPasskeyError(null);
    setPasskeyMessage(null);
    setIsDeletingPasskey(true);
    try {
      await deletePasskey(deletingPasskey.id);
      setDeletingPasskey(null);
      setPasskeyMessage('패스키를 삭제했습니다.');
      await loadPasskeys();
    } catch (reason) {
      setPasskeyError(readPasskeyError(reason));
    } finally {
      setIsDeletingPasskey(false);
    }
  }

  return (
    <VStack gap={6}>
      <HStack vAlign="center" hAlign="between" gap={4} wrap="wrap">
        <VStack gap={1}>
          <Heading level={2}>설정</Heading>
          <Text type="supporting" color="secondary">
            Prowlarr 및 ARR 연결, 화면 테마, 관리자 보안, 시스템 로그를 관리합니다.
          </Text>
        </VStack>
        <SegmentedControl label="화면 테마" value={themeMode} onChange={onThemeModeChange}>
          <SegmentedControlItem value="system" label="시스템" />
          <SegmentedControlItem value="light" label="라이트" />
          <SegmentedControlItem value="dark" label="다크" />
        </SegmentedControl>
      </HStack>

      <TabList
        value={settingsTab}
        onChange={value => setSettingsTab(value as SettingsTab)}
        hasDivider
      >
        <Tab value="connections" label="연결" />
        <Tab value="general" label="일반 및 보안" />
        <Tab value="logs" label="로그" />
      </TabList>

      {settingsTab === 'connections' && (
        <VStack gap={6}>
          {error && <Banner status="error" title={error} container="card" />}

          <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
            <VStack gap={2}>
              <Heading level={3}>Prowlarr 설정</Heading>
              <Text type="supporting" color="secondary">
                검색과 직접 다운로드에 사용할 Prowlarr 연결을 확인하고 저장합니다.
              </Text>
              <HStack gap={2} vAlign="center">
                <StatusDot
                  variant={healthDotVariant(prowlarr.health_state)}
                  label={`Prowlarr 상태: ${healthStateLabel(prowlarr.health_state)}`}
                />
                <Text type="supporting" color="secondary">
                  상태: {healthStateLabel(prowlarr.health_state)}
                </Text>
              </HStack>
            </VStack>
            <form onSubmit={handleProwlarrSave}>
              <FormLayout>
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
                <HStack gap={2} wrap="wrap">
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
              </FormLayout>
            </form>
          </Grid>

          <Divider />

          <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
            <VStack gap={1}>
              <Heading level={3}>등록된 연결</Heading>
              <Text type="supporting" color="secondary">
                서비스 이름과 별명으로 등록된 ARR 연결을 수정하거나 삭제합니다.
              </Text>
            </VStack>
            {isLoading ? (
              <List density="balanced">
                <ListItem label="연결을 불러오는 중입니다." />
              </List>
            ) : instances.length === 0 ? (
              <EmptyState
                isCompact
                title="등록된 ARR 연결이 없습니다."
                description="아래 새 ARR 연결 양식에서 Sonarr, Radarr, Lidarr 또는 Whisparr를 추가하세요."
              />
            ) : (
              <List density="balanced" hasDividers>
                {instances.map(instance => (
                  <ListItem
                    key={instance.instance_id}
                    label={
                      <Link
                        href={instance.base_url}
                        isExternalLink
                        newTabLabel="(새 탭에서 열림)"
                        weight="medium"
                      >
                        {instance.label}
                      </Link>
                    }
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
            )}
          </Grid>

          <Divider />

          <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
            <VStack gap={1}>
              <Heading level={3}>새 ARR 연결</Heading>
              <Text type="supporting" color="secondary">
                서비스 주소와 API 키를 확인한 후 저장합니다. Prowlarr가 설정되어 있으면 새 ARR
                연결을 Prowlarr 애플리케이션에 자동으로 연동합니다.
              </Text>
            </VStack>
            <form onSubmit={handleSubmit}>
              <FormLayout>
                {instanceFeedback && (
                  <Banner
                    status={instanceFeedback.status}
                    title={instanceFeedback.title}
                    container="card"
                  />
                )}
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
              </FormLayout>
            </form>
          </Grid>

          <Divider />

          <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
            <VStack gap={1}>
              <Heading level={3}>내장 커넥터</Heading>
              <Text type="supporting" color="secondary">
                사용할 ARR 서비스 유형을 활성화하거나 비활성화합니다.
              </Text>
            </VStack>
            <List density="balanced" hasDividers>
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

          {prowlarr.configured && (
            <>
              <Divider />
              <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
                <VStack gap={1}>
                  <Heading level={3}>Prowlarr 애플리케이션</Heading>
                  <Text type="supporting" color="secondary">
                    자동 연동된 Prowlarr 애플리케이션을 확인하고 필요할 때 수동으로 추가합니다.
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
                    <FormLayout>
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
                      <HStack gap={2} wrap="wrap">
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
                    </FormLayout>
                  </form>
                  <List density="balanced" hasDividers>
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
            </>
          )}
        </VStack>
      )}

      {settingsTab === 'general' && (
        <VStack gap={6}>
          <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
            <VStack gap={1}>
              <Heading level={3}>화면 테마</Heading>
              <Text type="supporting" color="secondary">
                시스템 설정에 맞추거나 라이트·다크 모드를 선택합니다.
              </Text>
            </VStack>
            <Selector
              label="색상 모드"
              options={[
                {
                  value: 'system',
                  label: `시스템 기본 (${systemIsDark ? '현재 다크' : '현재 라이트'})`,
                },
                {value: 'light', label: '라이트 모드'},
                {value: 'dark', label: '다크 모드'},
              ]}
              value={themeMode}
              onChange={onThemeModeChange}
            />
          </Grid>

          <Divider />

          <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
            <VStack gap={1}>
              <Heading level={3}>패스키</Heading>
              <Text type="supporting" color="secondary">
                HTTPS 도메인 또는 localhost 환경에서 비밀번호 없이 로그인할 수 있는 패스키를
                등록하고 관리합니다.
              </Text>
            </VStack>
            <VStack gap={4}>
              {passkeyError && <Banner status="error" title={passkeyError} container="card" />}
              {passkeyMessage && (
                <Banner status="success" title={passkeyMessage} container="card" />
              )}
              {passkeyData && !passkeyData.supported && (
                <Banner
                  status="info"
                  title={
                    passkeyData.unsupported_reason ??
                    '패스키는 HTTPS 도메인 또는 localhost 환경에서만 등록할 수 있습니다.'
                  }
                  container="card"
                />
              )}
              {passkeyData?.supported && passkeyCapabilitySupported === false && (
                <Banner
                  status="info"
                  title="현재 브라우저 또는 기기에서 패스키 인증기를 사용할 수 없습니다."
                  container="card"
                />
              )}
              {(!passkeyData || passkeyData.supported) && passkeyCapabilitySupported !== false && (
                <form onSubmit={handleRegisterPasskey}>
                  <FormLayout>
                    <TextInput
                      label="패스키 이름 (선택)"
                      placeholder="예: MacBook Touch ID"
                      value={passkeyName}
                      onChange={setPasskeyName}
                      isOptional
                    />
                    <HStack gap={2} wrap="wrap">
                      <Button
                        label="패스키 등록"
                        type="submit"
                        variant="primary"
                        isLoading={isRegisteringPasskey}
                        isDisabled={
                          isRegisteringPasskey ||
                          isLoadingPasskeys ||
                          !passkeyData?.supported
                        }
                      />
                    </HStack>
                  </FormLayout>
                </form>
              )}
              {isLoadingPasskeys && !passkeyData ? (
                <List density="balanced">
                  <ListItem label="패스키 목록을 불러오는 중입니다." />
                </List>
              ) : (passkeyData?.credentials.length ?? 0) === 0 ? (
                <EmptyState
                  isCompact
                  title="등록된 패스키가 없습니다."
                  description="패스키를 등록하면 로그인 화면에서 빠르게 인증할 수 있습니다."
                />
              ) : (
                <List density="balanced" hasDividers>
                  {passkeyData!.credentials.map(item => (
                    <ListItem
                      key={item.id}
                      label={item.name}
                      description={`등록: ${formatTimestamp(item.created_at)} · 마지막 사용: ${
                        item.last_used_at ? formatTimestamp(item.last_used_at) : '사용 기록 없음'
                      } · ${item.credential_backed_up ? '동기화됨' : '기기 전용'}`}
                      endContent={
                        <HStack gap={1}>
                          <Button
                            label={`${item.name} 이름 변경`}
                            variant="ghost"
                            size="sm"
                            onClick={() => openRenamePasskey(item)}
                          >
                            이름 변경
                          </Button>
                          <Button
                            label={`${item.name} 삭제`}
                            variant="ghost"
                            size="sm"
                            onClick={() => setDeletingPasskey(item)}
                          >
                            삭제
                          </Button>
                        </HStack>
                      }
                    />
                  ))}
                </List>
              )}
            </VStack>
          </Grid>

          <Divider />

          <Grid columns={{minWidth: 300, max: 2}} gap={6} align="start">
            <VStack gap={1}>
              <Heading level={3}>관리자 비밀번호 변경</Heading>
              <Text type="supporting" color="secondary">
                현재 비밀번호를 확인한 뒤 새 관리자 비밀번호로 변경합니다.
              </Text>
            </VStack>
            <form onSubmit={handlePasswordChange}>
              <FormLayout>
                {passwordError && (
                  <Banner status="error" title={passwordError} container="card" />
                )}
                {passwordMessage && (
                  <Banner status="success" title={passwordMessage} container="card" />
                )}
                <TextInput
                  label="현재 비밀번호"
                  type="password"
                  autoComplete="current-password"
                  value={currentPassword}
                  onChange={setCurrentPassword}
                  isRequired
                />
                <TextInput
                  label="새 비밀번호"
                  description="8자 이상 입력하세요."
                  type="password"
                  autoComplete="new-password"
                  value={newPassword}
                  onChange={setNewPassword}
                  isRequired
                />
                <TextInput
                  label="새 비밀번호 확인"
                  type="password"
                  autoComplete="new-password"
                  value={confirmPassword}
                  onChange={setConfirmPassword}
                  isRequired
                />
                <HStack>
                  <Button
                    label="비밀번호 변경"
                    type="submit"
                    variant="primary"
                    isLoading={isChangingPassword}
                    isDisabled={
                      !currentPassword ||
                      !newPassword ||
                      !confirmPassword ||
                      isChangingPassword
                    }
                  />
                </HStack>
              </FormLayout>
            </form>
          </Grid>
        </VStack>
      )}

      {settingsTab === 'logs' && (
        <VStack gap={4}>
          <VStack gap={1}>
            <Heading level={3}>로그</Heading>
            <Text type="supporting" color="secondary">
              최근 감사 로그와 애플리케이션 런타임 로그를 확인합니다.
            </Text>
          </VStack>
          {logError && <Banner status="error" title={logError} container="card" />}
          <Toolbar
            label="로그 필터 및 새로고침"
            size="sm"
            startContent={
              <SegmentedControl
                label="로그 유형"
                value={logTab}
                onChange={value => setLogTab(value as 'audit' | 'runtime')}
              >
                <SegmentedControlItem value="audit" label="감사 로그" />
                <SegmentedControlItem value="runtime" label="애플리케이션 로그" />
              </SegmentedControl>
            }
            endContent={
              <Button
                label="로그 새로고침"
                variant="secondary"
                isLoading={isLoadingLogs}
                isDisabled={isLoadingLogs}
                onClick={() => void refreshLogs()}
              >
                새로고침
              </Button>
            }
          />
          {logTab === 'audit' ? (
            auditEvents.length > 0 ? (
              <Table
                data={auditEvents}
                columns={AUDIT_COLUMNS}
                idKey="event_id"
                density="compact"
                hasHover
                textOverflow="wrap"
              />
            ) : (
              <EmptyState
                isCompact
                title="표시할 감사 로그가 없습니다."
                description="연결 저장, 등록, 다운로드 작업이 실행되면 여기에 기록됩니다."
              />
            )
          ) : runtimeLogRows.length > 0 ? (
            <Table
              data={runtimeLogRows}
              columns={RUNTIME_LOG_COLUMNS}
              idKey="row_id"
              density="compact"
              hasHover
              textOverflow="wrap"
            />
          ) : (
            <EmptyState
              isCompact
              title="표시할 애플리케이션 로그가 없습니다."
              description="백엔드 워커 또는 ARR 통신 로그가 수집되면 여기에 표시됩니다."
            />
          )}
        </VStack>
      )}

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
                <FormLayout>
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
                </FormLayout>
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

      <Dialog
        isOpen={renamingPasskey !== null}
        onOpenChange={open => !open && closeRenamePasskey()}
        purpose="form"
      >
        <form onSubmit={handleRenamePasskey}>
          <Layout
            header={
              <DialogHeader
                title="패스키 이름 변경"
                subtitle={renamingPasskey?.name}
                onOpenChange={open => !open && closeRenamePasskey()}
              />
            }
            content={
              <LayoutContent>
                <FormLayout>
                  {renamePasskeyError && (
                    <Banner status="error" title={renamePasskeyError} container="card" />
                  )}
                  <TextInput
                    label="패스키 이름"
                    value={renamePasskeyValue}
                    onChange={setRenamePasskeyValue}
                    isRequired
                  />
                </FormLayout>
              </LayoutContent>
            }
            footer={
              <LayoutFooter>
                <HStack gap={2} hAlign="end">
                  <Button label="취소" variant="secondary" onClick={closeRenamePasskey} />
                  <Button
                    label="저장"
                    type="submit"
                    variant="primary"
                    isLoading={isRenamingPasskey}
                  />
                </HStack>
              </LayoutFooter>
            }
          />
        </form>
      </Dialog>

      <AlertDialog
        isOpen={deletingPasskey !== null}
        onOpenChange={open => !open && !isDeletingPasskey && setDeletingPasskey(null)}
        title={`${deletingPasskey?.name ?? '패스키'} 삭제`}
        description="등록된 패스키를 삭제하면 해당 패스키로 더 이상 로그인할 수 없습니다."
        actionLabel="패스키 삭제"
        cancelLabel="취소"
        onAction={() => void handleDeletePasskey()}
        isActionLoading={isDeletingPasskey}
      />
    </VStack>
  );
}

function isUncertainMutation(reason: unknown): boolean {
  return (
    reason instanceof ApiError &&
    ['UPSTREAM_TIMEOUT', 'UPSTREAM_UNAVAILABLE'].includes(reason.code)
  );
}

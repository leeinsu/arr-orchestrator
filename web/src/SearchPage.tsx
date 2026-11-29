import {FormEvent, useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Dialog, DialogHeader} from '@astryxdesign/core/Dialog';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Grid} from '@astryxdesign/core/Grid';
import {useAnnounce} from '@astryxdesign/core/hooks';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutFooter,
  StackItem,
  VStack,
} from '@astryxdesign/core/Layout';
import {Section} from '@astryxdesign/core/Section';
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@astryxdesign/core/SegmentedControl';
import {Selector} from '@astryxdesign/core/Selector';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {
  Table,
  TableColumn,
  TableSortState,
  useTableSortable,
} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {Toolbar} from '@astryxdesign/core/Toolbar';
import {
  ApiError,
  Connector,
  Instance,
  InstanceCheck,
  MetadataMatch,
  ProwlarrConfiguration,
  RegistrationSettings,
  ReleaseCandidate,
  Submission,
  SubmissionState,
  cancelSubmission,
  checkInstance,
  getCandidateMatches,
  getRegistrationSettings,
  getSubmissions,
  markSubmissionSubmitted,
  reconcileSubmission,
  registerContent,
  rejectCandidateMatches,
  resubmitSubmission,
  searchDirect,
  searchManaged,
  submitDirect,
  submitFallback,
  submitManaged,
} from './api';
import {
  QueueTab,
  SUBMISSION_QUEUE_TAB,
  StatusBadgeSpec,
  formatBytes,
  formatTimestamp,
  generateRequestId,
  pickBestMetadataMatch,
  protocolLabel,
  queueStateBadge,
  readSearchError,
  routeLabel,
  stageLabel,
} from './format';

interface SearchPageProps {
  connectors: Connector[];
  instances: Instance[];
  prowlarr: ProwlarrConfiguration;
  onOpenSettings: () => void;
}

interface InstanceRegistrationDefaults {
  rootFolderId: string;
  qualityProfileId: string;
  metadataProfileId: string;
}

interface ActionBannerState {
  status: 'success' | 'info';
  title: string;
  description?: string;
}

const INSTANCE_DEFAULTS_STORAGE_KEY = 'arr-orchestrator-instance-defaults';

const BASE_RESULT_COLUMNS: TableColumn<ReleaseCandidate>[] = [
  {key: 'title', header: '제목', sortable: true},
  {key: 'indexer', header: '인덱서', sortable: true},
  {
    key: 'protocol',
    header: '방식',
    sortable: true,
    renderCell: item => protocolLabel(item.protocol),
  },
  {
    key: 'size',
    header: '크기',
    sortable: true,
    renderCell: item => formatBytes(item.size),
  },
  {
    key: 'seeders',
    header: '시드/피어',
    sortable: true,
    renderCell: item => `${item.seeders ?? '-'} / ${item.leechers ?? '-'}`,
  },
  {
    key: 'publish_time',
    header: '게시 시각',
    sortable: true,
    renderCell: item => formatTimestamp(item.publish_time),
  },
];

const ACTIVE_SUBMISSION_STATES = new Set<SubmissionState>([
  'READY',
  'LEASED',
  'SUBMITTING',
  'RETRY_WAIT',
]);

type CandidateStatus = 'registered' | 'already_registered' | 'failed' | 'unknown';

const FALLBACK_ERROR_CODES = new Set([
  'NO_METADATA_MATCH',
  'MATCH_REJECTED',
  'ARR_POLICY_REJECTED',
  'RELEASE_PUSH_UNSUPPORTED',
]);

type InstanceHealthState = InstanceCheck['state'] | 'PENDING';

function instanceHealthDescription(state: InstanceHealthState): string | undefined {
  if (state === 'PENDING') return '연결 상태를 확인하고 있습니다.';
  if (state === 'UNKNOWN') return '상태를 확인하지 못했습니다.';
  if (state === 'OFFLINE') return '오프라인 상태입니다.';
  if (state === 'UNAUTHORIZED') return '인증이 필요합니다.';
  if (state === 'INCOMPATIBLE') return '지원하지 않는 버전입니다.';
  if (state === 'DISABLED') return '비활성 상태입니다.';
  return undefined;
}

function canRetryInstanceHealth(state: InstanceHealthState | undefined): boolean {
  return state !== undefined && state !== 'PENDING' && state !== 'ONLINE';
}

export default function SearchPage({
  connectors,
  instances,
  prowlarr,
  onOpenSettings,
}: SearchPageProps) {
  const announce = useAnnounce();
  const [route, setRoute] = useState<'managed' | 'direct'>('managed');
  const [instanceId, setInstanceId] = useState('');
  const [managedResultInstanceId, setManagedResultInstanceId] = useState('');
  const [query, setQuery] = useState('');
  const [categoryIds, setCategoryIds] = useState('');
  const [indexerIds, setIndexerIds] = useState('');
  const [advancedOpen, setAdvancedOpen] = useState(false);

  const [results, setResults] = useState<ReleaseCandidate[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [actionBanner, setActionBanner] = useState<ActionBannerState | null>(null);
  const [hasSearched, setHasSearched] = useState(false);
  const [isSearching, setIsSearching] = useState(false);

  const [noMatchFallbackCandidate, setNoMatchFallbackCandidate] =
    useState<ReleaseCandidate | null>(null);

  const [settingsByInstance, setSettingsByInstance] = useState<
    Record<string, RegistrationSettings>
  >({});
  const [loadingSettingsIds, setLoadingSettingsIds] = useState<Record<string, boolean>>({});
  const [settingsErrors, setSettingsErrors] = useState<Record<string, string>>({});
  const [defaultsByInstance, setDefaultsByInstance] = useState<
    Record<string, InstanceRegistrationDefaults>
  >(readStoredDefaults);

  const [inFlightIds, setInFlightIds] = useState<Set<string>>(() => new Set());
  const [openingOptionsId, setOpeningOptionsId] = useState<string | null>(null);
  const [optionsCandidate, setOptionsCandidate] = useState<ReleaseCandidate | null>(null);
  const [optionsInstanceId, setOptionsInstanceId] = useState('');
  const [optionsMatches, setOptionsMatches] = useState<MetadataMatch[]>([]);
  const [optionsSelectedMatch, setOptionsSelectedMatch] = useState<MetadataMatch | null>(
    null,
  );
  const [searchOnAdd, setSearchOnAdd] = useState(false);
  const [registrationComplete, setRegistrationComplete] = useState(false);
  const [dialogError, setDialogError] = useState<string | null>(null);
  const [dialogAction, setDialogAction] = useState<
    'managed' | 'register' | 'fallback' | null
  >(null);

  const [queue, setQueue] = useState<Submission[]>([]);
  const [queueTab, setQueueTab] = useState<QueueTab>('queued');
  const [isQueueLoading, setIsQueueLoading] = useState(false);
  const [queueActionId, setQueueActionId] = useState<string | null>(null);
  const [resubmission, setResubmission] = useState<Submission | null>(null);
  const [sort, setSort] = useState<TableSortState<string>>([]);
  const [candidateStatuses, setCandidateStatuses] = useState<
    Record<string, CandidateStatus>
  >({});
  const [candidateRequestIds, setCandidateRequestIds] = useState<
    Record<string, string>
  >({});
  const [instanceHealth, setInstanceHealth] = useState<
    Record<string, InstanceHealthState>
  >({});

  const pendingDirectIdsRef = useRef<Record<string, string>>({});
  const pendingFallbackIdsRef = useRef<Record<string, string>>({});
  const pendingManagedRef = useRef<
    Record<string, {signature: string; requestId: string}>
  >({});
  const defaultsByInstanceRef = useRef(defaultsByInstance);
  defaultsByInstanceRef.current = defaultsByInstance;

  const sortPlugin = useTableSortable<ReleaseCandidate>({
    sort,
    onSortChange: setSort,
  });

  const sortedResults = useMemo(() => {
    if (sort.length === 0) return results;
    return [...results].sort((left, right) => {
      for (const entry of sort) {
        const cmp = compareReleaseCandidates(left, right, entry.sortKey, entry.direction);
        if (cmp !== 0) return cmp;
      }
      return 0;
    });
  }, [results, sort]);

  const hasActiveQueueItems = useMemo(
    () => queue.some(item => ACTIVE_SUBMISSION_STATES.has(item.state)),
    [queue],
  );

  const {queuedItems, downloadingItems, completedItems} = useMemo(() => {
    const queued: Submission[] = [];
    const downloading: Submission[] = [];
    const completed: Submission[] = [];
    for (const item of queue) {
      const targetTab = SUBMISSION_QUEUE_TAB[item.state];
      if (targetTab === 'queued') {
        queued.push(item);
      } else if (targetTab === 'downloading') {
        downloading.push(item);
      } else {
        completed.push(item);
      }
    }
    return {
      queuedItems: queued,
      downloadingItems: downloading,
      completedItems: completed,
    };
  }, [queue]);

  const activeQueueItems =
    queueTab === 'queued'
      ? queuedItems
      : queueTab === 'downloading'
        ? downloadingItems
        : completedItems;

  const eligibleInstances = useMemo(
    () =>
      instances.filter(
        instance =>
          instance.enabled &&
          connectors.some(
            connector =>
              connector.connector_id === instance.connector_id && connector.enabled,
          ),
      ),
    [connectors, instances],
  );

  const instanceChoices = useMemo(
    () =>
      eligibleInstances.map(instance => {
        const state = instanceHealth[instance.instance_id] ?? 'PENDING';
        return {
          value: instance.instance_id,
          label: instance.label,
          disabled: state !== 'ONLINE',
          description: instanceHealthDescription(state),
        };
      }),
    [eligibleInstances, instanceHealth],
  );

  const refreshInstanceHealth = useCallback(() => {
    let active = true;
    setInstanceHealth(current =>
      Object.fromEntries(
        eligibleInstances.map(instance => [
          instance.instance_id,
          current[instance.instance_id] ?? 'PENDING',
        ]),
      ),
    );
    eligibleInstances.forEach(instance => {
      void (async () => {
        try {
          const result = await checkInstance(instance.instance_id);
          if (active) {
            setInstanceHealth(current => ({
              ...current,
              [instance.instance_id]: result.state,
            }));
          }
        } catch {
          if (active) {
            setInstanceHealth(current => ({
              ...current,
              [instance.instance_id]: 'UNKNOWN',
            }));
          }
        }
      })();
    });
    return () => {
      active = false;
    };
  }, [eligibleInstances]);

  useEffect(() => {
    const cancel = refreshInstanceHealth();
    const refreshId = window.setInterval(refreshInstanceHealth, 60_000);
    return () => {
      cancel();
      window.clearInterval(refreshId);
    };
  }, [refreshInstanceHealth]);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const loaded = await getSubmissions();
        if (active && Array.isArray(loaded)) {
          setQueue(loaded);
        }
      } catch {
        // Ignore non-critical initial queue load failure
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!hasActiveQueueItems) return;
    let active = true;
    let inFlight = false;
    let consecutiveFailures = 0;
    const pollId = window.setInterval(() => {
      if (inFlight) return;
      inFlight = true;
      void (async () => {
        try {
          const nextQueue = await getSubmissions();
          consecutiveFailures = 0;
          if (active && Array.isArray(nextQueue)) {
            setQueue(nextQueue);
          }
        } catch (reason) {
          consecutiveFailures += 1;
          const authExpired =
            reason instanceof ApiError && reason.code === 'AUTH_REQUIRED';
          if (authExpired || consecutiveFailures >= 3) {
            window.clearInterval(pollId);
            if (active && authExpired) {
              setError('세션이 만료되었습니다. 다시 로그인하세요.');
            }
          }
        } finally {
          inFlight = false;
        }
      })();
    }, 2000);
    return () => {
      active = false;
      window.clearInterval(pollId);
    };
  }, [hasActiveQueueItems]);

  useEffect(() => {
    const state = instanceHealth[instanceId];
    if (instanceId && state !== undefined && state !== 'PENDING' && state !== 'ONLINE') {
      setInstanceId('');
    }
  }, [instanceHealth, instanceId]);

  // Auto-select the first ONLINE ARR instance so search is ready without extra clicks
  useEffect(() => {
    if (route !== 'managed' || instanceId) return;
    const firstOnline = eligibleInstances.find(
      instance => instanceHealth[instance.instance_id] === 'ONLINE',
    );
    if (firstOnline) {
      setInstanceId(firstOnline.instance_id);
    }
  }, [eligibleInstances, instanceHealth, instanceId, route]);

  const updateInstanceDefaults = useCallback(
    (
      targetInstanceId: string,
      updater: (current: InstanceRegistrationDefaults) => InstanceRegistrationDefaults,
    ) => {
      const prev = defaultsByInstanceRef.current[targetInstanceId] ?? {
        rootFolderId: '',
        qualityProfileId: '',
        metadataProfileId: '',
      };
      const nextDefaults = updater(prev);
      const updated = {...defaultsByInstanceRef.current, [targetInstanceId]: nextDefaults};
      defaultsByInstanceRef.current = updated;
      persistStoredDefaults(updated);
      setDefaultsByInstance(updated);
    },
    [],
  );

  const loadInstanceSettings = useCallback(
    async (
      targetInstanceId: string,
    ): Promise<{
      settings: RegistrationSettings;
      defaults: InstanceRegistrationDefaults;
    }> => {
      const cached = settingsByInstance[targetInstanceId];
      if (cached) {
        const resolved = resolveRegistrationDefaults(
          cached,
          defaultsByInstanceRef.current[targetInstanceId],
        );
        return {settings: cached, defaults: resolved};
      }
      setLoadingSettingsIds(current => ({...current, [targetInstanceId]: true}));
      setSettingsErrors(current => {
        const next = {...current};
        delete next[targetInstanceId];
        return next;
      });
      try {
        const settings = await getRegistrationSettings(targetInstanceId);
        setSettingsByInstance(current => ({...current, [targetInstanceId]: settings}));
        const resolved = resolveRegistrationDefaults(
          settings,
          defaultsByInstanceRef.current[targetInstanceId],
        );
        const updated = {...defaultsByInstanceRef.current, [targetInstanceId]: resolved};
        defaultsByInstanceRef.current = updated;
        persistStoredDefaults(updated);
        setDefaultsByInstance(updated);
        return {settings, defaults: resolved};
      } catch (reason) {
        setSettingsErrors(current => ({
          ...current,
          [targetInstanceId]: readSearchError(reason),
        }));
        throw reason;
      } finally {
        setLoadingSettingsIds(current => ({...current, [targetInstanceId]: false}));
      }
    },
    [settingsByInstance],
  );

  // Preload registration settings when an ONLINE ARR is chosen in managed mode
  useEffect(() => {
    if (route !== 'managed' || !instanceId) return;
    if (instanceHealth[instanceId] !== 'ONLINE') return;
    if (
      settingsByInstance[instanceId] ||
      loadingSettingsIds[instanceId] ||
      settingsErrors[instanceId]
    ) {
      return;
    }
    void loadInstanceSettings(instanceId).catch(() => undefined);
  }, [
    instanceHealth,
    instanceId,
    loadInstanceSettings,
    loadingSettingsIds,
    route,
    settingsByInstance,
    settingsErrors,
  ]);

  const activeSettings = instanceId ? settingsByInstance[instanceId] : undefined;
  const activeDefaults = instanceId ? defaultsByInstance[instanceId] : undefined;
  const activeSettingsLoading = instanceId ? Boolean(loadingSettingsIds[instanceId]) : false;
  const activeSettingsError = instanceId ? settingsErrors[instanceId] : undefined;

  const resultInstanceId = managedResultInstanceId || instanceId;
  const resultSettings = resultInstanceId
    ? settingsByInstance[resultInstanceId]
    : undefined;
  const resultDefaults = resultInstanceId
    ? defaultsByInstance[resultInstanceId]
    : undefined;
  const canQuickManagedDownload = resultSettings
    ? areRegistrationDefaultsComplete(resultSettings, resultDefaults)
    : false;
  const searchAvailable = prowlarr.configured && prowlarr.connector_enabled;

  const optionsSettings = optionsInstanceId
    ? settingsByInstance[optionsInstanceId]
    : undefined;
  const optionsDefaults = optionsInstanceId
    ? defaultsByInstance[optionsInstanceId]
    : undefined;
  const optionsCanSubmit =
    Boolean(optionsCandidate) &&
    Boolean(optionsSelectedMatch) &&
    Boolean(optionsSettings) &&
    areRegistrationDefaultsComplete(optionsSettings!, optionsDefaults);

  const isCandidateLocked = useCallback(
    (item: ReleaseCandidate) => {
      const mappedRequestId = candidateRequestIds[item.candidate_id];
      if (!mappedRequestId) return false;
      const queued = queue.find(entry => entry.request_id === mappedRequestId);
      if (!queued) return false;
      return queued.state === 'SUBMITTED' || ACTIVE_SUBMISSION_STATES.has(queued.state);
    },
    [candidateRequestIds, queue],
  );

  const handleRouteChange = (nextRoute: string) => {
    const typed = nextRoute === 'direct' ? 'direct' : 'managed';
    if (typed === route) return;
    setRoute(typed);
    setResults([]);
    setManagedResultInstanceId('');
    setHasSearched(false);
    setError(null);
    setActionBanner(null);
    setNoMatchFallbackCandidate(null);
    setCandidateStatuses({});
    setCandidateRequestIds({});
    closeOptionsDialog();
  };

  function closeOptionsDialog() {
    setOptionsCandidate(null);
    setOptionsInstanceId('');
    setOptionsMatches([]);
    setOptionsSelectedMatch(null);
    setSearchOnAdd(false);
    setRegistrationComplete(false);
    setDialogError(null);
    setDialogAction(null);
  }

  function addInFlight(candidateId: string) {
    setInFlightIds(current => {
      const next = new Set(current);
      next.add(candidateId);
      return next;
    });
  }

  function removeInFlight(candidateId: string) {
    setInFlightIds(current => {
      const next = new Set(current);
      next.delete(candidateId);
      return next;
    });
  }

  async function handleSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setActionBanner(null);
    setNoMatchFallbackCandidate(null);
    setCandidateStatuses({});
    setCandidateRequestIds({});
    closeOptionsDialog();

    let parsedCategories: number[];
    let parsedIndexers: number[];
    try {
      parsedCategories = parseIds(categoryIds, true);
      parsedIndexers = parseIds(indexerIds, false);
    } catch (reason) {
      setAdvancedOpen(true);
      setError(reason instanceof Error ? reason.message : '필터 값을 확인하세요.');
      return;
    }

    setIsSearching(true);
    try {
      const candidates =
        route === 'managed'
          ? await searchManaged(instanceId, query.trim(), parsedIndexers)
          : await searchDirect(query.trim(), parsedCategories, parsedIndexers);
      setResults(candidates);
      setManagedResultInstanceId(route === 'managed' ? instanceId : '');
      setHasSearched(true);
      if (route === 'managed' && instanceId && !settingsByInstance[instanceId]) {
        void loadInstanceSettings(instanceId).catch(() => undefined);
      }
    } catch (reason) {
      setError(readSearchError(reason));
      setResults([]);
      setManagedResultInstanceId('');
      setHasSearched(false);
    } finally {
      setIsSearching(false);
    }
  }

  async function handleDirectDownload(candidate: ReleaseCandidate) {
    setError(null);
    setActionBanner(null);
    addInFlight(candidate.candidate_id);
    try {
      const requestId =
        pendingDirectIdsRef.current[candidate.candidate_id] || generateRequestId();
      pendingDirectIdsRef.current[candidate.candidate_id] = requestId;
      const nextSubmission = await submitDirect({
        request_id: requestId,
        candidate_id: candidate.candidate_id,
      });
      delete pendingDirectIdsRef.current[candidate.candidate_id];
      setQueue(items => replaceQueueItem(items, nextSubmission));
      setCandidateStatuses(current => {
        const next = {...current};
        delete next[candidate.candidate_id];
        return next;
      });
      setCandidateRequestIds(current => ({
        ...current,
        [candidate.candidate_id]: nextSubmission.request_id,
      }));
      setActionBanner({
        status: 'success',
        title: '직접 다운로드 요청이 대기열에 등록되었습니다.',
        description: `${candidate.title} · 상태: ${nextSubmission.state} · 요청 ID: ${nextSubmission.request_id}`,
      });
      announce('직접 다운로드 요청이 대기열에 등록되었습니다.');
    } catch (reason) {
      setCandidateStatuses(current => ({
        ...current,
        [candidate.candidate_id]:
          reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
            ? 'unknown'
            : 'failed',
      }));
      setError(readSearchError(reason));
      announce('직접 다운로드 요청을 등록하지 못했습니다.', 'assertive');
    } finally {
      removeInFlight(candidate.candidate_id);
    }
  }

  async function executeManagedSubmit(
    candidate: ReleaseCandidate,
    match: MetadataMatch,
    defaults: InstanceRegistrationDefaults,
  ): Promise<Submission> {
    const signature = `${match.canonical_id}:${defaults.rootFolderId}:${defaults.qualityProfileId}:${defaults.metadataProfileId}`;
    const existingPending = pendingManagedRef.current[candidate.candidate_id];
    const requestId =
      existingPending && existingPending.signature === signature
        ? existingPending.requestId
        : generateRequestId();
    pendingManagedRef.current[candidate.candidate_id] = {signature, requestId};

    const nextSubmission = await submitManaged({
      request_id: requestId,
      candidate_id: candidate.candidate_id,
      canonical_id: match.canonical_id,
      root_folder_id: Number(defaults.rootFolderId),
      quality_profile_id: Number(defaults.qualityProfileId),
      ...(defaults.metadataProfileId
        ? {metadata_profile_id: Number(defaults.metadataProfileId)}
        : {}),
    });
    delete pendingManagedRef.current[candidate.candidate_id];
    setQueue(items => replaceQueueItem(items, nextSubmission));
    setCandidateStatuses(current => {
      const next = {...current};
      delete next[candidate.candidate_id];
      return next;
    });
    setCandidateRequestIds(current => ({
      ...current,
      [candidate.candidate_id]: nextSubmission.request_id,
    }));
    setNoMatchFallbackCandidate(current =>
      current?.candidate_id === candidate.candidate_id ? null : current,
    );
    setActionBanner({
      status: 'success',
      title: '관리 다운로드 요청이 대기열에 등록되었습니다.',
      description: `${match.title} · 상태: ${nextSubmission.state} · 요청 ID: ${nextSubmission.request_id}`,
    });
    announce('관리 다운로드 요청이 대기열에 등록되었습니다.');
    return nextSubmission;
  }

  async function handleManagedQuickDownload(candidate: ReleaseCandidate) {
    const targetInstanceId = managedResultInstanceId || instanceId;
    if (!targetInstanceId) {
      setError('검색 대상 ARR 정보를 찾을 수 없습니다. 다시 검색하세요.');
      return;
    }
    setError(null);
    setActionBanner(null);
    setNoMatchFallbackCandidate(null);
    addInFlight(candidate.candidate_id);
    try {
      const {settings, defaults} = await loadInstanceSettings(targetInstanceId);
      if (!areRegistrationDefaultsComplete(settings, defaults)) {
        setError('선택한 ARR의 Root folder, Quality profile 또는 Metadata profile을 확인하세요.');
        return;
      }
      const nextMatches = await getCandidateMatches(candidate.candidate_id);
      const bestMatch = pickBestMetadataMatch(candidate.title, nextMatches);
      await executeManagedSubmit(candidate, bestMatch, defaults);
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === 'NO_METADATA_MATCH') {
        setNoMatchFallbackCandidate(candidate);
      }
      setCandidateStatuses(current => ({
        ...current,
        [candidate.candidate_id]:
          reason instanceof ApiError && reason.code === 'ALREADY_REGISTERED'
            ? 'already_registered'
            : reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
              ? 'unknown'
              : 'failed',
      }));
      setError(readSearchError(reason));
      announce('관리 다운로드 요청을 등록하지 못했습니다.', 'assertive');
    } finally {
      removeInFlight(candidate.candidate_id);
    }
  }

  async function handleFallbackCandidateDownload(candidate: ReleaseCandidate) {
    setError(null);
    setActionBanner(null);
    addInFlight(candidate.candidate_id);
    try {
      const requestId =
        pendingFallbackIdsRef.current[candidate.candidate_id] || generateRequestId();
      pendingFallbackIdsRef.current[candidate.candidate_id] = requestId;
      const nextSubmission = await submitFallback({
        request_id: requestId,
        candidate_id: candidate.candidate_id,
      });
      delete pendingFallbackIdsRef.current[candidate.candidate_id];
      setQueue(items => replaceQueueItem(items, nextSubmission));
      setCandidateStatuses(current => {
        const next = {...current};
        delete next[candidate.candidate_id];
        return next;
      });
      setCandidateRequestIds(current => ({
        ...current,
        [candidate.candidate_id]: nextSubmission.request_id,
      }));
      setNoMatchFallbackCandidate(null);
      setActionBanner({
        status: 'success',
        title: '직접 다운로드 요청이 대기열에 등록되었습니다.',
        description: `${candidate.title} · 상태: ${nextSubmission.state} · 요청 ID: ${nextSubmission.request_id}`,
      });
      announce('직접 다운로드 요청이 대기열에 등록되었습니다.');
    } catch (reason) {
      setCandidateStatuses(current => ({
        ...current,
        [candidate.candidate_id]:
          reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
            ? 'unknown'
            : 'failed',
      }));
      setError(readSearchError(reason));
      announce('직접 다운로드 요청을 등록하지 못했습니다.', 'assertive');
    } finally {
      removeInFlight(candidate.candidate_id);
    }
  }

  async function handleOpenManagedOptions(candidate: ReleaseCandidate) {
    const targetInstanceId = managedResultInstanceId || instanceId;
    if (!targetInstanceId) {
      setError('검색 대상 ARR 정보를 찾을 수 없습니다. 다시 검색하세요.');
      return;
    }
    setError(null);
    setActionBanner(null);
    setNoMatchFallbackCandidate(null);
    setOpeningOptionsId(candidate.candidate_id);
    try {
      const [, nextMatches] = await Promise.all([
        loadInstanceSettings(targetInstanceId),
        getCandidateMatches(candidate.candidate_id),
      ]);
      const bestMatch = pickBestMetadataMatch(candidate.title, nextMatches);
      setOptionsInstanceId(targetInstanceId);
      setOptionsCandidate(candidate);
      setOptionsMatches(nextMatches);
      setOptionsSelectedMatch(bestMatch);
      setSearchOnAdd(false);
      setRegistrationComplete(false);
      setDialogError(null);
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === 'NO_METADATA_MATCH') {
        setNoMatchFallbackCandidate(candidate);
      }
      setError(readSearchError(reason));
    } finally {
      setOpeningOptionsId(null);
    }
  }

  async function handleDialogManagedDownload() {
    if (
      !optionsCandidate ||
      !optionsSelectedMatch ||
      !optionsSettings ||
      !areRegistrationDefaultsComplete(optionsSettings, optionsDefaults)
    ) {
      return;
    }
    setDialogError(null);
    setDialogAction('managed');
    try {
      await executeManagedSubmit(optionsCandidate, optionsSelectedMatch, optionsDefaults!);
      closeOptionsDialog();
    } catch (reason) {
      setCandidateStatuses(current => ({
        ...current,
        [optionsCandidate.candidate_id]:
          reason instanceof ApiError && reason.code === 'ALREADY_REGISTERED'
            ? 'already_registered'
            : reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
              ? 'unknown'
              : 'failed',
      }));
      setDialogError(readSearchError(reason));
      announce('관리 다운로드 요청을 등록하지 못했습니다.', 'assertive');
    } finally {
      setDialogAction(null);
    }
  }

  async function handleDialogRegisterOnly() {
    if (
      !optionsCandidate ||
      !optionsSelectedMatch ||
      !optionsSettings ||
      !areRegistrationDefaultsComplete(optionsSettings, optionsDefaults)
    ) {
      return;
    }
    setDialogError(null);
    setDialogAction('register');
    try {
      await registerContent({
        candidate_id: optionsCandidate.candidate_id,
        canonical_id: optionsSelectedMatch.canonical_id,
        root_folder_id: Number(optionsDefaults!.rootFolderId),
        quality_profile_id: Number(optionsDefaults!.qualityProfileId),
        ...(optionsDefaults!.metadataProfileId
          ? {metadata_profile_id: Number(optionsDefaults!.metadataProfileId)}
          : {}),
        search_on_add: searchOnAdd,
      });
      setRegistrationComplete(true);
      setCandidateStatuses(current => ({
        ...current,
        [optionsCandidate.candidate_id]: 'registered',
      }));
      announce('ARR 관리 항목으로 등록되었습니다.');
    } catch (reason) {
      setCandidateStatuses(current => ({
        ...current,
        [optionsCandidate.candidate_id]:
          reason instanceof ApiError && reason.code === 'ALREADY_REGISTERED'
            ? 'already_registered'
            : reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
              ? 'unknown'
              : 'failed',
      }));
      setDialogError(
        reason instanceof ApiError && reason.code === 'UPSTREAM_UNAVAILABLE'
          ? 'ARR 응답을 확인할 수 없습니다.'
          : readSearchError(reason),
      );
      announce('ARR 관리 항목을 등록하지 못했습니다.', 'assertive');
    } finally {
      setDialogAction(null);
    }
  }

  async function handleDialogFallback() {
    if (!optionsCandidate) return;
    setDialogError(null);
    setDialogAction('fallback');
    try {
      await rejectCandidateMatches(optionsCandidate.candidate_id);
      const requestId =
        pendingFallbackIdsRef.current[optionsCandidate.candidate_id] || generateRequestId();
      pendingFallbackIdsRef.current[optionsCandidate.candidate_id] = requestId;
      const nextSubmission = await submitFallback({
        request_id: requestId,
        candidate_id: optionsCandidate.candidate_id,
      });
      delete pendingFallbackIdsRef.current[optionsCandidate.candidate_id];
      setQueue(items => replaceQueueItem(items, nextSubmission));
      setCandidateStatuses(current => {
        const next = {...current};
        delete next[optionsCandidate.candidate_id];
        return next;
      });
      setCandidateRequestIds(current => ({
        ...current,
        [optionsCandidate.candidate_id]: nextSubmission.request_id,
      }));
      setActionBanner({
        status: 'success',
        title: '직접 다운로드 요청이 대기열에 등록되었습니다.',
        description: `${optionsCandidate.title} · 상태: ${nextSubmission.state} · 요청 ID: ${nextSubmission.request_id}`,
      });
      announce('직접 다운로드 요청이 대기열에 등록되었습니다.');
      closeOptionsDialog();
    } catch (reason) {
      setDialogError(readSearchError(reason));
      announce('직접 다운로드 요청을 등록하지 못했습니다.', 'assertive');
    } finally {
      setDialogAction(null);
    }
  }

  async function handleQueueRefresh() {
    setError(null);
    setIsQueueLoading(true);
    try {
      setQueue(await getSubmissions());
    } catch (reason) {
      setError(readSearchError(reason));
    } finally {
      setIsQueueLoading(false);
    }
  }

  async function handleQueueAction(
    item: Submission,
    action: 'cancel' | 'mark-submitted' | 'reconcile' | 'fallback',
  ) {
    setError(null);
    setActionBanner(null);
    setQueueActionId(item.request_id);
    try {
      if (action === 'fallback') {
        const key = `parent:${item.request_id}`;
        const requestId = pendingFallbackIdsRef.current[key] || generateRequestId();
        pendingFallbackIdsRef.current[key] = requestId;
        const nextSubmission = await submitFallback({
          request_id: requestId,
          parent_request_id: item.request_id,
        });
        delete pendingFallbackIdsRef.current[key];
        setQueue(items => replaceQueueItem(items, nextSubmission));
        setActionBanner({
          status: 'success',
          title: '직접 다운로드 요청이 대기열에 등록되었습니다.',
          description: `${item.candidate_title} · 상태: ${nextSubmission.state} · 요청 ID: ${nextSubmission.request_id}`,
        });
        announce('직접 다운로드 요청이 대기열에 등록되었습니다.');
        return;
      }

      const nextSubmission =
        action === 'cancel'
          ? await cancelSubmission(item.request_id)
          : action === 'mark-submitted'
            ? await markSubmissionSubmitted(item.request_id)
            : await reconcileSubmission(item.request_id);
      setQueue(items => replaceQueueItem(items, nextSubmission));
      announce('대기열 상태를 업데이트했습니다.');
    } catch (reason) {
      setError(readSearchError(reason));
      announce('대기열 상태를 업데이트하지 못했습니다.', 'assertive');
    } finally {
      setQueueActionId(null);
    }
  }

  async function confirmResubmission() {
    if (!resubmission) return;
    const item = resubmission;
    setError(null);
    setQueueActionId(item.request_id);
    try {
      const nextSubmission = await resubmitSubmission(item.request_id, generateRequestId());
      setQueue(items => replaceQueueItem(items, nextSubmission));
      announce('대기열 상태를 업데이트했습니다.');
      setResubmission(null);
    } catch (reason) {
      setError(readSearchError(reason));
      announce('대기열 상태를 업데이트하지 못했습니다.', 'assertive');
    } finally {
      setQueueActionId(null);
    }
  }

  async function retryInstanceHealth(instance: Instance) {
    setInstanceHealth(current => ({...current, [instance.instance_id]: 'PENDING'}));
    try {
      const result = await checkInstance(instance.instance_id);
      setInstanceHealth(current => ({...current, [instance.instance_id]: result.state}));
    } catch {
      setInstanceHealth(current => ({...current, [instance.instance_id]: 'UNKNOWN'}));
    }
  }

  const columns = useMemo<TableColumn<ReleaseCandidate>[]>(
    () => [
      ...BASE_RESULT_COLUMNS,
      {
        key: 'candidate_id',
        header: route === 'direct' ? '다운로드' : '작업',
        renderCell: item => {
          const statusBadge = resolveCandidateBadge(
            item,
            candidateStatuses,
            candidateRequestIds,
            queue,
          );
          const isBusy = inFlightIds.has(item.candidate_id);
          const isLocked = isCandidateLocked(item);
          if (route === 'direct') {
            return (
              <HStack gap={2} vAlign="center" wrap="nowrap">
                <Button
                  label={`${item.title} 다운로드`}
                  size="sm"
                  variant="primary"
                  isLoading={isBusy}
                  isDisabled={isBusy || isLocked}
                  onClick={() => void handleDirectDownload(item)}
                >
                  다운로드
                </Button>
                {statusBadge && (
                  <Badge variant={statusBadge.variant} label={statusBadge.label} />
                )}
              </HStack>
            );
          }
          return (
            <HStack gap={2} vAlign="center" wrap="nowrap">
              <Button
                label={`${item.title} 다운로드`}
                size="sm"
                variant="primary"
                isLoading={isBusy}
                isDisabled={isBusy || !canQuickManagedDownload || isLocked}
                onClick={() => void handleManagedQuickDownload(item)}
              >
                다운로드
              </Button>
              <Button
                label={`${item.title} 등록 옵션`}
                size="sm"
                variant="secondary"
                isLoading={openingOptionsId === item.candidate_id}
                isDisabled={openingOptionsId !== null || isBusy}
                onClick={() => void handleOpenManagedOptions(item)}
              >
                등록 옵션
              </Button>
              {statusBadge && (
                <Badge variant={statusBadge.variant} label={statusBadge.label} />
              )}
            </HStack>
          );
        },
      },
    ],
    [
      canQuickManagedDownload,
      candidateRequestIds,
      candidateStatuses,
      inFlightIds,
      isCandidateLocked,
      loadInstanceSettings,
      managedResultInstanceId,
      instanceId,
      openingOptionsId,
      queue,
      route,
    ],
  );

  const matchColumns = useMemo<TableColumn<MetadataMatch>[]>(
    () => [
      {key: 'title', header: '제목'},
      {key: 'year', header: '연도', renderCell: item => item.year ?? '-'},
      {key: 'canonical_id', header: '메타데이터 ID'},
      {key: 'detail', header: '세부 정보', renderCell: item => item.detail || '-'},
      {
        key: 'action',
        header: '선택',
        renderCell: item => {
          const isSelected = optionsSelectedMatch?.canonical_id === item.canonical_id;
          return isSelected ? (
            <Badge variant="success" label="선택됨" />
          ) : (
            <Button
              label={`${item.title} 선택`}
              size="sm"
              variant="secondary"
              onClick={() => {
                setOptionsSelectedMatch(item);
                setRegistrationComplete(false);
                setDialogError(null);
              }}
            >
              선택
            </Button>
          );
        },
      },
    ],
    [optionsSelectedMatch?.canonical_id],
  );

  const queueColumns = useMemo<TableColumn<Submission>[]>(
    () => [
      {key: 'candidate_title', header: '릴리스'},
      {
        key: 'route',
        header: '경로',
        renderCell: item => routeLabel(item.route),
      },
      {
        key: 'state',
        header: '상태',
        renderCell: item => {
          const badge = queueStateBadge(item.state);
          return <Badge variant={badge.variant} label={badge.label} />;
        },
      },
      {
        key: 'stage',
        header: '단계',
        renderCell: item => stageLabel(item.stage),
      },
      {key: 'attempt_count', header: '시도'},
      {
        key: 'last_error_code',
        header: '오류 코드',
        renderCell: item => item.last_error_code ?? '-',
      },
      {
        key: 'action',
        header: '작업',
        renderCell: item => (
          <HStack gap={2} wrap="wrap">
            {item.state === 'SUBMISSION_UNKNOWN' && (
              <Button
                label={`${item.candidate_title} 상태 확인`}
                size="sm"
                variant="secondary"
                isLoading={queueActionId === item.request_id}
                isDisabled={queueActionId !== null}
                onClick={() => void handleQueueAction(item, 'reconcile')}
              >
                확인
              </Button>
            )}
            {item.state === 'SUBMISSION_UNKNOWN' && (
              <Button
                label={`${item.candidate_title} 제출 완료로 표시`}
                size="sm"
                variant="secondary"
                isLoading={queueActionId === item.request_id}
                isDisabled={queueActionId !== null}
                onClick={() => void handleQueueAction(item, 'mark-submitted')}
              >
                제출 완료
              </Button>
            )}
            {item.state === 'SUBMISSION_UNKNOWN' && (
              <Button
                label={`${item.candidate_title} 재제출`}
                size="sm"
                variant="secondary"
                isLoading={queueActionId === item.request_id}
                isDisabled={queueActionId !== null}
                onClick={() => setResubmission(item)}
              >
                재제출
              </Button>
            )}
            {canCancel(item) && (
              <Button
                label={`${item.candidate_title} 취소`}
                size="sm"
                variant="secondary"
                isLoading={queueActionId === item.request_id}
                isDisabled={queueActionId !== null}
                onClick={() => void handleQueueAction(item, 'cancel')}
              >
                취소
              </Button>
            )}
            {canFallback(item) && (
              <Button
                label={`${item.candidate_title} 직접 다운로드`}
                size="sm"
                variant="secondary"
                isLoading={queueActionId === item.request_id}
                isDisabled={queueActionId !== null}
                onClick={() => void handleQueueAction(item, 'fallback')}
              >
                직접 다운로드
              </Button>
            )}
          </HStack>
        ),
      },
    ],
    [queueActionId],
  );

  const unhealthyInstances = eligibleInstances.filter(instance =>
    canRetryInstanceHealth(instanceHealth[instance.instance_id]),
  );

  return (
    <VStack gap={6}>
      <HStack vAlign="center" hAlign="between" gap={4} wrap="wrap">
        <VStack gap={1}>
          <Heading level={2}>릴리스 검색</Heading>
          <Text type="supporting" color="secondary">
            원하는 항목을 검색해 버튼 한 번으로 ARR 등록 및 다운로드를 실행합니다.
          </Text>
        </VStack>
        <SegmentedControl label="검색 경로" value={route} onChange={handleRouteChange}>
          <SegmentedControlItem value="managed" label="ARR 관리 검색" />
          <SegmentedControlItem value="direct" label="Prowlarr 직접 검색" />
        </SegmentedControl>
      </HStack>

      {!searchAvailable && (
        <Banner
          status="warning"
          title="검색하려면 Prowlarr를 설정하고 커넥터를 활성화하세요."
          endContent={
            <Button
              label="설정으로 이동"
              size="sm"
              variant="secondary"
              onClick={onOpenSettings}
            />
          }
          container="card"
        />
      )}

      {unhealthyInstances.length > 0 && (
        <Banner
          status="warning"
          title="상태를 확인하지 못한 ARR 연결이 있습니다."
          description="연결 상태를 다시 확인하거나 설정에서 주소와 API 키를 점검하세요."
          endContent={
            <HStack gap={2} wrap="wrap">
              {unhealthyInstances.map(instance => (
                <Button
                  key={instance.instance_id}
                  label={`${instance.label} 연결 상태 다시 확인`}
                  size="sm"
                  variant="secondary"
                  onClick={() => void retryInstanceHealth(instance)}
                >
                  {instance.label} 다시 확인
                </Button>
              ))}
            </HStack>
          }
          container="card"
        />
      )}

      {error && <Banner status="error" title={error} container="card" />}

      {actionBanner && (
        <Banner
          status={actionBanner.status}
          title={actionBanner.title}
          description={actionBanner.description}
          isDismissable
          onDismiss={() => setActionBanner(null)}
          container="card"
        />
      )}

      {noMatchFallbackCandidate && (
        <Banner
          status="warning"
          title={`${noMatchFallbackCandidate.title}에 대한 ARR 메타데이터 후보가 없습니다.`}
          description="메타데이터를 찾지 못한 경우에도 Prowlarr에서 직접 다운로드할 수 있습니다."
          endContent={
            <Button
              label="Prowlarr 직접 다운로드"
              size="sm"
              variant="primary"
              isLoading={inFlightIds.has(noMatchFallbackCandidate.candidate_id)}
              isDisabled={inFlightIds.has(noMatchFallbackCandidate.candidate_id)}
              onClick={() => void handleFallbackCandidateDownload(noMatchFallbackCandidate)}
            />
          }
          container="card"
        />
      )}

      <Section variant="muted" padding={5}>
        <form onSubmit={handleSearch}>
          <FormLayout>
            {route === 'managed' ? (
              <Grid columns={{minWidth: 260, max: 2}} gap={4} align="end">
                <Selector
                  label="검색 대상 ARR"
                  options={instanceChoices}
                  value={instanceId}
                  onChange={setInstanceId}
                  isDisabled={!searchAvailable || instanceChoices.length === 0}
                />
                <TextInput
                  label="검색어"
                  value={query}
                  onChange={setQuery}
                  type="search"
                  enterKeyHint="search"
                  hasClear
                  isRequired
                />
              </Grid>
            ) : (
              <VStack gap={2}>
                <TextInput
                  label="검색어"
                  value={query}
                  onChange={setQuery}
                  type="search"
                  enterKeyHint="search"
                  hasClear
                  isRequired
                />
                <Text type="supporting" color="secondary">
                  직접 검색 결과에서 다운로드를 누르면 Prowlarr 다운로드 클라이언트로 바로
                  전송됩니다.
                </Text>
              </VStack>
            )}

            {route === 'managed' && instanceId && (
              <VStack gap={2}>
                {activeSettingsError && (
                  <Banner
                    status="error"
                    title={`ARR 기본 설정을 불러오지 못했습니다: ${activeSettingsError}`}
                    endContent={
                      <Button
                        label="기본 설정 다시 불러오기"
                        size="sm"
                        variant="secondary"
                        onClick={() => void loadInstanceSettings(instanceId)}
                      />
                    }
                    container="card"
                  />
                )}
                {activeSettingsLoading && !activeSettings && (
                  <Text type="supporting" color="secondary">
                    선택한 ARR의 Root folder와 Quality profile을 불러오는 중입니다.
                  </Text>
                )}
                {activeSettings && (
                  <>
                    {!areRegistrationDefaultsComplete(activeSettings, activeDefaults) && (
                      <Banner
                        status="warning"
                        title="ARR 등록 기본 설정이 완전하지 않아 1회 클릭 다운로드를 사용할 수 없습니다."
                        description="선택한 ARR에 Root folder, Quality profile 및 필요한 경우 Metadata profile이 있는지 확인하세요."
                        container="card"
                      />
                    )}
                    <Grid
                      columns={{minWidth: 220, max: 3, repeat: 'fit'}}
                      gap={4}
                      align="end"
                    >
                      <Selector
                        label="Root folder"
                        options={activeSettings.root_folders.map(item => ({
                          value: String(item.id),
                          label: item.path,
                        }))}
                        value={activeDefaults?.rootFolderId ?? ''}
                        onChange={value =>
                          updateInstanceDefaults(instanceId, current => ({
                            ...current,
                            rootFolderId: value,
                          }))
                        }
                        isDisabled={activeSettings.root_folders.length === 0}
                      />
                      <Selector
                        label="Quality profile"
                        options={activeSettings.quality_profiles.map(item => ({
                          value: String(item.id),
                          label: item.name,
                        }))}
                        value={activeDefaults?.qualityProfileId ?? ''}
                        onChange={value =>
                          updateInstanceDefaults(instanceId, current => ({
                            ...current,
                            qualityProfileId: value,
                          }))
                        }
                        isDisabled={activeSettings.quality_profiles.length === 0}
                      />
                      {activeSettings.metadata_profiles !== undefined && (
                        <Selector
                          label="Metadata profile"
                          options={activeSettings.metadata_profiles.map(item => ({
                            value: String(item.id),
                            label: item.name,
                          }))}
                          value={activeDefaults?.metadataProfileId ?? ''}
                          onChange={value =>
                            updateInstanceDefaults(instanceId, current => ({
                              ...current,
                              metadataProfileId: value,
                            }))
                          }
                          isDisabled={activeSettings.metadata_profiles.length === 0}
                          isRequired
                        />
                      )}
                    </Grid>
                  </>
                )}
              </VStack>
            )}

            <Collapsible
              trigger={<Text weight="medium">고급 필터</Text>}
              isOpen={advancedOpen}
              onOpenChange={setAdvancedOpen}
            >
              <Grid columns={{minWidth: 240, max: 2, repeat: 'fit'}} gap={4}>
                {route === 'direct' && (
                  <TextInput
                    label="카테고리 ID"
                    description="쉼표로 구분합니다. 비워 두면 모든 카테고리를 검색합니다."
                    value={categoryIds}
                    onChange={setCategoryIds}
                    inputMode="numeric"
                    isOptional
                  />
                )}
                <TextInput
                  label="인덱서 ID"
                  description="쉼표로 구분합니다. 비워 두면 모든 인덱서를 검색합니다."
                  value={indexerIds}
                  onChange={setIndexerIds}
                  inputMode="numeric"
                  isOptional
                />
              </Grid>
            </Collapsible>

            <HStack hAlign="end">
              <Button
                label="검색"
                type="submit"
                variant="primary"
                isLoading={isSearching}
                isDisabled={
                  !searchAvailable ||
                  !query.trim() ||
                  (route === 'managed' && !instanceId) ||
                  isSearching
                }
              />
            </HStack>
          </FormLayout>
        </form>
      </Section>

      {results.length > 0 && (
        <VStack gap={3}>
          <Toolbar
            label="검색 결과 도구 모음"
            size="sm"
            startContent={
              <HStack gap={2} vAlign="center">
                <Heading level={3}>검색 결과</Heading>
                <Badge label={results.length} variant="neutral" />
              </HStack>
            }
          />
          <Table
            data={sortedResults}
            columns={columns}
            plugins={{sort: sortPlugin}}
            idKey="candidate_id"
            density="compact"
            hasHover
            textOverflow="wrap"
          />
        </VStack>
      )}

      {hasSearched && results.length === 0 && (
        <EmptyState
          isCompact
          title="검색 결과가 없습니다."
          description="검색어나 고급 필터 조건을 조정한 뒤 다시 검색해 보세요."
        />
      )}

      <VStack gap={3}>
        <Toolbar
          label="다운로드 대기열 도구 모음"
          size="sm"
          startContent={
            <HStack gap={2} vAlign="center">
              <Heading level={3}>다운로드 현황</Heading>
              <Badge label={queue.length} variant="neutral" />
            </HStack>
          }
          endContent={
            <Button
              label="대기열 새로고침"
              variant="secondary"
              isLoading={isQueueLoading}
              isDisabled={isQueueLoading}
              onClick={() => void handleQueueRefresh()}
            >
              새로고침
            </Button>
          }
        />
        <TabList
          value={queueTab}
          onChange={value => setQueueTab(value as QueueTab)}
          hasDivider
        >
          <Tab
            value="queued"
            label="다운로드 대기열"
            endContent={<Badge label={queuedItems.length} variant="neutral" />}
          />
          <Tab
            value="downloading"
            label="다운로드 중"
            endContent={<Badge label={downloadingItems.length} variant="neutral" />}
          />
          <Tab
            value="completed"
            label="다운로드 완료"
            endContent={<Badge label={completedItems.length} variant="neutral" />}
          />
        </TabList>
        {activeQueueItems.length > 0 ? (
          <Table
            data={activeQueueItems}
            columns={queueColumns}
            idKey="request_id"
            density="compact"
            hasHover
            textOverflow="wrap"
          />
        ) : (
          <EmptyState
            isCompact
            title={
              queueTab === 'queued'
                ? '다운로드 대기열이 비어 있습니다.'
                : queueTab === 'downloading'
                  ? '다운로드 중인 항목이 없습니다.'
                  : '완료된 다운로드 항목이 없습니다.'
            }
            description={
              queueTab === 'queued'
                ? '검색 결과에서 다운로드를 누르면 대기 항목이 여기에 표시됩니다.'
                : queueTab === 'downloading'
                  ? '진행 중이거나 확인이 필요한 항목이 여기에 표시됩니다.'
                  : '제출 완료, 실패 또는 취소된 항목이 여기에 표시됩니다.'
            }
          />
        )}
      </VStack>

      <Dialog
        isOpen={optionsCandidate !== null}
        onOpenChange={open => !open && dialogAction === null && closeOptionsDialog()}
        purpose="form"
      >
        <Layout
          header={
            <DialogHeader
              title="등록 및 다운로드 옵션"
              subtitle={optionsCandidate?.title}
              onOpenChange={open => !open && dialogAction === null && closeOptionsDialog()}
            />
          }
          content={
            <LayoutContent>
              <VStack gap={4}>
                {dialogError && <Banner status="error" title={dialogError} container="card" />}
                {registrationComplete && (
                  <Banner
                    status="success"
                    title="ARR 관리 항목으로 등록되었습니다."
                    container="card"
                  />
                )}
                <VStack gap={2}>
                  <Heading level={4}>메타데이터 후보</Heading>
                  <Table
                    data={optionsMatches}
                    columns={matchColumns}
                    idKey="canonical_id"
                    density="compact"
                    hasHover
                    textOverflow="wrap"
                  />
                </VStack>
                {optionsSettings && optionsInstanceId && (
                  <Grid columns={{minWidth: 200, max: 3, repeat: 'fit'}} gap={4}>
                    <Selector
                      label="Root folder"
                      options={optionsSettings.root_folders.map(item => ({
                        value: String(item.id),
                        label: item.path,
                      }))}
                      value={optionsDefaults?.rootFolderId ?? ''}
                      onChange={value => {
                        updateInstanceDefaults(optionsInstanceId, current => ({
                          ...current,
                          rootFolderId: value,
                        }));
                        setRegistrationComplete(false);
                      }}
                      isDisabled={optionsSettings.root_folders.length === 0}
                    />
                    <Selector
                      label="Quality profile"
                      options={optionsSettings.quality_profiles.map(item => ({
                        value: String(item.id),
                        label: item.name,
                      }))}
                      value={optionsDefaults?.qualityProfileId ?? ''}
                      onChange={value => {
                        updateInstanceDefaults(optionsInstanceId, current => ({
                          ...current,
                          qualityProfileId: value,
                        }));
                        setRegistrationComplete(false);
                      }}
                      isDisabled={optionsSettings.quality_profiles.length === 0}
                    />
                    {optionsSettings.metadata_profiles !== undefined && (
                      <Selector
                        label="Metadata profile"
                        options={optionsSettings.metadata_profiles.map(item => ({
                          value: String(item.id),
                          label: item.name,
                        }))}
                        value={optionsDefaults?.metadataProfileId ?? ''}
                        onChange={value => {
                          updateInstanceDefaults(optionsInstanceId, current => ({
                            ...current,
                            metadataProfileId: value,
                          }));
                          setRegistrationComplete(false);
                        }}
                        isDisabled={optionsSettings.metadata_profiles.length === 0}
                        isRequired
                      />
                    )}
                  </Grid>
                )}
                <CheckboxInput
                  label="등록 후 즉시 검색"
                  description="'ARR에 등록만 하기'를 실행할 때 누락 항목 검색을 함께 시작합니다."
                  value={searchOnAdd}
                  onChange={value => {
                    setSearchOnAdd(value);
                    setRegistrationComplete(false);
                  }}
                  isDisabled={dialogAction !== null}
                />
              </VStack>
            </LayoutContent>
          }
          footer={
            <LayoutFooter>
              <HStack gap={2} hAlign="between" wrap="wrap">
                <Button
                  label="직접 다운로드로 전환"
                  variant="secondary"
                  isLoading={dialogAction === 'fallback'}
                  isDisabled={dialogAction !== null}
                  onClick={() => void handleDialogFallback()}
                />
                <StackItem>
                  <HStack gap={2}>
                    <Button
                      label="ARR에 등록만 하기"
                      variant="secondary"
                      isLoading={dialogAction === 'register'}
                      isDisabled={
                        dialogAction !== null || !optionsCanSubmit || registrationComplete
                      }
                      onClick={() => void handleDialogRegisterOnly()}
                    />
                    <Button
                      label="다운로드"
                      variant="primary"
                      isLoading={dialogAction === 'managed'}
                      isDisabled={dialogAction !== null || !optionsCanSubmit}
                      onClick={() => void handleDialogManagedDownload()}
                    />
                  </HStack>
                </StackItem>
              </HStack>
            </LayoutFooter>
          }
        />
      </Dialog>

      <AlertDialog
        isOpen={resubmission !== null}
        onOpenChange={isOpen => {
          if (!isOpen && queueActionId === null) setResubmission(null);
        }}
        title="재제출하면 중복 다운로드가 발생할 수 있습니다."
        description="외부 서비스가 이전 요청을 처리했을 수 있습니다. 중복 위험을 이해한 경우에만 재제출하세요."
        actionLabel="중복 위험을 이해하고 재제출"
        cancelLabel="취소"
        onAction={() => void confirmResubmission()}
        isActionLoading={resubmission !== null && queueActionId === resubmission.request_id}
      />
    </VStack>
  );
}

function readStoredDefaults(): Record<string, InstanceRegistrationDefaults> {
  try {
    const raw = window.localStorage.getItem(INSTANCE_DEFAULTS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object') {
      return parsed as Record<string, InstanceRegistrationDefaults>;
    }
  } catch {
    // Ignore invalid storage entries
  }
  return {};
}

function persistStoredDefaults(
  defaults: Record<string, InstanceRegistrationDefaults>,
): void {
  try {
    window.localStorage.setItem(INSTANCE_DEFAULTS_STORAGE_KEY, JSON.stringify(defaults));
  } catch {
    // Ignore storage access errors
  }
}

function resolveRegistrationDefaults(
  settings: RegistrationSettings,
  saved?: InstanceRegistrationDefaults,
): InstanceRegistrationDefaults {
  const rootValid =
    saved?.rootFolderId &&
    settings.root_folders.some(item => String(item.id) === saved.rootFolderId);
  const qualityValid =
    saved?.qualityProfileId &&
    settings.quality_profiles.some(item => String(item.id) === saved.qualityProfileId);
  const metadataValid =
    settings.metadata_profiles !== undefined &&
    saved?.metadataProfileId &&
    settings.metadata_profiles.some(item => String(item.id) === saved.metadataProfileId);

  return {
    rootFolderId: rootValid
      ? saved!.rootFolderId
      : settings.root_folders[0]
        ? String(settings.root_folders[0].id)
        : '',
    qualityProfileId: qualityValid
      ? saved!.qualityProfileId
      : settings.quality_profiles[0]
        ? String(settings.quality_profiles[0].id)
        : '',
    metadataProfileId:
      settings.metadata_profiles === undefined
        ? ''
        : metadataValid
          ? saved!.metadataProfileId
          : settings.metadata_profiles[0]
            ? String(settings.metadata_profiles[0].id)
            : '',
  };
}

function areRegistrationDefaultsComplete(
  settings: RegistrationSettings,
  defaults?: InstanceRegistrationDefaults,
): boolean {
  if (!defaults) return false;
  if (!defaults.rootFolderId || !defaults.qualityProfileId) return false;
  if (settings.metadata_profiles !== undefined && !defaults.metadataProfileId) {
    return false;
  }
  return true;
}

function replaceQueueItem(items: Submission[], nextItem: Submission): Submission[] {
  const position = items.findIndex(item => item.request_id === nextItem.request_id);
  if (position < 0) return [nextItem, ...items];
  return items.map(item => (item.request_id === nextItem.request_id ? nextItem : item));
}

function compareReleaseCandidates(
  left: ReleaseCandidate,
  right: ReleaseCandidate,
  sortKey: string,
  direction: 'ascending' | 'descending',
): number {
  if (sortKey === 'size' || sortKey === 'seeders') {
    const leftVal = left[sortKey];
    const rightVal = right[sortKey];
    const leftNull = leftVal === null || leftVal === undefined;
    const rightNull = rightVal === null || rightVal === undefined;
    if (leftNull && rightNull) return 0;
    if (leftNull) return 1;
    if (rightNull) return -1;
    return direction === 'ascending' ? leftVal - rightVal : rightVal - leftVal;
  }
  if (sortKey === 'publish_time') {
    const leftMs = Date.parse(String(left.publish_time ?? ''));
    const rightMs = Date.parse(String(right.publish_time ?? ''));
    const leftInvalid = Number.isNaN(leftMs);
    const rightInvalid = Number.isNaN(rightMs);
    if (!leftInvalid && !rightInvalid) {
      return direction === 'ascending' ? leftMs - rightMs : rightMs - leftMs;
    }
    if (leftInvalid && !rightInvalid) return 1;
    if (!leftInvalid && rightInvalid) return -1;
  }
  const leftText = String(left[sortKey] ?? '');
  const rightText = String(right[sortKey] ?? '');
  const cmp = leftText.localeCompare(rightText);
  return direction === 'ascending' ? cmp : -cmp;
}

function resolveCandidateBadge(
  item: ReleaseCandidate,
  candidateStatuses: Record<string, CandidateStatus>,
  candidateRequestIds: Record<string, string>,
  queue: Submission[],
): StatusBadgeSpec | null {
  const mappedRequestId = candidateRequestIds[item.candidate_id];
  const matchedSubmission = mappedRequestId
    ? queue.find(entry => entry.request_id === mappedRequestId)
    : undefined;

  if (matchedSubmission) {
    if (matchedSubmission.state === 'SUBMITTED') {
      return {
        variant: 'success',
        label: matchedSubmission.route === 'managed' ? '등록·다운로드 OK' : '다운로드 OK',
      };
    }
    if (ACTIVE_SUBMISSION_STATES.has(matchedSubmission.state)) {
      return {variant: 'info', label: '전송 중'};
    }
    if (matchedSubmission.state === 'FAILED') {
      return {variant: 'error', label: '실패'};
    }
    if (matchedSubmission.state === 'SUBMISSION_UNKNOWN') {
      return {variant: 'warning', label: '확인 필요'};
    }
  }

  const localStatus = candidateStatuses[item.candidate_id];
  if (localStatus === 'registered') {
    return {variant: 'success', label: 'ARR 등록 OK'};
  }
  if (localStatus === 'already_registered') {
    return {variant: 'info', label: '이미 등록됨'};
  }
  if (localStatus === 'failed') {
    return {variant: 'error', label: '실패'};
  }
  if (localStatus === 'unknown') {
    return {variant: 'warning', label: '확인 필요'};
  }
  return null;
}

function canCancel(item: Submission): boolean {
  return ['READY', 'LEASED', 'RETRY_WAIT', 'SUBMISSION_UNKNOWN'].includes(item.state);
}

function canFallback(item: Submission): boolean {
  return (
    item.route === 'managed' &&
    item.state === 'FAILED' &&
    item.last_error_code !== null &&
    FALLBACK_ERROR_CODES.has(item.last_error_code)
  );
}

function parseIds(value: string, allowZero: boolean): number[] {
  if (!value.trim()) return [];
  return value.split(',').map(part => {
    const item = part.trim();
    if (!/^\d+$/.test(item) || (!allowZero && item === '0')) {
      throw new Error('필터 ID는 쉼표로 구분한 유효한 정수여야 합니다.');
    }
    return Number(item);
  });
}

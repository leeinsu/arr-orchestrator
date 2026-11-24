import {FormEvent, useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Grid} from '@astryxdesign/core/Grid';
import {useAnnounce} from '@astryxdesign/core/hooks';
import {HStack, VStack} from '@astryxdesign/core/Layout';
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@astryxdesign/core/SegmentedControl';
import {Selector} from '@astryxdesign/core/Selector';
import {
  Table,
  TableColumn,
  TableSortState,
  useTableSortable,
} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {
  ApiError,
  cancelSubmission,
  checkInstance,
  Connector,
  getCandidateMatches,
  getRegistrationSettings,
  getSubmissions,
  Instance,
  InstanceCheck,
  ManagedSubmission,
  markSubmissionSubmitted,
  MetadataMatch,
  ProwlarrConfiguration,
  reconcileSubmission,
  ReleaseCandidate,
  RegistrationSettings,
  resubmitSubmission,
  searchDirect,
  searchManaged,
  rejectCandidateMatches,
  registerContent,
  Submission,
  SubmissionState,
  submitDirect,
  submitFallback,
  submitManaged,
} from './api';

interface SearchPageProps {
  connectors: Connector[];
  instances: Instance[];
  prowlarr: ProwlarrConfiguration;
}

const COLUMNS: TableColumn<ReleaseCandidate>[] = [
  {key: 'title', header: '제목', sortable: true},
  {key: 'indexer', header: '인덱서', sortable: true},
  {key: 'protocol', header: '방식', sortable: true},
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
  {key: 'publish_time', header: '게시 시각', sortable: true},
];

const ACTIVE_SUBMISSION_STATES = new Set<SubmissionState>([
  'READY',
  'LEASED',
  'SUBMITTING',
  'RETRY_WAIT',
]);

type CandidateStatus = 'registered' | 'already_registered' | 'failed' | 'unknown';

interface StatusBadgeSpec {
  variant: 'success' | 'info' | 'warning' | 'error' | 'neutral';
  label: string;
}

const MATCH_COLUMNS: TableColumn<MetadataMatch>[] = [
  {key: 'title', header: '제목'},
  {key: 'year', header: '연도', renderCell: item => item.year ?? '-'},
  {key: 'canonical_id', header: '메타데이터 ID'},
  {key: 'detail', header: '세부 정보', renderCell: item => item.detail || '-'},
];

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

export default function SearchPage({connectors, instances, prowlarr}: SearchPageProps) {
  const announce = useAnnounce();
  const [route, setRoute] = useState<'managed' | 'direct'>('managed');
  const [instanceId, setInstanceId] = useState('');
  const [managedResultInstanceId, setManagedResultInstanceId] = useState('');
  const [query, setQuery] = useState('');
  const [categoryIds, setCategoryIds] = useState('');
  const [indexerIds, setIndexerIds] = useState('');
  const [results, setResults] = useState<ReleaseCandidate[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [hasSearched, setHasSearched] = useState(false);
  const [isSearching, setIsSearching] = useState(false);
  const [matches, setMatches] = useState<MetadataMatch[]>([]);
  const [matchedTitle, setMatchedTitle] = useState('');
  const [selectedCandidateId, setSelectedCandidateId] = useState('');
  const [matchingCandidateId, setMatchingCandidateId] = useState<string | null>(null);
  const [matchedCandidate, setMatchedCandidate] = useState<ReleaseCandidate | null>(null);
  const [isRejectingMatches, setIsRejectingMatches] = useState(false);
  const [directCandidate, setDirectCandidate] = useState<ReleaseCandidate | null>(null);
  const [fallbackCandidate, setFallbackCandidate] = useState<ReleaseCandidate | null>(null);
  const [fallbackParent, setFallbackParent] = useState<Submission | null>(null);
  const [directRequestId, setDirectRequestId] = useState('');
  const [selectedMatch, setSelectedMatch] = useState<MetadataMatch | null>(null);
  const [registrationSettings, setRegistrationSettings] =
    useState<RegistrationSettings | null>(null);
  const [rootFolderId, setRootFolderId] = useState('');
  const [qualityProfileId, setQualityProfileId] = useState('');
  const [metadataProfileId, setMetadataProfileId] = useState('');
  const [searchOnAdd, setSearchOnAdd] = useState(false);
  const [isRegistering, setIsRegistering] = useState(false);
  const [registrationComplete, setRegistrationComplete] = useState(false);
  const [settingsMatchId, setSettingsMatchId] = useState<string | null>(null);
  const [submissionRequestId, setSubmissionRequestId] = useState('');
  const [submission, setSubmission] = useState<ManagedSubmission | null>(null);
  const [queue, setQueue] = useState<Submission[]>([]);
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
  const directConfirmRef = useRef<HTMLElement | null>(null);
  const matchesRef = useRef<HTMLElement | null>(null);
  const registrationRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (directCandidate || fallbackCandidate || fallbackParent) {
      directConfirmRef.current?.scrollIntoView?.({behavior: 'smooth', block: 'nearest'});
    }
  }, [directCandidate, fallbackCandidate, fallbackParent]);

  useEffect(() => {
    if (matches.length > 0) {
      matchesRef.current?.scrollIntoView?.({behavior: 'smooth', block: 'nearest'});
    }
  }, [matches.length]);

  useEffect(() => {
    if (selectedMatch && registrationSettings) {
      registrationRef.current?.scrollIntoView?.({behavior: 'smooth', block: 'nearest'});
    }
  }, [selectedMatch, registrationSettings]);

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

  const eligibleInstances = useMemo(
    () =>
      instances
        .filter(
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
  const searchAvailable = prowlarr.configured && prowlarr.connector_enabled;
  const columns = useMemo<TableColumn<ReleaseCandidate>[]>(
    () =>
      route === 'direct'
        ? [
            ...COLUMNS,
            {
              key: 'candidate_id',
              header: '다운로드',
              renderCell: item => {
                const statusBadge = resolveCandidateBadge(
                  item,
                  candidateStatuses,
                  candidateRequestIds,
                  queue,
                );
                return (
                  <HStack gap={2} vAlign="center">
                    <Button
                      label={`${item.title} 직접 다운로드 확인`}
                      size="sm"
                      variant="secondary"
                      onClick={() => prepareDirectSubmission(item)}
                    >
                      다운로드
                    </Button>
                    {statusBadge && (
                      <Badge variant={statusBadge.variant} label={statusBadge.label} />
                    )}
                  </HStack>
                );
              },
            },
          ]
        : [
            ...COLUMNS,
            {
              key: 'candidate_id',
              header: '등록',
              renderCell: item => {
                const statusBadge = resolveCandidateBadge(
                  item,
                  candidateStatuses,
                  candidateRequestIds,
                  queue,
                );
                return (
                  <HStack gap={2} vAlign="center">
                    <Button
                      label={`${item.title} 등록`}
                      size="sm"
                      variant="secondary"
                      isLoading={matchingCandidateId === item.candidate_id}
                      isDisabled={matchingCandidateId !== null}
                      onClick={() => void handleMatch(item)}
                    >
                      등록
                    </Button>
                    {statusBadge && (
                      <Badge variant={statusBadge.variant} label={statusBadge.label} />
                    )}
                  </HStack>
                );
              },
            },
          ],
    [candidateRequestIds, candidateStatuses, matchingCandidateId, queue, route],
  );
  const matchColumns = useMemo<TableColumn<MetadataMatch>[]>(
    () => [
      ...MATCH_COLUMNS,
      {
        key: 'action',
        header: '선택',
        renderCell: item => (
          <Button
            label={`${item.title} 관리 설정 확인`}
            size="sm"
            variant="secondary"
            isLoading={settingsMatchId === item.canonical_id}
            isDisabled={settingsMatchId !== null}
            onClick={() => void handleSelectMatch(item)}
          >
            선택
          </Button>
        ),
      },
    ],
    [managedResultInstanceId, settingsMatchId],
  );
  const queueColumns = useMemo<TableColumn<Submission>[]>(
    () => [
      {key: 'candidate_title', header: '릴리스'},
      {key: 'route', header: '경로'},
      {
        key: 'state',
        header: '상태',
        renderCell: item => {
          const badge = queueStateBadge(item.state);
          return <Badge variant={badge.variant} label={badge.label} />;
        },
      },
      {key: 'stage', header: '단계'},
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
          <HStack gap={2}>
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
                label={`${item.candidate_title} 직접 다운로드 확인`}
                size="sm"
                variant="secondary"
                isDisabled={queueActionId !== null}
                onClick={() => prepareFallbackFromQueue(item)}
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

  async function handleSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    resetDirectConfirmation();
    setMatches([]);
    setMatchedTitle('');
    setSelectedCandidateId('');
    setMatchedCandidate(null);
    setCandidateStatuses({});
    setCandidateRequestIds({});
    resetRegistrationSelection();
    resetSubmission();
    let parsedCategories: number[];
    let parsedIndexers: number[];
    try {
      parsedCategories = parseIds(categoryIds, true);
      parsedIndexers = parseIds(indexerIds, false);
    } catch (reason) {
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
    } catch (reason) {
      setError(readSearchError(reason));
      setResults([]);
      setManagedResultInstanceId('');
      setHasSearched(false);
    } finally {
      setIsSearching(false);
    }
  }

  async function handleMatch(candidate: ReleaseCandidate) {
    setError(null);
    resetDirectConfirmation();
    setMatches([]);
    setSelectedCandidateId('');
    setMatchedCandidate(null);
    resetRegistrationSelection();
    resetSubmission();
    setMatchingCandidateId(candidate.candidate_id);
    try {
      const nextMatches = await getCandidateMatches(candidate.candidate_id);
      setMatches(nextMatches);
      setMatchedTitle(candidate.title);
      setSelectedCandidateId(candidate.candidate_id);
      setMatchedCandidate(candidate);
    } catch (reason) {
      setError(readSearchError(reason));
      if (reason instanceof ApiError && reason.code === 'NO_METADATA_MATCH') {
        setFallbackCandidate(candidate);
      }
    } finally {
      setMatchingCandidateId(null);
    }
  }

  async function handleSelectMatch(match: MetadataMatch) {
    setError(null);
    setSettingsMatchId(match.canonical_id);
    resetRegistrationSelection();
    resetSubmission();
    if (!managedResultInstanceId) {
      setError('검색 대상 ARR 정보를 찾을 수 없습니다. 다시 검색하세요.');
      setSettingsMatchId(null);
      return;
    }
    try {
      setRegistrationSettings(await getRegistrationSettings(managedResultInstanceId));
      setSelectedMatch(match);
    } catch (reason) {
      setError(readSearchError(reason));
    } finally {
      setSettingsMatchId(null);
    }
  }

  function resetRegistrationSelection() {
    setSelectedMatch(null);
    setRegistrationSettings(null);
    setRootFolderId('');
    setQualityProfileId('');
    setMetadataProfileId('');
    setSearchOnAdd(false);
    setRegistrationComplete(false);
  }

  function resetSubmission() {
    setSubmissionRequestId('');
    setSubmission(null);
  }

  function resetDirectConfirmation() {
    setDirectCandidate(null);
    setFallbackCandidate(null);
    setFallbackParent(null);
    setDirectRequestId('');
  }

  function prepareDirectSubmission(candidate: ReleaseCandidate) {
    setError(null);
    resetSubmission();
    setFallbackCandidate(null);
    setFallbackParent(null);
    setDirectCandidate(candidate);
    setDirectRequestId('');
  }

  function prepareFallbackFromQueue(item: Submission) {
    setError(null);
    resetSubmission();
    setDirectCandidate(null);
    setFallbackCandidate(null);
    setFallbackParent(item);
    setDirectRequestId('');
  }

  async function handleDirectSubmit() {
    const candidate = fallbackCandidate ?? directCandidate;
    if (!candidate && !fallbackParent) return;
    setError(null);
    try {
      const requestId = directRequestId || generateRequestId();
      if (!directRequestId) setDirectRequestId(requestId);
      const nextSubmission = fallbackParent
        ? await submitFallback({request_id: requestId, parent_request_id: fallbackParent.request_id})
        : fallbackCandidate
          ? await submitFallback({request_id: requestId, candidate_id: candidate!.candidate_id})
          : await submitDirect({request_id: requestId, candidate_id: candidate!.candidate_id});
      setSubmission(nextSubmission);
      setDirectRequestId('');
      setQueue(items => replaceQueueItem(items, nextSubmission));
      if (candidate) {
        setCandidateStatuses(current => {
          const next = {...current};
          delete next[candidate.candidate_id];
          return next;
        });
        setCandidateRequestIds(current => ({
          ...current,
          [candidate.candidate_id]: nextSubmission.request_id,
        }));
      }
      announce('직접 다운로드 요청이 대기열에 등록되었습니다.');
    } catch (reason) {
      if (candidate) {
        setCandidateStatuses(current => ({
          ...current,
          [candidate.candidate_id]:
            reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
              ? 'unknown'
              : 'failed',
        }));
      }
      setError(readSearchError(reason));
      announce('직접 다운로드 요청을 등록하지 못했습니다.', 'assertive');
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
    action: 'cancel' | 'mark-submitted' | 'reconcile',
  ) {
    setError(null);
    setQueueActionId(item.request_id);
    try {
      const nextSubmission =
        action === 'cancel'
          ? await cancelSubmission(item.request_id)
          : action === 'mark-submitted'
            ? await markSubmissionSubmitted(item.request_id)
            : action === 'reconcile'
              ? await reconcileSubmission(item.request_id)
              : item;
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

  async function rejectMatches() {
    if (!selectedCandidateId || !matchedCandidate) return;
    setError(null);
    setIsRejectingMatches(true);
    try {
      await rejectCandidateMatches(selectedCandidateId);
      setMatches([]);
      resetRegistrationSelection();
      resetSubmission();
      setFallbackCandidate(matchedCandidate);
      announce('메타데이터 후보를 모두 거절했습니다.');
    } catch (reason) {
      setError(readSearchError(reason));
      announce('메타데이터 후보를 거절하지 못했습니다.', 'assertive');
    } finally {
      setIsRejectingMatches(false);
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

  async function handleManagedSubmit() {
    const requiresMetadataProfile =
      registrationSettings?.metadata_profiles !== undefined;
    if (
      !selectedCandidateId ||
      !selectedMatch ||
      !rootFolderId ||
      !qualityProfileId ||
      (requiresMetadataProfile && !metadataProfileId)
    ) {
      return;
    }
    setError(null);
    try {
      const requestId = submissionRequestId || generateRequestId();
      if (!submissionRequestId) setSubmissionRequestId(requestId);
      const nextSubmission = await submitManaged({
        request_id: requestId,
        candidate_id: selectedCandidateId,
        canonical_id: selectedMatch.canonical_id,
        root_folder_id: Number(rootFolderId),
        quality_profile_id: Number(qualityProfileId),
        ...(metadataProfileId
          ? {metadata_profile_id: Number(metadataProfileId)}
          : {}),
      });
      setSubmission(nextSubmission);
      setSubmissionRequestId('');
      setQueue(items => replaceQueueItem(items, nextSubmission));
      setCandidateStatuses(current => {
        const next = {...current};
        delete next[selectedCandidateId];
        return next;
      });
      setCandidateRequestIds(current => ({
        ...current,
        [selectedCandidateId]: nextSubmission.request_id,
      }));
      announce('관리 다운로드 요청이 대기열에 등록되었습니다.');
    } catch (reason) {
      setCandidateStatuses(current => ({
        ...current,
        [selectedCandidateId]:
          reason instanceof ApiError && reason.code === 'ALREADY_REGISTERED'
            ? 'already_registered'
            : reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
              ? 'unknown'
              : 'failed',
      }));
      setError(readSearchError(reason));
      announce('관리 다운로드 요청을 등록하지 못했습니다.', 'assertive');
    }
  }

  async function handleRegistration() {
    const requiresMetadataProfile =
      registrationSettings?.metadata_profiles !== undefined;
    if (
      !selectedCandidateId ||
      !selectedMatch ||
      !rootFolderId ||
      !qualityProfileId ||
      (requiresMetadataProfile && !metadataProfileId)
    ) {
      return;
    }
    setError(null);
    setIsRegistering(true);
    try {
      await registerContent({
        candidate_id: selectedCandidateId,
        canonical_id: selectedMatch.canonical_id,
        root_folder_id: Number(rootFolderId),
        quality_profile_id: Number(qualityProfileId),
        ...(metadataProfileId
          ? {metadata_profile_id: Number(metadataProfileId)}
          : {}),
        search_on_add: searchOnAdd,
      });
      setRegistrationComplete(true);
      setCandidateStatuses(current => ({
        ...current,
        [selectedCandidateId]: 'registered',
      }));
      announce('ARR 관리 항목으로 등록되었습니다.');
    } catch (reason) {
      setCandidateStatuses(current => ({
        ...current,
        [selectedCandidateId]:
          reason instanceof ApiError && reason.code === 'ALREADY_REGISTERED'
            ? 'already_registered'
            : reason instanceof ApiError && reason.code === 'SUBMISSION_UNKNOWN'
              ? 'unknown'
              : 'failed',
      }));
      setError(
        reason instanceof ApiError && reason.code === 'UPSTREAM_UNAVAILABLE'
          ? 'ARR 응답을 확인할 수 없습니다.'
          : readSearchError(reason),
      );
      announce('ARR 관리 항목을 등록하지 못했습니다.', 'assertive');
    } finally {
      setIsRegistering(false);
    }
  }

  return (
    <VStack gap={6}>
      <VStack gap={1}>
        <Heading level={2}>릴리스 검색</Heading>
        <Text type="supporting" color="secondary">
          ARR 관리 검색 또는 Prowlarr 직접 검색을 실행합니다.
        </Text>
      </VStack>
      {!searchAvailable && (
        <Banner
          status="warning"
          title="검색하려면 Prowlarr를 설정하고 커넥터를 활성화하세요."
          container="card"
        />
      )}
      {error && <Banner status="error" title={error} container="card" />}
      {eligibleInstances.some(instance =>
        canRetryInstanceHealth(instanceHealth[instance.instance_id]),
      ) && (
        <VStack gap={2}>
          <Text type="supporting" color="secondary">
            상태를 확인하지 못한 ARR을 개별적으로 다시 확인할 수 있습니다.
          </Text>
          {eligibleInstances
            .filter(instance => canRetryInstanceHealth(instanceHealth[instance.instance_id]))
            .map(instance => (
              <HStack key={instance.instance_id}>
                <Button
                  label={`${instance.label} 연결 상태 다시 확인`}
                  size="sm"
                  variant="secondary"
                  onClick={() => void retryInstanceHealth(instance)}
                >
                  {instance.label} 다시 확인
                </Button>
              </HStack>
            ))}
        </VStack>
      )}
      <form onSubmit={handleSearch}>
        <VStack gap={4}>
          <SegmentedControl
            label="검색 경로"
            value={route}
            onChange={value => {
              setRoute(value as 'managed' | 'direct');
              resetSubmission();
              resetDirectConfirmation();
            }}
          >
            <SegmentedControlItem value="managed" label="ARR 관리 검색" />
            <SegmentedControlItem value="direct" label="Prowlarr 직접 검색" />
          </SegmentedControl>
          {route === 'managed' ? (
            <Selector
              label="검색 대상 ARR"
              options={instanceChoices}
              value={instanceId}
              onChange={value => {
                setInstanceId(value);
                resetSubmission();
                resetDirectConfirmation();
              }}
              isDisabled={!searchAvailable || instanceChoices.length === 0}
            />
          ) : (
            <TextInput
              label="카테고리 ID"
              description="쉼표로 구분합니다. 비워 두면 모든 카테고리를 검색합니다."
              value={categoryIds}
              onChange={setCategoryIds}
              inputMode="numeric"
              isOptional
            />
          )}
          <Grid columns={{minWidth: 280}} gap={4}>
            <TextInput
              label="검색어"
              value={query}
              onChange={value => {
                setQuery(value);
                resetSubmission();
                resetDirectConfirmation();
              }}
              type="search"
              enterKeyHint="search"
              hasClear
              isRequired
            />
            <TextInput
              label="인덱서 ID"
              description="쉼표로 구분합니다. 비워 두면 모든 인덱서를 검색합니다."
              value={indexerIds}
              onChange={setIndexerIds}
              inputMode="numeric"
              isOptional
            />
          </Grid>
          <HStack>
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
        </VStack>
      </form>
      {(directCandidate || fallbackCandidate || fallbackParent) && (
        <VStack gap={3} ref={directConfirmRef}>
          <VStack gap={1}>
            <Heading level={3}>직접 다운로드 확인</Heading>
            <Text type="supporting" color="secondary">
              {fallbackParent?.candidate_title ?? fallbackCandidate?.title ?? directCandidate?.title}
              을(를) Prowlarr에서 직접 다운로드합니다.
            </Text>
          </VStack>
          <Banner
            status="warning"
            title="직접 다운로드는 ARR 관리와 완료된 다운로드 가져오기를 보장하지 않습니다."
            container="card"
          />
          <HStack>
            <Button
              label="직접 다운로드 요청 등록"
              variant="primary"
              clickAction={handleDirectSubmit}
              isDisabled={submission !== null}
            />
          </HStack>
          {submission && submission.route !== 'managed' && (
            <Banner
              status="success"
              title="직접 다운로드 요청이 대기열에 등록되었습니다."
              description={`상태: ${submission.state} · 요청 ID: ${submission.request_id}`}
              container="card"
            />
          )}
        </VStack>
      )}
      {matches.length > 0 && (
        <VStack gap={2} ref={matchesRef}>
          <Heading level={3}>메타데이터 후보</Heading>
          <Text type="supporting" color="secondary">
            {matchedTitle}에 연결할 항목을 확인하세요. 자동으로 선택하지 않습니다.
          </Text>
          <Table
            data={matches}
            columns={matchColumns}
            idKey="canonical_id"
            density="compact"
            textOverflow="wrap"
          />
          <HStack>
            <Button
              label="메타데이터 후보 모두 거절"
              size="sm"
              variant="secondary"
              isLoading={isRejectingMatches}
              isDisabled={isRejectingMatches}
              onClick={() => void rejectMatches()}
            >
              후보 모두 거절
            </Button>
          </HStack>
        </VStack>
      )}
      {route === 'managed' && selectedMatch && registrationSettings && (
        <VStack gap={3} ref={registrationRef}>
          <VStack gap={1}>
            <Heading level={3}>관리 설정 확인</Heading>
            <Text type="supporting" color="secondary">
              {selectedMatch.title}에 사용할 현재 ARR 설정을 선택하세요. 아직 ARR을 변경하지
              않습니다.
            </Text>
          </VStack>
          <Grid columns={{minWidth: 280}} gap={4}>
            <Selector
              label="Root folder"
              options={registrationSettings.root_folders.map(item => ({
                value: String(item.id),
                label: item.path,
              }))}
              value={rootFolderId}
              onChange={value => {
                setRootFolderId(value);
                resetSubmission();
                setRegistrationComplete(false);
              }}
            />
            <Selector
              label="Quality profile"
              options={registrationSettings.quality_profiles.map(item => ({
                value: String(item.id),
                label: item.name,
              }))}
              value={qualityProfileId}
              onChange={value => {
                setQualityProfileId(value);
                resetSubmission();
                setRegistrationComplete(false);
              }}
            />
            {registrationSettings.metadata_profiles !== undefined && (
              <Selector
                label="Metadata profile"
                options={registrationSettings.metadata_profiles.map(item => ({
                  value: String(item.id),
                  label: item.name,
                }))}
                value={metadataProfileId}
                onChange={value => {
                  setMetadataProfileId(value);
                  resetSubmission();
                  setRegistrationComplete(false);
                }}
                isRequired
              />
            )}
          </Grid>
          <CheckboxInput
            label="등록 후 즉시 검색"
            description="등록 직후 선택한 ARR에서 누락 항목 검색을 시작합니다."
            value={searchOnAdd}
            onChange={value => {
              setSearchOnAdd(value);
              setRegistrationComplete(false);
            }}
            isDisabled={isRegistering}
          />
          <HStack>
            <Button
              label="ARR에 등록만 하기"
              variant="secondary"
              clickAction={handleRegistration}
              isLoading={isRegistering}
              isDisabled={
                !selectedCandidateId ||
                !selectedMatch ||
                !rootFolderId ||
                !qualityProfileId ||
                (registrationSettings.metadata_profiles !== undefined &&
                  !metadataProfileId) ||
                registrationComplete
              }
            />
            <Button
              label="관리 다운로드 요청 등록"
              variant="primary"
              clickAction={handleManagedSubmit}
              isDisabled={
                !selectedCandidateId ||
                !selectedMatch ||
                !rootFolderId ||
                !qualityProfileId ||
                (registrationSettings.metadata_profiles !== undefined &&
                  !metadataProfileId) ||
                submission !== null ||
                isRegistering
              }
            />
          </HStack>
          {registrationComplete && (
            <Banner
              status="success"
              title="ARR 관리 항목으로 등록되었습니다."
              container="card"
            />
          )}
          {submission && (
            <Banner
              status="success"
              title="관리 다운로드 요청이 대기열에 등록되었습니다."
              description={`상태: ${submission.state} · 요청 ID: ${submission.request_id}`}
              container="card"
            />
          )}
        </VStack>
      )}
      {results.length > 0 && (
        <VStack gap={2}>
          <Heading level={3}>검색 결과</Heading>
          <Table
            data={sortedResults}
            columns={columns}
            plugins={{sort: sortPlugin}}
            idKey="candidate_id"
            density="compact"
            textOverflow="wrap"
          />
        </VStack>
      )}
      {hasSearched && results.length === 0 && (
        <Text color="secondary">검색 결과가 없습니다.</Text>
      )}
      <VStack gap={2}>
        <HStack>
          <Heading level={3}>다운로드 대기열</Heading>
          <Button
            label="대기열 새로고침"
            size="sm"
            variant="secondary"
            isLoading={isQueueLoading}
            isDisabled={isQueueLoading}
            onClick={() => void handleQueueRefresh()}
          >
            새로고침
          </Button>
        </HStack>
        {queue.length > 0 ? (
          <Table
            data={queue}
            columns={queueColumns}
            idKey="request_id"
            density="compact"
            textOverflow="wrap"
          />
        ) : (
          <Text type="supporting" color="secondary">
            표시할 대기열 항목이 없습니다.
          </Text>
        )}
      </VStack>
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

function generateRequestId(): string {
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

function queueStateBadge(state: SubmissionState): StatusBadgeSpec {
  if (state === 'SUBMITTED') return {variant: 'success', label: 'OK'};
  if (state === 'FAILED') return {variant: 'error', label: '실패'};
  if (state === 'SUBMISSION_UNKNOWN') return {variant: 'warning', label: '확인 필요'};
  if (state === 'CANCELLED') return {variant: 'neutral', label: '취소됨'};
  return {variant: 'info', label: '진행 중'};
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

function formatBytes(value: number): string {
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

function readSearchError(reason: unknown): string {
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
    return 'ARR 메타데이터 후보가 없습니다. Prowlarr 직접 검색 경로를 사용할 수 있습니다.';
  }
  if (reason.code === 'CANDIDATE_EXPIRED') return '검색 결과가 만료되었습니다. 다시 검색하세요.';
  return reason.message;
}

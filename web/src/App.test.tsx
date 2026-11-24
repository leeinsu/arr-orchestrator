import {cleanup, fireEvent, render, screen, waitFor, within} from '@testing-library/react';
import {afterEach, beforeAll, describe, expect, it, vi} from 'vitest';
import App from './App';

const connectors = [
  connector('sonarr', 'Sonarr', 4),
  connector('radarr', 'Radarr', 6),
  connector('lidarr', 'Lidarr', 3),
  connector('whisparr', 'Whisparr', 3),
  connector('prowlarr', 'Prowlarr', 2, false),
];

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.localStorage.clear();
  document.documentElement.removeAttribute('data-theme');
});

describe('App', () => {
  it('uses API choices, refreshes the list, and clears the secret on success', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr()),
      jsonResponse(instance(), 201),
      jsonResponse([instance()]),
    ]);

    render(<App />);
    expect(await screen.findByText('설정')).toBeVisible();
    for (const label of ['Sonarr v4', 'Radarr v6', 'Lidarr v3', 'Whisparr v3']) {
      expect((await screen.findAllByText(label)).length).toBeGreaterThan(0);
    }
    expect(screen.queryByText('Prowlarr v2')).not.toBeInTheDocument();

    fireEvent.change(screen.getAllByLabelText(/^별명/)[0], {target: {value: '영화'}});
    fireEvent.change(screen.getAllByLabelText(/^서비스 주소/)[0], {
      target: {value: 'http://127.0.0.1:7878'},
    });
    const secret = screen.getByLabelText(/^API 키/) as HTMLInputElement;
    fireEvent.change(secret, {target: {value: 'secret-key'}});
    fireEvent.click(screen.getByRole('button', {name: '연결 확인 및 저장'}));

    expect(await screen.findByText('Radarr · 영화')).toBeVisible();
    expect(secret.value).toBe('');
    expect(calls).toHaveLength(6);
    expect(calls[4][1]).toEqual(
      expect.objectContaining({credentials: 'include'}),
    );
    expect((calls[4][1]?.headers as Headers).get('X-CSRF-Token')).toBe(
      'csrf-token',
    );
  });

  it('shows the Korean server error and clears the secret on failure', async () => {
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr()),
      jsonResponse({code: 'STATE_CONFLICT', message: '같은 별명이 이미 있습니다.'}, 409),
    ]);

    render(<App />);
    await screen.findAllByText('Sonarr v4');
    fireEvent.change(screen.getAllByLabelText(/^별명/)[0], {target: {value: '영화'}});
    fireEvent.change(screen.getAllByLabelText(/^서비스 주소/)[0], {
      target: {value: 'http://127.0.0.1:7878'},
    });
    const secret = screen.getByLabelText(/^API 키/) as HTMLInputElement;
    fireEvent.change(secret, {target: {value: 'secret-key'}});
    fireEvent.click(screen.getByRole('button', {name: '연결 확인 및 저장'}));

    expect(
      await screen.findByText('오류: 같은 설정이 이미 있거나 등록할 수 없습니다.'),
    ).toBeVisible();
    await waitFor(() => expect(secret.value).toBe(''));
  });

  it('shows login and loads protected data after authentication', async () => {
    const {calls} = mockAppFetch([
      jsonResponse({code: 'AUTH_REQUIRED', message: 'Login is required.'}, 401),
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr()),
    ]);

    const {container} = render(<App />);
    expect(await screen.findByRole('heading', {name: '관리자 로그인'})).toBeVisible();
    const password = container.querySelector<HTMLInputElement>('input[type="password"]')!;
    fireEvent.change(password, {target: {value: 'test-password'}});
    fireEvent.click(screen.getByRole('button', {name: '로그인'}));

    expect(await screen.findByRole('heading', {name: '새 ARR 연결'})).toBeVisible();
    expect(screen.queryByLabelText('관리자 비밀번호')).not.toBeInTheDocument();
    expect(calls).toHaveLength(5);
    expect(calls[1][1]).toEqual(
      expect.objectContaining({credentials: 'include'}),
    );
  });

  it('edits with a minimal patch and keeps a blank API key out of the request', async () => {
    const updated = {...instance(), alias: 'Cinema', label: 'Radarr · Cinema'};
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr()),
      jsonResponse(updated),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByRole('button', {name: 'Radarr · 영화 수정'}));
    const dialog = screen.getByRole('dialog', {name: 'ARR 연결 수정'});
    expect(dialog).toBeVisible();
    expect(within(dialog).getByLabelText('새 API 키')).toHaveValue('');
    fireEvent.change(within(dialog).getAllByRole('textbox')[0], {
      target: {value: 'Cinema'},
    });
    fireEvent.click(screen.getByRole('button', {name: '변경 저장'}));

    expect(await screen.findByText('Radarr · Cinema')).toBeVisible();
    expect(calls[4][0]).toBe(
      '/api/v1/instances/3e9c7f99-e3ba-4dfb-a706-bb936d22ff8b',
    );
    expect(JSON.parse(calls[4][1]?.body as string)).toEqual({
      alias: 'Cinema',
    });
    expect((calls[4][1]?.headers as Headers).get('X-CSRF-Token')).toBe(
      'csrf-token',
    );
  });

  it('keeps the edit dialog open and clears the key after a failed update', async () => {
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr()),
      jsonResponse({code: 'API_INCOMPATIBLE', message: 'Verification failed.'}, 422),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByRole('button', {name: 'Radarr · 영화 수정'}));
    const dialog = screen.getByRole('dialog', {name: 'ARR 연결 수정'});
    const secret = within(dialog).getByLabelText('새 API 키');
    fireEvent.change(secret, {target: {value: 'replacement-secret'}});
    fireEvent.click(screen.getByRole('button', {name: '변경 저장'}));

    expect(
      await within(dialog).findByText('ARR 서비스와 지원 버전을 확인하세요.'),
    ).toBeVisible();
    expect(dialog).toBeVisible();
    await waitFor(() => expect(secret).toHaveValue(''));
  });

  it('requires confirmation before deleting one local connection', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr()),
      new Response(null, {status: 204}),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByRole('button', {name: 'Radarr · 영화 삭제'}));
    expect(screen.getByRole('alertdialog')).toHaveTextContent(
      '외부 ARR 서비스와 미디어는 변경하지 않습니다.',
    );
    expect(calls).toHaveLength(4);
    fireEvent.click(screen.getByRole('button', {name: '연결 삭제'}));

    await waitFor(() => expect(screen.queryByText('Radarr · 영화')).not.toBeInTheDocument());
    expect(calls[4][1]).toEqual(
      expect.objectContaining({method: 'DELETE', credentials: 'include'}),
    );
  });

  it('disables a connector while preserving its registered instance', async () => {
    const disabledRadarr = {...connectors[1], enabled: false};
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr()),
      jsonResponse(disabledRadarr),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByLabelText('Radarr 활성화'));

    await waitFor(() => expect(calls).toHaveLength(5));
    expect(screen.getByText('Radarr · 영화')).toBeVisible();
    expect(screen.queryByText('Radarr v6')).not.toBeInTheDocument();
    expect(JSON.parse(calls[4][1]?.body as string)).toEqual({enabled: false});
  });

  it('saves the first Prowlarr configuration and clears its key', async () => {
    const saved = prowlarr(true);
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr()),
      jsonResponse(saved),
      jsonResponse([]),
    ]);

    render(<App />);
    await screen.findByRole('heading', {name: 'Prowlarr 설정'});
    const url = screen.getByRole('textbox', {name: /^Prowlarr 주소/});
    const secret = screen.getByLabelText(/^Prowlarr API 키/);
    const save = screen.getByRole('button', {name: 'Prowlarr 연결 확인 및 저장'});
    expect(save).toHaveAttribute('aria-disabled', 'true');
    fireEvent.change(url, {target: {value: 'http://127.0.0.1:9696'}});
    fireEvent.change(secret, {target: {value: 'prowlarr-secret'}});
    fireEvent.click(save);

    expect(await screen.findByText('Prowlarr 설정을 확인하고 저장했습니다.')).toBeVisible();
    expect(secret).toHaveValue('');
    expect(JSON.parse(calls[4][1]?.body as string)).toEqual({
      base_url: 'http://127.0.0.1:9696',
      api_key: 'prowlarr-secret',
    });
    expect((calls[4][1]?.headers as Headers).get('X-CSRF-Token')).toBe(
      'csrf-token',
    );
  });

  it('omits a blank saved key and checks only stored Prowlarr settings', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse({state: 'ONLINE', checked_at: '2026-11-12T00:00:00+00:00'}),
      jsonResponse(prowlarr(true)),
    ]);

    render(<App />);
    const secret = await screen.findByLabelText('새 Prowlarr API 키');
    expect(secret).toHaveValue('');
    fireEvent.click(screen.getByRole('button', {name: '저장된 Prowlarr 연결 확인'}));
    expect(
      await screen.findByText('Prowlarr 상태를 확인했습니다: 온라인'),
    ).toBeVisible();
    expect(screen.getByText('상태: 온라인')).toBeVisible();
    fireEvent.click(screen.getByRole('button', {name: 'Prowlarr 연결 확인 및 저장'}));
    await screen.findByText('Prowlarr 설정을 확인하고 저장했습니다.');

    expect(calls[5][0]).toBe('/api/v1/prowlarr/check');
    expect(calls[5][1]?.body).toBeUndefined();
    expect(JSON.parse(calls[6][1]?.body as string)).toEqual({
      base_url: 'http://127.0.0.1:9696',
    });
  });

  it('keeps Prowlarr maintenance available while its connector is disabled', async () => {
    const disabledConnectors = connectors.map(item =>
      item.connector_id === 'prowlarr' ? {...item, enabled: false} : item,
    );
    const disabledProwlarr = {
      ...prowlarr(true),
      connector_enabled: false,
      health_state: 'DISABLED',
    };
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(disabledConnectors),
      jsonResponse([]),
      jsonResponse(disabledProwlarr),
      jsonResponse([]),
    ]);

    render(<App />);
    expect(
      await screen.findByText(
        'Prowlarr 커넥터가 비활성 상태입니다. 설정 유지보수는 계속할 수 있습니다.',
      ),
    ).toBeVisible();
    expect(
      screen.getByRole('button', {name: 'Prowlarr 연결 확인 및 저장'}),
    ).toBeEnabled();
    expect(screen.getByRole('button', {name: '저장된 Prowlarr 연결 확인'})).toBeEnabled();
  });

  it('creates a Prowlarr application and confirms Full Sync', async () => {
    const application = {
      application_id: 41,
      name: 'Radarr · 영화',
      implementation: 'Radarr',
      sync_level: 'fullSync',
      instance_id: instance().instance_id,
      instance_label: 'Radarr · 영화',
    };
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(application, 201),
      jsonResponse([application]),
    ]);

    render(<App />);
    await screen.findByRole('heading', {name: 'Prowlarr 애플리케이션'});
    fireEvent.click(screen.getByRole('combobox', {name: 'ARR 연결'}));
    fireEvent.click(screen.getByRole('option', {name: 'Radarr · 영화'}));
    fireEvent.click(screen.getByRole('combobox', {name: '동기화 수준'}));
    fireEvent.click(screen.getByRole('option', {name: '전체 동기화'}));
    expect(
      screen.getByText('전체 동기화는 ARR의 인덱서 설정을 덮어쓸 수 있습니다.'),
    ).toBeVisible();
    const add = screen.getByRole('button', {name: '애플리케이션 추가'});
    expect(add).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(screen.getByLabelText('덮어쓰기 위험을 이해했습니다.'));
    fireEvent.click(add);

    expect(await screen.findByRole('button', {name: 'Radarr · 영화 삭제'})).toBeVisible();
    expect(JSON.parse(calls[5][1]?.body as string)).toEqual({
      instance_id: instance().instance_id,
      sync_level: 'fullSync',
      full_sync_confirmed: true,
    });
  });

  it('searches through a selected ARR and displays safe release fields', async () => {
    const requestId = 'da907d53-1300-4fd2-8553-7bab83ae4d87';
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(requestId);
    const otherInstance = {
      ...instance(),
      instance_id: 'b45489e2-c2f9-4ae4-92b9-e9ed1f2fe62c',
      connector_id: 'sonarr',
      alias: 'TV',
      label: 'Sonarr · TV',
      base_url: 'http://127.0.0.1:8989',
    };
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance(), otherInstance]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck(instance().instance_id)),
      jsonResponse(instanceCheck(otherInstance.instance_id)),
      jsonResponse([candidate()]),
      jsonResponse([
        {
          canonical_id: '603',
          title: 'The Matrix',
          year: 1999,
          detail: 'Warner Bros.',
        },
      ]),
      jsonResponse({
        root_folders: [{id: 1, path: '/media/movies'}],
        quality_profiles: [{id: 3, name: 'HD-1080p'}],
      }),
      jsonResponse(
        {
          request_id: requestId,
          route: 'managed',
          state: 'READY',
          stage: 'ENSURE_CONTENT',
          instance_id: instance().instance_id,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Radarr · 영화'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);

    expect(await screen.findByText('The.Matrix.1999.1080p')).toBeVisible();
    expect(screen.getByText('Example Indexer')).toBeVisible();
    expect(JSON.parse(calls[7][1]?.body as string)).toEqual({
      instance_id: instance().instance_id,
      query: 'matrix',
      indexer_ids: [],
    });
    expect(calls[7][0]).toBe('/api/v1/search/managed');

    fireEvent.click(
      screen.getByRole('button', {name: 'The.Matrix.1999.1080p 등록'}),
    );
    expect(await screen.findByText('The Matrix')).toBeVisible();
    expect(screen.getByText('603')).toBeVisible();
    expect(screen.getByText('Warner Bros.')).toBeVisible();
    expect(calls[8][0]).toBe(
      '/api/v1/candidates/opaque-candidate-id/matches',
    );

    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Sonarr · TV'}));
    fireEvent.click(screen.getByRole('button', {name: 'The Matrix 관리 설정 확인'}));
    expect(await screen.findByRole('combobox', {name: 'Root folder'})).toBeVisible();
    expect(screen.getByRole('combobox', {name: 'Quality profile'})).toBeVisible();
    expect(screen.queryByRole('combobox', {name: 'Metadata profile'})).not.toBeInTheDocument();
    expect(calls[9][0]).toBe(
      `/api/v1/instances/${instance().instance_id}/registration-settings`,
    );

    fireEvent.click(screen.getByRole('combobox', {name: 'Root folder'}));
    fireEvent.click(screen.getByRole('option', {name: '/media/movies'}));
    fireEvent.click(screen.getByRole('combobox', {name: 'Quality profile'}));
    fireEvent.click(screen.getByRole('option', {name: 'HD-1080p'}));
    fireEvent.click(screen.getByRole('button', {name: '관리 다운로드 요청 등록'}));

    expect(
      await screen.findByText('관리 다운로드 요청이 대기열에 등록되었습니다.'),
    ).toBeVisible();
    expect(screen.getByText(`상태: READY · 요청 ID: ${requestId}`)).toBeVisible();
    expect(calls[10][0]).toBe('/api/v1/submissions/managed');
    expect(JSON.parse(calls[10][1]?.body as string)).toEqual({
      request_id: requestId,
      candidate_id: 'opaque-candidate-id',
      canonical_id: '603',
      root_folder_id: 1,
      quality_profile_id: 3,
    });
  });

  it.each([{searchOnAdd: false}, {searchOnAdd: true}])(
    'registers ARR content without a queue when immediate search is $searchOnAdd',
    async ({searchOnAdd}) => {
      const {calls} = mockAppFetch([
        jsonResponse(session()),
        jsonResponse(connectors),
        jsonResponse([instance()]),
        jsonResponse(prowlarr(true)),
        jsonResponse([]),
        jsonResponse(instanceCheck()),
        jsonResponse([candidate()]),
        jsonResponse([
          {
            canonical_id: '603',
            title: 'The Matrix',
            year: 1999,
            detail: 'Warner Bros.',
          },
        ]),
        jsonResponse({
          root_folders: [{id: 1, path: '/media/movies'}],
          quality_profiles: [{id: 3, name: 'HD-1080p'}],
        }),
        new Response(null, {status: 204}),
      ]);

      render(<App />);
      fireEvent.click(await screen.findByText('검색'));
      fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
      fireEvent.click(await screen.findByRole('option', {name: 'Radarr · 영화'}));
      fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
        target: {value: 'matrix'},
      });
      fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
      fireEvent.click(
        await screen.findByRole('button', {
          name: 'The.Matrix.1999.1080p 등록',
        }),
      );
      fireEvent.click(
        await screen.findByRole('button', {name: 'The Matrix 관리 설정 확인'}),
      );
      fireEvent.click(await screen.findByRole('combobox', {name: 'Root folder'}));
      fireEvent.click(screen.getByRole('option', {name: '/media/movies'}));
      fireEvent.click(screen.getByRole('combobox', {name: 'Quality profile'}));
      fireEvent.click(screen.getByRole('option', {name: 'HD-1080p'}));

      const immediateSearch = screen.getByRole('checkbox', {
        name: '등록 후 즉시 검색',
      });
      expect(immediateSearch).not.toBeChecked();
      expect(
        screen.getByRole('button', {name: '관리 다운로드 요청 등록'}),
      ).toBeVisible();
      if (searchOnAdd) {
        fireEvent.click(immediateSearch);
      }
      fireEvent.click(screen.getByRole('button', {name: 'ARR에 등록만 하기'}));

      expect(await screen.findByText('ARR 관리 항목으로 등록되었습니다.')).toBeVisible();
      expect(calls[9][0]).toBe('/api/v1/registrations');
      expect(calls[9][1]?.method).toBe('POST');
      expect(JSON.parse(String(calls[9][1]?.body))).toEqual({
        candidate_id: 'opaque-candidate-id',
        canonical_id: '603',
        root_folder_id: 1,
        quality_profile_id: 3,
        search_on_add: searchOnAdd,
      });
      expect(
        calls.some(([url]) => url === '/api/v1/submissions/managed'),
      ).toBe(false);
    },
  );

  it('keeps an offline ARR visible but prevents selection', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck(undefined, 'OFFLINE')),
      jsonResponse(instanceCheck()),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));

    const option = await screen.findByRole('option', {
      name: 'Radarr · 영화오프라인 상태입니다.',
    });
    expect(option).toHaveAttribute('aria-disabled', 'true');
    expect(calls[5][0]).toBe(
      `/api/v1/instances/${instance().instance_id}/check`,
    );
    fireEvent.click(screen.getByRole('button', {name: 'Radarr · 영화 연결 상태 다시 확인'}));
    expect(await screen.findByRole('option', {name: 'Radarr · 영화'})).not.toHaveAttribute(
      'aria-disabled',
      'true',
    );
    expect(calls[6][0]).toBe(
      `/api/v1/instances/${instance().instance_id}/check`,
    );
  });

  it('marks a failed ARR probe as unknown and offers manual retry', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      new TypeError('Network error'),
      jsonResponse(instanceCheck()),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));

    const option = await screen.findByRole('option', {
      name: 'Radarr · 영화상태를 확인하지 못했습니다.',
    });
    expect(option).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(screen.getByRole('button', {name: 'Radarr · 영화 연결 상태 다시 확인'}));
    expect(await screen.findByRole('option', {name: 'Radarr · 영화'})).not.toHaveAttribute(
      'aria-disabled',
      'true',
    );
    expect(calls[6][0]).toBe(
      `/api/v1/instances/${instance().instance_id}/check`,
    );
  });

  it('reuses a failed request ID until a confirmation selection changes', async () => {
    const firstRequestId = '1cb96193-b5d2-42ae-bc29-b87bcfc4dc1b';
    const nextRequestId = 'be711175-4604-40f0-833a-c42e90c13ed0';
    vi.spyOn(globalThis.crypto, 'randomUUID')
      .mockReturnValueOnce(firstRequestId)
      .mockReturnValueOnce(nextRequestId);
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate()]),
      jsonResponse([
        {
          canonical_id: '603',
          title: 'The Matrix',
          year: 1999,
          detail: 'Warner Bros.',
        },
      ]),
      jsonResponse({
        root_folders: [
          {id: 1, path: '/media/movies'},
          {id: 2, path: '/media/archive'},
        ],
        quality_profiles: [{id: 3, name: 'HD-1080p'}],
      }),
      jsonResponse({code: 'UPSTREAM_UNAVAILABLE', message: 'Unavailable.'}, 503),
      jsonResponse({code: 'UPSTREAM_UNAVAILABLE', message: 'Unavailable.'}, 503),
      jsonResponse(
        {
          request_id: nextRequestId,
          route: 'managed',
          state: 'READY',
          stage: 'ENSURE_CONTENT',
          instance_id: instance().instance_id,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Radarr · 영화'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 등록',
      }),
    );
    fireEvent.click(
      await screen.findByRole('button', {name: 'The Matrix 관리 설정 확인'}),
    );
    fireEvent.click(await screen.findByRole('combobox', {name: 'Root folder'}));
    fireEvent.click(screen.getByRole('option', {name: '/media/movies'}));
    fireEvent.click(screen.getByRole('combobox', {name: 'Quality profile'}));
    fireEvent.click(screen.getByRole('option', {name: 'HD-1080p'}));

    const submit = screen.getByRole('button', {name: '관리 다운로드 요청 등록'});
    fireEvent.click(submit);
    await screen.findByText('Prowlarr 응답을 확인할 수 없습니다.');
    await waitFor(() => expect(submit).not.toHaveAttribute('aria-busy', 'true'));
    fireEvent.click(submit);
    await waitFor(() => expect(calls).toHaveLength(11));

    expect(JSON.parse(calls[9][1]?.body as string).request_id).toBe(
      firstRequestId,
    );
    expect(JSON.parse(calls[10][1]?.body as string).request_id).toBe(
      firstRequestId,
    );

    fireEvent.click(screen.getByRole('combobox', {name: 'Root folder'}));
    fireEvent.click(screen.getByRole('option', {name: '/media/archive'}));
    fireEvent.click(submit);

    expect(await screen.findByText(`상태: READY · 요청 ID: ${nextRequestId}`)).toBeVisible();
    expect(JSON.parse(calls[11][1]?.body as string).request_id).toBe(
      nextRequestId,
    );
  });

  it('requires a Lidarr metadata profile and sends it with a new request ID after changes', async () => {
    const firstRequestId = '815e947a-306a-4df1-a39c-8a3295f13c03';
    const nextRequestId = 'b1047f8c-fd4a-4687-9f6e-bb9f916ab068';
    vi.spyOn(globalThis.crypto, 'randomUUID')
      .mockReturnValueOnce(firstRequestId)
      .mockReturnValueOnce(nextRequestId);
    const lidarrInstance = {
      ...instance(),
      connector_id: 'lidarr',
      alias: '음악',
      label: 'Lidarr · 음악',
      base_url: 'http://127.0.0.1:8686',
    };
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([lidarrInstance]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck(lidarrInstance.instance_id)),
      jsonResponse([candidate()]),
      jsonResponse([
        {
          canonical_id: 'musicbrainz-artist-id',
          title: 'The Matrix',
          year: null,
          detail: 'MusicBrainz',
        },
      ]),
      jsonResponse({
        root_folders: [{id: 1, path: '/media/music'}],
        quality_profiles: [{id: 3, name: 'Lossless'}],
        metadata_profiles: [
          {id: 4, name: 'Standard'},
          {id: 5, name: 'Extended'},
        ],
      }),
      jsonResponse({code: 'UPSTREAM_UNAVAILABLE', message: 'Unavailable.'}, 503),
      jsonResponse(
        {
          request_id: nextRequestId,
          route: 'managed',
          state: 'READY',
          stage: 'ENSURE_CONTENT',
          instance_id: lidarrInstance.instance_id,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Lidarr · 음악'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 등록',
      }),
    );
    fireEvent.click(
      await screen.findByRole('button', {name: 'The Matrix 관리 설정 확인'}),
    );
    fireEvent.click(await screen.findByRole('combobox', {name: 'Root folder'}));
    fireEvent.click(screen.getByRole('option', {name: '/media/music'}));
    fireEvent.click(screen.getByRole('combobox', {name: 'Quality profile'}));
    fireEvent.click(screen.getByRole('option', {name: 'Lossless'}));

    const metadataProfile = screen.getByRole('combobox', {name: /Metadata profile/});
    const submit = screen.getByRole('button', {name: '관리 다운로드 요청 등록'});
    expect(metadataProfile).toBeVisible();
    expect(submit).toHaveAttribute('aria-disabled', 'true');

    fireEvent.click(metadataProfile);
    fireEvent.click(screen.getByRole('option', {name: 'Standard'}));
    fireEvent.click(submit);
    await screen.findByText('Prowlarr 응답을 확인할 수 없습니다.');

    expect(JSON.parse(calls[9][1]?.body as string)).toEqual({
      request_id: firstRequestId,
      candidate_id: 'opaque-candidate-id',
      canonical_id: 'musicbrainz-artist-id',
      root_folder_id: 1,
      quality_profile_id: 3,
      metadata_profile_id: 4,
    });

    fireEvent.click(metadataProfile);
    fireEvent.click(screen.getByRole('option', {name: 'Extended'}));
    fireEvent.click(submit);

    expect(await screen.findByText(`상태: READY · 요청 ID: ${nextRequestId}`)).toBeVisible();
    expect(JSON.parse(calls[10][1]?.body as string)).toEqual({
      request_id: nextRequestId,
      candidate_id: 'opaque-candidate-id',
      canonical_id: 'musicbrainz-artist-id',
      root_folder_id: 1,
      quality_profile_id: 3,
      metadata_profile_id: 5,
    });
  });

  it('keeps Lidarr confirmation disabled when it returns no metadata profiles', async () => {
    const lidarrInstance = {
      ...instance(),
      connector_id: 'lidarr',
      alias: '음악',
      label: 'Lidarr · 음악',
      base_url: 'http://127.0.0.1:8686',
    };
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([lidarrInstance]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck(lidarrInstance.instance_id)),
      jsonResponse([candidate()]),
      jsonResponse([
        {
          canonical_id: 'musicbrainz-artist-id',
          title: 'The Matrix',
          year: null,
          detail: 'MusicBrainz',
        },
      ]),
      jsonResponse({
        root_folders: [{id: 1, path: '/media/music'}],
        quality_profiles: [{id: 3, name: 'Lossless'}],
        metadata_profiles: [],
      }),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Lidarr · 음악'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 등록',
      }),
    );
    fireEvent.click(
      await screen.findByRole('button', {name: 'The Matrix 관리 설정 확인'}),
    );
    fireEvent.click(await screen.findByRole('combobox', {name: 'Root folder'}));
    fireEvent.click(screen.getByRole('option', {name: '/media/music'}));
    fireEvent.click(screen.getByRole('combobox', {name: 'Quality profile'}));
    fireEvent.click(screen.getByRole('option', {name: 'Lossless'}));

    expect(
      screen.getByRole('combobox', {name: /Metadata profile/}),
    ).toBeVisible();
    const submit = screen.getByRole('button', {name: '관리 다운로드 요청 등록'});
    expect(submit).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(submit);
    expect(calls).toHaveLength(9);
  });

  it('passes explicit category and indexer filters to direct search', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([]),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('radio', {name: 'Prowlarr 직접 검색'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'unmatched movie'},
    });
    fireEvent.change(screen.getByRole('textbox', {name: /카테고리 ID/}), {
      target: {value: '2000, 2010'},
    });
    fireEvent.change(screen.getByRole('textbox', {name: /인덱서 ID/}), {
      target: {value: '7'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);

    expect(await screen.findByText('검색 결과가 없습니다.')).toBeVisible();
    expect(JSON.parse(calls[6][1]?.body as string)).toEqual({
      query: 'unmatched movie',
      category_ids: [2000, 2010],
      indexer_ids: [7],
    });
    expect(calls[6][0]).toBe('/api/v1/search/direct');
  });

  it('confirms direct submission for a direct search result', async () => {
    const requestId = 'be711175-4604-40f0-833a-c42e90c13ed0';
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(requestId);
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate()]),
      jsonResponse(
        {
          request_id: requestId,
          route: 'direct',
          state: 'READY',
          stage: 'ADD_TO_DOWNLOAD_CLIENT',
          instance_id: null,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('radio', {name: 'Prowlarr 직접 검색'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 직접 다운로드 확인',
      }),
    );

    expect(
      screen.getByText('직접 다운로드는 ARR 관리와 완료된 다운로드 가져오기를 보장하지 않습니다.'),
    ).toBeVisible();
    fireEvent.click(screen.getByRole('button', {name: '직접 다운로드 요청 등록'}));

    expect(await screen.findByText(`상태: READY · 요청 ID: ${requestId}`)).toBeVisible();
    expect(calls[7][0]).toBe('/api/v1/submissions/direct');
    expect(JSON.parse(calls[7][1]?.body as string)).toEqual({
      request_id: requestId,
      candidate_id: 'opaque-candidate-id',
    });
  });

  it('shows direct download isolation guidance when confirmation is blocked', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate()]),
      jsonResponse(
        {
          code: 'DIRECT_CATEGORY_CONFLICT',
          message: 'Direct category conflicts with managed category.',
        },
        409,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('radio', {name: 'Prowlarr 직접 검색'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 직접 다운로드 확인',
      }),
    );
    fireEvent.click(screen.getByRole('button', {name: '직접 다운로드 요청 등록'}));

    expect(
      await screen.findByText('직접 다운로드 카테고리가 ARR 관리 카테고리와 충돌합니다.'),
    ).toBeVisible();
    expect(calls[7][0]).toBe('/api/v1/submissions/direct');
  });

  it('shows only actions that are valid for each safe queue state', async () => {
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([
        {
          request_id: 'unknown-request-id',
          route: 'direct',
          state: 'SUBMISSION_UNKNOWN',
          stage: 'ADD_TO_DOWNLOAD_CLIENT',
          instance_id: null,
          candidate_title: 'Unknown release',
          attempt_count: 1,
          last_error_code: 'UPSTREAM_UNAVAILABLE',
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        {
          request_id: 'submitted-request-id',
          route: 'direct',
          state: 'SUBMITTED',
          stage: 'ADD_TO_DOWNLOAD_CLIENT',
          instance_id: null,
          candidate_title: 'Submitted release',
          attempt_count: 1,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
      ]),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('button', {name: '대기열 새로고침'}));

    expect(await screen.findByText('Unknown release')).toBeVisible();
    expect(screen.getByRole('button', {name: 'Unknown release 상태 확인'})).toBeVisible();
    expect(screen.getByRole('button', {name: 'Unknown release 제출 완료로 표시'})).toBeVisible();
    expect(screen.getByRole('button', {name: 'Unknown release 재제출'})).toBeVisible();
    expect(screen.getByRole('button', {name: 'Unknown release 취소'})).toBeVisible();
    expect(screen.queryByRole('button', {name: 'Submitted release 취소'})).not.toBeInTheDocument();
    expect(screen.queryByRole('button', {name: 'Submitted release 상태 확인'})).not.toBeInTheDocument();
  });

  it('confirms fallback for the original candidate after a metadata miss', async () => {
    const requestId = 'ce711175-4604-40f0-833a-c42e90c13ed0';
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(requestId);
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate()]),
      jsonResponse(
        {code: 'NO_METADATA_MATCH', message: 'No metadata match exists.'},
        409,
      ),
      jsonResponse(
        {
          request_id: requestId,
          route: 'fallback',
          state: 'READY',
          stage: 'ADD_TO_DOWNLOAD_CLIENT',
          instance_id: null,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Radarr · 영화'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 등록',
      }),
    );
    expect(await screen.findByRole('heading', {name: '직접 다운로드 확인'})).toBeVisible();
    expect(screen.getByText('The.Matrix.1999.1080p을(를) Prowlarr에서 직접 다운로드합니다.')).toBeVisible();
    fireEvent.click(screen.getByRole('button', {name: '직접 다운로드 요청 등록'}));

    expect(await screen.findByText(`상태: READY · 요청 ID: ${requestId}`)).toBeVisible();
    expect(calls[8][0]).toBe('/api/v1/submissions/fallback');
    expect(JSON.parse(calls[8][1]?.body as string)).toEqual({
      request_id: requestId,
      candidate_id: 'opaque-candidate-id',
    });
  });

  it('enables fallback after the administrator rejects every metadata candidate', async () => {
    const requestId = 'de711175-4604-40f0-833a-c42e90c13ed0';
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(requestId);
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate()]),
      jsonResponse([
        {
          canonical_id: '603',
          title: 'The Matrix',
          year: 1999,
          detail: 'Warner Bros.',
        },
      ]),
      new Response(null, {status: 204}),
      jsonResponse(
        {
          request_id: requestId,
          route: 'fallback',
          state: 'READY',
          stage: 'ADD_TO_DOWNLOAD_CLIENT',
          instance_id: null,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Radarr · 영화'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 등록',
      }),
    );
    fireEvent.click(await screen.findByRole('button', {name: '메타데이터 후보 모두 거절'}));

    expect(await screen.findByRole('heading', {name: '직접 다운로드 확인'})).toBeVisible();
    expect(calls[8][0]).toBe('/api/v1/candidates/opaque-candidate-id/reject');
    fireEvent.click(screen.getByRole('button', {name: '직접 다운로드 요청 등록'}));
    expect(await screen.findByText(`상태: READY · 요청 ID: ${requestId}`)).toBeVisible();
    expect(JSON.parse(calls[9][1]?.body as string)).toEqual({
      request_id: requestId,
      candidate_id: 'opaque-candidate-id',
    });
  });

  it('requires explicit duplicate-risk confirmation before resubmission', async () => {
    const retryRequestId = 'ee711175-4604-40f0-833a-c42e90c13ed0';
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(retryRequestId);
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([
        {
          request_id: 'unknown-request-id',
          route: 'direct',
          state: 'SUBMISSION_UNKNOWN',
          stage: 'ADD_TO_DOWNLOAD_CLIENT',
          instance_id: null,
          candidate_title: 'Unknown release',
          attempt_count: 1,
          last_error_code: 'SUBMISSION_UNKNOWN',
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
      ]),
      jsonResponse(
        {
          request_id: retryRequestId,
          route: 'direct',
          state: 'READY',
          stage: 'ADD_TO_DOWNLOAD_CLIENT',
          instance_id: null,
          candidate_title: 'Unknown release',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('button', {name: '대기열 새로고침'}));
    fireEvent.click(await screen.findByRole('button', {name: 'Unknown release 재제출'}));

    expect(screen.getByRole('alertdialog')).toHaveTextContent('중복 다운로드가 발생할 수 있습니다.');
    expect(calls).toHaveLength(7);
    fireEvent.click(screen.getByRole('button', {name: '중복 위험을 이해하고 재제출'}));

    await waitFor(() => expect(calls).toHaveLength(8));
    expect(calls[7][0]).toBe(
      '/api/v1/submissions/unknown-request-id/resubmit',
    );
    expect(JSON.parse(calls[7][1]?.body as string)).toEqual({
      request_id: retryRequestId,
      duplicate_risk_confirmed: true,
    });
  });

  it('sorts search results when table headers are clicked', async () => {
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([
        {
          ...candidate(),
          candidate_id: 'cand-b',
          title: 'Beta.Release',
          size: 500,
          seeders: null,
          leechers: null,
        },
        {
          ...candidate(),
          candidate_id: 'cand-c',
          title: 'Charlie.Release',
          size: 200,
          seeders: 50,
          leechers: 1,
        },
        {
          ...candidate(),
          candidate_id: 'cand-a',
          title: 'Alpha.Release',
          size: 1000,
          seeders: 5,
          leechers: 2,
        },
      ]),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Radarr · 영화'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'release'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);

    await screen.findByText('Alpha.Release');
    const getResultTitles = () => {
      const table = screen.getAllByRole('table')[0];
      return within(table)
        .getAllByRole('row')
        .slice(1)
        .map(row => within(row).getAllByRole('cell')[0].textContent);
    };

    const titleHeaderButton = within(screen.getByRole('columnheader', {name: /제목/})).getByRole(
      'button',
    );
    fireEvent.click(titleHeaderButton);
    expect(getResultTitles()).toEqual(['Alpha.Release', 'Beta.Release', 'Charlie.Release']);

    fireEvent.click(titleHeaderButton);
    expect(getResultTitles()).toEqual(['Charlie.Release', 'Beta.Release', 'Alpha.Release']);

    const seedersHeaderButton = within(
      screen.getByRole('columnheader', {name: /시드\/피어/}),
    ).getByRole('button');
    fireEvent.click(seedersHeaderButton);
    expect(getResultTitles()).toEqual(['Alpha.Release', 'Charlie.Release', 'Beta.Release']);

    fireEvent.click(seedersHeaderButton);
    expect(getResultTitles()).toEqual(['Charlie.Release', 'Alpha.Release', 'Beta.Release']);
  });

  it('shows ARR 등록 OK and download OK badges on search result rows', async () => {
    const requestId = 'f1111111-1111-4111-8111-111111111111';
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(requestId);
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate()]),
      jsonResponse([
        {
          canonical_id: '603',
          title: 'The Matrix',
          year: 1999,
          detail: 'Warner Bros.',
        },
      ]),
      jsonResponse({
        root_folders: [{id: 1, path: '/media/movies'}],
        quality_profiles: [{id: 3, name: 'HD-1080p'}],
      }),
      new Response(null, {status: 204}),
      jsonResponse(
        {
          request_id: requestId,
          route: 'managed',
          state: 'READY',
          stage: 'ENSURE_CONTENT',
          instance_id: instance().instance_id,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 0,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:00Z',
        },
        202,
      ),
      jsonResponse([
        {
          request_id: requestId,
          route: 'managed',
          state: 'SUBMITTED',
          stage: 'DONE',
          instance_id: instance().instance_id,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 1,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:01Z',
        },
      ]),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('combobox', {name: '검색 대상 ARR'}));
    fireEvent.click(await screen.findByRole('option', {name: 'Radarr · 영화'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {name: 'The.Matrix.1999.1080p 등록'}),
    );
    fireEvent.click(
      await screen.findByRole('button', {name: 'The Matrix 관리 설정 확인'}),
    );
    fireEvent.click(await screen.findByRole('combobox', {name: 'Root folder'}));
    fireEvent.click(screen.getByRole('option', {name: '/media/movies'}));
    fireEvent.click(screen.getByRole('combobox', {name: 'Quality profile'}));
    fireEvent.click(screen.getByRole('option', {name: 'HD-1080p'}));
    fireEvent.click(screen.getByRole('button', {name: 'ARR에 등록만 하기'}));

    expect(await screen.findByText('ARR 등록 OK')).toBeVisible();

    fireEvent.click(screen.getByRole('button', {name: '관리 다운로드 요청 등록'}));
    expect(await screen.findByText('전송 중')).toBeVisible();
    expect(screen.getByText('진행 중')).toBeVisible();

    fireEvent.click(screen.getByRole('button', {name: '대기열 새로고침'}));
    expect(await screen.findByText('등록·다운로드 OK')).toBeVisible();
    expect(screen.getByText('OK')).toBeVisible();
  });

  it('shows 다운로드 OK badge on direct search row when submitted', async () => {
    const requestId = 'f2222222-2222-4222-8222-222222222222';
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(requestId);
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate()]),
      jsonResponse(
        {
          request_id: requestId,
          route: 'direct',
          state: 'SUBMITTED',
          stage: 'DONE',
          instance_id: null,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 1,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:01Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('radio', {name: 'Prowlarr 직접 검색'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 직접 다운로드 확인',
      }),
    );
    fireEvent.click(screen.getByRole('button', {name: '직접 다운로드 요청 등록'}));

    expect(await screen.findByText('다운로드 OK')).toBeVisible();
    expect(screen.getByText('OK')).toBeVisible();
  });

  it('submits direct download over plain HTTP when crypto.randomUUID is unavailable', async () => {
    const originalCrypto = globalThis.crypto;
    Object.defineProperty(globalThis, 'crypto', {
      configurable: true,
      value: {
        getRandomValues: (buffer: Uint8Array) => originalCrypto.getRandomValues(buffer),
      },
    });
    try {
      const {calls} = mockAppFetch([
        jsonResponse(session()),
        jsonResponse(connectors),
        jsonResponse([instance()]),
        jsonResponse(prowlarr(true)),
        jsonResponse([]),
        jsonResponse(instanceCheck()),
        jsonResponse([candidate()]),
        jsonResponse(
          {
            request_id: '00000000-0000-4000-8000-000000000001',
            route: 'direct',
            state: 'SUBMITTED',
            stage: 'DONE',
            instance_id: null,
            candidate_title: 'The.Matrix.1999.1080p',
            attempt_count: 1,
            last_error_code: null,
            created_at: '2026-11-12T00:00:00Z',
            updated_at: '2026-11-12T00:00:01Z',
          },
          202,
        ),
      ]);

      render(<App />);
      fireEvent.click(await screen.findByText('검색'));
      fireEvent.click(screen.getByRole('radio', {name: 'Prowlarr 직접 검색'}));
      fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
        target: {value: 'matrix'},
      });
      fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);
      fireEvent.click(
        await screen.findByRole('button', {
          name: 'The.Matrix.1999.1080p 직접 다운로드 확인',
        }),
      );
      fireEvent.click(screen.getByRole('button', {name: '직접 다운로드 요청 등록'}));

      expect(await screen.findByText('다운로드 OK')).toBeVisible();
      expect(calls[7][0]).toBe('/api/v1/submissions/direct');
      const sentBody = JSON.parse(calls[7][1]?.body as string);
      expect(sentBody.candidate_id).toBe('opaque-candidate-id');
      expect(sentBody.request_id).toMatch(
        /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
      );
    } finally {
      Object.defineProperty(globalThis, 'crypto', {
        configurable: true,
        value: originalCrypto,
      });
    }
  });

  it('re-enables direct download confirmation when selecting a second result', async () => {
    const firstId = 'f3333333-3333-4333-8333-333333333331';
    const secondId = 'f3333333-3333-4333-8333-333333333332';
    vi.spyOn(globalThis.crypto, 'randomUUID')
      .mockReturnValueOnce(firstId)
      .mockReturnValueOnce(secondId);
    const secondCandidate = {
      ...candidate(),
      candidate_id: 'second-candidate-id',
      title: 'The.Matrix.Reloaded.2003.1080p',
    };
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([instance()]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instanceCheck()),
      jsonResponse([candidate(), secondCandidate]),
      jsonResponse(
        {
          request_id: firstId,
          route: 'direct',
          state: 'SUBMITTED',
          stage: 'DONE',
          instance_id: null,
          candidate_title: 'The.Matrix.1999.1080p',
          attempt_count: 1,
          last_error_code: null,
          created_at: '2026-11-12T00:00:00Z',
          updated_at: '2026-11-12T00:00:01Z',
        },
        202,
      ),
      jsonResponse(
        {
          request_id: secondId,
          route: 'direct',
          state: 'SUBMITTED',
          stage: 'DONE',
          instance_id: null,
          candidate_title: 'The.Matrix.Reloaded.2003.1080p',
          attempt_count: 1,
          last_error_code: null,
          created_at: '2026-11-12T00:00:02Z',
          updated_at: '2026-11-12T00:00:03Z',
        },
        202,
      ),
    ]);

    render(<App />);
    fireEvent.click(await screen.findByText('검색'));
    fireEvent.click(screen.getByRole('radio', {name: 'Prowlarr 직접 검색'}));
    fireEvent.change(screen.getByRole('searchbox', {name: /검색어/}), {
      target: {value: 'matrix'},
    });
    fireEvent.click(screen.getAllByRole('button', {name: '검색'})[1]);

    fireEvent.click(
      await screen.findByRole('button', {
        name: 'The.Matrix.1999.1080p 직접 다운로드 확인',
      }),
    );
    fireEvent.click(screen.getByRole('button', {name: '직접 다운로드 요청 등록'}));
    expect(await screen.findByText(`상태: SUBMITTED · 요청 ID: ${firstId}`)).toBeVisible();

    fireEvent.click(
      screen.getByRole('button', {
        name: 'The.Matrix.Reloaded.2003.1080p 직접 다운로드 확인',
      }),
    );
    const confirmButton = screen.getByRole('button', {name: '직접 다운로드 요청 등록'});
    expect(confirmButton).not.toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(confirmButton);

    expect(await screen.findByText(`상태: SUBMITTED · 요청 ID: ${secondId}`)).toBeVisible();
    expect(JSON.parse(calls[8][1]?.body as string)).toEqual({
      request_id: secondId,
      candidate_id: 'second-candidate-id',
    });
  });

  it('refreshes Prowlarr applications and displays auto-link banner on X-Prowlarr-Sync: linked', async () => {
    const syncedApp = {
      application_id: 77,
      name: 'Radarr · 영화',
      implementation: 'Radarr',
      sync_level: 'addOnly',
      instance_id: instance().instance_id,
      instance_label: 'Radarr · 영화',
    };
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr(true)),
      jsonResponse([]),
      jsonResponse(instance(), 201, {'X-Prowlarr-Sync': 'linked'}),
      jsonResponse([instance()]),
      jsonResponse([syncedApp]),
    ]);

    render(<App />);
    await screen.findByRole('heading', {name: '새 ARR 연결'});
    fireEvent.change(screen.getAllByLabelText(/^별명/)[0], {target: {value: '영화'}});
    fireEvent.change(screen.getAllByLabelText(/^서비스 주소/)[0], {
      target: {value: 'http://127.0.0.1:7878'},
    });
    fireEvent.change(screen.getByLabelText(/^API 키/), {
      target: {value: 'secret-key'},
    });
    fireEvent.click(screen.getByRole('button', {name: '연결 확인 및 저장'}));

    expect(
      await screen.findByText('ARR 연결을 저장하고 Prowlarr에 자동 연동했습니다.'),
    ).toBeVisible();
    await waitFor(() => {
      expect(screen.getAllByRole('button', {name: 'Radarr · 영화 삭제'})).toHaveLength(2);
    });
    expect(screen.getByText('Radarr · 영화 · 추가 및 삭제만')).toBeVisible();
    expect(calls.filter(([url]) => url === '/api/v1/prowlarr/applications')).toHaveLength(2);
  });

  it('changes administrator password via 관리자 비밀번호 변경', async () => {
    const {calls} = mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr()),
      jsonResponse({authenticated: true, csrf_token: 'rotated-csrf-token'}),
    ]);

    render(<App />);
    await screen.findByRole('heading', {name: '관리자 비밀번호 변경'});

    const currentInput = screen.getByLabelText(/^현재 비밀번호/) as HTMLInputElement;
    const newInput = screen.getByLabelText(/^새 비밀번호(?! 확인)/) as HTMLInputElement;
    const confirmInput = screen.getByLabelText(/^새 비밀번호 확인/) as HTMLInputElement;
    const submitButton = screen.getByRole('button', {name: '비밀번호 변경'});

    fireEvent.change(currentInput, {target: {value: 'old-password'}});
    fireEvent.change(newInput, {target: {value: 'short'}});
    fireEvent.change(confirmInput, {target: {value: 'short'}});
    fireEvent.click(submitButton);
    expect(await screen.findByText('새 비밀번호는 8자 이상이어야 합니다.')).toBeVisible();
    expect(calls).toHaveLength(4);

    fireEvent.change(newInput, {target: {value: 'new-strong-password'}});
    fireEvent.change(confirmInput, {target: {value: 'different-password'}});
    fireEvent.click(submitButton);
    expect(
      await screen.findByText('새 비밀번호와 비밀번호 확인이 일치하지 않습니다.'),
    ).toBeVisible();
    expect(calls).toHaveLength(4);

    fireEvent.change(confirmInput, {target: {value: 'new-strong-password'}});
    fireEvent.click(submitButton);

    expect(await screen.findByText('관리자 비밀번호를 변경했습니다.')).toBeVisible();
    expect(currentInput.value).toBe('');
    expect(newInput.value).toBe('');
    expect(confirmInput.value).toBe('');
    expect(calls[4][0]).toBe('/api/v1/auth/password');
    expect(JSON.parse(calls[4][1]?.body as string)).toEqual({
      current_password: 'old-password',
      new_password: 'new-strong-password',
      confirm_password: 'new-strong-password',
    });
  });

  it('switches between 감사 로그 and 애플리케이션 로그 in 설정', async () => {
    mockAppFetch(
      [
        jsonResponse(session()),
        jsonResponse(connectors),
        jsonResponse([]),
        jsonResponse(prowlarr()),
      ],
      {
        auditEvents: [
          {
            event_id: 'evt-1',
            event_type: 'INSTANCE_CREATED',
            request_id: null,
            target_type: 'INSTANCE',
            target_id: 'inst-1',
            outcome: 'SUCCEEDED',
            safe_details: {connector: 'radarr'},
            created_at: '2026-11-23T10:00:00Z',
          },
        ],
        runtimeLogs: [
          {
            timestamp: '2026-11-23T10:01:00Z',
            level: 'WARNING',
            logger: 'app.prowlarr',
            message: 'Prowlarr sync skipped because Prowlarr is not configured.',
          },
        ],
      },
    );

    render(<App />);
    await screen.findByRole('heading', {name: '로그'});
    expect(await screen.findByText('INSTANCE_CREATED')).toBeVisible();
    expect(screen.getByText('INSTANCE:inst-1')).toBeVisible();
    expect(screen.getByText('connector=radarr')).toBeVisible();

    fireEvent.click(screen.getByRole('radio', {name: '애플리케이션 로그'}));
    expect(await screen.findByText('WARNING')).toBeVisible();
    expect(screen.getByText('app.prowlarr')).toBeVisible();
    expect(
      screen.getByText('Prowlarr sync skipped because Prowlarr is not configured.'),
    ).toBeVisible();
  });

  it('changes 색상 모드 selector to dark mode and persists to localStorage', async () => {
    mockAppFetch([
      jsonResponse(session()),
      jsonResponse(connectors),
      jsonResponse([]),
      jsonResponse(prowlarr()),
    ]);

    render(<App />);
    await screen.findByRole('heading', {name: '화면 테마'});

    fireEvent.click(screen.getByRole('combobox', {name: '색상 모드'}));
    fireEvent.click(screen.getByRole('option', {name: '다크 모드'}));

    await waitFor(() => {
      expect(window.localStorage.getItem('arr-orchestrator-theme-mode')).toBe('dark');
      expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
    });
  });
});

function connector(
  connector_id: string,
  title: string,
  supported_major: number,
  instance_registration = true,
) {
  return {connector_id, title, supported_major, instance_registration, enabled: true};
}

function instance() {
  return {
    instance_id: '3e9c7f99-e3ba-4dfb-a706-bb936d22ff8b',
    connector_id: 'radarr',
    alias: '영화',
    label: 'Radarr · 영화',
    base_url: 'http://127.0.0.1:7878',
    enabled: true,
  };
}

function session() {
  return {authenticated: true, csrf_token: 'csrf-token'};
}

function prowlarr(configured = false) {
  return {
    configured,
    connector_enabled: true,
    base_url: configured ? 'http://127.0.0.1:9696' : null,
    api_key_configured: configured,
    health_state: 'UNKNOWN',
  };
}

function instanceCheck(
  instance_id = instance().instance_id,
  state:
    | 'UNKNOWN'
    | 'ONLINE'
    | 'OFFLINE'
    | 'UNAUTHORIZED'
    | 'INCOMPATIBLE'
    | 'DISABLED' = 'ONLINE',
) {
  return {instance_id, state, checked_at: '2026-11-12T00:00:00Z'};
}

function candidate() {
  return {
    candidate_id: 'opaque-candidate-id',
    title: 'The.Matrix.1999.1080p',
    indexer: 'Example Indexer',
    protocol: 'torrent',
    size: 123456,
    publish_time: '2026-11-11T10:00:00Z',
    seeders: 10,
    leechers: 2,
  };
}

function mockAppFetch(
  queue: Array<Response | Error>,
  options: {
    auditEvents?: unknown[];
    runtimeLogs?: unknown[];
  } = {},
) {
  const remaining = [...queue];
  const calls: Array<[RequestInfo | URL, RequestInit | undefined]> = [];
  let initialSubmissionsServed = false;
  const fetchMock = vi
    .spyOn(globalThis, 'fetch')
    .mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (method === 'GET' && url.startsWith('/api/v1/audit-events')) {
        return jsonResponse(options.auditEvents ?? []);
      }
      if (method === 'GET' && url.startsWith('/api/v1/logs')) {
        return jsonResponse(options.runtimeLogs ?? []);
      }
      if (method === 'GET' && url === '/api/v1/submissions' && !initialSubmissionsServed) {
        initialSubmissionsServed = true;
        return jsonResponse([]);
      }
      calls.push([input, init]);
      const next = remaining.shift();
      if (!next) {
        throw new Error(`Unexpected fetch: ${method} ${url}`);
      }
      if (next instanceof Error) {
        throw next;
      }
      return next;
    });
  return {fetchMock, calls};
}

function jsonResponse(
  body: unknown,
  status = 200,
  extraHeaders: Record<string, string> = {},
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {'Content-Type': 'application/json', ...extraHeaders},
  });
}

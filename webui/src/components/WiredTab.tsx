/**
 * Virtual wired clients page (虚拟有线) — scope-aware (Task 10).
 *
 * The create form (count + optional VLAN) is a scope action: it runs
 * `apiCreateWired` on every device in scope through `runAcross`, so one click
 * creates clients on the whole scope. The table merges every scoped device's
 * rows:
 *   - rows are seeded per device with `GET /devices/{id}/wired/status` and
 *     replaced in place by SSE `wired` batches (matched by `device_id`);
 *   - the device column carries a short colour bar + name/host;
 *   - selection is keyed by `(device_id, index)` and grouped per device for
 *     删除所选; 全部删除 / 刷新 / 轮询间隔 also fan out via `runAcross`;
 *   - per-device failures are shown in the `成功 n / 失败 m` banner with the
 *     failed device list (never swallowed).
 *
 * Simulation lives on its own page (Task 11); this page no longer embeds it.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Input, InputNumber, Table, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { on } from '../events';
import {
  apiCreateWired,
  apiDeleteWired,
  apiGetWiredStatus,
  apiRefreshWired,
  apiSetPollInterval,
  apiStartSimulation,
  type DeviceState,
  type WiredClientStatus,
} from '../fleet-api';
import { useFleet } from '../fleet-context';
import { runAcross, type RunResult } from '../fleet-run';
import { buildPresetSimulationConfig } from '../simulation-config';
import { downloadCsv, fileStamp, toCsv } from '../exportCsv';
import { useI18n } from '../i18n';
import { clientRowKey, useScopedStatus } from '../use-scoped-status';
import { fitColumnWidths, SELECTION_COL_WIDTH, useTableWidth } from '../use-table-width';
import type { PageKey } from './NavRail';
import DeviceTag, { deviceLabel } from './DeviceTag';
import Panel from './Panel';
import RunSummary from './RunSummary';
import SimulateSelectedModal from './SimulateSelectedModal';
import StatusChip, { type ChipTone } from './StatusChip';

const { Text } = Typography;

type WiredRow = WiredClientStatus & { device_id: string };
type BusyOp = 'create' | 'delete' | 'deleteAll' | 'refresh' | 'poll' | 'simulate';

/** Minimum merged-table width; below it the table scrolls sideways. */
const MIN_TABLE_WIDTH = 860;
/** Column weights (device, MAC, VLAN, IP, status) — scaled to the wrapper. */
const COL_WEIGHTS = [0.24, 0.27, 0.11, 0.23, 0.15];

/** Wired state → chip tone (online→ok, offline→warn, disconnect→bad). */
const STATE_TONE: Record<string, ChipTone> = {
  online: 'ok',
  offline: 'warn',
  disconnect: 'bad',
};

/** A device the create action can actually write to (old form lock rules). */
function isWritable(device: DeviceState): boolean {
  return Boolean(device.connected) && !device.locks?.wired && !device.locks?.lan_ip;
}

export interface WiredTabProps {
  onNavigate: (page: PageKey) => void;
}

export default function WiredTab({ onNavigate }: WiredTabProps): JSX.Element {
  const { t } = useI18n();
  const { message } = AntdApp.useApp();
  const { fleet, scoped, toggle, device, loading, error, refresh, lastSimConfig } =
    useFleet();

  const scopedIds = useMemo(() => scoped.map((d) => d.id), [scoped]);
  const scopeKey = scopedIds.join('\u0001');

  const subscribeWired = useCallback(
    (handler: (deviceId: string, items: WiredClientStatus[]) => void) =>
      on('wired', (event) => {
        if (event.device_id) handler(event.device_id, event.items);
      }),
    []
  );

  const {
    rows,
    reloadMany,
    replaceDevice,
    selectedKeys,
    setSelectedKeys,
    selectedByDevice,
  } = useScopedStatus<WiredClientStatus>({
    scopedIds,
    load: apiGetWiredStatus,
    subscribe: subscribeWired,
  });

  const labelFor = useCallback((id: string) => deviceLabel(device(id), id), [device]);

  const [count, setCount] = useState(1);
  const [vlan, setVlan] = useState('');
  const [runResults, setRunResults] = useState<RunResult<unknown>[] | null>(null);
  const [busy, setBusy] = useState<BusyOp | null>(null);
  const [simOpen, setSimOpen] = useState(false);
  // Latest scope identity: if the scope changes while an action's requests are
  // still in flight, its per-device summary refers to the old scope and is
  // dropped (the scope change already cleared the banner).
  const scopeKeyRef = useRef(scopeKey);
  scopeKeyRef.current = scopeKey;

  // Poll interval input: seeded from the first scoped device and re-synced
  // when that device's server-side value changes (or the first device does).
  const firstScoped = scoped[0];
  const serverInterval = firstScoped?.poll?.wired_interval;
  const firstScopedId = firstScoped?.id;
  const [intervalSec, setIntervalSec] = useState<number>(() =>
    typeof serverInterval === 'number' && serverInterval > 0 ? serverInterval : 10
  );

  useEffect(() => {
    if (typeof serverInterval === 'number' && serverInterval > 0) setIntervalSec(serverInterval);
  }, [serverInterval, firstScopedId]);

  // A scope change invalidates the previous action's per-device summary and
  // any rows / selection of devices that left (the hook drops those).
  useEffect(() => {
    setRunResults(null);
  }, [scopeKey]);

  const intervalSeconds = Math.round(intervalSec);
  const intervalValid =
    Number.isFinite(intervalSec) && intervalSeconds >= 2 && intervalSeconds <= 300;

  // Table width: virtual mode needs numeric scroll.x + fixed column widths;
  // the columns are scaled so their sum equals the measured wrapper width.
  const [tableRef, tableX] = useTableWidth(MIN_TABLE_WIDTH);
  const colWidths = useMemo(() => {
    const [deviceW, macW, vlanW, ipW, statusW] = fitColumnWidths(
      tableX - SELECTION_COL_WIDTH,
      COL_WEIGHTS
    );
    return { device: deviceW, mac: macW, vlan: vlanW, ip: ipW, status: statusW };
  }, [tableX]);
  const virtual = rows.length > 200;

  const canCreate = useMemo(() => scoped.some(isWritable), [scoped]);

  const columns: ColumnsType<WiredRow> = useMemo(
    () => [
      {
        title: t('clients_col_device'),
        key: 'device',
        width: colWidths.device,
        render: (_value: unknown, record: WiredRow) => <DeviceTag deviceId={record.device_id} />,
      },
      {
        title: t('client_mac'),
        dataIndex: 'macaddr',
        key: 'macaddr',
        width: colWidths.mac,
        render: (value: string) => <Text copyable={{ text: value }}>{value}</Text>,
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('wired_vlan_col'),
        dataIndex: 'vlan_id',
        key: 'vlan_id',
        width: colWidths.vlan,
        render: (value: number | null) => value ?? '—',
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('client_ip'),
        dataIndex: 'ip_address',
        key: 'ip_address',
        width: colWidths.ip,
        render: (value: string) => value || '—',
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('client_status'),
        dataIndex: 'state',
        key: 'state',
        width: colWidths.status,
        render: (value: WiredClientStatus['state']) => (
          <StatusChip tone={STATE_TONE[value] ?? 'neutral'}>
            {value === 'online'
              ? t('status_online')
              : value === 'offline'
                ? t('status_offline')
                : t('status_disconnect')}
          </StatusChip>
        ),
      },
    ],
    [t, colWidths]
  );

  /** Show the run summary + a toast: success copy, or the partial-failure hint. */
  const finishRun = useCallback(
    (results: RunResult<unknown>[], okText: string) => {
      setRunResults(results);
      const ok = results.filter((r) => r.ok).length;
      const failed = results.length - ok;
      if (failed === 0) {
        if (ok > 0) message.success(okText);
      } else {
        message.warning(t('run_partial_toast', { ok, failed }));
      }
    },
    [message, t]
  );

  const onCreate = async () => {
    if (busy || scopedIds.length === 0 || !canCreate) return;
    // VLAN validation (ported from the old wired form): 1-4094 or empty.
    let vlanId: number | undefined;
    const raw = vlan.trim();
    if (raw) {
      const parsed = Number(raw);
      if (!Number.isInteger(parsed) || parsed < 1 || parsed > 4094) {
        message.warning(t('wired_vlan_invalid'));
        return;
      }
      vlanId = parsed;
    }
    const requested =
      typeof count === 'number' && Number.isFinite(count)
        ? Math.max(1, Math.min(999, Math.round(count)))
        : 1;
    const key = scopeKey;
    setBusy('create');
    setRunResults(null);
    try {
      const results = await runAcross(scopedIds, (id) =>
        apiCreateWired(id, requested, vlanId)
      );
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      let createdOk = 0;
      let createdTotal = 0;
      for (const result of results) {
        if (!result.ok) continue;
        const payload = result.value?.result as { ok?: number; total?: number } | undefined;
        createdOk += typeof payload?.ok === 'number' ? payload.ok : requested;
        createdTotal += typeof payload?.total === 'number' ? payload.total : requested;
      }
      // Re-fetch the devices that changed; failed devices keep their rows.
      await reloadMany(okIds);
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('wired_created_done', { ok: createdOk, total: createdTotal }));
    } finally {
      setBusy(null);
    }
  };

  const onDeleteSelected = async () => {
    if (busy || selectedByDevice.size === 0) return;
    const groups = selectedByDevice;
    const ids = [...groups.keys()];
    const key = scopeKey;
    setBusy('delete');
    setRunResults(null);
    try {
      const results = await runAcross(ids, (id) =>
        apiDeleteWired(id, { indices: groups.get(id) ?? [] })
      );
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      // Re-fetch the devices that changed; failed devices keep their rows and
      // selection so the user can retry them.
      await reloadMany(okIds);
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('wired_deleted'));
    } finally {
      setBusy(null);
    }
  };

  const onDeleteAll = async () => {
    if (busy || scopedIds.length === 0) return;
    const key = scopeKey;
    setBusy('deleteAll');
    setRunResults(null);
    try {
      const results = await runAcross(scopedIds, (id) => apiDeleteWired(id, { all: true }));
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      await reloadMany(okIds);
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('wired_deleted'));
    } finally {
      setBusy(null);
    }
  };

  const onRefresh = async () => {
    if (busy || scopedIds.length === 0) return;
    const key = scopeKey;
    setBusy('refresh');
    setRunResults(null);
    try {
      const results = await runAcross(scopedIds, (id) => apiRefreshWired(id));
      let total = 0;
      for (const result of results) {
        if (!result.ok) continue;
        const items = result.value ?? [];
        total += items.length;
        // `apiRefreshWired` already unwrapped the backend `{items}` envelope;
        // apply the fresh list directly instead of waiting for the SSE echo.
        replaceDevice(result.id, items);
      }
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('wired_refreshed', { count: total }));
    } finally {
      setBusy(null);
    }
  };

  const onApplyPoll = async () => {
    if (busy || scopedIds.length === 0 || !intervalValid) return;
    // The backend only accepts whole seconds (we send Math.round below): show
    // the rounded value in the input so 2.5 does not silently become 2 while
    // the field still displays 2.5.
    setIntervalSec(intervalSeconds);
    const key = scopeKey;
    setBusy('poll');
    setRunResults(null);
    try {
      const results = await runAcross(scopedIds, (id) =>
        apiSetPollInterval(id, 'wired', intervalSeconds)
      );
      if (scopeKeyRef.current !== key) return;
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      finishRun(
        results,
        t('poll_interval_set', { seconds: intervalSeconds, devices: okIds.length })
      );
    } finally {
      setBusy(null);
    }
  };

  // ── Simulate selected clients (legacy SimPanel "Run Selected") ──
  // Selection is grouped per device by `useScopedStatus`; one per-device
  // `/simulation/start` call per group carries that device's own indices.
  const onSimulateSelected = async (urls: string[], rateLimitMbps: number) => {
    setSimOpen(false);
    if (busy || selectedByDevice.size === 0) return;
    const groups = selectedByDevice;
    const ids = [...groups.keys()];
    const selectedClients = [...groups.values()].reduce((n, list) => n + list.length, 0);
    const key = scopeKey;
    setBusy('simulate');
    setRunResults(null);
    try {
      const results = await runAcross(ids, (id) =>
        apiStartSimulation(id, {
          type: 'download',
          ...buildPresetSimulationConfig('wired', rateLimitMbps, groups.get(id) ?? []),
          urls,
        })
      );
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      if (scopeKeyRef.current !== key) return;
      finishRun(
        results,
        t('sim_selected_started', { devices: okIds.length, clients: selectedClients })
      );
    } finally {
      setBusy(null);
    }
  };

  const onExport = () => {
    const statusLabel = (state: WiredClientStatus['state']) =>
      state === 'online'
        ? t('status_online')
        : state === 'offline'
          ? t('status_offline')
          : t('status_disconnect');
    const csv = toCsv(
      [
        t('clients_col_device'),
        t('client_mac'),
        t('wired_vlan_col'),
        t('client_ip'),
        t('client_status'),
      ],
      rows.map((row) => [
        labelFor(row.device_id),
        row.macaddr,
        row.vlan_id ?? '',
        row.ip_address ?? '',
        statusLabel(row.state),
      ])
    );
    downloadCsv(`wired-clients-${fileStamp()}.csv`, csv);
  };

  const hasDevices = fleet.devices.length > 0;

  let content: JSX.Element;
  if (loading && !hasDevices) {
    content = (
      <div className="page-empty page-empty--loading" role="status" aria-live="polite">
        <p className="page-empty__text">{t('shell_loading')}</p>
      </div>
    );
  } else if (error && !hasDevices) {
    content = (
      <div className="page-empty page-empty--error" role="alert">
        <p className="page-empty__text">{t('shell_load_failed', { error })}</p>
        <button type="button" className="btn-amber" onClick={() => void refresh()}>
          {t('refresh')}
        </button>
      </div>
    );
  } else if (!hasDevices) {
    content = (
      <div className="page-empty" data-clients-empty="wired">
        <p className="page-empty__text">{t('empty_no_devices')}</p>
        <button type="button" className="btn-amber" onClick={() => onNavigate('devices')}>
          {t('empty_go_devices')}
        </button>
      </div>
    );
  } else if (scoped.length === 0) {
    content = (
      <div className="clients__empty-scope" data-clients-scope-empty="1">
        <p className="clients__hint-text">{t('clients_scope_empty')}</p>
        <div className="clients__chips">
          {fleet.devices.map((d) => (
            <button
              key={d.id}
              type="button"
              className="clients__chip"
              data-add-channel={d.id}
              onClick={() => toggle(d.id)}
              title={t('scope_add')}
            >
              <DeviceTag deviceId={d.id} />
              <span className="clients__chip-act">{t('scope_add')}</span>
            </button>
          ))}
        </div>
      </div>
    );
  } else {
    content = (
      <Panel
        title={t('wired_group')}
        meta={
          <span className="mono" data-wired-selected={selectedKeys.length}>
            {t('clients_selected_meta', { selected: selectedKeys.length, total: rows.length })}
          </span>
        }
      >
        <div className="clients__form" data-wired-form="1">
          <Text type="secondary">{t('wired_count')}</Text>
          <InputNumber
            min={1}
            max={999}
            step={1}
            value={count}
            onChange={(value) => {
              if (typeof value === 'number' && Number.isFinite(value)) setCount(value);
            }}
            disabled={busy !== null || !canCreate}
            aria-label={t('wired_count')}
          />
          <Text type="secondary">{t('wired_vlan')}</Text>
          <Input
            style={{ width: 200 }}
            placeholder={t('wired_vlan_placeholder')}
            value={vlan}
            onChange={(e) => setVlan(e.target.value)}
            disabled={busy !== null || !canCreate}
            aria-label={t('wired_vlan')}
          />
          <Button
            type="primary"
            loading={busy === 'create'}
            disabled={busy !== null || !canCreate}
            onClick={() => void onCreate()}
            data-action="wired-create"
            title={t('scope_action_hint')}
          >
            {t('wired_create_btn')}
          </Button>
          <Text type="secondary" className="clients__form-hint">
            {t('scope_action_hint')}
          </Text>
        </div>

        <div className="clients__table-wrap" ref={tableRef} data-clients-table="wired">
          <Table<WiredRow>
            className="clients__table"
            size="small"
            rowKey={(record) => clientRowKey(record.device_id, record.index, record.macaddr)}
            columns={columns}
            dataSource={rows}
            pagination={false}
            virtual={virtual}
            scroll={{ x: tableX, y: 560 }}
            locale={{ emptyText: t('wired_no_clients') }}
            rowSelection={{
              selectedRowKeys: selectedKeys,
              onChange: (keys) => setSelectedKeys(keys),
              preserveSelectedRowKeys: true,
              columnWidth: SELECTION_COL_WIDTH,
            }}
          />
        </div>

        <div className="clients__toolbar" data-wired-toolbar="1">
          <Button
            danger
            loading={busy === 'delete'}
            disabled={busy !== null || selectedKeys.length === 0}
            onClick={() => void onDeleteSelected()}
            data-action="wired-delete-selected"
            title={t('clients_selected_action_hint')}
          >
            {t('delete_selected')}
          </Button>
          <Button
            danger
            loading={busy === 'deleteAll'}
            disabled={busy !== null || rows.length === 0}
            onClick={() => void onDeleteAll()}
            data-action="wired-delete-all"
            title={t('scope_action_hint')}
          >
            {t('delete_all')}
          </Button>
          <Button
            loading={busy === 'refresh'}
            disabled={busy !== null || scopedIds.length === 0}
            onClick={() => void onRefresh()}
            data-action="wired-refresh"
            title={t('scope_action_hint')}
          >
            {t('refresh')}
          </Button>
          <Button
            loading={busy === 'simulate'}
            disabled={busy !== null || selectedKeys.length === 0}
            onClick={() => setSimOpen(true)}
            data-action="wired-simulate-selected"
            title={t('sim_selected_hint', {
              type: t('sim_client_type_wired'),
              clients: selectedKeys.length,
              devices: selectedByDevice.size,
            })}
          >
            {t('sim_selected_action')}
          </Button>
          <Button disabled={rows.length === 0} onClick={onExport} data-action="wired-export">
            {t('client_export')}
          </Button>
          <span className="clients__poll" data-poll-control="wired">
            <Text type="secondary">{t('poll_interval')}</Text>
            <InputNumber
              min={2}
              max={300}
              step={1}
              value={intervalSec}
              suffix="s"
              onChange={(value) => {
                if (typeof value === 'number' && Number.isFinite(value)) setIntervalSec(value);
              }}
              onPressEnter={() => void onApplyPoll()}
              disabled={busy !== null || scopedIds.length === 0}
              aria-label={t('poll_interval')}
            />
            <Button
              loading={busy === 'poll'}
              disabled={busy !== null || scopedIds.length === 0 || !intervalValid}
              onClick={() => void onApplyPoll()}
              data-action="wired-poll-apply"
              title={t('poll_interval_apply_hint')}
            >
              {t('apply')}
            </Button>
          </span>
        </div>
      </Panel>
    );
  }

  return (
    <div className="page page--wired" data-page="wired">
      <header className="page-head">
        <h1 className="page-head__title">{t('nav_wired')}</h1>
        <span className="page-head__rule" aria-hidden="true" />
        {hasDevices ? (
          <span className="page-head__count" data-clients-meta="wired">
            {t('clients_scope_meta', { clients: rows.length, devices: scoped.length })}
          </span>
        ) : null}
      </header>

      {runResults ? (
        <RunSummary
          results={runResults}
          labelFor={labelFor}
          onDismiss={() => setRunResults(null)}
        />
      ) : null}

      <SimulateSelectedModal
        open={simOpen}
        clientType="wired"
        groups={selectedByDevice}
        defaultRate={lastSimConfig?.rate_limit_mbps ?? 1}
        onCancel={() => setSimOpen(false)}
        onStart={(urls, rate) => void onSimulateSelected(urls, rate)}
      />

      {content}
    </div>
  );
}

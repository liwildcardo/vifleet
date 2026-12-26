/**
 * Virtual wireless clients page (虚拟无线) — scope-aware (Task 10).
 *
 * One merged client table over every device in scope:
 *   - rows are seeded per device with `GET /devices/{id}/vifs/status` and
 *     replaced in place by SSE `vifs` batches (matched by `device_id`);
 *   - the device column carries a short colour bar + name/host;
 *   - checkbox selection is keyed by `(device_id, index)` and grouped per
 *     device: 删除所选 / 重连 / 全部删除 / 刷新 each fan out through
 *     `runAcross` (one call per device with that device's own index subset);
 *   - a per-device failure is never swallowed: the page shows the
 *     `成功 n / 失败 m` banner with the failed device list and error text.
 *
 * Scan + create remain single-device operations (they act on one radio of one
 * device), so they only appear when exactly one device is in scope. With more
 * than one device the page says «扫描与创建需要先独奏一台设备» and lists the
 * scoped channels as one-click 独奏 shortcuts; with an empty scope it lists
 * every device the same way. Simulation lives on its own page (Task 11).
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Input, InputNumber, Select, Space, Table, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { on } from '../events';
import {
  apiCreateVifs,
  apiDeleteVifs,
  apiGetVifStatus,
  apiReconnectVifs,
  apiRefreshVifs,
  apiScan,
  apiSetPollInterval,
  apiStartSimulation,
  type ApInfo,
  type DeviceState,
  type VifStatus,
} from '../fleet-api';
import { useFleet } from '../fleet-context';
import { runAcross, runErrorText, type RunResult } from '../fleet-run';
import { buildPresetSimulationConfig } from '../simulation-config';
import { bandLabel } from '../format';
import { downloadCsv, fileStamp, toCsv } from '../exportCsv';
import { useI18n } from '../i18n';
import { clientRowKey, useScopedStatus } from '../use-scoped-status';
import { fitColumnWidths, SELECTION_COL_WIDTH, useTableWidth } from '../use-table-width';
import { validateWirelessCredentials } from '../wireless-credentials';
import type { PageKey } from './NavRail';
import DeviceTag, { deviceLabel } from './DeviceTag';
import Panel from './Panel';
import RunSummary from './RunSummary';
import SimulateSelectedModal from './SimulateSelectedModal';
import StatusChip, { type ChipTone } from './StatusChip';

const { Text } = Typography;

type VifRow = VifStatus & { device_id: string };
type BusyOp = 'delete' | 'reconnect' | 'deleteAll' | 'refresh' | 'poll' | 'simulate';

/** Minimum merged-table width; below it the table scrolls sideways. */
const MIN_TABLE_WIDTH = 860;
/** Column weights (device, MAC, band, IP, status) — scaled to the wrapper. */
const COL_WEIGHTS = [0.25, 0.25, 0.1, 0.23, 0.17];

/** VIF state → chip tone (online→ok, offline→warn, disconnect→bad). */
const STATE_TONE: Record<string, ChipTone> = {
  online: 'ok',
  offline: 'warn',
  disconnect: 'bad',
};

/** Encryption options (label → UCI value), ported from the old ScanPanel. */
const ENCRYPTION_OPTIONS = [
  { label: 'Open', value: 'none' },
  { label: 'WEP', value: 'wep' },
  { label: 'WPA-PSK', value: 'psk' },
  { label: 'WPA2-PSK', value: 'psk2' },
  { label: 'WPA/WPA2-PSK', value: 'psk-mixed' },
  { label: 'WPA3-SAE', value: 'sae' },
  { label: 'WPA2/WPA3-SAE', value: 'sae-mixed' },
];

// ────────────────────────────── Scan + create (single device) ──

interface ScanCreatePanelProps {
  device: DeviceState;
  /** Rows of this device only (already loaded / SSE-updated). */
  deviceRows: VifRow[];
  /** Re-fetch this device's VIF rows after a create. */
  onReload: () => Promise<void>;
}

/**
 * The old ScanPanel ported to one `deviceId`: radio selection, scan, AP table
 * with encryption auto-match, and the associate form. Mounted with
 * `key={device.id}` so all of its local state resets when the soloed device
 * changes (and it unmounts entirely outside single-device scope).
 */
function ScanCreatePanel({ device: d, deviceRows, onReload }: ScanCreatePanelProps): JSX.Element {
  const { t } = useI18n();
  const { message, modal } = AntdApp.useApp();

  const [radioName, setRadioName] = useState<string | undefined>(() => d.radios?.[0]?.name);
  const [aps, setAps] = useState<ApInfo[]>([]);
  const [selectedAp, setSelectedAp] = useState<ApInfo | null>(null);
  const [encryption, setEncryption] = useState('none');
  const [key, setKey] = useState('');
  const [count, setCount] = useState(1);
  const [compat20, setCompat20] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [creating, setCreating] = useState(false);
  // Latest AP list delivered by SSE `scan`, used as the fallback when the job
  // result carries no list (the backend publishes the event before finishing).
  const scanApsRef = useRef<ApInfo[]>([]);

  const radios = useMemo(() => (Array.isArray(d.radios) ? d.radios : []), [d.radios]);
  const maxStas = typeof d.max_stas === 'number' && d.max_stas > 0 ? d.max_stas : 19;
  const locked = Boolean(d.locks?.vif || d.locks?.lan_ip) || !d.connected;
  const apFrequency = selectedAp?.frequency ?? 0;
  const supportsCompat =
    d.vif_compat_selection === true &&
    radios.some((radio) => radio.name === radioName && radio.band === '5g') &&
    apFrequency >= 5000 && apFrequency <= 5895 && apFrequency % 5 === 0;

  // Keep a valid radio selected when the device's radio list changes.
  useEffect(() => {
    setRadioName((prev) => {
      if (radios.length === 0) return undefined;
      return prev && radios.some((r) => r.name === prev) ? prev : radios[0].name;
    });
  }, [radios]);

  // SSE scan push for this device + radio (e.g. results after reconnect).
  useEffect(() => {
    return on('scan', (event) => {
      if (event.device_id !== d.id || event.radio !== radioName) return;
      scanApsRef.current = event.aps;
      setAps(event.aps);
      setSelectedAp(null);
    });
  }, [d.id, radioName]);

  // Existing VIFs on the selected radio: take the larger of the session state
  // (`vif_indices`, refreshed by every state event) and the loaded rows, so a
  // lagging source can never let the guard over-create past `max_stas`.
  const vifCountForRadio = useMemo(() => {
    if (!radioName) return 0;
    const fromState = (d.vif_indices?.[radioName] ?? []).length;
    const fromRows = deviceRows.filter((row) => row.radio_name === radioName).length;
    return Math.max(fromState, fromRows);
  }, [d.vif_indices, deviceRows, radioName]);

  const selectAp = useCallback((record: ApInfo) => {
    setCompat20(false);
    setSelectedAp(record);
    // Auto-match the encryption mode of the selected AP.
    if (
      record.uci_encryption &&
      ENCRYPTION_OPTIONS.some((option) => option.value === record.uci_encryption)
    ) {
      setEncryption(record.uci_encryption);
    }
  }, []);

  const onRadioChange = (value: string) => {
    setCompat20(false);
    setRadioName(value);
    scanApsRef.current = [];
    setAps([]);
    setSelectedAp(null);
  };

  const onScan = async () => {
    if (!radioName) return;
    // Hardware-limit guard before scanning (old ScanPanel modal).
    if (vifCountForRadio >= maxStas) {
      modal.warning({
        title: t('scan_unavailable'),
        content: t('scan_blocked_max_vifs', { max: maxStas }),
      });
      return;
    }
    setScanning(true);
    scanApsRef.current = [];
    try {
      const job = await apiScan(d.id, radioName);
      // Contract: result is ApInfo[]; tolerate a legacy {aps:[...]} wrapper.
      const raw = job.result as ApInfo[] | { aps?: ApInfo[] } | null | undefined;
      const fromJob: ApInfo[] = Array.isArray(raw)
        ? raw
        : Array.isArray(raw?.aps)
          ? raw.aps
          : [];
      const fromEvent = scanApsRef.current;
      setAps(fromJob.length > 0 ? fromJob : fromEvent);
      setSelectedAp(null);
    } catch (e) {
      message.error(t('scan_failed', { error: runErrorText(e) }));
    } finally {
      setScanning(false);
    }
  };

  const onCreate = async () => {
    if (!selectedAp || !radioName) return;
    const credentialError = validateWirelessCredentials(encryption, key);
    if (credentialError) {
      message.error(t(credentialError), 8);
      return;
    }
    // Normalise the count input (integer in [1, maxStas]) before both the
    // batch-limit check and the request body.
    const requested = Math.max(1, Math.min(maxStas, Math.round(count) || 1));
    // Batch limit check.
    if (vifCountForRadio + requested > maxStas) {
      message.error(
        t('max_vifs_reached', { requested, max: maxStas, existing: vifCountForRadio }),
        8
      );
      return;
    }
    setCreating(true);
    try {
      await apiCreateVifs(d.id, {
        radio_name: radioName,
        ssid: selectedAp.ssid,
        bssid: selectedAp.bssid,
        encryption,
        key,
        count: requested,
        compat_frequency: supportsCompat && compat20 ? apFrequency : undefined,
      });
      message.success(t('batch_completed'));
      setCompat20(false);
      await onReload();
    } catch (e) {
      message.error(t('create_vif_failed', { error: runErrorText(e) }));
    } finally {
      setCreating(false);
    }
  };

  const apColumns: ColumnsType<ApInfo> = [
    {
      title: t('table_header_ssid'),
      dataIndex: 'ssid',
      key: 'ssid',
      sorter: (a, b) => a.ssid.localeCompare(b.ssid),
    },
    {
      title: t('table_header_bssid'),
      dataIndex: 'bssid',
      key: 'bssid',
      sorter: (a, b) => a.bssid.localeCompare(b.bssid),
      onCell: () => ({ className: 'mono' }),
      onHeaderCell: () => ({ className: 'mono' }),
    },
    {
      title: t('table_header_ch'),
      dataIndex: 'channel',
      key: 'channel',
      width: 80,
      sorter: (a, b) => a.channel - b.channel,
      onCell: () => ({ className: 'mono' }),
      onHeaderCell: () => ({ className: 'mono' }),
    },
    {
      title: t('table_header_signal'),
      dataIndex: 'signal',
      key: 'signal',
      width: 90,
      sorter: (a, b) => a.signal - b.signal,
      onCell: () => ({ className: 'mono' }),
      onHeaderCell: () => ({ className: 'mono' }),
    },
    {
      title: t('table_header_encryption'),
      dataIndex: 'encryption',
      key: 'encryption',
      sorter: (a, b) => a.encryption.localeCompare(b.encryption),
    },
  ];

  return (
    <>
      <Panel
        title={t('scan')}
        meta={
          <span className="clients__scan-meta">
            <DeviceTag deviceId={d.id} />
            <span className="mono" data-vif-count={`${vifCountForRadio}/${maxStas}`}>
              {t('count_label')} {vifCountForRadio}/{maxStas}
            </span>
          </span>
        }
      >
        <Space wrap style={{ marginBottom: 12 }}>
          <Text type="secondary">{t('radio')}</Text>
          <Select
            style={{ minWidth: 220 }}
            value={radioName}
            options={radios.map((r) => ({ value: r.name, label: r.display_name }))}
            onChange={onRadioChange}
            disabled={locked || radios.length === 0 || scanning}
            aria-label={t('radio')}
          />
          <Button
            type="primary"
            loading={scanning}
            disabled={locked || !radioName}
            onClick={() => void onScan()}
            data-action="scan-start"
          >
            {t('scan')}
          </Button>
        </Space>
        <Table<ApInfo>
          className="clients__ap-table"
          size="small"
          rowKey="bssid"
          columns={apColumns}
          dataSource={aps}
          pagination={false}
          scroll={{ x: 'max-content', y: 300 }}
          locale={{ emptyText: t('empty_scan') }}
          rowSelection={{
            type: 'radio',
            selectedRowKeys: selectedAp ? [selectedAp.bssid] : [],
            onSelect: (record) => selectAp(record),
            hideSelectAll: true,
          }}
          onRow={(record) => ({
            onClick: () => selectAp(record),
          })}
        />
      </Panel>

      <Panel title={t('associate')}>
        <Space wrap size={12}>
          <Text type="secondary">{t('encryption_label')}</Text>
          <Select
            style={{ width: 170 }}
            value={encryption}
            options={ENCRYPTION_OPTIONS}
            onChange={setEncryption}
            disabled={locked}
            aria-label={t('encryption_label')}
          />
          <Text type="secondary">{t('password_label')}</Text>
          <Input.Password
            style={{ width: 180 }}
            value={key}
            onChange={(e) => setKey(e.target.value)}
            disabled={locked}
            aria-label={t('password_label')}
          />
          <Text type="secondary">{t('count_label')}</Text>
          <InputNumber
            min={1}
            max={maxStas}
            step={1}
            value={count}
            onChange={(value) => {
              if (typeof value === 'number' && Number.isFinite(value)) setCount(value);
            }}
            disabled={locked}
            aria-label={t('count_label')}
          />
          {supportsCompat && (
            <>
              <Text type="secondary">{t('vif_link_mode')}</Text>
              <Select
                style={{ minWidth: 240 }}
                value={compat20 ? 'compat' : 'auto'}
                options={[
                  { value: 'auto', label: t('vif_link_mode_auto') },
                  { value: 'compat', label: t('vif_link_mode_compat') },
                ]}
                onChange={(value) => setCompat20(value === 'compat')}
                disabled={locked || creating}
                aria-label={t('vif_link_mode')}
              />
            </>
          )}
          <Button
            type="primary"
            loading={creating}
            disabled={locked || !selectedAp}
            onClick={() => void onCreate()}
            data-action="vif-create"
          >
            {t('create_vif_btn')}
          </Button>
        </Space>
        {selectedAp ? (
          <div className="clients__selected-ap">
            <Text type="secondary">
              {t('table_header_ssid')}: {selectedAp.ssid} ({selectedAp.bssid})
            </Text>
          </div>
        ) : null}
      </Panel>
    </>
  );
}

// ────────────────────────────── Page ──

export interface WirelessTabProps {
  onNavigate: (page: PageKey) => void;
}

export default function WirelessTab({ onNavigate }: WirelessTabProps): JSX.Element {
  const { t } = useI18n();
  const { message } = AntdApp.useApp();
  const { fleet, scoped, solo, device, loading, error, refresh, lastSimConfig } =
    useFleet();

  const scopedIds = useMemo(() => scoped.map((d) => d.id), [scoped]);
  const scopeKey = scopedIds.join('\u0001');
  const single = scoped.length === 1 ? scoped[0] : undefined;

  const subscribeVifs = useCallback(
    (handler: (deviceId: string, items: VifStatus[]) => void) =>
      on('vifs', (event) => {
        if (event.device_id) handler(event.device_id, event.items);
      }),
    []
  );

  const { rows, reload, reloadMany, selectedKeys, setSelectedKeys, selectedByDevice } =
    useScopedStatus<VifStatus>({
      scopedIds,
      load: apiGetVifStatus,
      subscribe: subscribeVifs,
    });

  const labelFor = useCallback((id: string) => deviceLabel(device(id), id), [device]);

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
  const serverInterval = firstScoped?.poll?.vif_interval;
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
    const [deviceW, macW, bandW, ipW, statusW] = fitColumnWidths(
      tableX - SELECTION_COL_WIDTH,
      COL_WEIGHTS
    );
    return { device: deviceW, mac: macW, band: bandW, ip: ipW, status: statusW };
  }, [tableX]);
  const virtual = rows.length > 200;

  const columns: ColumnsType<VifRow> = useMemo(
    () => [
      {
        title: t('clients_col_device'),
        key: 'device',
        width: colWidths.device,
        render: (_value: unknown, record: VifRow) => <DeviceTag deviceId={record.device_id} />,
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
        title: t('client_band'),
        dataIndex: 'band',
        key: 'band',
        width: colWidths.band,
        render: (value: string) => bandLabel(value),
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
        render: (value: VifStatus['state']) => (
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

  const onDeleteSelected = async () => {
    if (busy || selectedByDevice.size === 0) return;
    const groups = selectedByDevice;
    const ids = [...groups.keys()];
    const key = scopeKey;
    setBusy('delete');
    setRunResults(null);
    try {
      const results = await runAcross(ids, (id) =>
        apiDeleteVifs(id, { indices: groups.get(id) ?? [] })
      );
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      // Re-fetch the devices that changed; failed devices keep their rows and
      // selection so the user can retry them.
      await reloadMany(okIds);
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('clients_deleted_across', { devices: okIds.length }));
    } finally {
      setBusy(null);
    }
  };

  const onReconnect = async () => {
    if (busy || selectedByDevice.size === 0) return;
    const groups = selectedByDevice;
    const ids = [...groups.keys()];
    const key = scopeKey;
    setBusy('reconnect');
    setRunResults(null);
    try {
      const results = await runAcross(ids, (id) => apiReconnectVifs(id, groups.get(id) ?? []));
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      if (okIds.length > 0) await reloadMany(okIds);
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('vifs_reconnect_done'));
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
      const results = await runAcross(scopedIds, (id) => apiDeleteVifs(id, { all: true }));
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      await reloadMany(okIds);
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('all_vifs_deleted'));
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
      const results = await runAcross(scopedIds, (id) => apiRefreshVifs(id));
      const okIds = results.filter((r) => r.ok).map((r) => r.id);
      const count = results.reduce((sum, result) => {
        if (!result.ok || !result.value) return sum;
        const lists = Object.values(result.value.vif_indices ?? {});
        return sum + lists.reduce((n, list) => n + (Array.isArray(list) ? list.length : 0), 0);
      }, 0);
      await reloadMany(okIds);
      if (scopeKeyRef.current !== key) return;
      finishRun(results, t('clients_refreshed_across', { devices: okIds.length, count }));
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
        apiSetPollInterval(id, 'vif', intervalSeconds)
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
          ...buildPresetSimulationConfig('wireless', rateLimitMbps, groups.get(id) ?? []),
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
    const statusLabel = (state: VifStatus['state']) =>
      state === 'online'
        ? t('status_online')
        : state === 'offline'
          ? t('status_offline')
          : t('status_disconnect');
    const csv = toCsv(
      [
        t('clients_col_device'),
        t('client_mac'),
        t('client_band'),
        t('client_ip'),
        t('client_status'),
      ],
      rows.map((row) => [
        labelFor(row.device_id),
        row.macaddr,
        bandLabel(row.band),
        row.ip_address ?? '',
        statusLabel(row.state),
      ])
    );
    downloadCsv(`vif-clients-${fileStamp()}.csv`, csv);
  };

  const renderSoloChips = (devices: DeviceState[]) => (
    <div className="clients__chips">
      {devices.map((d) => {
        const offline = !(d.online || d.connected);
        return (
          <button
            key={d.id}
            type="button"
            className="clients__chip"
            data-solo-channel={d.id}
            disabled={offline}
            onClick={() => solo(d.id)}
            title={t('ch_solo_hint')}
          >
            <DeviceTag deviceId={d.id} />
            <span className="clients__chip-act">{t('ch_solo')}</span>
          </button>
        );
      })}
    </div>
  );

  const hasDevices = fleet.devices.length > 0;
  const singleRows = single ? rows.filter((row) => row.device_id === single.id) : [];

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
      <div className="page-empty" data-clients-empty="wireless">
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
        {renderSoloChips(fleet.devices)}
      </div>
    );
  } else {
    content = (
      <>
        {single ? (
          <ScanCreatePanel
            key={single.id}
            device={single}
            deviceRows={singleRows}
            onReload={() => reload(single.id)}
          />
        ) : (
          <Panel title={t('clients_scan_create')}>
            <div className="clients__hint" data-solo-hint="1">
              <p className="clients__hint-text">{t('clients_scan_need_solo')}</p>
              {renderSoloChips(scoped)}
            </div>
          </Panel>
        )}

        <Panel
          title={t('virtual_clients')}
          meta={
            <span className="mono" data-vif-selected={selectedKeys.length}>
              {t('clients_selected_meta', { selected: selectedKeys.length, total: rows.length })}
            </span>
          }
        >
          <div className="clients__table-wrap" ref={tableRef} data-clients-table="wireless">
            <Table<VifRow>
              className="clients__table"
              size="small"
              rowKey={(record) => clientRowKey(record.device_id, record.index, record.macaddr)}
              columns={columns}
              dataSource={rows}
              pagination={false}
              virtual={virtual}
              scroll={{ x: tableX, y: 560 }}
              locale={{ emptyText: t('empty_clients') }}
              rowSelection={{
                selectedRowKeys: selectedKeys,
                onChange: (keys) => setSelectedKeys(keys),
                preserveSelectedRowKeys: true,
                columnWidth: SELECTION_COL_WIDTH,
              }}
            />
          </div>

          <div className="clients__toolbar" data-vif-toolbar="1">
            <Button
              danger
              loading={busy === 'delete'}
              disabled={busy !== null || selectedKeys.length === 0}
              onClick={() => void onDeleteSelected()}
              data-action="vif-delete-selected"
              title={t('clients_selected_action_hint')}
            >
              {t('delete_selected')}
            </Button>
            <Button
              loading={busy === 'reconnect'}
              disabled={busy !== null || selectedKeys.length === 0}
              onClick={() => void onReconnect()}
              data-action="vif-reconnect"
              title={t('clients_selected_action_hint')}
            >
              {t('reconnect')}
            </Button>
            <Button
              loading={busy === 'simulate'}
              disabled={busy !== null || selectedKeys.length === 0}
              onClick={() => setSimOpen(true)}
              data-action="vif-simulate-selected"
              title={t('sim_selected_hint', {
                type: t('sim_client_type_wireless'),
                clients: selectedKeys.length,
                devices: selectedByDevice.size,
              })}
            >
              {t('sim_selected_action')}
            </Button>
            <Button
              danger
              loading={busy === 'deleteAll'}
              disabled={busy !== null || rows.length === 0}
              onClick={() => void onDeleteAll()}
              data-action="vif-delete-all"
              title={t('scope_action_hint')}
            >
              {t('delete_all')}
            </Button>
            <Button
              loading={busy === 'refresh'}
              disabled={busy !== null || scopedIds.length === 0}
              onClick={() => void onRefresh()}
              data-action="vif-refresh"
              title={t('scope_action_hint')}
            >
              {t('refresh')}
            </Button>
            <Button disabled={rows.length === 0} onClick={onExport} data-action="vif-export">
              {t('client_export')}
            </Button>
            <span className="clients__poll" data-poll-control="vif">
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
                data-action="vif-poll-apply"
                title={t('poll_interval_apply_hint')}
              >
                {t('apply')}
              </Button>
            </span>
          </div>
        </Panel>
      </>
    );
  }

  return (
    <div className="page page--wireless" data-page="wireless">
      <header className="page-head">
        <h1 className="page-head__title">{t('nav_wireless')}</h1>
        <span className="page-head__rule" aria-hidden="true" />
        {hasDevices ? (
          <span className="page-head__count" data-clients-meta="wireless">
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
        clientType="wireless"
        groups={selectedByDevice}
        defaultRate={lastSimConfig?.rate_limit_mbps ?? 1}
        onCancel={() => setSimOpen(false)}
        onStart={(urls, rate) => void onSimulateSelected(urls, rate)}
      />

      {content}
    </div>
  );
}

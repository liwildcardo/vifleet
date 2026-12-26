/**
 * Fleet simulation page (业务仿真) — scope-level config + per-device progress
 * (Task 11).
 *
 * One form configures every device in scope: client type (wired/wireless), the
 * verified preset pool and the per-client rate limit. Starting calls the backend
 * fan-out `apiFleetSimStart({client_type, urls, rate_limit_mbps, indices: 'all'})`, so
 * the job result carries one entry per device:
 *   `per_device[id] = {state: 'done'|'error', result: {started, queued,
 *   started_at}, error, started_at}`.
 * On success the config is saved through `setLastSimConfig(cfg)` so the top bar
 * can replay it without opening this page.
 *
 * The table is per device: 设备 | 客户端数 | 状态 | 速率合计 | 起跑时间.
 *   - started/queued come from the fan-out result (the client count is their
 *     sum; `skipped` is shown when present);
 *   - `started_at` is `per_device[id].result.started_at` (the per-device start
 *     call's return time) rendered as local `HH:mm:ss.SSS` — the timestamp is
 *     what makes starts alignable in the post-run analysis;
 *   - SSE `sim-progress` events (device_id + client_type + running + rows) feed
 *     the live status, client count, total speed (`Σ speed_bps`) and the
 *     expandable per-client detail rows (MAC/IP/state/bytes/speed, plus the
 *     old SimPanel "delete finished entry" action → `apiDeleteSimulationRow`);
 *   - a failed device keeps its error text inline and in the RunSummary banner;
 *   - 停止 calls `apiFleetSimStop(client_type)` for the client type currently
 *     selected in the form (same client type the top bar stops via
 *     `lastSimConfig`).
 *
 * SSE progress is kept per client type, so switching the type in the form shows
 * that type's last run result/progress without mixing wired and wireless rows.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  App as AntdApp,
  Button,
  InputNumber,
  Select,
  Table,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { on } from '../events';
import {
  apiDeleteSimulationRow,
  apiFleetSimStart,
  apiFleetSimStop,
  apiGetSimulationStatus,
  type FanoutDeviceResult,
  type FanoutResult,
  type FleetSimDeviceResult,
  type SimClientType,
  type SimRow,
  type SimState,
} from '../fleet-api';
import { useFleet, type SimConfig } from '../fleet-context';
import { runErrorText, type RunResult } from '../fleet-run';
import { downloadPresets } from '../data/downloadPresets';
import { formatSize } from '../format';
import { useI18n } from '../i18n';
import { buildPresetSimulationConfig } from '../simulation-config';
import { clientCountFor } from '../simulation-count';
import { fitColumnWidths, useTableWidth } from '../use-table-width';
import type { PageKey } from './NavRail';
import DeviceTag, { deviceLabel } from './DeviceTag';
import Panel from './Panel';
import RunSummary from './RunSummary';
import StatusChip, { type ChipTone } from './StatusChip';

const { Text } = Typography;

/** Minimum table width; the columns scale to the wrapper above it. */
const MIN_TABLE_WIDTH = 860;
/** AntD's expand column width, reserved before scaling the data columns. */
const EXPAND_COL_WIDTH = 42;
/** Column weights (device, clients, status, total speed, start time). */
const COL_WEIGHTS = [0.23, 0.13, 0.25, 0.15, 0.24];
/** Device rows above this use AntD's virtual body (the expandable detail is
 *  dropped in that mode: virtual + expandable rows are not combined). */
const VIRTUAL_THRESHOLD = 200;

/** Stable empty fallback (keeps `useMemo` deps from changing every render). */
const EMPTY_OUTCOMES: Record<string, FanoutDeviceResult<FleetSimDeviceResult>> = {};

/** Row state → chip tone for the per-client detail table (ported from SimPanel). */
const SIM_TONE: Record<SimState, ChipTone> = {
  queued: 'neutral',
  running: 'live',
  success: 'ok',
  failed: 'bad',
  stopped: 'warn',
};

/** Order the per-device status breakdown is shown in. */
const ROW_STATES: SimState[] = ['running', 'queued', 'success', 'failed', 'stopped'];

type SimProgress = {
  running: boolean;
  rows: SimRow[];
  stopError?: string | null;
  /**
   * True once a progress snapshot for this run was received (SSE push or
   * hydration GET) — including an empty row list. Distinguishes "no progress
   * yet" (fall back to the start result) from "rows were received and are now
   * empty" (e.g. the user deleted the last finished row).
   */
  received: boolean;
  /**
   * Last non-empty status of the run (terminal kinds only), kept after all
   * rows are deleted so the row does not flip back to 已启动 / invent success.
   */
  lastKind?: SimDeviceStatus;
};
type SimProgressMap = Record<string, Partial<Record<SimClientType, SimProgress>>>;
type SimOutcomeMap = Record<string, FanoutDeviceResult<FleetSimDeviceResult>>;
/** Per-client detail row inside an expanded device row. */
type SimClientRow = SimRow & { deviceId: string };

interface SimDeviceRow {
  id: string;
  /** Entry of the last start job for the selected client type, if any. */
  outcome?: FanoutDeviceResult<FleetSimDeviceResult>;
  /** `running` flag of the latest SSE progress push for this type. */
  running: boolean;
  stopError?: string | null;
  /** Client rows of the latest SSE progress push for this type. */
  rows: SimRow[];
  /** A progress snapshot exists for this run (rows were pushed/hydrated). */
  progressKnown: boolean;
  /** Last non-empty terminal status, used when every row was deleted. */
  lastKind?: SimDeviceStatus;
  /**
   * Clients of the selected type that exist on this device (wireless VIFs /
   * wired clients) — shown in the Clients column while no run is known.
   */
  availableClients: number;
}

type SimDeviceStatus =
  | 'idle'
  | 'started'
  | 'error'
  | 'running'
  | 'queued'
  | 'success'
  | 'failed'
  | 'partial'
  | 'stopped';

interface SimStatusView {
  kind: SimDeviceStatus;
  tone: ChipTone;
  pulse: boolean;
  labelKey: string;
}

function formatSpeed(bps: number): string {
  if (!Number.isFinite(bps) || bps <= 0) return '0 B/s';
  if (bps >= 1024 * 1024) return `${(bps / 1024 / 1024).toFixed(2)} MB/s`;
  return `${(bps / 1024).toFixed(1)} KB/s`;
}

/** Local wall-clock time with milliseconds: `HH:mm:ss.SSS`. */
function formatLocalMs(epochSeconds: number): string {
  const date = new Date(epochSeconds * 1000);
  const pad = (n: number, width = 2) => String(n).padStart(width, '0');
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(
    date.getMilliseconds(),
    3
  )}`;
}

function toCount(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

/** Validate the fan-out job result shape (`{done, total, per_device}`). */
function parseFanout(result: unknown): FanoutResult<FleetSimDeviceResult> | null {
  if (!result || typeof result !== 'object') return null;
  const fanout = result as Partial<FanoutResult<FleetSimDeviceResult>>;
  const perDevice = fanout.per_device;
  if (!perDevice || typeof perDevice !== 'object') return null;
  const count = Object.keys(perDevice).length;
  return {
    done: typeof fanout.done === 'number' ? fanout.done : count,
    total: typeof fanout.total === 'number' ? fanout.total : count,
    per_device: perDevice,
  };
}

/** Map the per-device fan-out entries to the shared RunSummary input. */
function runResultsFrom(perDevice: SimOutcomeMap): RunResult<unknown>[] {
  return Object.entries(perDevice).map(([id, entry]) =>
    entry.state === 'done'
      ? { id, ok: true }
      : { id, ok: false, error: entry.error ?? undefined }
  );
}

/** Status derived purely from the client rows of the latest progress snapshot. */
function kindFromRows(rows: SimRow[]): SimDeviceStatus {
  if (rows.length === 0) return 'idle';
  if (rows.some((r) => r.state === 'running')) return 'running';
  if (rows.some((r) => r.state === 'queued')) return 'queued';
  const failed = rows.filter((r) => r.state === 'failed').length;
  if (failed > 0) return failed === rows.length ? 'failed' : 'partial';
  if (rows.some((r) => r.state === 'stopped')) return 'stopped';
  return 'success';
}

const STATUS_VIEWS: Record<SimDeviceStatus, SimStatusView> = {
  idle: { kind: 'idle', tone: 'neutral', pulse: false, labelKey: 'sim_device_idle' },
  started: { kind: 'started', tone: 'ok', pulse: false, labelKey: 'sim_device_started' },
  error: { kind: 'error', tone: 'bad', pulse: false, labelKey: 'sim_device_error' },
  running: { kind: 'running', tone: 'live', pulse: true, labelKey: 'sim_status_running' },
  queued: { kind: 'queued', tone: 'neutral', pulse: false, labelKey: 'sim_status_queued' },
  success: { kind: 'success', tone: 'ok', pulse: false, labelKey: 'sim_status_success' },
  failed: { kind: 'failed', tone: 'bad', pulse: false, labelKey: 'sim_status_failed' },
  partial: { kind: 'partial', tone: 'bad', pulse: false, labelKey: 'sim_device_partial' },
  stopped: { kind: 'stopped', tone: 'warn', pulse: false, labelKey: 'sim_status_stopped' },
};

/** Only settled kinds are remembered across the "all rows deleted" state. */
function settledKind(kind: SimDeviceStatus | undefined): SimDeviceStatus | undefined {
  if (kind === 'success' || kind === 'failed' || kind === 'partial' || kind === 'stopped') {
    return kind;
  }
  return undefined;
}

/**
 * Store one progress snapshot (SSE push or hydration GET) for a device/type.
 * `received` is set even when `rows` is empty; `lastKind` keeps the last
 * non-empty settled status so deleting every row does not turn the run back
 * into 已启动.
 */
function withProgress(
  prev: SimProgressMap,
  deviceId: string,
  type: SimClientType,
  running: boolean,
  rows: SimRow[],
  stopError?: string | null
): SimProgressMap {
  const current = prev[deviceId]?.[type];
  const kind = rows.length > 0 ? kindFromRows(rows) : undefined;
  const lastKind = settledKind(kind) ?? current?.lastKind;
  const effectiveStopError = stopError === undefined ? current?.stopError : stopError;
  return {
    ...prev,
    [deviceId]: {
      ...prev[deviceId],
      [type]: {
        running,
        rows,
        received: true,
        ...(lastKind ? { lastKind } : {}),
        ...(effectiveStopError ? { stopError: effectiveStopError } : {}),
      },
    },
  };
}

/**
 * Per-device status for the selected client type. Result-level failure always
 * wins (the user just tried to start and it failed); otherwise live SSE rows
 * decide running/queued/terminal. When rows were received for the run and are
 * now empty (the last finished row was deleted), keep the run's last settled
 * status instead of falling back to 已启动; a done result without any progress
 * snapshot yet still shows 已启动, and a device with neither is 未启动.
 */
function simStatusFor(row: SimDeviceRow): SimStatusView {
  if (row.outcome?.state === 'error') return STATUS_VIEWS.error;
  if (row.stopError) return STATUS_VIEWS.error;
  if (row.rows.length > 0) return STATUS_VIEWS[kindFromRows(row.rows)];
  if (row.running) return STATUS_VIEWS.running;
  if (row.progressKnown) {
    // Rows were received for this run and are empty now (the last finished
    // entry was deleted): keep the last settled status, never 已启动.
    return STATUS_VIEWS[settledKind(row.lastKind) ?? 'idle'];
  }
  if (row.outcome?.state === 'done') return STATUS_VIEWS.started;
  return STATUS_VIEWS.idle;
}

/**
 * Start timestamp of one device: `per_device[id].result.started_at` (epoch
 * seconds, taken after that device's start call returned); `null` for failed or
 * never-started devices.
 */
function simStartedAt(row: SimDeviceRow): number | null {
  const outcome = row.outcome;
  if (!outcome || outcome.state !== 'done') return null;
  const resultAt = outcome.result?.started_at;
  const at =
    typeof resultAt === 'number' && Number.isFinite(resultAt) ? resultAt : outcome.started_at;
  return typeof at === 'number' && Number.isFinite(at) ? at : null;
}

export interface SimulationTabProps {
  onNavigate: (page: PageKey) => void;
}

export default function SimulationTab({ onNavigate }: SimulationTabProps): JSX.Element {
  const { t } = useI18n();
  const { message } = AntdApp.useApp();
  const {
    fleet,
    scoped,
    toggle,
    device,
    loading,
    error,
    refresh,
    lastSimConfig,
    setLastSimConfig,
    simOutcomes,
    setSimOutcomes,
    clientCountsByType,
  } = useFleet();

  const scopedIds = useMemo(() => scoped.map((d) => d.id), [scoped]);
  const scopeKey = scopedIds.join('\u0001');
  // Re-hydrate when a device connects: its status GET may have failed while it
  // was offline, and the run started on it (e.g. from the top bar) then has
  // rows the page has never seen.
  const connectedKey = scoped
    .filter((d) => d.connected)
    .map((d) => d.id)
    .join('\u0001');

  // Seed the form from the last successfully started config so reopening the
  // page (or the persisted localStorage entry) picks up where the user left off.
  const [clientType, setClientType] = useState<SimClientType>(
    () => lastSimConfig?.client_type ?? 'wired'
  );
  const [rate, setRate] = useState<number>(() => lastSimConfig?.rate_limit_mbps ?? 1);
  const [busy, setBusy] = useState<'start' | 'stop' | null>(null);
  const [progress, setProgress] = useState<SimProgressMap>({});
  const [runResults, setRunResults] = useState<RunResult<unknown>[] | null>(null);
  // Hydration guards: the scope token invalidates in-flight status GETs on a
  // scope change/unmount; the per-(device,type) SSE version drops a GET
  // response that lost the race to a newer live `sim-progress` push.
  const scopeTokenRef = useRef(0);
  const sseVersionRef = useRef<Record<string, number>>({});

  // ── SSE: per-device, per-client-type simulation progress ──
  useEffect(() => {
    return on('sim-progress', (event) => {
      const deviceId = event.device_id;
      if (!deviceId) return;
      const type = event.client_type;
      const rows = Array.isArray(event.rows) ? event.rows : [];
      const key = `${deviceId}\u0001${type}`;
      sseVersionRef.current[key] = (sseVersionRef.current[key] ?? 0) + 1;
      setProgress((prev) =>
        withProgress(
          prev,
          deviceId,
          type,
          Boolean(event.running),
          rows,
          prev[deviceId]?.[type]?.stopError
        )
      );
    });
  }, []);

  // ── Hydrate progress from the backend on mount / scope change ──
  // The backend keeps the current run's rows, so leaving and re-entering the
  // page (or a run started from the top bar while this page was unmounted)
  // must not lose client rows or turn a completed run back into "已启动".
  // Both client types are fetched per scoped device: that covers the form's
  // active type as well as a top-bar `lastSimConfig` run of the other type.
  // SSE stays authoritative: a push that arrives after a request started
  // bumps the version and discards the older snapshot.
  useEffect(() => {
    const token = (scopeTokenRef.current += 1);
    if (scopedIds.length === 0) return undefined;
    const timers: ReturnType<typeof setTimeout>[] = [];
    const types: SimClientType[] = ['wired', 'wireless'];

    const hydrate = (deviceId: string, type: SimClientType, attempt: number): void => {
      const key = `${deviceId}\u0001${type}`;
      const sseVersion = sseVersionRef.current[key] ?? 0;
      void apiGetSimulationStatus(deviceId, type)
        .then((status) => {
          if (scopeTokenRef.current !== token) return; // scope changed / unmounted
          if ((sseVersionRef.current[key] ?? 0) !== sseVersion) return; // SSE won
          const rows = Array.isArray(status?.rows) ? status.rows : [];
          setProgress((prev) =>
            withProgress(
              prev,
              deviceId,
              type,
              Boolean(status?.running),
              rows,
              status?.stop_error
            )
          );
        })
        .catch(() => {
          // A transient failure (e.g. a reconnect race) must not leave the
          // page without rows until remount: retry once after a short delay,
          // unless SSE already delivered a fresher snapshot for this key.
          // Permanently offline/removed devices simply stay on their last-known
          // rows and never break the page.
          if (scopeTokenRef.current !== token || attempt > 0) return;
          const retry = setTimeout(() => {
            if (scopeTokenRef.current !== token) return;
            if ((sseVersionRef.current[key] ?? 0) !== sseVersion) return;
            hydrate(deviceId, type, attempt + 1);
          }, 1500);
          timers.push(retry);
        });
    };

    for (const deviceId of scopedIds) {
      for (const type of types) hydrate(deviceId, type, 0);
    }
    return () => {
      // Invalidate in-flight hydration and pending retries on scope change/unmount.
      scopeTokenRef.current += 1;
      for (const timer of timers) clearTimeout(timer);
    };
    // `scopedIds` is fully described by `scopeKey`; the array identity changes
    // every render, so the effect keys on the stable joined key instead.
    // `connectedKey` re-hydrates when a device connects.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey, connectedKey]);

  // A scope change invalidates the previous action's per-device summary (the
  // table keeps showing the last start result/progress of devices still in
  // scope so start timestamps are never lost by a scope toggle).
  useEffect(() => {
    setRunResults(null);
  }, [scopeKey]);

  const outcomesForType: SimOutcomeMap = simOutcomes[clientType] ?? EMPTY_OUTCOMES;

  // Show the per-device summary of whichever start result is current for the
  // selected client type — whether that run was started here or from the top
  // bar (both write `simOutcomes` in the fleet context).
  useEffect(() => {
    if (outcomesForType === EMPTY_OUTCOMES) {
      setRunResults(null);
      return;
    }
    setRunResults(runResultsFrom(outcomesForType));
  }, [outcomesForType]);

  const deviceRows = useMemo<SimDeviceRow[]>(
    () =>
      scoped.map((d) => ({
        id: d.id,
        outcome: outcomesForType[d.id],
        running: progress[d.id]?.[clientType]?.running ?? false,
        stopError: progress[d.id]?.[clientType]?.stopError,
        rows: progress[d.id]?.[clientType]?.rows ?? [],
        progressKnown: Boolean(progress[d.id]?.[clientType]),
        lastKind: progress[d.id]?.[clientType]?.lastKind,
        availableClients: clientCountsByType[clientType]?.[d.id] ?? 0,
      })),
    [scoped, outcomesForType, progress, clientType, clientCountsByType]
  );

  const typeRunning = deviceRows.some((row) => row.running);
  const totals = useMemo(() => {
    let clients = 0;
    let running = 0;
    for (const row of deviceRows) {
      clients += clientCountFor(row) ?? 0;
      for (const item of row.rows) {
        if (item.state === 'running') running += 1;
      }
    }
    return { clients, running };
  }, [deviceRows]);

  const labelFor = useCallback((id: string) => deviceLabel(device(id), id), [device]);
  const typeLabel =
    clientType === 'wired' ? t('sim_client_type_wired') : t('sim_client_type_wireless');

  // ── Table width / virtual mode (device rows above 200 drop the expandable
  //    per-client detail; the summary table itself stays fully functional) ──
  const [tableRef, tableX] = useTableWidth(MIN_TABLE_WIDTH);
  const virtual = deviceRows.length > VIRTUAL_THRESHOLD;
  const colWidths = useMemo(() => {
    const [deviceW, clientsW, statusW, rateW, startW] = fitColumnWidths(
      tableX - (virtual ? 0 : EXPAND_COL_WIDTH),
      COL_WEIGHTS
    );
    return { device: deviceW, clients: clientsW, status: statusW, rate: rateW, start: startW };
  }, [tableX, virtual]);

  // ── Actions ──
  const onStart = async () => {
    if (busy || scopedIds.length === 0) return;
    if (downloadPresets.length === 0) {
      message.warning(t('sim_url_required'));
      return;
    }
    if (!Number.isFinite(rate) || rate < 0.1) {
      message.warning(t('sim_rate_invalid'));
      return;
    }
    const type = clientType;
    const cfg: SimConfig = buildPresetSimulationConfig(type, rate, 'all');
    setBusy('start');
    setRunResults(null);
    try {
      const job = await apiFleetSimStart(cfg, scopedIds);
      const fanout = parseFanout(job.result);
      const perDevice = fanout?.per_device ?? {};
      setSimOutcomes(type, perDevice);
      // A previous run whose rows were all deleted leaves an empty progress
      // snapshot behind. Drop those stale empty entries for the devices that
      // just started so they show 已启动 until the new run's first push — a
      // non-empty snapshot (the new rows already arrived over SSE) is kept.
      setProgress((prev) => {
        let next = prev;
        for (const [id, entry] of Object.entries(perDevice)) {
          if (entry.state !== 'done') continue;
          if ((next[id]?.[type]?.rows.length ?? -1) !== 0) continue;
          const byType = { ...next[id] };
          delete byType[type];
          const copy = { ...next };
          if (Object.keys(byType).length === 0) delete copy[id];
          else copy[id] = byType;
          next = copy;
        }
        return next;
      });
      const results = runResultsFrom(perDevice);
      const ok = results.filter((r) => r.ok).length;
      const failed = results.length - ok;
      // "Started" means at least one client actually got started/queued on
      // that device: a successful fan-out entry with zero eligible clients is
      // NOT a started simulation and must be surfaced as skipped instead.
      let startedDevices = 0;
      let skippedClients = 0;
      for (const entry of Object.values(perDevice)) {
        if (entry.state !== 'done' || !entry.result) continue;
        const started = toCount(entry.result.started);
        const queued = toCount(entry.result.queued);
        if (started + queued > 0) startedDevices += 1;
        skippedClients += toCount(entry.result.skipped);
      }
      // Only remember a config that actually started on at least one device
      // (a job-level result with no per-device detail at all is treated as
      // accepted by the fleet). The top bar replays this config later.
      if (fanout === null || startedDevices > 0) setLastSimConfig(cfg);
      if (failed > 0) {
        message.warning(t('run_partial_toast', { ok, failed }));
      } else if (startedDevices > 0) {
        if (skippedClients > 0) {
          message.success(
            t('sim_started_ok_skipped', {
              devices: startedDevices,
              skipped: skippedClients,
            })
          );
        } else {
          message.success(t('sim_started_ok', { devices: startedDevices }));
        }
      } else if (ok > 0 || skippedClients > 0) {
        message.warning(t('sim_nothing_started', { skipped: skippedClients }));
      } else {
        message.warning(t('top_sim_no_scope'));
      }
    } catch (e) {
      message.error(t('sim_start_failed', { error: runErrorText(e) }), 6);
    } finally {
      setBusy(null);
    }
  };

  const onStop = async () => {
    if (busy || scopedIds.length === 0) return;
    const type = clientType;
    setBusy('stop');
    setRunResults(null);
    try {
      const job = await apiFleetSimStop(type, scopedIds);
      const fanout = parseFanout(job.result);
      const perDevice = fanout?.per_device ?? {};
      const results = runResultsFrom(perDevice);
      const ok = results.filter((r) => r.ok).length;
      const failed = results.length - ok;
      // Optimistically settle the live rows of the devices whose stop call
      // succeeded, so a missed final SSE `sim-progress` (running=false) cannot
      // leave the Start button disabled. Later pushes overwrite this.
      const settled = new Set(
        Object.entries(perDevice)
          .filter(([, entry]) => entry.state === 'done')
          .map(([id]) => id)
      );
      if (settled.size > 0) {
        setProgress((prev) => {
          let changed = false;
          let next = prev;
          for (const id of settled) {
            const current = prev[id]?.[type];
            if (!current) continue;
            const stillActive = current.running || current.rows.some(
              (item) => item.state === 'running' || item.state === 'queued'
            );
            if (!stillActive) continue;
            changed = true;
            const rows = current.rows.map((item) =>
              item.state === 'running' || item.state === 'queued'
                ? { ...item, state: 'stopped' as const, speed_bps: 0 }
                : item
            );
            next = withProgress(next, id, type, false, rows, null);
          }
          return changed ? next : prev;
        });
      }
      if (results.length > 0) setRunResults(results);
      if (failed > 0) message.warning(t('run_partial_toast', { ok, failed }));
      else message.success(t('sim_stopped_ok', { devices: ok }));
    } catch (e) {
      message.error(t('sim_stop_failed', { error: runErrorText(e) }), 6);
    } finally {
      setBusy(null);
    }
  };

  /** Remove one finished client entry on its device (old SimPanel "Delete"). */
  const onDeleteRow = useCallback(
    async (deviceId: string, index: number) => {
      try {
        const result = await apiDeleteSimulationRow(deviceId, index, clientType);
        if (!result.deleted) message.warning(t('sim_delete_row_failed'));
      } catch (e) {
        message.error(runErrorText(e), 6);
      }
    },
    [clientType, message, t]
  );

  // ── Columns: per-device summary ──
  const columns: ColumnsType<SimDeviceRow> = useMemo(
    () => [
      {
        title: t('clients_col_device'),
        key: 'device',
        width: colWidths.device,
        render: (_value: unknown, row: SimDeviceRow) => <DeviceTag deviceId={row.id} />,
      },
      {
        title: t('sim_col_clients'),
        key: 'clients',
        width: colWidths.clients,
        render: (_value: unknown, row: SimDeviceRow) => {
          const outcome = row.outcome;
          const result = outcome?.state === 'done' ? outcome.result : null;
          const count = clientCountFor(row);
          const main = count === null ? '—' : String(count);
          let sub: string[] = [];
          // started / queued always come from this device's start result.
          if (result) {
            const started = toCount(result.started);
            const queued = toCount(result.queued);
            const skipped = toCount(result.skipped);
            sub = [
              t('sim_count_started', { count: started }),
              t('sim_count_queued', { count: queued }),
            ];
            if (skipped > 0) sub.push(t('sim_count_skipped', { count: skipped }));
          }
          return (
            <span className="sim__cell" data-sim-clients={main}>
              <span className="mono sim__value">{main}</span>
              {sub.length > 0 ? <span className="sim__counts">{sub.join(' · ')}</span> : null}
            </span>
          );
        },
      },
      {
        title: t('sim_col_status'),
        key: 'status',
        width: colWidths.status,
        render: (_value: unknown, row: SimDeviceRow) => {
          const status = simStatusFor(row);
          const breakdown = ROW_STATES.map((state) => ({
            state,
            count: row.rows.filter((item) => item.state === state).length,
          })).filter((item) => item.count > 0);
          const errorText = row.stopError
            ? t('sim_stop_unconfirmed_ui', { error: row.stopError })
            : row.outcome?.state === 'error'
              ? row.outcome.error
              : null;
          return (
            <span
              className="sim__cell"
              data-sim-status={status.kind}
              data-sim-result={row.outcome?.state ?? 'none'}
            >
              <StatusChip tone={status.tone} pulse={status.pulse}>
                {t(status.labelKey)}
              </StatusChip>
              {errorText ? <span className="sim__error">{errorText}</span> : null}
              {breakdown.length > 0 ? (
                <span className="sim__counts">
                  {breakdown
                    .map((item) => `${t(`sim_status_${item.state}`)} ${item.count}`)
                    .join(' · ')}
                </span>
              ) : null}
            </span>
          );
        },
      },
      {
        title: t('sim_col_rate_total'),
        key: 'rate',
        width: colWidths.rate,
        render: (_value: unknown, row: SimDeviceRow) => {
          if (row.rows.length === 0) return <span className="sim__muted">—</span>;
          const speed = row.rows.reduce(
            (sum, item) => sum + (Number.isFinite(item.speed_bps) ? item.speed_bps : 0),
            0
          );
          return (
            <span className="mono" data-sim-speed={speed}>
              {formatSpeed(speed)}
            </span>
          );
        },
      },
      {
        title: t('sim_col_started_at'),
        key: 'started',
        width: colWidths.start,
        render: (_value: unknown, row: SimDeviceRow) => {
          const at = simStartedAt(row);
          if (at === null) return <span className="sim__muted">—</span>;
          const clock = formatLocalMs(at);
          return (
            <span className="mono" data-sim-started-at={clock} title={new Date(at * 1000).toLocaleString()}>
              {clock}
            </span>
          );
        },
      },
    ],
    [t, colWidths]
  );

  // ── Columns: per-client detail (expandable row, ported from SimPanel) ──
  const clientColumns: ColumnsType<SimClientRow> = useMemo(
    () => [
      {
        title: t('sim_col_iface'),
        dataIndex: 'iface',
        key: 'iface',
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('client_mac'),
        dataIndex: 'mac',
        key: 'mac',
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('client_ip'),
        dataIndex: 'ip',
        key: 'ip',
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('sim_col_current_file'),
        dataIndex: 'current_file',
        key: 'current_file',
        render: (value: string | undefined) => (
          <span title={value}>{value || '—'}</span>
        ),
      },
      {
        title: t('sim_col_cycles'),
        key: 'cycles',
        render: (_value: unknown, row: SimClientRow) => (
          <span className="mono">
            {t('sim_cycle_counts', {
              ok: row.completed_downloads ?? 0,
              failed: row.failed_downloads ?? 0,
            })}
          </span>
        ),
      },
      {
        title: t('client_status'),
        dataIndex: 'state',
        key: 'state',
        render: (value: SimState) => (
          <StatusChip tone={SIM_TONE[value] ?? 'neutral'} pulse={value === 'running'}>
            {t(`sim_status_${value}`)}
          </StatusChip>
        ),
      },
      {
        title: t('sim_col_traffic'),
        dataIndex: 'bytes',
        key: 'bytes',
        render: (value: number) => formatSize(value),
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('sim_col_speed'),
        dataIndex: 'speed_bps',
        key: 'speed_bps',
        render: (value: number) => formatSpeed(value),
        onCell: () => ({ className: 'mono' }),
        onHeaderCell: () => ({ className: 'mono' }),
      },
      {
        title: t('sim_col_action'),
        key: 'action',
        width: 80,
        render: (_value: unknown, row: SimClientRow) => {
          const active = row.state === 'running' || row.state === 'queued';
          return (
            <Button
              type="link"
              danger
              size="small"
              disabled={active}
              onClick={() => void onDeleteRow(row.deviceId, row.index)}
              // Explain only the disabled state; a finished row must not show
              // the "only finished entries can be deleted" error as tooltip.
              title={active ? t('sim_delete_row_failed') : undefined}
              data-action="sim-delete-row"
              data-delete-device={row.deviceId}
              data-delete-index={row.index}
            >
              {t('sim_delete_row')}
            </Button>
          );
        },
      },
    ],
    [t, onDeleteRow]
  );

  const expandedRowRender = (row: SimDeviceRow): JSX.Element => (
    <div className="sim__expand" data-sim-clients-for={row.id}>
      {row.rows.length === 0 ? (
        <p className="sim__expand-empty">{t('sim_rows_empty')}</p>
      ) : (
        <Table<SimClientRow>
          className="clients__table sim__client-table"
          size="small"
          rowKey="index"
          columns={clientColumns}
          dataSource={row.rows.map((item) => ({ ...item, deviceId: row.id }))}
          pagination={false}
          scroll={{ x: 920 }}
        />
      )}
    </div>
  );

  const idleHint = deviceRows.length > 0 && deviceRows.every((row) => !row.outcome && row.rows.length === 0);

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
      <div className="page-empty" data-sim-empty="1">
        <p className="page-empty__text">{t('empty_no_devices')}</p>
        <button type="button" className="btn-amber" onClick={() => onNavigate('devices')}>
          {t('empty_go_devices')}
        </button>
      </div>
    );
  } else if (scoped.length === 0) {
    content = (
      <div className="clients__empty-scope" data-sim-scope-empty="1">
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
      <>
        <Panel title={t('sim_config_panel')}>
          <div className="sim__form" data-sim-form="1">
            <Text type="secondary">{t('sim_client_type')}</Text>
            <Select<SimClientType>
              className="sim__type"
              value={clientType}
              onChange={setClientType}
              disabled={busy !== null}
              aria-label={t('sim_client_type')}
              options={[
                { value: 'wired', label: t('sim_client_type_wired') },
                { value: 'wireless', label: t('sim_client_type_wireless') },
              ]}
            />
            <Text type="secondary">{t('sim_type')}</Text>
            <Select
              className="sim__biz"
              value="download"
              disabled
              aria-label={t('sim_type')}
              options={[{ value: 'download', label: t('sim_type_download') }]}
            />
            <Text type="secondary">{t('sim_preset')}</Text>
            <Text className="sim__hint" data-sim-random-pool={downloadPresets.length}>
              {t('sim_random_pool_hint', { count: downloadPresets.length })}
            </Text>
          </div>
          <div className="sim__form">
            <Text type="secondary">{t('sim_rate_limit')}</Text>
            <InputNumber
              min={0.1}
              step={0.5}
              value={rate}
              onChange={(value) =>
                setRate(typeof value === 'number' && Number.isFinite(value) ? value : 1)
              }
              disabled={busy !== null}
              suffix="Mbps"
              aria-label={t('sim_rate_limit')}
            />
          </div>
          <div className="sim__actions" data-sim-actions="1">
            <Button
              type="primary"
              loading={busy === 'start'}
              disabled={busy !== null || scopedIds.length === 0 || typeRunning}
              onClick={() => void onStart()}
              data-action="sim-start"
              title={typeRunning ? t('sim_running_hint') : t('scope_action_hint')}
            >
              {t('sim_start_fleet')}
            </Button>
            <Button
              danger
              loading={busy === 'stop'}
              disabled={busy !== null || scopedIds.length === 0}
              onClick={() => void onStop()}
              data-action="sim-stop"
              title={t('sim_stop_hint')}
            >
              {t('sim_stop_fleet')}
            </Button>
            <Text type="secondary" className="sim__hint">
              {typeRunning ? t('sim_running_hint') : t('sim_target_hint', { type: typeLabel })}
            </Text>
          </div>
        </Panel>

        <Panel
          title={t('sim_progress_panel')}
          meta={
            <span className="mono" data-sim-progress-meta="1">
              {t('sim_progress_meta', {
                devices: scoped.length,
                clients: totals.clients,
                running: totals.running,
              })}
            </span>
          }
        >
          {idleHint ? <p className="sim__empty-hint">{t('sim_no_rows')}</p> : null}
          <div className="clients__table-wrap" ref={tableRef} data-sim-table="1">
            <Table<SimDeviceRow>
              className="clients__table sim__table"
              size="small"
              rowKey="id"
              columns={columns}
              dataSource={deviceRows}
              pagination={false}
              virtual={virtual}
              scroll={{ x: tableX, y: 560 }}
              locale={{ emptyText: t('sim_no_rows') }}
              expandable={
                virtual
                  ? undefined
                  : {
                      expandedRowRender,
                      rowExpandable: (row) => row.rows.length > 0 || Boolean(row.outcome),
                      columnWidth: EXPAND_COL_WIDTH,
                    }
              }
            />
          </div>
        </Panel>
      </>
    );
  }

  return (
    <div className="page page--simulation" data-page="simulation">
      <header className="page-head">
        <h1 className="page-head__title">{t('nav_simulation')}</h1>
        <span className="page-head__rule" aria-hidden="true" />
        {hasDevices ? (
          <span className="page-head__count" data-sim-scope-count={scoped.length}>
            {t('scope_devices_meta', { devices: scoped.length })}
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

      {content}
    </div>
  );
}

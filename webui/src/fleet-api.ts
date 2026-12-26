/**
 * Fleet REST client — the device-dimension API used by the multi-router UI.
 *
 * Contract (backend `app.py` / `device_api.py` / `fleet.py`):
 *   - every response is wrapped as `{ok: true, data: T}` or
 *     `{ok: false, error: {message, code?}}` (HTTP status is normally 200);
 *   - device-scoped routes live under `/api/devices/{device_id}/…`; every
 *     device-level function below takes `deviceId` first and URL-encodes it;
 *   - slow operations return `{job_id}` and are awaited through `waitForJob`
 *     (SSE `job` events + polling fallback), resolving with the finished
 *     `JobInfo` or rejecting with an `ApiError`.
 *
 * Shared data types (`AppState`, `VifStatus`, `SystemInfoData`, …) are defined
 * in the legacy `api.ts` module and re-exported here so new pages only need to
 * import from `fleet-api`. The old API functions in `api.ts` are not used by
 * the new shell.
 *
 * Inventory vs. fleet state: `GET /api/devices`, `POST /api/devices` and
 * `PATCH /api/devices/{id}` return only the backend's lightweight inventory
 * view (`id`, `host`, `username`, `name`, `online`) — typed `DeviceRecord`, no
 * session fields. Full live state (`connected`, `radios`, `locks`, …) comes
 * from `GET /api/fleet/state` (`DeviceState` = `AppState` + `DeviceRecord`) or
 * `useFleet().fleet.devices`.
 */

import {
  ApiError,
  jobErrorToApiError,
  type AppState,
  type CaptureBandConfig,
  type CaptureStatus,
  type CreateVifsPayload,
  type DirListing,
  type JobInfo,
  type SimClientType,
  type SimStatus,
  type SystemInfoData,
  type VifStatus,
  type WiredClientStatus,
} from './api';
import { on, type JobEvent } from './events';

export { ApiError, jobErrorToApiError };
export type {
  ApInfo,
  AppState,
  BoardInfo,
  CaptureBandConfig,
  CaptureState,
  CaptureStatus,
  ClientState,
  CreateVifsPayload,
  DirListing,
  JobError,
  JobInfo,
  JobState,
  Locks,
  LogEntry,
  PollIntervals,
  RadioInfo,
  SimClientType,
  SimRow,
  SimState,
  SimStatus,
  SystemInfoData,
  VifStatus,
  WiredClientStatus,
} from './api';

// ────────────────────────────── Errors ──

/** API error that also carries the backend error `code` (e.g. `not_found`). */
export class FleetApiError extends ApiError {
  code?: string;

  constructor(message: string, code?: string, stage?: string) {
    super(message, stage);
    this.name = 'FleetApiError';
    this.code = code;
  }
}

// ────────────────────────────── Core request ──

interface ErrorPayload {
  message?: string;
  code?: string;
  stage?: string;
}

interface Envelope<T> {
  ok: boolean;
  data?: T;
  error?: ErrorPayload;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, init);
  } catch (e) {
    const err = new FleetApiError(e instanceof Error ? e.message : String(e));
    err.network = true;
    throw err;
  }
  let body: Envelope<T>;
  try {
    body = (await res.json()) as Envelope<T>;
  } catch {
    const err = new FleetApiError(`HTTP ${res.status}`);
    err.network = true;
    throw err;
  }
  if (!body.ok || body.data === undefined) {
    throw new FleetApiError(
      body.error?.message ?? `HTTP ${res.status}`,
      body.error?.code,
      body.error?.stage
    );
  }
  return body.data;
}

function get<T>(path: string): Promise<T> {
  return request<T>(path);
}

function post<T>(path: string, payload?: unknown): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    headers: payload === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
}

function patch<T>(path: string, payload: unknown): Promise<T> {
  return request<T>(path, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

function del<T>(path: string): Promise<T> {
  return request<T>(path, { method: 'DELETE' });
}

// ────────────────────────────── Jobs ──

interface JobRef {
  job_id: string;
}

function isTerminalJobState(state: JobInfo['state']): boolean {
  return state === 'done' || state === 'error' || state === 'cancelled';
}

function jobFromEvent(event: JobEvent): JobInfo {
  return {
    id: event.job_id,
    kind: event.kind,
    state: event.state,
    result: event.result,
    error: event.error,
    progress: event.progress,
  };
}

/**
 * Fetch one job's current snapshot (`GET /api/jobs/{id}`). Used as the
 * authoritative reconciliation path when an SSE terminal frame was missed
 * (e.g. a slow fan-out outliving the top bar's safety timer).
 */
export function apiGetJob(jobId: string): Promise<JobInfo> {
  return get<JobInfo>(`/api/jobs/${encodeURIComponent(jobId)}`);
}

// Terminal job events are cached for the page lifetime so a job that finished
// before `waitForJob` started listening still resolves immediately. The cache
// is bounded (`MAX_FINISHED_JOBS`, oldest entry evicted first) so a long-lived
// page does not accumulate every job it has ever seen.
const MAX_FINISHED_JOBS = 200;
const finishedJobs = new Map<string, JobInfo>();
on('job', (event) => {
  if (!isTerminalJobState(event.state)) return;
  // Re-insert so the Map's insertion order stays "oldest first".
  finishedJobs.delete(event.job_id);
  finishedJobs.set(event.job_id, jobFromEvent(event));
  while (finishedJobs.size > MAX_FINISHED_JOBS) {
    const oldest = finishedJobs.keys().next().value;
    if (oldest === undefined) break;
    finishedJobs.delete(oldest);
  }
});

/**
 * Wait for a job to reach a terminal state via SSE `job` events, with polling
 * of `GET /api/jobs/{id}` as a fallback. Resolves with the finished `JobInfo`
 * on `done`, rejects with an `ApiError` otherwise.
 *
 * Only terminal events settle the promise: the backend also emits `queued`
 * and `running` job events, which must never be mistaken for a failure (the
 * legacy `api.ts` helper rejected on any event, so the fleet client keeps its
 * own terminal-only waiter instead of importing that one).
 */
export function waitForJob(jobId: string, timeoutMs = 600_000): Promise<JobInfo> {
  return new Promise<JobInfo>((resolve, reject) => {
    let settled = false;
    let off: (() => void) | null = null;
    let poll: ReturnType<typeof setInterval> | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let pollFailures = 0;

    const cleanup = () => {
      if (off) {
        off();
        off = null;
      }
      if (poll) {
        clearInterval(poll);
        poll = null;
      }
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
    };
    const finish = (job: JobInfo) => {
      if (settled || !isTerminalJobState(job.state)) return;
      settled = true;
      cleanup();
      if (job.state === 'done') resolve(job);
      else reject(jobErrorToApiError(job));
    };

    const seen = finishedJobs.get(jobId);
    if (seen) {
      finishedJobs.delete(jobId);
      finish(seen);
      return;
    }
    off = on('job', (event) => {
      if (event.job_id !== jobId) return;
      finishedJobs.delete(jobId);
      finish(jobFromEvent(event));
    });
    poll = setInterval(() => {
      apiGetJob(jobId)
        .then((job) => {
          pollFailures = 0;
          finish(job);
        })
        .catch((e: unknown) => {
          if (settled) return;
          // An unknown/evicted job never becomes terminal: reject immediately
          // instead of hanging until the 10-minute timeout. SSE could still
          // deliver a terminal frame, but only for a job the server knows.
          if (e instanceof FleetApiError && e.code === 'not_found') {
            settled = true;
            cleanup();
            reject(e);
            return;
          }
          // A non-network application error repeated a few times in a row is
          // not a transient poll glitch — stop waiting and surface it.
          const network = e instanceof ApiError && e.network;
          if (!network) {
            pollFailures += 1;
            if (pollFailures >= 3) {
              settled = true;
              cleanup();
              reject(
                e instanceof Error
                  ? e
                  : new FleetApiError(String(e))
              );
              return;
            }
          } else {
            pollFailures = 0;
          }
          /* transient polling failure – keep waiting for SSE/poll */
        });
    }, 1000);
    timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new FleetApiError('Job timed out'));
    }, timeoutMs);
  });
}

/**
 * Start a slow operation and wait for its job to finish. `onProgress` (when
 * given) receives the intermediate `job` SSE events — e.g. package upload
 * progress.
 */
async function runJob(
  start: () => Promise<JobRef>,
  onProgress?: (job: JobInfo) => void
): Promise<JobInfo> {
  const ref = await start();
  if (!onProgress) return waitForJob(ref.job_id);
  const off = on('job', (event) => {
    if (event.job_id !== ref.job_id) return;
    onProgress(jobFromEvent(event));
  });
  try {
    return await waitForJob(ref.job_id);
  } finally {
    off();
  }
}

function devicePath(deviceId: string, suffix: string): string {
  return `/api/devices/${encodeURIComponent(deviceId)}${suffix}`;
}

// ────────────────────────────── Fleet state & scope ──

/**
 * Inventory row returned by `GET/POST/PATCH /api/devices` (never contains a
 * password, never session state). This is what the device CRUD routes really
 * return; `DeviceState` adds the live session snapshot on top of it.
 */
export interface DeviceRecord {
  id: string;
  host: string;
  username: string;
  name: string;
  online: boolean;
}

/**
 * Device state as pushed by `GET /api/fleet/state`: session snapshot + inventory.
 *
 * The inventory fields win over the session snapshot (`id`, `name`, `host`,
 * `username`, `online`). In particular `username` is always the stored record
 * username: the session's own username is "" until the first connect and
 * keeps the previous login name after an edit. Edit/Test prefill still reads
 * the canonical record from `GET /api/devices` itself.
 */
export interface DeviceState extends AppState, DeviceRecord {
  /** Present on the wire (session snapshot key); equals `id`. */
  device_id?: string;
}

export interface FleetState {
  devices: DeviceState[];
  scope: string[];
  language: 'en' | 'zh';
}

export interface AddDeviceInput {
  host: string;
  username: string;
  password: string;
  name?: string;
}

export type UpdateDeviceInput = Partial<{
  host: string;
  username: string;
  password: string;
  name: string;
}>;

export interface TestConnectionInput {
  host: string;
  username: string;
  password: string;
}

export function apiGetFleetState(): Promise<FleetState> {
  return get<FleetState>('/api/fleet/state');
}

/** Sync the global scope to the backend; resolves with the cleaned id list. */
export function apiSetScope(ids: string[]): Promise<string[]> {
  return post<string[]>('/api/fleet/scope', { ids });
}

// ────────────────────────────── Device inventory ──

/** List inventory rows (`GET /api/devices`); full live state comes from fleet state. */
export function apiListDevices(): Promise<DeviceRecord[]> {
  return get<DeviceRecord[]>('/api/devices');
}

/** Add a device; resolves with the inventory row (no session fields). */
export function apiAddDevice(input: AddDeviceInput): Promise<DeviceRecord> {
  return post<DeviceRecord>('/api/devices', input);
}

/** Update a device; resolves with the inventory row (no session fields). */
export function apiUpdateDevice(id: string, changes: UpdateDeviceInput): Promise<DeviceRecord> {
  return patch<DeviceRecord>(`/api/devices/${encodeURIComponent(id)}`, changes);
}

export function apiTestConnection(input: TestConnectionInput): Promise<JobInfo> {
  return runJob(() => post<JobRef>('/api/devices/test', input));
}

/** Remove a device: the job first cleans up its virtual clients, then deletes it. */
export function apiRemoveDevice(id: string): Promise<JobInfo> {
  return runJob(() => del<JobRef>(`/api/devices/${encodeURIComponent(id)}`));
}

// ────────────────────────────── Per-device: connection & system ──

/** Connect (or retry connecting) to a device; no request body. */
export function apiConnect(deviceId: string): Promise<JobInfo> {
  return runJob(() => post<JobRef>(devicePath(deviceId, '/connect')));
}

export function apiDisconnect(deviceId: string): Promise<unknown> {
  return post<unknown>(devicePath(deviceId, '/disconnect'));
}

export function apiGetSystemInfo(deviceId: string): Promise<SystemInfoData> {
  return get<SystemInfoData>(devicePath(deviceId, '/system/info'));
}

export function apiSetFan(deviceId: string, mode: 'auto' | 'on' | 'off'): Promise<unknown> {
  return post<unknown>(devicePath(deviceId, '/system/fan'), { mode });
}

export function apiSetLanIp(deviceId: string, ip: string): Promise<JobInfo> {
  return runJob(() => post<JobRef>(devicePath(deviceId, '/system/lan-ip'), { ip }));
}

export function apiInstallPackages(
  deviceId: string,
  files: File[],
  onProgress?: (job: JobInfo) => void
): Promise<JobInfo> {
  const form = new FormData();
  for (const file of files) form.append('files', file, file.name);
  return runJob(
    () => request<JobRef>(devicePath(deviceId, '/system/packages'), { method: 'POST', body: form }),
    onProgress
  );
}

// ────────────────────────────── Per-device: wireless VIFs ──

export function apiScan(deviceId: string, radioName: string): Promise<JobInfo> {
  return runJob(() =>
    request<JobRef>(`${devicePath(deviceId, '/scan')}?radio=${encodeURIComponent(radioName)}`)
  );
}

export function apiCreateVifs(deviceId: string, payload: CreateVifsPayload): Promise<JobInfo> {
  return runJob(() => post<JobRef>(devicePath(deviceId, '/vifs'), payload));
}

export function apiDeleteVifs(
  deviceId: string,
  payload: { indices: number[] } | { all: true }
): Promise<JobInfo> {
  return runJob(() => post<JobRef>(devicePath(deviceId, '/vifs/delete'), payload));
}

export function apiReconnectVifs(deviceId: string, indices: number[]): Promise<JobInfo> {
  return runJob(() => post<JobRef>(devicePath(deviceId, '/vifs/reconnect'), { indices }));
}

export function apiRefreshVifs(
  deviceId: string
): Promise<{ vif_indices: Record<string, number[]> }> {
  return post<{ vif_indices: Record<string, number[]> }>(devicePath(deviceId, '/vifs/refresh'));
}

export function apiGetVifStatus(deviceId: string): Promise<VifStatus[]> {
  return get<VifStatus[]>(devicePath(deviceId, '/vifs/status'));
}

// ────────────────────────────── Per-device: wired clients ──

export function apiCreateWired(deviceId: string, count: number, vlanId?: number): Promise<JobInfo> {
  return runJob(() =>
    post<JobRef>(
      devicePath(deviceId, '/wired'),
      vlanId === undefined ? { count } : { count, vlan_id: vlanId }
    )
  );
}

export function apiDeleteWired(
  deviceId: string,
  payload: { indices: number[] } | { all: true }
): Promise<JobInfo> {
  return runJob(() => post<JobRef>(devicePath(deviceId, '/wired/delete'), payload));
}

/**
 * Re-discover wired clients on the device and return the refreshed rows.
 * The backend answers `{items: WiredClientStatus[]}`; the wrapper unwraps it
 * (and still accepts a bare array) so callers get the promised list.
 */
export async function apiRefreshWired(deviceId: string): Promise<WiredClientStatus[]> {
  const data = await post<WiredClientStatus[] | { items: WiredClientStatus[] }>(
    devicePath(deviceId, '/wired/refresh')
  );
  if (Array.isArray(data)) return data;
  return Array.isArray(data?.items) ? data.items : [];
}

export function apiGetWiredStatus(deviceId: string): Promise<WiredClientStatus[]> {
  return get<WiredClientStatus[]>(devicePath(deviceId, '/wired/status'));
}

// ────────────────────────────── Per-device: polling & capture ──

export function apiSetPollInterval(
  deviceId: string,
  target: 'vif' | 'wired',
  seconds: number
): Promise<unknown> {
  return post<unknown>(devicePath(deviceId, '/poll/interval'), { target, seconds });
}

export function apiStartCapture(
  deviceId: string,
  saveDir: string,
  bands: { '2g'?: CaptureBandConfig; '5g'?: CaptureBandConfig }
): Promise<{ ifaces: string[] }> {
  return post<{ ifaces: string[] }>(devicePath(deviceId, '/capture/start'), {
    save_dir: saveDir,
    bands,
  });
}

export function apiStopCapture(
  deviceId: string,
  payload: { iface: string } | { all: true }
): Promise<unknown> {
  return post<unknown>(devicePath(deviceId, '/capture/stop'), payload);
}

export function apiGetCaptureStatus(deviceId: string): Promise<CaptureStatus[]> {
  return get<CaptureStatus[]>(devicePath(deviceId, '/capture/status'));
}

// ────────────────────────────── Per-device: business simulation ──

export interface StartSimulationPayload {
  /** Business type; only `download` exists today (backend default). */
  type?: string;
  url: string;
  /** Full preset pool; non-empty values select continuous random downloads. */
  urls: string[];
  rate_limit_mbps: number;
  indices?: number[] | 'all';
  client_type: SimClientType;
}

export function apiStartSimulation(
  deviceId: string,
  payload: StartSimulationPayload
): Promise<{ started: number; queued: number }> {
  return post<{ started: number; queued: number }>(devicePath(deviceId, '/simulation/start'), {
    type: 'download',
    ...payload,
  });
}

export function apiGetSimulationStatus(
  deviceId: string,
  clientType: SimClientType
): Promise<SimStatus> {
  return get<SimStatus>(
    `${devicePath(deviceId, '/simulation/status')}?client_type=${encodeURIComponent(clientType)}`
  );
}

export function apiDeleteSimulationRow(
  deviceId: string,
  index: number,
  clientType: SimClientType
): Promise<{ deleted: boolean }> {
  return post<{ deleted: boolean }>(devicePath(deviceId, '/simulation/row/delete'), {
    index,
    client_type: clientType,
  });
}

// ────────────────────────────── Fleet actions ──

export interface FleetSimStartPayload {
  client_type: SimClientType;
  url: string;
  urls: string[];
  rate_limit_mbps: number;
  indices?: number[] | 'all';
}

/** One device's entry inside a fleet fan-out job result. */
export interface FanoutDeviceResult<T = unknown> {
  state: 'done' | 'error';
  result: T | null;
  error: string | null;
  /** Epoch seconds (server clock) when this device's action started. */
  started_at: number;
}

/** Shape of `job.result` for fleet fan-out jobs (sim start/stop). */
export interface FanoutResult<T = unknown> {
  done: number;
  total: number;
  per_device: Record<string, FanoutDeviceResult<T>>;
}

/** Result of one device's `simulation_start` inside a fan-out job. */
export interface FleetSimDeviceResult {
  started: number;
  queued: number;
  skipped?: number;
  /** Epoch seconds (server clock) when the per-device start call returned. */
  started_at: number;
}

/**
 * Start one simulation across every device in scope (backend fan-out).
 * Resolves with the finished job; `job.result` is
 * `{done, total, per_device: {[id]: {state, result, error, started_at}}}`.
 */
export function apiFleetSimStart(payload: FleetSimStartPayload, deviceIds: string[]): Promise<JobInfo> {
  return runJob(() =>
    post<JobRef>('/api/fleet/sim/start', {
      ...payload,
      device_ids: deviceIds,
      indices: payload.indices ?? 'all',
    })
  );
}

/** Stop one client type's simulation across the current scope. */
export function apiFleetSimStop(clientType: SimClientType, deviceIds: string[]): Promise<JobInfo> {
  return runJob(() => post<JobRef>('/api/fleet/sim/stop', {
    client_type: clientType, device_ids: deviceIds,
  }));
}

export type FleetExportKind = 'samples' | 'events';
export type FleetExportClientType = 'all' | 'wired' | 'wireless';

export interface FleetExportPayload {
  kind: FleetExportKind;
  from: number;
  to: number;
  client_type: FleetExportClientType;
}

/** Shape of `job.result` for `apiFleetExport` (`summary_path` is samples-only). */
export interface FleetExportResult {
  path: string;
  rows: number;
  summary_path: string | null;
}

/**
 * Export samples or event logs for the current scope. Resolves with the
 * finished job; `job.result` is `{path, rows, summary_path}` (summary only
 * for `samples`, in the same directory).
 */
export function apiFleetExport(payload: FleetExportPayload): Promise<JobInfo> {
  return runJob(() => post<JobRef>('/api/fleet/export', payload));
}

export type MonitorReportClientType = 'all' | 'wired' | 'wireless';

export interface MonitorReportPayload {
  device_ids: string[];
  client_type: MonitorReportClientType;
  from?: number;
  to?: number;
}

export interface MonitorReportResult {
  path: string;
  html_path: string;
  mounts: number;
  raw_samples: number;
  rollup_rows: number;
  attempts: number;
  report_from: number;
  report_to: number;
  verdict: MonitorReportVerdict;
  passed_clients: number;
  failed_clients: number;
  inconclusive_clients: number;
  dut_verdicts: MonitorDutVerdict[];
  readouts: MonitorReportReadout[];
}

export type MonitorReportVerdict = 'pass' | 'fail' | 'inconclusive';

export interface MonitorDutVerdict {
  device_id: string;
  device_name: string;
  status: MonitorReportVerdict;
  passed: number;
  failed: number;
  inconclusive: number;
}

export interface MonitorReportReadout {
  label: string;
  value: string;
}

/** Generate one white-theme HTML report and Markdown evidence file for the accepted scope. */
export function apiMonitorReport(
  payload: MonitorReportPayload,
  onProgress?: (job: JobInfo) => void
): Promise<JobInfo> {
  return runJob(() => post<JobRef>('/api/fleet/monitor-report', payload), onProgress);
}

export async function apiOpenMonitorReport(path: string): Promise<void> {
  await post<{ opened: boolean }>('/api/fleet/monitor-report/open', { path });
}

// ────────────────────────────── Monitor ──

/** One monitor sample row, mirroring backend `SAMPLE_COLUMNS` (monitor.py). */
export interface MonitorSample {
  ts: number;
  device_id: string;
  client_type: 'wired' | 'wireless';
  index: number;
  iface: string;
  mac: string;
  state: string;
  tx_rate: number | null;
  rx_rate: number | null;
  rssi: number | null;
  ip: string;
  ping_dut_rtt: number | null;
  ping_dut_loss: number | null;
  ping_wan_rtt: number | null;
  ping_wan_loss: number | null;
  dns_ok: boolean | null;
  dns_ms: number | null;
  http_code: number | null;
  http_ms: number | null;
  /**
   * Throughput delta from `/proc/net/dev` byte counters in **bytes per second**
   * (despite the `_bps` name): backend `monitor.py` computes
   * `(bytes_now - bytes_prev) / elapsed` without converting to bits.
   * The UI multiplies by 8 / 1,000,000 for every Mbps display
   * (`monitor-data.ts` `throughputMbps` / `throughputSeries`).
   */
  rx_bps: number | null;
  /** Bytes per second (see `rx_bps`) — NOT bits per second. */
  tx_bps: number | null;
  rx_bytes: number | null;
  tx_bytes: number | null;
  /** Extra display columns stored with each sample (optional on the wire). */
  device_host?: string;
  device_name?: string;
}

export interface MonitorTargets {
  dut: string;
  wan: string;
  dns: string;
  http_url: string;
}

export interface MonitorConfig {
  interval_s: number;
  targets: MonitorTargets;
}

export interface MonitorSamplesParams {
  /** Device ids to query (an explicit non-empty list; never "all"). */
  devices: string[] | string;
  from?: number;
  to?: number;
  bucket?: number;
}

export function apiGetMonitorSamples(params: MonitorSamplesParams): Promise<MonitorSample[]> {
  const query = new URLSearchParams();
  const devices = Array.isArray(params.devices) ? params.devices.join(',') : params.devices;
  query.set('devices', devices);
  if (params.from !== undefined) query.set('from', String(params.from));
  if (params.to !== undefined) query.set('to', String(params.to));
  if (params.bucket !== undefined) query.set('bucket', String(params.bucket));
  return get<MonitorSample[]>(`/api/monitor/samples?${query.toString()}`);
}

export function apiGetMonitorConfig(): Promise<MonitorConfig> {
  return get<MonitorConfig>('/api/monitor/config');
}

export function apiSetMonitorConfig(cfg: MonitorConfig): Promise<MonitorConfig> {
  return post<MonitorConfig>('/api/monitor/config', cfg);
}

// ────────────────────────────── Global settings & local FS ──

export function apiSetLanguage(lang: 'en' | 'zh'): Promise<unknown> {
  return post<unknown>('/api/language', { lang });
}

/** Ask the backend to clean up and exit; a dropped response means it is stopping. */
export async function apiShutdown(): Promise<void> {
  try {
    await post<unknown>('/api/shutdown');
  } catch (e) {
    if (e instanceof ApiError && e.network) return;
    throw e;
  }
}

/** Local filesystem browser (the capture save-directory picker uses this). */
export function apiGetDirRoots(): Promise<{ roots: string[] }> {
  return get<{ roots: string[] }>('/api/fs/dirs');
}

export function apiListDir(path: string): Promise<DirListing> {
  return get<DirListing>(`/api/fs/dirs?path=${encodeURIComponent(path)}`);
}

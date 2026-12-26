/**
 * Shared web-UI data types and small helpers.
 *
 * The device-dimension REST client lives in `fleet-api.ts`; pages import from
 * there. This module keeps the snake_case data types that mirror the backend
 * models (re-exported by `fleet-api.ts`), the `ApiError` class and the shared
 * job-error mapping, plus the two page-lifecycle beacons (`apiHello` /
 * `apiGoodbye`) which are not part of the fleet REST client.
 */

// ────────────────────────────── Data types (snake_case, mirrors backend models.py) ──

export interface RadioInfo {
  name: string; // UCI wifi-device name, e.g. "radio0"
  band: string; // "2g" | "5g" | "6g" | "unknown"
  channel: number;
  htmode: string;
  device_path: string;
  display_name: string; // e.g. "radio0 (2.4G ch6)"
}

export interface ApInfo {
  ssid: string;
  bssid: string;
  channel: number;
  signal: number; // dBm
  encryption: string; // display label
  frequency: number; // MHz
  uci_encryption: string; // e.g. "psk2", "sae", "none"
}

export type ClientState = 'online' | 'offline' | 'disconnect';

export interface VifStatus {
  index: number;
  radio_name: string;
  ssid: string;
  bssid: string;
  ip_address: string;
  state: ClientState;
  macaddr: string;
  band: string; // "2g" | "5g" | "6g"
}

export interface WiredClientStatus {
  index: number;
  macaddr: string;
  vlan_id: number | null;
  ip_address: string;
  state: ClientState;
  /** Ethernet link speed in Mbps (from network.device status); null/absent when unknown. */
  link_speed?: number | null;
}

export type CaptureState = 'capturing' | 'stopped' | 'idle';

export interface CaptureStatus {
  iface: string;
  state: CaptureState;
  channel: number;
  bandwidth?: string;
  packets: number;
  size_bytes: number;
}

export interface Locks {
  vif: boolean;
  wired: boolean;
  lan_ip: boolean;
}

export interface PollIntervals {
  vif_interval: number;
  wired_interval: number;
}

export interface AppState {
  connected: boolean;
  host: string;
  last_host: string;
  username: string;
  radios: RadioInfo[];
  max_stas: number;
  vif_compat_selection?: boolean;
  vif_indices: Record<string, number[]>;
  locks: Locks;
  poll: PollIntervals;
  captures: CaptureStatus[];
  simulation_stop_errors?: Record<string, string>;
  language: 'en' | 'zh';
  /** Relative name of the default capture save dir (resolved against the tool folder). */
  default_save_dir?: string;
  /** Absolute path the relative default name resolves to on this PC. */
  default_save_dir_resolved?: string;
}

export interface BoardInfo {
  model: string;
  kernel: string;
  release: { distribution: string; version: string };
}

export interface SystemInfoData {
  board: BoardInfo;
  info: {
    uptime: number; // seconds
    load: number[]; // [load1, load5, load15] raw load averages (ubus Q16 normalized at collection)
    memory: { total: number; available: number }; // bytes
    root: { total: number; free: number }; // KiB (df output)
  };
  temperatures: { cpu: number; wifi_2g: number; wifi_5g: number };
  fan: { visible: boolean; mode: 'auto' | 'on' | 'off'; enable: number; pwm: number };
  lan_ip: string;
}

export type JobState = 'queued' | 'running' | 'done' | 'error' | 'cancelled';

export interface JobError {
  stage?: string;
  message: string;
}

export interface JobInfo {
  id: string;
  kind: string;
  state: JobState;
  result?: unknown;
  error?: JobError | string;
  progress?: number;
}

export interface LogEntry {
  ts: string | number;
  level: 'INFO' | 'WARN' | 'ERROR';
  text: string;
}

/** Payload of `POST /api/devices/{id}/vifs` (create wireless clients). */
export interface CreateVifsPayload {
  radio_name: string;
  ssid: string;
  bssid: string;
  encryption: string;
  key: string;
  count: number;
  compat_frequency?: number;
}

export interface CaptureBandConfig {
  channel: number;
  bandwidth: string;
  follow_radio?: boolean;
}

export type SimClientType = 'wired' | 'wireless';

export type SimState = 'queued' | 'running' | 'success' | 'failed' | 'stopped';

export interface SimRow {
  index: number;
  iface: string;
  mac: string;
  ip: string;
  state: SimState;
  bytes: number;
  speed_bps: number;
  /** Continuous device-side workers expose per-file counters. */
  completed_downloads?: number;
  failed_downloads?: number;
  current_file?: string;
  last_exit_code?: number | null;
}

export interface SimStatus {
  running: boolean;
  rows: SimRow[];
  stop_error?: string | null;
}

/** `GET /api/fs/dirs` listing (local filesystem browser for the capture picker). */
export interface DirListing {
  path: string;
  parent: string | null;
  dirs: string[];
}

// ────────────────────────────── Error handling ──

export class ApiError extends Error {
  stage?: string;
  /** True when the request never reached the server (network/parse failure). */
  network = false;

  constructor(message: string, stage?: string) {
    super(message);
    this.name = 'ApiError';
    this.stage = stage;
  }
}

/** Turn a failed job's `error` (string or `{message, stage}`) into an `ApiError`. */
export function jobErrorToApiError(job: JobInfo): ApiError {
  const err = job.error;
  if (typeof err === 'string') return new ApiError(err);
  if (err && typeof err === 'object') return new ApiError(err.message ?? 'Job failed', err.stage);
  return new ApiError('Job failed');
}

// ────────────────────────────── Lifecycle beacons ──

interface Envelope<T> {
  ok: boolean;
  data?: T;
  error?: JobError;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, init);
  } catch (e) {
    const err = new ApiError(e instanceof Error ? e.message : String(e));
    err.network = true;
    throw err;
  }
  let body: Envelope<T>;
  try {
    body = (await res.json()) as Envelope<T>;
  } catch {
    const err = new ApiError(`HTTP ${res.status}`);
    err.network = true;
    throw err;
  }
  if (!body.ok || body.data === undefined) {
    throw new ApiError(body.error?.message ?? `HTTP ${res.status}`, body.error?.stage);
  }
  return body.data;
}

function post<T>(path: string, payload?: unknown): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
}

/** Announce a (re)loaded page; cancels any pending auto-shutdown. */
export function apiHello(): Promise<unknown> {
  return post('/api/hello');
}

/** Fire-and-forget "the tab is really going away" beacon (sendBeacon on unload). */
export function apiGoodbye(): void {
  try {
    if (navigator.sendBeacon('/api/goodbye', '')) return;
  } catch {
    /* fall through to fetch */
  }
  void fetch('/api/goodbye', { method: 'POST', keepalive: true }).catch(() => undefined);
}

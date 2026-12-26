/**
 * Fleet-wide frontend state: device inventory + live session state, the global
 * scope, recent logs, and the last fleet-simulation config.
 *
 * Data flow:
 *   - mount: `GET /api/fleet/state` seeds devices + scope, then one aggregated
 *     SSE stream (`/api/events`) keeps them live;
 *   - `state`  → patch that device (preserving inventory fields);
 *   - `scope`  → adopt the backend's scope mirror (unless local POSTs are in
 *     flight — then our own optimistic state is authoritative);
 *   - `fleet`  → re-fetch fleet state (inventory changed: add/update/remove, or
 *     the backend's online probe cache flipped);
 *   - `log`    → append to the shared log buffer (`logs`);
 *   - `sim-progress` / `vifs` / `wired` → lightweight per-device activity used
 *     by the channel strip (simulation lamp, client counts).
 *
 * `online` lives only on the backend (`refresh_online()` / the lifeline update
 * its probe cache silently and publish a `fleet` event when it flips), so the
 * provider also runs a slow visible-tab poll as a safety net for a missed
 * `fleet` event. Every `loadFleet` call gets a monotonic token: an older
 * in-flight response can never overwrite a newer snapshot.
 *
 * The poll can still resolve after an SSE `state` frame that was patched while
 * the GET was in flight. Every `state` frame stamps a per-device version; the
 * GET captures those versions at request start and, for a device stamped in
 * between, refreshes only inventory fields and keeps the newer session fields
 * (see `mergeFleetSnapshot` in `fleet-merge.ts`).
 *
 * Scope rules live in `scope.ts` (pure). Every scope change is applied
 * optimistically, POSTed to `/api/fleet/scope`, and the returned cleaned id
 * list is applied when the response arrives. Inventory removals prune both
 * `ids` and the solo `restore` list.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import {
  ApiError,
  apiGetFleetState,
  apiSetScope,
  type DeviceState,
  type FanoutDeviceResult,
  type FleetSimDeviceResult,
  type FleetState,
  type LogEntry,
  type SimClientType,
} from './fleet-api';
import { mergeFleetSnapshot } from './fleet-merge';
import { on, startEvents, stopEvents, type LogEvent } from './events';
import { hasStoredLang, translateLogEvent, useI18n } from './i18n';
import {
  emptyScope,
  pruneScope,
  selectAll as selectAllScope,
  selectOnline as selectOnlineScope,
  soloDevice,
  toggleDevice,
  type ScopeState,
} from './scope';
import { normalizeSimulationConfig, type PresetSimulationConfig } from './simulation-config';

const MAX_LOGS = 1000;
const SIM_CONFIG_STORAGE_KEY = 'bpi-fleet-last-sim';

/** One log line in the bottom console (device-tagged). */
export interface FleetLogItem extends LogEntry {
  id: number;
  device_id?: string;
}

/**
 * Last successfully started fleet-simulation config. The top bar replays it
 * without a trip to the simulation page; persisted under `bpi-fleet-last-sim`.
 */
export interface SimConfig extends PresetSimulationConfig {}

/**
 * Per-device start results of the most recent fleet simulation, one map per
 * client type. Shared so a run started from the top bar still fills the
 * simulation page's start timestamps / per-device failure summary, and so the
 * last result survives leaving and reopening the page (in-memory, session
 * only — `started_at` is not persisted across reloads).
 */
export type SimOutcomes = Partial<
  Record<SimClientType, Record<string, FanoutDeviceResult<FleetSimDeviceResult>>>
>;

export interface FleetContextValue {
  /** Inventory + live state; `fleet.scope` always mirrors `scope.ids`. */
  fleet: FleetState;
  scope: ScopeState;
  toggle: (id: string) => void;
  solo: (id: string) => void;
  selectAll: () => void;
  selectOnline: () => void;
  device: (id: string) => DeviceState | undefined;
  /** Devices in scope, in scope order. */
  scoped: DeviceState[];
  /** Ids of devices whose SSH session is currently connected. */
  connectedIds: string[];
  /**
   * Re-fetch fleet state. Resolves with the error message when the refresh
   * failed (the failure is also stored in `error`), or `null` on success.
   */
  refresh: () => Promise<string | null>;
  lastSimConfig: SimConfig | null;
  setLastSimConfig: (cfg: SimConfig | null) => void;
  /** Latest per-device start result for wired / wireless simulation. */
  simOutcomes: SimOutcomes;
  setSimOutcomes: (
    clientType: SimClientType,
    perDevice: Record<string, FanoutDeviceResult<FleetSimDeviceResult>>
  ) => void;
  // ── add-ons shared with later pages ──
  /** Device-tagged log buffer (newest last, capped). */
  logs: FleetLogItem[];
  clearLogs: () => void;
  /** Per-device "any simulation running" derived from SSE `sim-progress`. */
  simRunning: Record<string, boolean>;
  /** Per-device "a connect job is actually in flight" (SSE `job` kind=connect). */
  connecting: Record<string, boolean>;
  /** Per-device client count (wireless VIFs + wired clients) for the strip. */
  clientCounts: Record<string, number>;
  /**
   * Per-device client counts split by client type. Used where the *type*
   * matters — e.g. the simulation page shows how many wireless (VIFs) or
   * wired clients a device has when no run has started yet.
   */
  clientCountsByType: {
    wireless: Record<string, number>;
    wired: Record<string, number>;
  };
  /** True until the first `GET /api/fleet/state` settles. */
  loading: boolean;
  error: string | null;
}

const FleetContext = createContext<FleetContextValue | null>(null);

// ────────────────────────────── pure helpers ──

function dedupeIds(ids: readonly string[]): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const id of ids) {
    if (typeof id !== 'string' || id.length === 0 || seen.has(id)) continue;
    seen.add(id);
    out.push(id);
  }
  return out;
}

function sameIds(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function sameRestore(a: string[] | null, b: string[] | null): boolean {
  if (a === null || b === null) return a === b;
  return sameIds(a, b);
}

function loadLastSimConfig(): SimConfig | null {
  try {
    const raw = localStorage.getItem(SIM_CONFIG_STORAGE_KEY);
    if (!raw) return null;
    return normalizeSimulationConfig(JSON.parse(raw));
  } catch {
    return null;
  }
}

// ────────────────────────────── provider ──

export function FleetProvider({ children }: { children: ReactNode }): JSX.Element {
  const { t, setLang } = useI18n();
  // Latest translator, so log events always translate in the current language
  // without re-subscribing the SSE handlers.
  const tRef = useRef(t);
  tRef.current = t;

  const [devices, setDevices] = useState<DeviceState[]>([]);
  const [language, setLanguage] = useState<'en' | 'zh'>('en');
  const [scope, setScopeState] = useState<ScopeState>(emptyScope);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [logs, setLogs] = useState<FleetLogItem[]>([]);
  const [lastSimConfig, setLastSimConfigState] = useState<SimConfig | null>(loadLastSimConfig);
  const [simOutcomes, setSimOutcomesState] = useState<SimOutcomes>({});
  const [simByDevice, setSimByDevice] = useState<
    Record<string, { wired?: boolean; wireless?: boolean }>
  >({});
  const [connecting, setConnecting] = useState<Record<string, boolean>>({});
  const [vifCounts, setVifCounts] = useState<Record<string, number>>({});
  const [wiredCounts, setWiredCounts] = useState<Record<string, number>>({});

  // Refs mirror the latest state synchronously so consecutive reducers and
  // in-flight requests never read stale closures.
  const scopeRef = useRef<ScopeState>(emptyScope);
  const devicesRef = useRef<DeviceState[]>([]);
  const allIdsRef = useRef<string[]>([]);
  const onlineIdsRef = useRef<string[]>([]);
  const epochRef = useRef(0);
  const scopePostSeqRef = useRef(0);
  const pendingScopePostsRef = useRef(0);
  // Scope POSTs are chained so rapid scope changes reach the backend in the
  // same order the user made them (and their `scope` echoes come back in order).
  const scopeChainRef = useRef<Promise<void>>(Promise.resolve());
  // Latest `loadFleet`, for reconciling after a failed scope POST (declared
  // below; assigned right after its definition so closures can call it).
  const loadFleetRef = useRef<(initial: boolean) => Promise<string | null>>(async () => null);
  const logIdRef = useRef(0);
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Monotonic fleet-state request token: only the newest in-flight load may
  // apply its snapshot (an older response cannot overwrite newer state).
  const loadSeqRef = useRef(0);
  // Per-device counter stamped on every SSE `state` frame, so an in-flight
  // fleet-state GET cannot overwrite session fields patched after it started.
  const stateVersionRef = useRef<Record<string, number>>({});
  // Set once the fresh-browser language seed has been considered, so a newer
  // load that supersedes the first one still seeds the UI language.
  const langSeededRef = useRef(false);

  const syncDevices = useCallback((next: DeviceState[]) => {
    devicesRef.current = next;
    allIdsRef.current = next.map((d) => d.id);
    onlineIdsRef.current = next.filter((d) => d.online || d.connected).map((d) => d.id);
    setDevices(next);
  }, []);

  const writeScope = useCallback((next: ScopeState, bumpEpoch: boolean) => {
    scopeRef.current = next;
    if (bumpEpoch) epochRef.current += 1;
    setScopeState(next);
  }, []);

  const commitScope = useCallback(
    (next: ScopeState) => {
      writeScope(next, true);
      const seq = ++scopePostSeqRef.current;
      pendingScopePostsRef.current += 1;
      scopeChainRef.current = scopeChainRef.current
        .catch(() => undefined)
        .then(() => apiSetScope(next.ids))
        .then((clean) => {
          if (seq !== scopePostSeqRef.current) return; // a newer change superseded this one
          const cleanedIds = dedupeIds(Array.isArray(clean) ? clean : next.ids);
          const validIds = new Set<string>([...allIdsRef.current, ...cleanedIds]);
          const current = scopeRef.current;
          const restore =
            current.restore === null
              ? null
              : current.restore.filter((id) => validIds.has(id));
          if (sameIds(current.ids, cleanedIds) && sameRestore(current.restore, restore)) return;
          // Apply the backend-cleaned ids without POSTing again.
          writeScope({ ids: cleanedIds, restore }, true);
        })
        .catch(() => {
          /* The POST was rejected or its response was lost: the optimistic
             scope may no longer match the backend mirror. Re-fetch once this
             request is no longer counted as pending so the server scope wins
             (an SSE `scope` echo also reconciles if the write did land). */
          setTimeout(() => {
            if (pendingScopePostsRef.current === 0) void loadFleetRef.current(false);
          }, 0);
        })
        .finally(() => {
          pendingScopePostsRef.current = Math.max(0, pendingScopePostsRef.current - 1);
        });
    },
    [writeScope]
  );

  const toggle = useCallback(
    (id: string) => {
      commitScope(toggleDevice(scopeRef.current, id));
    },
    [commitScope]
  );

  const solo = useCallback(
    (id: string) => {
      commitScope(soloDevice(scopeRef.current, id));
    },
    [commitScope]
  );

  const selectAll = useCallback(() => {
    commitScope(selectAllScope(scopeRef.current, allIdsRef.current));
  }, [commitScope]);

  const selectOnline = useCallback(() => {
    commitScope(selectOnlineScope(scopeRef.current, onlineIdsRef.current));
  }, [commitScope]);

  const loadFleet = useCallback(
    async (initial: boolean): Promise<string | null> => {
      const seq = (loadSeqRef.current += 1);
      const epochAtStart = epochRef.current;
      // Versions before the request: any device stamped later already has a
      // newer session patch than this snapshot can contain.
      const stateVersionsAtStart = { ...stateVersionRef.current };
      try {
        const data = await apiGetFleetState();
        // A newer load (fleet event, poll, refresh) started while this request
        // was in flight: its snapshot is at least as fresh, so drop this one
        // instead of overwriting the newer devices / scope / error state.
        if (seq !== loadSeqRef.current) return null;
        const incomingDevices = Array.isArray(data?.devices) ? data.devices : [];
        // Do not let this (older) snapshot overwrite per-device session fields
        // that an SSE `state` frame patched while the GET was in flight; the
        // inventory fields for those devices still refresh.
        const nextDevices = mergeFleetSnapshot(
          devicesRef.current,
          incomingDevices,
          stateVersionsAtStart,
          stateVersionRef.current
        );
        syncDevices(nextDevices);
        const serverLang: 'en' | 'zh' = data?.language === 'zh' ? 'zh' : 'en';
        setLanguage(serverLang);
        // A fresh browser has no stored choice: seed the UI language from the
        // backend's persisted `fleet.language` (even when a newer load
        // superseded the initial one). Once the user picks a language (NavRail
        // writes it to localStorage and POSTs /api/language), the stored
        // choice is the source of truth.
        if (!langSeededRef.current && !hasStoredLang()) {
          langSeededRef.current = true;
          setLang(serverLang);
        }
        const allIds = nextDevices.map((d) => d.id);
        const prev = scopeRef.current;
        let next = pruneScope(prev, allIds);
        // Adopt the backend scope mirror unless a local scope change happened
        // while this request was in flight (epoch guard — this also covers the
        // very first GET: a fast local toggle must not be clobbered when the
        // initial response lands), or local scope POSTs are still queued (the
        // POST/SSE echo will win then).
        if (epochRef.current === epochAtStart && pendingScopePostsRef.current === 0) {
          const serverIds = dedupeIds(Array.isArray(data?.scope) ? data.scope : []).filter((id) =>
            allIds.includes(id)
          );
          const restore =
            next.restore === null ? null : next.restore.filter((id) => allIds.includes(id));
          next = { ids: serverIds, restore };
        }
        if (!sameIds(prev.ids, next.ids) || !sameRestore(prev.restore, next.restore)) {
          writeScope(next, false);
        }
        setError(null);
        return null;
      } catch (e) {
        if (seq !== loadSeqRef.current) return null;
        const message = e instanceof ApiError ? e.message : String(e);
        // A failed manual/background refresh after a successful first load
        // must not be silent: surface it in `error` (and to callers such as
        // the Devices page refresh button, which get the message returned).
        setError(message);
        return message;
      } finally {
        if (initial) setLoading(false);
      }
    },
    [setLang, syncDevices, writeScope]
  );
  // Latest loader for the failed-POST reconciliation closure above.
  loadFleetRef.current = loadFleet;

  const refresh = useCallback(async (): Promise<string | null> => loadFleet(false), [loadFleet]);

  // ── SSE subscription + initial seed (one aggregated stream) ──
  useEffect(() => {
    startEvents();

    const setDeviceConnecting = (deviceId: string, active: boolean) => {
      setConnecting((prev) => {
        if (active) return prev[deviceId] ? prev : { ...prev, [deviceId]: true };
        if (!(deviceId in prev)) return prev;
        const next = { ...prev };
        delete next[deviceId];
        return next;
      });
    };

    const scheduleRefresh = () => {
      if (refreshTimerRef.current !== null) clearTimeout(refreshTimerRef.current);
      refreshTimerRef.current = setTimeout(() => {
        refreshTimerRef.current = null;
        void loadFleet(false);
      }, 400);
    };

    const offState = on('state', (event) => {
      const deviceId = event.device_id;
      if (!deviceId) return;
      // Stamp the patch before anything else: an in-flight fleet-state GET
      // that started before it must not overwrite this session's fields.
      stateVersionRef.current[deviceId] = (stateVersionRef.current[deviceId] ?? 0) + 1;
      const existing = devicesRef.current.find((d) => d.id === deviceId);
      if (!existing) {
        // A state frame can beat the initial fleet-state response (or refer to
        // a device added elsewhere): never drop it silently — schedule a
        // coalesced re-fetch. The load token keeps the newest snapshot.
        scheduleRefresh();
        return;
      }
      const { type: _eventType, ...rest } = event;
      void _eventType;
      const patch = rest as Partial<DeviceState>;
      const next = devicesRef.current.map((d) =>
        d.id !== deviceId
          ? d
          : {
              ...d,
              ...patch,
              id: d.id,
              name: d.name,
              // `host` / `username` in a session state frame are the LOGIN
              // session values ("" before the first connect, stale after an
              // inventory edit). The inventory record is canonical, so never
              // let an SSE `state` merge blank or overwrite them.
              host: d.host,
              username: d.username,
              // A connected session proves the host is reachable even if the
              // probe-cache `online` flag has not caught up yet.
              online: d.online || Boolean(event.connected),
              device_id: d.device_id ?? deviceId,
            }
      );
      syncDevices(next);
      // A state event saying "connected" proves any in-flight connect finished
      // (also covers a missed `job` event).
      if (event.connected) setDeviceConnecting(deviceId, false);
      // A connected→disconnected transition may be a link drop; re-fetch soon
      // so `online` reflects the lifeline probe. (Manual disconnect stays
      // online: the probe cache says reachable.)
      if (existing.connected && !event.connected) scheduleRefresh();
    });

    const offScope = on('scope', (event) => {
      // Ignore echoes while our own scope POSTs are in flight: the optimistic
      // state (and the cleaned ids from the response) is authoritative.
      if (pendingScopePostsRef.current > 0) return;
      const cur = scopeRef.current;
      const ids = dedupeIds(Array.isArray(event.ids) ? event.ids : []);
      if (sameIds(cur.ids, ids)) return;
      writeScope({ ids, restore: cur.restore }, true);
    });

    // The backend publishes `fleet` on inventory changes and when the online
    // probe cache flips (online ↔ offline), including after a failed connect.
    const offFleet = on('fleet', () => {
      void loadFleet(false);
    });

    // A connect job actually in flight (manual click, retry, or the automatic
    // lifeline) — the only thing that may show 连接中… for an online channel.
    const offJob = on('job', (event) => {
      if (event.kind !== 'connect' || !event.device_id) return;
      setDeviceConnecting(
        event.device_id,
        event.state === 'queued' || event.state === 'running'
      );
    });

    const offLog = on('log', (event: LogEvent) => {
      const item: FleetLogItem = {
        id: (logIdRef.current += 1),
        ts: event.ts,
        level: event.level,
        text: translateLogEvent(tRef.current, event),
        device_id: event.device_id,
      };
      setLogs((prev) => {
        const next = [...prev, item];
        return next.length > MAX_LOGS ? next.slice(next.length - MAX_LOGS) : next;
      });
    });

    const offSim = on('sim-progress', (event) => {
      const deviceId = event.device_id;
      if (!deviceId) return;
      const clientType = event.client_type;
      const running = Boolean(event.running);
      setSimByDevice((prev) => {
        const cur = prev[deviceId] ?? {};
        if (cur[clientType] === running) return prev;
        return { ...prev, [deviceId]: { ...cur, [clientType]: running } };
      });
    });

    const offVifs = on('vifs', (event) => {
      const deviceId = event.device_id;
      if (!deviceId) return;
      const count = Array.isArray(event.items) ? event.items.length : 0;
      setVifCounts((prev) => (prev[deviceId] === count ? prev : { ...prev, [deviceId]: count }));
    });

    const offWired = on('wired', (event) => {
      const deviceId = event.device_id;
      if (!deviceId) return;
      const count = Array.isArray(event.items) ? event.items.length : 0;
      setWiredCounts((prev) =>
        prev[deviceId] === count ? prev : { ...prev, [deviceId]: count }
      );
    });

    void loadFleet(true);

    return () => {
      offState();
      offScope();
      offFleet();
      offJob();
      offLog();
      offSim();
      offVifs();
      offWired();
      if (refreshTimerRef.current !== null) {
        clearTimeout(refreshTimerRef.current);
        refreshTimerRef.current = null;
      }
      stopEvents();
    };
  }, [loadFleet, syncDevices, writeScope]);

  // ── Slow online reconciliation poll (visible tab only) ──
  // Startup probe races and any missed `fleet` event are healed by a 12 s
  // re-fetch. Hidden tabs do not poll; becoming visible triggers one refresh.
  useEffect(() => {
    if (typeof document === 'undefined') return undefined;
    const POLL_MS = 12_000;
    const refreshIfVisible = () => {
      if (document.visibilityState === 'visible') void loadFleet(false);
    };
    const timer = setInterval(refreshIfVisible, POLL_MS);
    document.addEventListener('visibilitychange', refreshIfVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', refreshIfVisible);
    };
  }, [loadFleet]);

  const setLastSimConfig = useCallback((cfg: SimConfig | null) => {
    setLastSimConfigState(cfg);
    try {
      if (cfg) localStorage.setItem(SIM_CONFIG_STORAGE_KEY, JSON.stringify(cfg));
      else localStorage.removeItem(SIM_CONFIG_STORAGE_KEY);
    } catch {
      /* storage unavailable: the choice still applies for this session */
    }
  }, []);

  const setSimOutcomes = useCallback(
    (clientType: SimClientType, perDevice: Record<string, FanoutDeviceResult<FleetSimDeviceResult>>) => {
      setSimOutcomesState((prev) => ({ ...prev, [clientType]: perDevice }));
    },
    []
  );

  const clearLogs = useCallback(() => setLogs([]), []);

  // ── derived views ──
  const fleet = useMemo<FleetState>(
    () => ({ devices, scope: scope.ids, language }),
    [devices, scope.ids, language]
  );

  const device = useCallback((id: string) => devices.find((d) => d.id === id), [devices]);

  const scoped = useMemo<DeviceState[]>(() => {
    const byId = new Map(devices.map((d) => [d.id, d]));
    return scope.ids
      .map((id) => byId.get(id))
      .filter((d): d is DeviceState => Boolean(d));
  }, [devices, scope.ids]);

  const connectedIds = useMemo(
    () => devices.filter((d) => d.connected).map((d) => d.id),
    [devices]
  );

  const simRunning = useMemo<Record<string, boolean>>(() => {
    const out: Record<string, boolean> = {};
    for (const [id, byType] of Object.entries(simByDevice)) {
      out[id] = Boolean(byType.wired || byType.wireless);
    }
    return out;
  }, [simByDevice]);

  const clientCountsByType = useMemo<{
    wireless: Record<string, number>;
    wired: Record<string, number>;
  }>(() => {
    const wireless: Record<string, number> = {};
    const wired: Record<string, number> = {};
    for (const d of devices) {
      const fallback = Object.values(d.vif_indices ?? {}).reduce<number>(
        (n, indices) => n + (Array.isArray(indices) ? indices.length : 0),
        0
      );
      // `vif_indices` updates with every state event (e.g. right after a
      // create), while `vifs` events arrive on poll/delete; taking the larger
      // of the two avoids a stale lag in either direction.
      wireless[d.id] = Math.max(vifCounts[d.id] ?? 0, fallback);
      wired[d.id] = wiredCounts[d.id] ?? 0;
    }
    return { wireless, wired };
  }, [devices, vifCounts, wiredCounts]);

  const clientCounts = useMemo<Record<string, number>>(() => {
    const out: Record<string, number> = {};
    for (const d of devices) {
      out[d.id] =
        (clientCountsByType.wireless[d.id] ?? 0) + (clientCountsByType.wired[d.id] ?? 0);
    }
    return out;
  }, [devices, clientCountsByType]);

  const value = useMemo<FleetContextValue>(
    () => ({
      fleet,
      scope,
      toggle,
      solo,
      selectAll,
      selectOnline,
      device,
      scoped,
      connectedIds,
      refresh,
      lastSimConfig,
      setLastSimConfig,
      simOutcomes,
      setSimOutcomes,
      logs,
      clearLogs,
      simRunning,
      connecting,
      clientCounts,
      clientCountsByType,
      loading,
      error,
    }),
    [
      fleet,
      scope,
      toggle,
      solo,
      selectAll,
      selectOnline,
      device,
      scoped,
      connectedIds,
      refresh,
      lastSimConfig,
      setLastSimConfig,
      simOutcomes,
      setSimOutcomes,
      logs,
      clearLogs,
      simRunning,
      connecting,
      clientCounts,
      clientCountsByType,
      loading,
      error,
    ]
  );

  return <FleetContext.Provider value={value}>{children}</FleetContext.Provider>;
}

export function useFleet(): FleetContextValue {
  const ctx = useContext(FleetContext);
  if (!ctx) throw new Error('useFleet must be used inside <FleetProvider>');
  return ctx;
}

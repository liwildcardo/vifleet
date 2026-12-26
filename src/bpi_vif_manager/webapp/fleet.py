"""FleetManager — multi-router registry: sessions, scope, bounded fan-out, lifeline.

Each managed router gets one lazily-created :class:`DeviceSession`; this module
bridges the persistent inventory (:class:`DeviceStore`), mirrors the global
scope, runs bounded-concurrency fan-out jobs and drives the reconnect lifeline
(spec §5.4). Passwords are read from the store only when a connect job is
started and never reach logs, events, URLs or snapshots.
"""

from __future__ import annotations

import json
import math
import socket
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from bpi_vif_manager.ubus_client import UbusClient
from bpi_vif_manager.webapp import i18n
from bpi_vif_manager.webapp.devices import DeviceRecord, DeviceStore
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.jobs import Job, JobManager, UserError
from bpi_vif_manager.webapp.probes import ProbeTargets
from bpi_vif_manager.webapp.session import DeviceSession, SessionError
from bpi_vif_manager.wireless_manager import WirelessManager

if TYPE_CHECKING:
    from bpi_vif_manager.webapp.monitor import MonitorSampler, MonitorStore

ONLINE_TTL_S = 10.0
FANOUT_MAX_WORKERS = 4
PROBE_MAX_WORKERS = 4
LIFELINE_INTERVAL_S = 10.0
MAX_RECONNECT_ATTEMPTS = 5
RECONNECT_BACKOFF_S = (5.0, 10.0, 20.0, 40.0, 60.0)
# How long a removal waits for an in-flight connect job to settle before it
# refuses (record kept) rather than risk a late connect creating an orphan.
CONNECT_SETTLE_TIMEOUT_S = 15.0

MONITOR_CONFIG_KEY = "monitor_config"
DEFAULT_MONITOR_INTERVAL_S = 5.0
MIN_MONITOR_INTERVAL_S = 1.0


def _targets_dict(targets: ProbeTargets) -> dict[str, str]:
    return {
        "dut": targets.dut,
        "wan": targets.wan,
        "dns": targets.dns,
        "http_url": targets.http_url,
    }


def _normalize_targets(data: Any) -> dict[str, str]:
    """Return a complete ``ProbeTargets`` dict, falling back per field."""
    defaults = _targets_dict(ProbeTargets())
    if not isinstance(data, dict):
        return defaults
    out: dict[str, str] = {}
    for key, default in defaults.items():
        value = data.get(key, default)
        out[key] = value.strip() if isinstance(value, str) else default
    return out


def _coerce_interval(value: Any) -> float:
    """Best-effort interval normalization for persisted config (never raises)."""
    try:
        interval = float(value)
    except (TypeError, ValueError):
        return DEFAULT_MONITOR_INTERVAL_S
    if not math.isfinite(interval):
        return DEFAULT_MONITOR_INTERVAL_S
    return max(MIN_MONITOR_INTERVAL_S, interval)


def _parse_monitor_config(raw: str) -> dict | None:
    """Normalize a persisted ``monitor_config`` JSON blob; None when unusable."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {
        "interval_s": _coerce_interval(data.get("interval_s")),
        "targets": _normalize_targets(data.get("targets")),
    }


class FleetError(UserError):
    """Expected, user-facing fleet failure."""


class DeviceNotFound(FleetError):  # noqa: N818 - interface name fixed by the fleet plan
    """The requested device id is not in the persistent inventory."""


def _default_probe(host: str) -> bool:
    """Cheap liveness check: TCP port 22 accepts a connection within one second."""
    try:
        with socket.create_connection((host, 22), timeout=1.0):
            return True
    except OSError:
        return False


class FleetManager:
    def __init__(
        self,
        events: EventBus,
        jobs: JobManager,
        store: DeviceStore,
        *,
        probe: Callable[[str], bool] | None = None,
        session_factory: Callable[[str, EventBus, JobManager], DeviceSession] | None = None,
    ) -> None:
        self.events = events
        self.jobs = jobs
        self.store = store
        self.language: str = i18n.load_language()
        self._probe = probe or _default_probe
        self._session_factory = session_factory
        self._clock: Callable[[], float] = time.time
        self._lock = threading.RLock()
        self._sessions: dict[str, DeviceSession] = {}
        # Global scope mirror: defaults to every known device id, in list order.
        self._scope: list[str] = [rec.id for rec in store.list()]
        self._online_cache: dict[str, tuple[float, bool]] = {}
        self._ever_online: set[str] = set()
        self._ever_connected: set[str] = set()
        self._manual_off: set[str] = set()
        self._removing: set[str] = set()
        # Per-device reconnect state for the lifeline.
        self._reconnect_attempts: dict[str, int] = {}
        self._next_retry_at: dict[str, float] = {}
        self._connect_jobs: dict[str, Job] = {}
        self._lifeline_stop = threading.Event()
        self._lifeline_thread: threading.Thread | None = None
        self._monitor_store: MonitorStore | None = None
        self._sampler: MonitorSampler | None = None

    # ------------------------------------------------------------------
    # Registry
    # ------------------------------------------------------------------

    def records(self) -> list[DeviceRecord]:
        return self.store.list()

    def get(self, device_id: str) -> DeviceRecord:
        rec = self.store.get(device_id)
        if rec is None:
            raise DeviceNotFound(f"unknown device: {device_id}")
        return rec

    def session(self, device_id: str) -> DeviceSession:
        """Return the device's session, creating it lazily on first use."""
        self.get(device_id)  # unknown ids fail before anything is created
        with self._lock:
            existing = self._sessions.get(device_id)
            if existing is not None:
                return existing
            if self._session_factory is not None:
                session = self._session_factory(device_id, self.events, self.jobs)
            else:
                session = DeviceSession(self.events, self.jobs, device_id=device_id)
            self._sessions[device_id] = session
            report_store = self._monitor_store
        if report_store is not None:
            set_report_store = getattr(session, "set_report_store", None)
            if callable(set_report_store):
                set_report_store(report_store)
        # A session created after a language switch follows the fleet language.
        if hasattr(session, "set_language") and getattr(session, "language", None) != (
            self.language
        ):
            session.set_language(self.language)
        return session

    def _forget_device(self, device_id: str) -> None:
        """Drop every in-memory trace of a removed device (caller holds the lock)."""
        self._sessions.pop(device_id, None)
        self._online_cache.pop(device_id, None)
        self._ever_online.discard(device_id)
        self._ever_connected.discard(device_id)
        self._manual_off.discard(device_id)
        self._removing.discard(device_id)
        self._reconnect_attempts.pop(device_id, None)
        self._next_retry_at.pop(device_id, None)
        self._connect_jobs.pop(device_id, None)
        if device_id in self._scope:
            self._scope.remove(device_id)

    # ------------------------------------------------------------------
    # Online probe (10 s cache)
    # ------------------------------------------------------------------

    def online(self, device_id: str) -> bool:
        rec = self.get(device_id)
        with self._lock:
            cached = self._online_cache.get(device_id)
        if cached is not None and self._clock() - cached[0] < ONLINE_TTL_S:
            return cached[1]
        try:
            ok = bool(self._probe(rec.host))
        except Exception:  # noqa: BLE001 - a probe failure means "offline", never a crash
            ok = False
        with self._lock:
            self._online_cache[device_id] = (self._clock(), ok)
            if ok:
                self._ever_online.add(device_id)
        return ok

    def online_cached(self, device_id: str) -> bool:
        """Last probed online state (never probes; False until a probe ran)."""
        with self._lock:
            cached = self._online_cache.get(device_id)
        return bool(cached[1]) if cached is not None else False

    def refresh_online(self) -> None:
        """Probe every record with bounded concurrency (at most four sockets)."""
        records = self.records()
        if not records:
            return

        def check(rec: DeviceRecord) -> tuple[str, bool]:
            try:
                return rec.id, bool(self._probe(rec.host))
            except Exception:  # noqa: BLE001 - one bad probe must not fail the refresh
                return rec.id, False

        with ThreadPoolExecutor(max_workers=PROBE_MAX_WORKERS) as pool:
            results = list(pool.map(check, records))
        now = self._clock()
        changed = False
        with self._lock:
            for device_id, ok in results:
                previous = self._online_cache.get(device_id)
                previous_ok = bool(previous[1]) if previous is not None else False
                self._online_cache[device_id] = (now, ok)
                if ok:
                    self._ever_online.add(device_id)
                if previous_ok != ok:
                    changed = True
        if changed:
            # Liveness is part of the fleet snapshot the frontend holds. Publish
            # a fleet refresh whenever a flag flips so clients reconcile online
            # state without waiting for an unrelated inventory mutation.
            self.events.publish({"type": "fleet"})

    # ------------------------------------------------------------------
    # Snapshot / scope / language
    # ------------------------------------------------------------------

    def state_snapshot(self) -> dict:
        devices: list[dict] = []
        for rec in self.records():
            try:
                session = self.session(rec.id)
                # Never probe synchronously here: one offline device would cost
                # up to 1 s per state request. refresh_online() fills the cache.
                online = self.online_cached(rec.id)
            except DeviceNotFound:
                # Removed between records() and this row: drop it from the view.
                continue
            devices.append(
                {
                    **session.state_snapshot(),
                    "id": rec.id,
                    "name": rec.name,
                    "host": rec.host,
                    # Inventory credentials are canonical. The session's
                    # username is "" until _on_connected and keeps the old
                    # login name after an inventory edit, so let the record
                    # win (same as host/name above) — the Devices UI prefills
                    # Edit/Test and builds PATCH bodies from this row.
                    "username": rec.username,
                    "online": online,
                }
            )
        return {"devices": devices, "scope": self.scope(), "language": self.language}

    def set_scope(self, ids: list[str]) -> list[str]:
        valid = {rec.id for rec in self.records()}
        clean: list[str] = []
        for device_id in ids:
            if device_id in valid and device_id not in clean:
                clean.append(device_id)
        with self._lock:
            self._scope = clean
        self.events.publish({"type": "scope", "ids": list(clean)})
        return list(clean)

    def scope(self) -> list[str]:
        with self._lock:
            return list(self._scope)

    def set_language(self, lang: str) -> None:
        if lang not in ("en", "zh"):
            return
        self.language = lang
        i18n.save_language(lang)
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.set_language(lang)

    # ------------------------------------------------------------------
    # Device inventory actions
    # ------------------------------------------------------------------

    def add_device(self, host: str, username: str, password: str, name: str = "") -> DeviceRecord:
        rec = self.store.add(host, username, password, name)
        with self._lock:
            if rec.id not in self._scope:
                self._scope.append(rec.id)
        self.events.publish({"type": "fleet"})
        return rec

    def update_device(self, device_id: str, **changes: Any) -> DeviceRecord:
        self.get(device_id)  # unknown ids raise DeviceNotFound
        rec = self.store.update(device_id, **changes)
        with self._lock:
            # The host may have changed: the cached liveness result is stale.
            self._online_cache.pop(device_id, None)
        self.events.publish({"type": "fleet"})
        return rec

    # ------------------------------------------------------------------
    # Connection jobs
    # ------------------------------------------------------------------

    def test_connection(self, host: str, username: str, password: str) -> Job:
        """Probe SSH login + radios for a candidate device (not yet in the store)."""
        target = host.strip()

        def _run(_job: Job) -> dict:
            try:
                client = UbusClient(host=target)
                if not client.login(username, password):
                    raise SessionError(i18n.tr("auth_failed", self.language))
                radios = WirelessManager(client, username).get_radios()
            except SessionError:
                raise
            except Exception as e:  # noqa: BLE001 - transport/login failure: same old text
                raise SessionError(
                    i18n.tr("connection_failed", self.language, error=e)
                ) from e
            return {"radios": len(radios)}

        return self.jobs.submit("test_connection", _run)

    def connect_device(self, device_id: str) -> Job:
        rec = self.get(device_id)
        with self._lock:
            if device_id in self._removing:
                # A removal is waiting on an in-flight connect / cleaning up:
                # a new connect now could outlive the removal as an orphan.
                raise FleetError(i18n.tr("device_removing", self.language, id=device_id))
            self._manual_off.discard(device_id)  # an explicit connect re-enables the lifeline
        session = self.session(device_id)
        password = self.store.password_of(rec)
        job = session.connect(rec.host, rec.username, password)
        with self._lock:
            # Track every connect (manual or automatic) so the lifeline never
            # stacks a second attempt on an in-flight connect and can tell that
            # a finished job succeeded even if the device dropped again.
            self._connect_jobs[device_id] = job
        if session.manager is not None:
            # Synchronous test fakes (and a fast connect) already succeeded.
            self._note_connected(device_id)
        return job

    def disconnect_device(self, device_id: str) -> None:
        """User-initiated disconnect: the lifeline must not auto-reconnect it.

        Marks the device manual-off, cancels an in-flight connect (so a late
        success cannot attach a live session and "stays off" is immediate),
        then tears the session down through the normal ``disconnect()`` path
        when one exists. An explicit :meth:`connect_device` clears the mark.
        """
        self.get(device_id)
        with self._lock:
            if device_id in self._removing:
                # A removal owns the session and is about to clean it up: a
                # concurrent disconnect would clear the managers mid-cleanup.
                raise FleetError(
                    i18n.tr("device_removal_in_progress", self.language, id=device_id)
                )
            session = self._sessions.get(device_id)
            self._manual_off.add(device_id)
            if session is not None and session.manager is not None:
                self._ever_connected.add(device_id)  # it was connected before this
            connect_job = self._connect_jobs.get(device_id)
            # A manual disconnect ends the current reconnect cycle.
            self._reconnect_attempts.pop(device_id, None)
            self._next_retry_at.pop(device_id, None)
            # The connect job stays tracked (cancelled or already settled) so a
            # removal can wait for it to finish before deciding what to clean.
        if connect_job is not None and connect_job.state in ("queued", "running"):
            connect_job.cancel()
        if session is not None:
            session.disconnect()

    def _wait_for_connect_to_settle(self, device_id: str) -> Job | None:
        """Wait (bounded) for the device's connect job to leave queued/running.

        Returns the settled job (or ``None`` when no connect is tracked). Raises
        :class:`FleetError` when it is still running after
        ``CONNECT_SETTLE_TIMEOUT_S``: removing now could let the late success
        attach an untracked live session, so the record is kept instead.
        """
        deadline = time.monotonic() + CONNECT_SETTLE_TIMEOUT_S
        while True:
            with self._lock:
                job = self._connect_jobs.get(device_id)
            if job is None or job.state not in ("queued", "running"):
                return job
            if time.monotonic() >= deadline:
                raise FleetError(i18n.tr("device_connecting", self.language, id=device_id))
            time.sleep(0.02)

    def remove_device(self, device_id: str) -> Job:
        """Clean the device first, then delete its record (cleanup failure keeps it)."""
        self.get(device_id)
        with self._lock:
            if device_id in self._removing:
                # Reject a concurrent duplicate remove synchronously: one
                # removal at a time owns the cleanup/delete sequence.
                raise FleetError(
                    i18n.tr("device_removal_in_progress", self.language, id=device_id)
                )
            # Mark synchronously (before the job thread starts) so a connect,
            # disconnect or second remove arriving immediately already sees it.
            self._removing.add(device_id)

        def _run(_job: Job) -> dict:
            try:
                # A manual/lifeline connect may still be in flight. Wait for it
                # to settle (bounded) before deciding: a late success would
                # otherwise attach a live session (poller + simulations) the
                # fleet no longer tracks, leaving untracked residuals behind.
                settled = self._wait_for_connect_to_settle(device_id)
                with self._lock:
                    session = self._sessions.get(device_id)
                    ever_connected = device_id in self._ever_connected
                connect_succeeded = (
                    settled is not None and settled.state == "done" and not settled.cancelled
                )
                # Never connected → nothing on the device to clean: remove
                # directly. Connected before (even if currently disconnected) →
                # clean first; cleanup_for_removal raises not_connected while the
                # manager is gone, which keeps the record.
                if session is not None and (
                    session.manager is not None
                    or ever_connected
                    or connect_succeeded
                    or bool(getattr(session, "ever_connected", False))
                ):
                    session.cleanup_for_removal()
                self.store.remove(device_id)
                with self._lock:
                    self._forget_device(device_id)
                    scope = list(self._scope)
                self.events.publish({"type": "scope", "ids": scope})
                self.events.publish({"type": "fleet"})
                return {"removed": device_id}
            finally:
                with self._lock:
                    self._removing.discard(device_id)

        try:
            return self.jobs.submit("remove_device", _run, device_id=device_id)
        except Exception:
            with self._lock:
                self._removing.discard(device_id)
            raise

    # ------------------------------------------------------------------
    # Bounded fan-out
    # ------------------------------------------------------------------

    def fanout(
        self,
        kind: str,
        fn: Callable[[DeviceSession], Any],
        device_ids: list[str] | None = None,
    ) -> Job:
        """Run ``fn(session)`` for each target, at most four devices at a time.

        One device raising only marks that device's entry as ``error``; the job
        itself still finishes as ``done`` with ``done == total``.
        """
        if device_ids is None:
            ids = self.scope()
        else:
            ids = list(device_ids)
            for device_id in ids:
                self.get(device_id)  # explicit unknown ids are rejected up front
        ids = list(dict.fromkeys(ids))

        def _run(_job: Job) -> dict:
            def run_one(device_id: str) -> tuple[str, dict]:
                started_at = time.time()
                try:
                    result = fn(self.session(device_id))
                except Exception as e:  # noqa: BLE001 - partial failure is per device
                    return device_id, {
                        "state": "error",
                        "result": None,
                        "error": str(e) or e.__class__.__name__,
                        "code": getattr(e, "code", None),
                        "started_at": started_at,
                    }
                return device_id, {
                    "state": "done",
                    "result": result,
                    "error": None,
                    "started_at": started_at,
                }

            per_device: dict[str, dict] = {}
            with ThreadPoolExecutor(
                max_workers=FANOUT_MAX_WORKERS, thread_name_prefix="fleet-fanout"
            ) as pool:
                for device_id, entry in pool.map(run_one, ids):
                    per_device[device_id] = entry
            return {"done": len(per_device), "total": len(ids), "per_device": per_device}

        return self.jobs.submit(kind, _run)

    # ------------------------------------------------------------------
    # Lifeline (spec §5.4): reconnect dropped devices with exponential backoff
    # ------------------------------------------------------------------

    def _note_connected(self, device_id: str) -> None:
        with self._lock:
            self._ever_connected.add(device_id)
            self._ever_online.add(device_id)
            self._reconnect_attempts.pop(device_id, None)
            self._next_retry_at.pop(device_id, None)

    def lifeline_tick(self, now: float | None = None) -> None:
        """One lifeline cycle: refresh online state, then reconnect dropped devices.

        The refreshed probe is the source of truth for liveness:

        * a session whose ``manager`` is still set but whose probe says offline
          is treated as dropped — it goes through ``session.disconnect()`` and
          schedules a reconnect with the usual backoff;
        * a device manually disconnected via :meth:`disconnect_device` is never
          auto-reconnected until an explicit :meth:`connect_device`;
        * otherwise an online device with ``manager is None`` is eligible when
          it was online/connected before. After a failure the next attempt waits
          5 → 10 → 20 → 40 → 60 s; five consecutive failures stop automatic
          retries (manual connect still works). Manual/automatic success resets
          the counter and backoff.
        """
        now = self._clock() if now is None else float(now)
        self.refresh_online()
        if self._lifeline_stop.is_set():
            return  # shutting down: never start new connections
        for rec in self.records():
            device_id = rec.id
            with self._lock:
                session = self._sessions.get(device_id)
                last_job = self._connect_jobs.get(device_id)
                manual_off = device_id in self._manual_off
                removing = device_id in self._removing
            if session is None:
                continue  # sessions are lazy: only devices already in use reconnect
            if removing:
                continue  # a removal is in progress: never start a competing connect
            if manual_off:
                if session.manager is not None:
                    # An in-flight connect finished after the user disconnected:
                    # enforce the manual-off state instead of leaving it connected.
                    try:
                        session.disconnect()
                    except Exception:  # noqa: BLE001 - a stale manager must still be dropped
                        session.manager = None
                continue  # user disconnected it: never auto-reconnect
            if session.manager is not None:
                if self.online_cached(device_id):
                    self._note_connected(device_id)
                    continue
                # Probe says offline while the session still holds a manager:
                # the link dropped (pollers swallow transient errors, so the
                # manager alone is not proof of a live connection). Tear the
                # session down through the normal disconnect path and reconnect
                # with the usual 5 s first backoff.
                try:
                    session.disconnect()
                except Exception:  # noqa: BLE001 - a stale manager must still be dropped
                    session.manager = None
                with self._lock:
                    self._reconnect_attempts.pop(device_id, None)
                    self._next_retry_at[device_id] = now + RECONNECT_BACKOFF_S[0]
                    self._connect_jobs.pop(device_id, None)
                continue
            if last_job is not None:
                if last_job.state in ("queued", "running"):
                    continue  # connect still in flight: never stack attempts
                if last_job.state == "done" and not last_job.cancelled:
                    # The last connect succeeded at some point and the device
                    # dropped again since: a success resets the failure count.
                    self._note_connected(device_id)
            if not self.online_cached(device_id):
                continue
            with self._lock:
                attempts = self._reconnect_attempts.get(device_id, 0)
                due_at = self._next_retry_at.get(device_id, 0.0)
                eligible = (
                    device_id in self._ever_connected or device_id in self._ever_online
                )
            if not eligible or attempts >= MAX_RECONNECT_ATTEMPTS or now < due_at:
                continue
            if self._lifeline_stop.is_set():
                return
            try:
                self.connect_device(device_id)
            except Exception:  # noqa: BLE001 - e.g. password decrypt failed: count and back off
                with self._lock:
                    # Don't let an older "done" job look like a fresh success.
                    self._connect_jobs.pop(device_id, None)
            if session.manager is not None:
                continue  # connect_device already reset the counter via _note_connected
            with self._lock:
                attempts = self._reconnect_attempts.get(device_id, 0) + 1
                self._reconnect_attempts[device_id] = attempts
                index = min(attempts - 1, len(RECONNECT_BACKOFF_S) - 1)
                self._next_retry_at[device_id] = now + RECONNECT_BACKOFF_S[index]

    def start_lifeline(self) -> None:
        """Start the daemon thread that calls ``lifeline_tick`` every 10 s."""
        with self._lock:
            thread = self._lifeline_thread
            if thread is not None and thread.is_alive():
                return
            self._lifeline_stop.clear()
            thread = threading.Thread(
                target=self._lifeline_loop, name="fleet-lifeline", daemon=True
            )
            self._lifeline_thread = thread
            thread.start()

    def stop_lifeline(self) -> None:
        self._lifeline_stop.set()
        with self._lock:
            thread = self._lifeline_thread
            self._lifeline_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _lifeline_loop(self) -> None:
        while not self._lifeline_stop.is_set():
            try:
                self.lifeline_tick()
            except Exception:  # noqa: BLE001 - a lifeline tick must never kill the thread
                pass
            if self._lifeline_stop.wait(LIFELINE_INTERVAL_S):
                break

    # ------------------------------------------------------------------
    # Monitor: store/sampler wiring and persisted config
    # ------------------------------------------------------------------

    @property
    def monitor_store(self) -> MonitorStore | None:
        """The attached monitor SQLite store, or None for a bare fleet."""
        return self._monitor_store

    @property
    def sampler(self) -> MonitorSampler | None:
        """The attached background sampler, or None for a bare fleet."""
        return self._sampler

    def attach_monitor(self, store: MonitorStore, sampler: MonitorSampler) -> None:
        """Attach the monitor components and apply the persisted config to the sampler.

        Also wires the store as the event bus's ``log`` sink, so every log line
        emitted from this point on is persisted to the ``events`` table for
        exports that must survive a restart (the in-memory ring stays for SSE
        replay). EventBus ignores a failing sink, so a broken store can never
        break device work.
        """
        with self._lock:
            self._monitor_store = store
            self._sampler = sampler
            sessions = list(self._sessions.values())
        for session in sessions:
            set_report_store = getattr(session, "set_report_store", None)
            if callable(set_report_store):
                set_report_store(store)
        if store is None or sampler is None:
            return
        set_log_sink = getattr(self.events, "set_log_sink", None)
        if callable(set_log_sink):
            set_log_sink(store.insert_event)
        try:
            raw = store.get_meta(MONITOR_CONFIG_KEY, "")
        except Exception:  # noqa: BLE001 - a broken meta read must not block startup
            raw = ""
        config = _parse_monitor_config(raw)
        if config is None:
            return  # no (usable) saved config: keep the sampler's current settings
        sampler.interval_s = config["interval_s"]
        sampler.targets = ProbeTargets(**config["targets"])

    @property
    def monitor_config(self) -> dict:
        """Current monitor config: live sampler state, else persisted meta, else defaults."""
        sampler = self._sampler
        if sampler is not None:
            targets = getattr(sampler, "targets", None)
            if not isinstance(targets, ProbeTargets):
                targets = ProbeTargets()
            interval = _coerce_interval(getattr(sampler, "interval_s", DEFAULT_MONITOR_INTERVAL_S))
            return {"interval_s": interval, "targets": _targets_dict(targets)}
        store = self._monitor_store
        if store is not None:
            try:
                raw = store.get_meta(MONITOR_CONFIG_KEY, "")
            except Exception:  # noqa: BLE001 - a broken meta read falls back to defaults
                raw = ""
            config = _parse_monitor_config(raw)
            if config is not None:
                return config
        return {"interval_s": DEFAULT_MONITOR_INTERVAL_S, "targets": _targets_dict(ProbeTargets())}

    def set_monitor_config(self, interval_s: float, targets: ProbeTargets) -> dict:
        """Validate, persist and apply the monitor config.

        ``interval_s`` is clamped to at least 1 s. The JSON blob is written to
        the store meta key ``monitor_config``, the sampler attributes are
        updated and its run loop is woken so the new settings apply now.
        """
        try:
            interval = float(interval_s)
        except (TypeError, ValueError) as e:
            raise FleetError("interval_s must be a number") from e
        if not math.isfinite(interval):
            raise FleetError("interval_s must be a finite number")
        interval = max(MIN_MONITOR_INTERVAL_S, interval)
        target_dict = _normalize_targets(_targets_dict(targets))
        config = {"interval_s": interval, "targets": target_dict}
        with self._lock:
            store = self._monitor_store
            sampler = self._sampler
        if store is None:
            raise FleetError("monitor is not available")
        store.set_meta(MONITOR_CONFIG_KEY, json.dumps(config, ensure_ascii=False))
        if sampler is not None:
            sampler.interval_s = interval
            sampler.targets = ProbeTargets(**target_dict)
            wake = getattr(sampler, "wake", None)
            if callable(wake):
                wake()
        return config

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def has_active_or_pending_simulation(self) -> bool:
        """True when any existing session has active or retiring simulations."""
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            checker = getattr(session, "has_active_or_pending_simulation", None)
            if callable(checker):
                try:
                    if checker():
                        return True
                except Exception:  # noqa: BLE001 - unknown activity blocks automatic cleanup
                    return True
                continue
            simulations = getattr(session, "simulations", {}) or {}
            retired = getattr(session, "_retired_simulations", set()) or set()
            if any(
                bool(getattr(sim, "active", getattr(sim, "running", False)))
                for sim in list(simulations.values()) + list(retired)
            ):
                return True
        return False

    def shutdown_all(self) -> None:
        """Stop monitor sampling + the lifeline, then clean up every existing session."""
        sampler = self._sampler
        if sampler is not None:
            try:
                sampler.stop()
            except Exception:  # noqa: BLE001 - best-effort: one failure must not block exit
                pass
        self.stop_lifeline()
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            try:
                session.shutdown()
            except Exception:  # noqa: BLE001 - best-effort: one device must not block exit
                pass

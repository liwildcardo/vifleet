"""Business simulation runner: per-client rate-limited large-file download.

Orchestration mirrors the design doc: ONE SSH dispatcher command launches
the selected clients' curls concurrently (each bound to its own IP, rate
limited, body discarded); a 2 s poll loop reads interface counters and exit
codes in a single SSH call and publishes ``sim-progress`` events. At most
``MAX_CONCURRENT`` downloads run at once; the rest queue and fill free
slots on later ticks.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from bpi_vif_manager.simulation import (
    POLL_SEP,
    DownloadTarget,
    build_continuous_start_command,
    build_poll_command,
    build_start_command,
    build_stop_command,
    normalize_download_urls,
    parse_cycle_summaries,
    parse_rx_bytes,
    parse_statuses,
    rate_limit_arg,
)
from bpi_vif_manager.ssh_utils import ssh_exec
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.report_model import (
    BusinessAttempt,
    normalize_target_host,
)

logger = logging.getLogger(__name__)

MAX_CONCURRENT = 200
_STATUS_PATH = "/tmp/bpi-sim-status"
_PID_PATH = "/tmp/bpi-sim-pids"
_POLL_INTERVAL_S = 2.0
_STALL_WARN_S = 300.0

_TERMINAL = ("success", "failed", "stopped")
_UNSET = object()


class SimulationBusyError(Exception):
    """A simulation is already running."""


class SimulationToolError(Exception):
    """The device has no usable download tool (curl)."""


class SimulationSshError(Exception):
    """SSH transport itself failed (ssh exits 255) — not a missing tool."""


class SimulationCapacityError(Exception):
    """A continuous start would exceed the per-client-type concurrency limit."""

    def __init__(self, limit: int, eligible: int, running: int) -> None:
        self.limit = limit
        self.eligible = eligible
        self.running = running
        super().__init__(
            f"continuous simulation limit is {limit} eligible clients per client type; "
            f"requested {eligible}, already running {running}"
        )


class SimulationStartCancelledError(Exception):
    """A pending start was cancelled before it could leave a device-side worker."""


class _StartRequest:
    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.finished = threading.Event()


class SimulationSession:
    def __init__(
        self,
        host: str,
        username: str,
        events: EventBus,
        poll_interval: float = _POLL_INTERVAL_S,
        log=None,
        status_path: str = _STATUS_PATH,
        pid_path: str = _PID_PATH,
        client_type: str = "wired",
        device_id: str = "",
        report_sink: Callable[[Sequence[BusinessAttempt]], None] | None = None,
        resolve_mount: Callable[[int, str, float], str | None] | None = None,
    ) -> None:
        self.host = host
        self.username = username
        self.events = events
        self.device_id = device_id
        self._log = log
        self._poll_interval = poll_interval
        self._status_path = status_path
        self._pid_path = pid_path
        self._client_type = client_type
        self._report_sink = report_sink
        self._resolve_mount = resolve_mount
        self._lock = threading.RLock()
        self._request_lock = threading.Lock()
        self._pending_start_requests: set[_StartRequest] = set()
        self._active_start_request: _StartRequest | None = None
        self._external_cancel_event: threading.Event | None = None
        self._rows: dict[int, dict[str, Any]] = {}
        self._queue: list[DownloadTarget] = []
        self._url = ""
        self._urls: tuple[str, ...] = ()
        self._continuous = False
        self._rate_arg = ""
        self._prev_raw: dict[int, int] = {}
        self._baseline: dict[int, int] = {}
        self._last_progress: dict[int, tuple[float, int]] = {}
        self._stalled: set[int] = set()
        self._prev_t: float | None = None
        self._running = False
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._wall_clock: Callable[[], float] = time.time
        self._run_id = ""
        self._attempts: dict[int, dict[str, Any]] = {}
        self._rate_mbps: float | None = None
        self._target_host = ""
        self._activity_depth = 0
        self._start_cancelled = False
        self._activity_idle = threading.Event()
        self._activity_idle.set()
        self._run_generation = 0

    @property
    def running(self) -> bool:
        return self._running

    @property
    def client_type(self) -> str:
        return self._client_type

    @property
    def active(self) -> bool:
        """True while running or while a start/stop operation owns the session."""
        # Activity must remain observable while start/stop holds the state lock
        # during remote I/O. Both values are atomic scalar snapshots in CPython.
        with self._request_lock:
            pending = bool(self._pending_start_requests)
        return self._running or self._activity_depth > 0 or pending

    def rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in sorted(self._rows.values(), key=lambda r: r["index"])]

    def remove_row(self, index: int) -> bool:
        """Drop one finished row from the progress table (feedback: the user
        must be able to delete entries). Running/queued rows are refused —
        their download still occupies a concurrency slot and its exit code
        must land somewhere."""
        with self._lock:
            row = self._rows.get(index)
            if row is None or row["state"] not in _TERMINAL:
                return False
            del self._rows[index]
            self._prev_raw.pop(index, None)
            self._baseline.pop(index, None)
            self._last_progress.pop(index, None)
            self._stalled.discard(index)
            self._attempts.pop(index, None)
            self._publish()
            return True

    def _update_attempt(
        self,
        index: int,
        *,
        observed_at: float,
        status: Any = _UNSET,
        started_at: Any = _UNSET,
        finished_at: Any = _UNSET,
        exit_code: Any = _UNSET,
        rx_bytes_delta: Any = _UNSET,
    ) -> None:
        state = self._attempts.get(index)
        if state is None:
            return
        state["observed_at"] = observed_at
        for name, value in (
            ("status", status),
            ("started_at", started_at),
            ("finished_at", finished_at),
            ("exit_code", exit_code),
            ("rx_bytes_delta", rx_bytes_delta),
        ):
            if value is not _UNSET:
                state[name] = value

    def _persist_attempts(self, indices: Sequence[int] | None = None) -> None:
        if self._report_sink is None:
            return
        selected = list(self._attempts) if indices is None else list(indices)
        attempts = [
            BusinessAttempt(**self._attempts[index])
            for index in selected
            if index in self._attempts
        ]
        if not attempts:
            return
        try:
            self._report_sink(attempts)
        except Exception as error:  # noqa: BLE001 - history cannot change live download semantics
            logger.warning("could not persist simulation history: %s", error)
            self._emit("WARN", "report_store_failed", error=error)

    def start(
        self,
        targets: list[DownloadTarget],
        url: str | Sequence[str],
        rate_mbps: float,
        *,
        urls: Sequence[str] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        request = _StartRequest()
        with self._request_lock:
            self._pending_start_requests.add(request)
        try:
            return self._start_request(
                request, targets, url, rate_mbps, urls=urls, cancel_event=cancel_event
            )
        finally:
            with self._request_lock:
                self._pending_start_requests.discard(request)
            request.finished.set()

    def _start_request(
        self,
        request: _StartRequest,
        targets: list[DownloadTarget],
        url: str | Sequence[str],
        rate_mbps: float,
        *,
        urls: Sequence[str] | None,
        cancel_event: threading.Event | None,
    ) -> dict[str, Any]:
        with self._lock:
            if (
                self._running
                or self._activity_depth > 0
                or (self._thread is not None and self._thread.is_alive())
            ):
                raise SimulationBusyError("a simulation is already running")
            self._activity_depth += 1
            self._activity_idle.clear()
            self._active_start_request = request
            self._external_cancel_event = cancel_event
            self._start_cancelled = False
        try:
            return self._start(targets, url, rate_mbps, urls=urls)
        finally:
            with self._lock:
                self._active_start_request = None
                self._external_cancel_event = None
                self._activity_depth -= 1
                if self._activity_depth == 0:
                    self._activity_idle.set()

    def _start(
        self,
        targets: list[DownloadTarget],
        url: str | Sequence[str],
        rate_mbps: float,
        *,
        urls: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        self._raise_if_start_cancelled()
        if urls is not None:
            download_urls = normalize_download_urls(urls)
            continuous = True
        elif isinstance(url, str):
            download_urls = ()
            continuous = False
        else:
            download_urls = normalize_download_urls(url)
            continuous = True
        with self._lock:
            if self._running:
                raise SimulationBusyError("a simulation is already running")
            skipped = sum(1 for t in targets if not t.ip)
            queue = [t for t in targets if t.ip]
            if not queue:
                self._rows = {}
                self._attempts = {}
                self._urls = download_urls
                self._continuous = continuous
                self._publish()
                return {"started": 0, "queued": 0, "skipped": skipped}
            if continuous and len(queue) > MAX_CONCURRENT:
                raise SimulationCapacityError(MAX_CONCURRENT, len(queue), 0)
            self._raise_if_start_cancelled()
            probe = ssh_exec(self.host, self.username, "command -v curl", timeout=10)
            if probe.returncode == 255:
                # ssh's own failure code: transport/auth, nothing ran remotely.
                raise SimulationSshError(probe.stderr.strip() or "ssh unreachable")
            if probe.returncode != 0:
                raise SimulationToolError("curl not found on device")
            self._raise_if_start_cancelled()
            self._url = url if isinstance(url, str) else ""
            self._urls = download_urls
            self._continuous = continuous
            self._rate_arg = rate_limit_arg(rate_mbps)
            queued_at = float(self._wall_clock())
            try:
                rate_value = float(rate_mbps)
                if not math.isfinite(rate_value):
                    rate_value = None
            except (TypeError, ValueError):
                rate_value = None
            self._rate_mbps = rate_value
            if continuous:
                hosts = {urlsplit(item).hostname or "" for item in download_urls}
                hosts.discard("")
                self._target_host = next(iter(hosts)) if len(hosts) == 1 else ""
            else:
                self._target_host = normalize_target_host(url)
            self._run_id = uuid4().hex
            self._rows = {}
            for t in queue:
                row: dict[str, Any] = {
                    "index": t.index,
                    "iface": t.iface,
                    "mac": t.mac,
                    "ip": t.ip,
                    "state": "queued",
                    "bytes": 0,
                    "speed_bps": 0,
                }
                if continuous:
                    row.update(
                        completed_downloads=0,
                        failed_downloads=0,
                        current_file="",
                        last_exit_code=None,
                    )
                self._rows[t.index] = row
            self._attempts = {}
            for target in queue:
                mount_id = None
                if self._resolve_mount is not None:
                    try:
                        mount_id = self._resolve_mount(target.index, self._client_type, queued_at)
                    except Exception as error:  # noqa: BLE001 - unresolved history is still usable
                        self._emit("WARN", "report_store_failed", error=error)
                self._attempts[target.index] = {
                    "attempt_id": uuid4().hex,
                    "run_id": self._run_id,
                    "device_id": self.device_id,
                    "client_type": self._client_type,
                    "index": target.index,
                    "mac": target.mac,
                    "mount_id": mount_id,
                    "business_type": "download",
                    "target_host": self._target_host,
                    "rate_mbps": self._rate_mbps,
                    "queued_at": queued_at,
                    "started_at": None,
                    "finished_at": None,
                    "observed_at": queued_at,
                    "status": "queued",
                    "exit_code": None,
                    "rx_bytes_delta": None,
                }
            self._persist_attempts([target.index for target in queue])
            self._queue = list(queue)
            self._prev_raw = {}
            self._baseline = self._take_counters()  # per-run byte baseline
            self._last_progress = {}
            self._stalled = set()
            self._prev_t = None
            first = self._take_next(MAX_CONCURRENT, observed_at=queued_at)
            try:
                self._launch(first, reset=True)
            except Exception:
                failed_at = float(self._wall_clock())
                for t in first:
                    self._rows[t.index]["state"] = "failed"
                    self._update_attempt(
                        t.index,
                        observed_at=failed_at,
                        status="failed",
                        finished_at=failed_at,
                    )
                self._persist_attempts([t.index for t in first])
                self._publish()
                raise
            launched_at = float(self._wall_clock())
            for t in first:
                self._update_attempt(
                    t.index,
                    observed_at=launched_at,
                    status="running",
                )
            self._persist_attempts([t.index for t in first])
            with self._lock:
                self._running = True
            cancelled_after_launch = self._is_start_cancelled()
            if cancelled_after_launch:
                raise SimulationStartCancelledError("download start cancelled after launch")
            with self._lock:
                self._run_generation += 1
                generation = self._run_generation
            self._thread = threading.Thread(target=self._loop, args=(generation,), daemon=True)
            self._thread.start()
            self._publish()
            return {"started": len(first), "queued": len(self._queue), "skipped": skipped}

    def stop(self) -> dict[str, Any]:
        self._start_cancelled = True
        with self._request_lock:
            pending = list(self._pending_start_requests)
        for request in pending:
            request.cancelled.set()
        for request in pending:
            request.finished.wait()
        while True:
            with self._lock:
                active = self._activity_depth > 0
                if not self._running and not active:
                    return {"stopped": 0}
                if self._running:
                    self._activity_depth += 1
                    break
                idle = self._activity_idle
            idle.wait()
        try:
            return self._stop()
        finally:
            with self._lock:
                self._activity_depth -= 1

    def cancel_start(self) -> None:
        """Cancel an admitted start without waiting on its remote operation."""
        self._start_cancelled = True
        with self._request_lock:
            pending = list(self._pending_start_requests)
        for request in pending:
            request.cancelled.set()

    def _raise_if_start_cancelled(self) -> None:
        if self._is_start_cancelled():
            raise SimulationStartCancelledError("download start cancelled")

    def _is_start_cancelled(self) -> bool:
        if self._start_cancelled:
            return True
        request = self._active_start_request
        if request is not None and request.cancelled.is_set():
            return True
        event = self._external_cancel_event
        return bool(event is not None and event.is_set())

    def _stop(self) -> dict[str, Any]:
        with self._lock:
            if not self._running:
                return {"stopped": 0}
            old_thread = self._thread
            try:
                result = ssh_exec(
                    self.host,
                    self.username,
                    build_stop_command(self._pid_path),
                    timeout=10,
                )
                exit_code = getattr(result, "returncode", 0)
                if exit_code not in (None, 0):
                    raise SimulationSshError(f"download stop was not confirmed (exit {exit_code})")
            except SimulationSshError:
                raise
            except Exception as error:
                raise SimulationSshError(f"download stop was not confirmed: {error}") from error
            stopped = 0
            stopped_at = float(self._wall_clock())
            for row in self._rows.values():
                if row["state"] in ("queued", "running"):
                    row["state"] = "stopped"
                    self._update_attempt(
                        row["index"],
                        observed_at=stopped_at,
                        status="stopped",
                        finished_at=stopped_at,
                        rx_bytes_delta=int(row["bytes"]),
                    )
                    stopped += 1
            self._persist_attempts()
            self._queue = []
            self._run_generation += 1
            self._running = False
            self._thread = None
            self._wake.set()
            self._publish()
        if old_thread is not None and old_thread is not threading.current_thread():
            old_thread.join(timeout=15)
            if old_thread.is_alive():
                raise SimulationSshError("previous simulation poller did not stop")
        return {"stopped": stopped}

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _take_next(self, n: int, observed_at: float | None = None) -> list[DownloadTarget]:
        chunk = self._queue[:n]
        self._queue = self._queue[n:]
        at = float(self._wall_clock()) if observed_at is None else float(observed_at)
        for t in chunk:
            self._rows[t.index]["state"] = "running"
            self._update_attempt(t.index, observed_at=at, status="running", started_at=at)
        self._persist_attempts([t.index for t in chunk])
        return chunk

    def _launch(self, chunk: list[DownloadTarget], reset: bool) -> None:
        if not chunk:
            return
        if self._continuous:
            cmd = build_continuous_start_command(
                chunk,
                self._urls,
                self._rate_arg,
                self._status_path,
                self._pid_path,
                reset=reset,
                run_id=self._run_id,
            )
        else:
            cmd = build_start_command(
                chunk, self._url, self._rate_arg, self._status_path, self._pid_path, reset=reset
            )
        result = ssh_exec(self.host, self.username, "sh -s", timeout=15, script=cmd + "\n")
        exit_code = getattr(result, "returncode", 0)
        if exit_code not in (None, 0):
            raise RuntimeError(f"download launch failed (exit {exit_code})")
        return result

    def _take_counters(self) -> dict[int, int]:
        """Per-run rx counter baseline keyed by client index ({} on failure)."""
        ifaces = {r["index"]: r["iface"] for r in self._rows.values()}
        if not ifaces:
            return {}
        try:
            out = (
                ssh_exec(
                    self.host,
                    self.username,
                    build_poll_command(self._status_path, sorted(set(ifaces.values()))),
                    timeout=10,
                ).stdout
                or ""
            )
        except Exception:  # noqa: BLE001 - no baseline: fall back to first sight
            return {}
        rx = parse_rx_bytes(out.partition(POLL_SEP)[0], sorted(set(ifaces.values())))
        return {idx: rx.get(iface, 0) for idx, iface in ifaces.items()}

    def _emit(self, level: str, key: str, **params) -> None:
        if self._log is not None:
            try:
                self._log(level, key, **params)
            except Exception:  # noqa: BLE001 - logging must never kill the runner
                pass

    def _tick(self, now: float | None = None, generation: int | None = None) -> None:
        supplied_now = now
        now = time.monotonic() if supplied_now is None else supplied_now
        observed_at = float(self._wall_clock()) if supplied_now is None else float(supplied_now)
        with self._lock:
            if not self._running:
                return
            if generation is not None and generation != self._run_generation:
                return
            ifaces = sorted({r["iface"] for r in self._rows.values()})
            try:
                out = (
                    ssh_exec(
                        self.host,
                        self.username,
                        build_poll_command(self._status_path, ifaces),
                        timeout=10,
                    ).stdout
                    or ""
                )
            except Exception:  # noqa: BLE001 - transient read failure: skip cycle
                return
            rx_text, _, status_text = out.partition(POLL_SEP)
            rx = parse_rx_bytes(rx_text, ifaces)
            codes = parse_statuses(status_text)
            summaries = (
                parse_cycle_summaries(status_text, run_id=self._run_id) if self._continuous else {}
            )
            elapsed = max(now - (self._prev_t if self._prev_t is not None else now), 1e-6)
            for row in self._rows.values():
                if row["state"] != "running":
                    continue
                raw = rx.get(row["iface"], self._prev_raw.get(row["index"], 0))
                base = self._baseline.setdefault(row["index"], raw)
                if raw < base:  # counter reset (device reboot): re-baseline
                    self._baseline[row["index"]] = raw
                    base = raw
                row["bytes"] = max(0, raw - base)
                if row["index"] in self._prev_raw:
                    delta = raw - self._prev_raw[row["index"]]
                    row["speed_bps"] = max(0, int(delta / elapsed))
                else:
                    row["speed_bps"] = 0
                self._prev_raw[row["index"]] = raw
                # Stall detection: no progress and no exit code for too long.
                progress = self._last_progress.get(row["index"])
                if progress is not None and progress[1] != raw:
                    self._last_progress[row["index"]] = (now, raw)
                elif progress is None:
                    self._last_progress[row["index"]] = (now, raw)
                elif row["index"] not in self._stalled and now - progress[0] > _STALL_WARN_S:
                    self._stalled.add(row["index"])
                    self._emit("WARN", "sim_stall", index=row["index"])
                if self._continuous:
                    summary = summaries.get(row["index"])
                    if summary is not None:
                        row["completed_downloads"] = summary.successes
                        row["failed_downloads"] = summary.failures
                        row["last_exit_code"] = (
                            summary.last_exit_code if summary.last_exit_code >= 0 else None
                        )
                        if 1 <= summary.current_url_index <= len(self._urls):
                            row["current_file"] = _download_filename(
                                self._urls[summary.current_url_index - 1]
                            )
                    self._update_attempt(
                        row["index"],
                        observed_at=observed_at,
                        status="running",
                        exit_code=None,
                        rx_bytes_delta=int(row["bytes"]),
                    )
                elif row["index"] in codes:
                    exit_code = int(codes[row["index"]])
                    row["state"] = "success" if exit_code == 0 else "failed"
                    self._update_attempt(
                        row["index"],
                        observed_at=observed_at,
                        status=row["state"],
                        finished_at=observed_at,
                        exit_code=exit_code,
                        rx_bytes_delta=int(row["bytes"]),
                    )
                else:
                    self._update_attempt(
                        row["index"],
                        observed_at=observed_at,
                        status="running",
                        rx_bytes_delta=int(row["bytes"]),
                    )
            free = MAX_CONCURRENT - sum(1 for r in self._rows.values() if r["state"] == "running")
            if not self._continuous and self._queue and free > 0:
                chunk = self._take_next(free, observed_at=observed_at)
                try:
                    self._launch(chunk, reset=False)
                except Exception as e:  # noqa: BLE001 - keep the poll thread alive
                    for t in chunk:
                        self._rows[t.index]["state"] = "failed"
                        self._update_attempt(
                            t.index,
                            observed_at=observed_at,
                            status="failed",
                            finished_at=observed_at,
                        )
                    self._emit("ERROR", "sim_launch_failed", error=e)
                else:
                    launched_at = (
                        observed_at if supplied_now is not None else float(self._wall_clock())
                    )
                    for t in chunk:
                        self._update_attempt(
                            t.index,
                            observed_at=launched_at,
                            status="running",
                        )
                self._persist_attempts([t.index for t in chunk])
            self._prev_t = now
            if (
                not self._continuous
                and self._rows
                and all(r["state"] in _TERMINAL for r in self._rows.values())
            ):
                self._running = False
                self._wake.set()
                ok = sum(1 for r in self._rows.values() if r["state"] == "success")
                fail = sum(1 for r in self._rows.values() if r["state"] == "failed")
                self._emit("INFO", "sim_finished", ok=ok, fail=fail)
            self._persist_attempts()
            self._publish()

    def _loop(self, generation: int) -> None:
        while self._running and generation == self._run_generation:
            self._wake.wait(self._poll_interval)
            self._wake.clear()
            if not self._running or generation != self._run_generation:
                break
            try:
                self._tick(generation=generation)
            except Exception as e:  # noqa: BLE001 - never let the poll thread die
                self._emit("ERROR", "sim_poll_error", error=e)

    def _publish(self) -> None:
        self.events.publish(
            {
                "type": "sim-progress",
                "device_id": self.device_id,
                "client_type": self._client_type,
                "running": self._running,
                "rows": self.rows(),
            }
        )


def _download_filename(url: str) -> str:
    parsed = urlsplit(url)
    filename = unquote(parsed.path).rsplit("/", 1)[-1]
    return filename or parsed.hostname or "download"

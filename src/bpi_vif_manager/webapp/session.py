"""DeviceSession — the device session state machine.

Locks, hardware limits, discovery-on-connect, poll enrichment, LAN-IP change
window semantics and exit cleanup all follow the documented behavior of the
tool. Device access uses the shared Qt-free core modules unchanged.
"""

from __future__ import annotations

import ipaddress
import math
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from bpi_vif_manager.capture.capture_manager import CaptureManager
from bpi_vif_manager.lan_ip import validate_lan_ip
from bpi_vif_manager.models import VifConfig, VifStatus
from bpi_vif_manager.simulation import DownloadTarget, normalize_download_urls
from bpi_vif_manager.sta_compat import StaProfileError
from bpi_vif_manager.ubus_client import UbusClient
from bpi_vif_manager.webapp import i18n, localfs, ops
from bpi_vif_manager.webapp.credentials import validate_wireless_credentials
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.jobs import Job, JobCancelledError, JobManager, UserError
from bpi_vif_manager.webapp.monitor import MonitorStore
from bpi_vif_manager.webapp.report_model import ClientIdentity, normalize_mac
from bpi_vif_manager.webapp.simulation import (
    MAX_CONCURRENT,
    SimulationBusyError,
    SimulationCapacityError,
    SimulationSession,
    SimulationSshError,
    SimulationStartCancelledError,
    SimulationToolError,
)
from bpi_vif_manager.wired_manager import WiredManager
from bpi_vif_manager.wireless_manager import WirelessManager


class SessionError(UserError):
    """Operation failure carrying a ready-to-display (translated) message."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


MIN_POLL_INTERVAL_S = 1.0
MAX_POLL_INTERVAL_S = 3600.0


def _coerce_poll_interval(seconds: float) -> float:
    """Clamp a client-supplied poll interval to a finite, waitable range.

    ``1e309`` parses to ``inf``: storing that in the session state poisons
    JSON serialisation and makes ``Event.wait(inf)`` raise ``OverflowError``
    in the poller thread. Non-finite / out-of-range input is clamped instead.
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return MIN_POLL_INTERVAL_S
    if not math.isfinite(value):
        return MAX_POLL_INTERVAL_S if value > 0 else MIN_POLL_INTERVAL_S
    return min(max(MIN_POLL_INTERVAL_S, value), MAX_POLL_INTERVAL_S)


def capture_filename(device_id: str, band: str, ts: str) -> str:
    """Build a device-tagged capture filename.

    The first six characters of the device id tag the file so two devices
    capturing in the same second never collide and every file is traceable.
    """
    return f"capture_{device_id[:6]}_{band}_{ts}.pcap"


class _CaptureStartReservation:
    """Cancellation token identifying one per-device capture startup."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.finished = threading.Event()
        self.draining = False
        self.pending_runs: set[Any] = set()


class _SimulationStartReservation:
    """Admission and cancellation token for one simulation start request."""

    def __init__(self, client_type: str) -> None:
        self.client_type = client_type
        self.cancelled = threading.Event()
        self.finished = threading.Event()


class _VifPoller(threading.Thread):
    """Port of StatusPollWorker + MainWindow._on_poll_statuses enrichment."""

    def __init__(self, session: DeviceSession, indices: list[int]) -> None:
        super().__init__(daemon=True)
        self._session = session
        self._indices = list(indices)
        self._running = True
        self.interval_s: float = 10.0
        self._wake = threading.Event()

    def set_interval(self, seconds: float) -> None:
        self.interval_s = _coerce_poll_interval(seconds)

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        while self._running:
            self._wake.clear()
            try:
                self._session.poll_vif_statuses(self._indices)
            except Exception:  # noqa: BLE001 - transient read failure: skip cycle
                pass
            self._wake.wait(self.interval_s)


class _WiredPoller(threading.Thread):
    """Port of WiredPollWorker."""

    def __init__(self, session: DeviceSession) -> None:
        super().__init__(daemon=True)
        self._session = session
        self._running = True
        self.interval_s: float = 10.0
        self._wake = threading.Event()

    def set_interval(self, seconds: float) -> None:
        self.interval_s = _coerce_poll_interval(seconds)

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        while self._running:
            self._wake.clear()
            manager = self._session.wired_manager
            if manager is not None:
                with self._session._lock:
                    generation = self._session._disconnect_generation
                    report_generation = self._session._report_generation
                try:
                    statuses = manager.get_client_statuses()
                except Exception:  # noqa: BLE001
                    statuses = None  # transient read failure: no update this cycle
                # The tick may have started before disconnect() cleared the
                # manager and published []; never let that late read resurrect
                # wired rows on a disconnected device (nor publish after stop).
                if (
                    statuses is not None
                    and self._running
                    and self._session.wired_manager is manager
                ):
                    self._session.publish_wired_statuses(
                        statuses,
                        owner=manager,
                        generation=generation,
                        report_generation=report_generation,
                    )
            self._wake.wait(self.interval_s)


class DeviceSession:
    def __init__(self, events: EventBus, jobs: JobManager, device_id: str = "") -> None:
        self.events = events
        self.jobs = jobs
        self.device_id = device_id
        self._lock = threading.RLock()
        self.language = i18n.load_language()
        self.last_host = i18n.load_last_host()

        self.manager: WirelessManager | None = None
        self._last_wireless_manager: WirelessManager | None = None
        self._vif_create_lock = threading.RLock()
        self._wired_mutation_lock = threading.Lock()
        self.wired_manager: WiredManager | None = None
        self._last_wired_manager: WiredManager | None = None
        self._pending_wired_manager: WiredManager | None = None
        self._wired_connection_generation: int | None = None
        self.host = ""
        self.username = ""
        self._password = ""
        self.radios: list = []
        self.max_stas = 19
        self.vif_indices: dict[str, list[int]] = {}
        self.next_vif_index = 0

        self.vif_op_in_progress = False
        self.wired_op_in_progress = False
        self._lan_ip_active = False
        self._lan_ip_job: Job | None = None
        self._lan_ip_owner: object | None = None
        self._pending_lan_ip = ""
        self._has_fan = False

        self.vif_interval_s = 10.0
        self.wired_interval_s = 10.0
        self._poller: _VifPoller | None = None
        self._wired_poller: _WiredPoller | None = None

        self.captures: dict[str, ops.CaptureRun] = {}
        self._capture_start_reservation: _CaptureStartReservation | None = None
        self.simulations: dict[str, SimulationSession] = {}
        self._retired_simulations: list[SimulationSession] = []
        self._simulation_start_reservations: set[_SimulationStartReservation] = set()
        self._simulation_stop_errors: dict[str, str] = {}
        self._vif_statuses: list[dict] = []
        self._wired_statuses: list[dict] = []
        self._report_store: MonitorStore | None = None
        self._report_mounts: dict[tuple[str, int], tuple[str, str]] = {}
        self._report_generation = 0
        self._report_observation_owner = uuid4().hex
        self._report_observation_counter = 0
        self._report_clock: Callable[[], float] = time.time
        self._policy_binding_snapshot: dict[int, tuple[str, str]] | None = None
        self._policy_route_lock = threading.Lock()
        self._shutdown_done = False
        self._cleanup_completed = False
        self._removal_in_progress = False
        self._removal_done = False
        self._ever_connected = False
        # Bumped by every disconnect(): an in-flight connect/_on_connected that
        # captured an older value must not attach a late zombie session.
        self._disconnect_generation = 0
        # Every replacement attach and disconnect invalidates prior wired
        # ownership, including LAN-IP reconnects that do not call disconnect().
        self._connection_generation = 0

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @property
    def simulation(self) -> SimulationSession | None:
        """Compatibility alias: the wired session (pre-split callers/tests)."""
        return self.simulations.get("wired")

    @property
    def wired_simulation(self) -> SimulationSession | None:
        return self.simulations.get("wired")

    @property
    def wireless_simulation(self) -> SimulationSession | None:
        return self.simulations.get("wireless")

    @property
    def ever_connected(self) -> bool:
        """True once a login succeeded (used by fleet removal decisions)."""
        return self._ever_connected

    def _operation_closed_error_locked(self) -> SessionError | None:
        if self._shutdown_done:
            return SessionError(self.tr("server_stopping"))
        if self._removal_done:
            return SessionError(self.tr("device_removed", id=self.device_id))
        if self._removal_in_progress:
            return SessionError(self.tr("device_removal_in_progress", id=self.device_id))
        return None

    def _raise_if_operations_closed(self) -> None:
        with self._lock:
            error = self._operation_closed_error_locked()
        if error is not None:
            raise error

    @staticmethod
    def _simulation_is_active(sim: Any) -> bool:
        return bool(getattr(sim, "active", getattr(sim, "running", False)))

    @staticmethod
    def _simulation_client_type(sim: Any, fallback: str) -> str:
        return getattr(sim, "client_type", getattr(sim, "_client_type", fallback))

    def _stop_simulation(
        self, client_type: str, *, simulation: SimulationSession | None = None
    ) -> bool:
        """Stop one type's simulation when it runs (spec §5.6 lifecycle).

        A disruptive operation must only stop the affected client type's
        simulation; the other type keeps downloading.
        """
        sim = simulation if simulation is not None else self.simulations.get(client_type)
        if sim is None:
            return True
        if not self._simulation_is_active(sim):
            self._simulation_stop_errors.pop(client_type, None)
            return True
        try:
            sim.stop()
        except Exception as error:  # noqa: BLE001 - retain ownership and report the failure
            self._simulation_stop_errors[client_type] = str(error)
            self.log("ERROR", "sim_stop_unconfirmed", error=error)
            return False
        if self._simulation_is_active(sim):
            message = "simulation remains active after stop"
            self._simulation_stop_errors[client_type] = message
            self.log("ERROR", "sim_stop_unconfirmed", error=message)
            return False
        self._simulation_stop_errors.pop(client_type, None)
        return True

    def _stop_all_simulations(self) -> None:
        with self._lock:
            current = list(self.simulations.items())
            retired = list(self._retired_simulations)
        seen: set[int] = set()
        for client_type, sim in current:
            seen.add(id(sim))
            self._stop_simulation(client_type, simulation=sim)
        for sim in retired:
            if id(sim) in seen:
                continue
            client_type = self._simulation_client_type(sim, "wired")
            seen.add(id(sim))
            self._stop_simulation(client_type, simulation=sim)

    def has_active_or_pending_simulation(self) -> bool:
        """Include current simulations and disconnect teardowns still in flight."""
        with self._lock:
            if self._simulation_start_reservations:
                return True
            simulations = list(self.simulations.values()) + list(self._retired_simulations)
        for sim in simulations:
            try:
                if self._simulation_is_active(sim):
                    return True
            except Exception:  # noqa: BLE001 - unknown activity blocks automatic cleanup
                return True
        return False

    def tr(self, key: str, **params: Any) -> str:
        return i18n.tr(key, self.language, **params)

    def log(self, level: str, key: str, **params: Any) -> None:
        """Translate at emit time and push to the frontend log panel."""
        self.events.publish(
            {
                "type": "log",
                "ts": time.time(),
                "level": level,
                "text": self.tr(key, **params),
                "device_id": self.device_id,
            }
        )

    def set_language(self, lang: str) -> None:
        if lang in ("en", "zh"):
            self.language = lang
            i18n.save_language(lang)

    @staticmethod
    def default_save_dir() -> str:
        return localfs.DEFAULT_SAVE_DIR_NAME

    def set_report_store(self, store: MonitorStore | None) -> None:
        """Install report persistence for this session and reconcile existing config."""
        with self._lock:
            self._report_store = store
            if store is None:
                self._report_mounts.clear()
                self._rebind_cached_report_mounts_locked()
            wireless_manager = self.manager
            wired_manager = self.wired_manager
        if store is not None and wireless_manager is not None:
            self._observe_configured_mounts(
                "wireless", wireless_manager, source="discovered", complete=True
            )
        if store is not None and wired_manager is not None:
            self._observe_configured_mounts(
                "wired", wired_manager, source="discovered", complete=True
            )

    def report_sample_snapshot(self) -> tuple[list[dict], list[dict]]:
        """Copy both cached client views together, retaining internal mount markers."""
        with self._lock:
            wireless = [dict(row) for row in self._vif_statuses]
            wired = [dict(row) for row in self._wired_statuses]
        return wireless, wired

    def is_report_mount_current(self, client_type: str, index: int, mount_id: str) -> bool:
        """Whether this session has confirmed exactly this mount in its current connection."""
        try:
            key = (str(client_type), int(index))
        except (TypeError, ValueError):
            return False
        with self._lock:
            binding = self._report_mounts.get(key)
            if binding is None or binding[0] != str(mount_id):
                return False
            manager = self.manager if key[0] == "wireless" else self.wired_manager
            return manager is not None

    @staticmethod
    def _public_status(row: dict) -> dict:
        return {
            key: value
            for key, value in row.items()
            if key not in ("report_mount_id", "report_observed_at")
        }

    def _invalidate_report_mounts(self, client_type: str, indices: list[int] | None = None) -> None:
        wanted = None if indices is None else {int(index) for index in indices}
        with self._lock:
            for key in list(self._report_mounts):
                if key[0] == client_type and (wanted is None or key[1] in wanted):
                    self._report_mounts.pop(key, None)
            self._rebind_cached_report_mounts_locked(client_type)
            self._report_generation += 1

    def _rebind_cached_report_mounts_locked(self, client_type: str | None = None) -> None:
        for kind, rows in (("wireless", self._vif_statuses), ("wired", self._wired_statuses)):
            if client_type is not None and kind != client_type:
                continue
            for row in rows:
                if self._report_store is None:
                    row.pop("report_mount_id", None)
                    row.pop("report_observed_at", None)
                    continue
                try:
                    index = int(row.get("index"))
                except (TypeError, ValueError):
                    index = -1
                binding = self._report_mounts.get((kind, index))
                mac = normalize_mac(row.get("macaddr"))
                if binding is not None and mac == binding[1]:
                    row["report_mount_id"] = binding[0]
                else:
                    row["report_mount_id"] = None

    def _report_store_failure(self, error: BaseException) -> None:
        try:
            self.log("WARN", "report_store_failed", error=error)
        except Exception:  # noqa: BLE001 - diagnostics must not affect device work
            pass

    def _next_report_observation_token(self) -> str:
        self._report_observation_counter += 1
        return f"{self._report_observation_owner}:{self._report_observation_counter:020d}"

    @staticmethod
    def _configured_inventory_snapshot(manager: Any) -> tuple[list, list, bool] | None:
        reader = getattr(manager, "get_configured_clients", None)
        if not callable(reader):
            return None
        try:
            inventory = reader()
        except Exception:
            return None
        if inventory is None:
            return None
        identities = list(getattr(inventory, "identities", []) or [])
        confirmed_indices = getattr(inventory, "confirmed_indices", None)
        if confirmed_indices is None:
            confirmed_identities = identities
        else:
            confirmed_identities = [
                identity
                for identity in identities
                if isinstance(identity, ClientIdentity) and identity.index in confirmed_indices
            ]
        complete = bool(getattr(inventory, "complete", False))
        return identities, confirmed_identities, complete

    def _confirmed_absent_indices(
        self, client_type: str, manager: Any, candidate_indices: list[int]
    ) -> tuple[set[int], tuple[list, list, bool] | None]:
        with self._lock:
            current = self.manager if client_type == "wireless" else self.wired_manager
            connection_generation = self._disconnect_generation
            if manager is None or manager is not current:
                return set(), None
        snapshot = self._configured_inventory_snapshot(manager)
        with self._lock:
            current = self.manager if client_type == "wireless" else self.wired_manager
            if manager is not current or connection_generation != self._disconnect_generation:
                return set(), None
        if snapshot is None:
            return set(), None
        _identities, confirmed_identities, complete = snapshot
        if not complete:
            return set(), snapshot
        present = {
            identity.index
            for identity in confirmed_identities
            if isinstance(identity, ClientIdentity) and identity.is_complete
        }
        return (
            {index for index in candidate_indices if index not in present},
            snapshot,
        )

    def _report_business_attempts(self, attempts) -> None:
        with self._lock:
            store = self._report_store
        if store is None:
            return
        try:
            store.write_business_attempts(attempts)
        except Exception as error:  # noqa: BLE001 - live simulation semantics are unchanged
            self._report_store_failure(error)

    def _resolve_report_mount(self, index: int, client_type: str, at: float) -> str | None:
        try:
            key = (str(client_type), int(index))
            at_value = float(at)
        except (TypeError, ValueError):
            return None
        with self._lock:
            binding = self._report_mounts.get(key)
            store = self._report_store
        if binding is None or store is None:
            return None
        try:
            confirmed = store.find_mount_id(self.device_id, key[0], key[1], binding[1], at_value)
        except Exception as error:  # noqa: BLE001 - an unresolved mount never blocks a download
            self._report_store_failure(error)
            return None
        return binding[0] if confirmed == binding[0] else None

    def _record_created_mount(
        self, client_type: str, manager: Any, connection_generation: int, identity: ClientIdentity
    ) -> None:
        if not identity.is_complete:
            return
        with self._lock:
            store = self._report_store
            current = self.manager if client_type == "wireless" else self.wired_manager
            if (
                store is None
                or manager is not current
                or connection_generation != self._disconnect_generation
            ):
                return
            observed_at = float(self._report_clock())
            observation_token = self._next_report_observation_token()
        try:
            opened = store.observe_mounts(
                self.device_id,
                client_type,
                [identity],
                observed_at=observed_at,
                source="created",
                complete=False,
                observation_token=observation_token,
            )
        except Exception as error:  # noqa: BLE001 - report persistence is best effort
            self._report_store_failure(error)
            return
        mount_id = opened.get(identity.index)
        if mount_id is None:
            return
        with self._lock:
            current = self.manager if client_type == "wireless" else self.wired_manager
            if (
                self._report_store is store
                and manager is current
                and connection_generation == self._disconnect_generation
            ):
                before = self._report_mounts.copy()
                self._report_mounts[(client_type, identity.index)] = (mount_id, identity.mac)
                self._rebind_cached_report_mounts_locked(client_type)
                if before != self._report_mounts:
                    self._report_generation += 1

    def _owned_wired_manager_locked(
        self, *, allow_last_wired: bool, allow_retired_cleanup: bool = False
    ) -> WiredManager | None:
        """Return owned wired state without confusing retired and current connections."""
        if (
            self.wired_manager is not None
            and self._wired_connection_generation == self._connection_generation
        ):
            return self.wired_manager
        if allow_retired_cleanup:
            return (
                self._pending_wired_manager
                or self.wired_manager
                or (self._last_wired_manager if allow_last_wired else None)
            )
        if allow_last_wired and self.manager is None:
            return self._last_wired_manager
        return None

    def _owned_report_manager_locked(
        self,
        client_type: str,
        *,
        allow_last_wireless: bool,
        allow_last_wired: bool,
        allow_retired_wired_cleanup: bool,
    ) -> Any:
        if client_type == "wireless":
            current = self.manager
            if current is None and allow_last_wireless:
                current = self._last_wireless_manager
            return current
        return self._owned_wired_manager_locked(
            allow_last_wired=allow_last_wired,
            allow_retired_cleanup=allow_retired_wired_cleanup,
        )

    def _observe_configured_mounts(
        self,
        client_type: str,
        manager: Any,
        *,
        observed_at: float | None = None,
        source: str,
        complete: bool,
        allow_last_wireless: bool = False,
        allow_last_wired: bool = False,
        allow_retired_wired_cleanup: bool = False,
        absent_indices: set[int] | None = None,
        candidate_indices: list[int] | None = None,
        inventory_snapshot: tuple[list, list, bool] | None = None,
    ) -> dict[int, str]:
        """Read and reconcile one owned remote inventory without holding the session lock."""
        with self._lock:
            store = self._report_store
            disconnect_generation = self._disconnect_generation
            owner_connection_generation = self._connection_generation
            current = self._owned_report_manager_locked(
                client_type,
                allow_last_wireless=allow_last_wireless,
                allow_last_wired=allow_last_wired,
                allow_retired_wired_cleanup=allow_retired_wired_cleanup,
            )
            if store is None or manager is None or manager is not current:
                return {}
            if observed_at is None:
                observed_at = float(self._report_clock())
            observation_token = self._next_report_observation_token()
        if inventory_snapshot is None:
            inventory_snapshot = self._configured_inventory_snapshot(manager)
        if inventory_snapshot is None:
            return {}
        identities, confirmed_identities, snapshot_complete = inventory_snapshot
        confirmed_indices = (
            None
            if len(confirmed_identities) == len(identities)
            else {
                identity.index
                for identity in confirmed_identities
                if isinstance(identity, ClientIdentity)
            }
        )
        inventory_complete = bool(snapshot_complete) and bool(complete)
        with self._lock:
            current = self._owned_report_manager_locked(
                client_type,
                allow_last_wireless=allow_last_wireless,
                allow_last_wired=allow_last_wired,
                allow_retired_wired_cleanup=allow_retired_wired_cleanup,
            )
            if (
                self._report_store is not store
                or manager is not current
                or disconnect_generation != self._disconnect_generation
                or owner_connection_generation != self._connection_generation
            ):
                return {}
        try:
            opened, accepted = store.reconcile_mounts(
                self.device_id,
                client_type,
                confirmed_identities,
                observed_at=observed_at,
                source=source,
                complete=inventory_complete,
                observation_token=observation_token,
            )
        except Exception as error:  # noqa: BLE001 - report persistence is best effort
            self._report_store_failure(error)
            return {}
        if not accepted:
            return {}
        if (
            confirmed_identities
            and not opened
            and any(
                isinstance(identity, ClientIdentity) and identity.is_complete
                for identity in confirmed_identities
            )
        ):
            # The store rejects stale observations. Do not invalidate newer bindings.
            return {}
        with self._lock:
            current = self._owned_report_manager_locked(
                client_type,
                allow_last_wireless=allow_last_wireless,
                allow_last_wired=allow_last_wired,
                allow_retired_wired_cleanup=allow_retired_wired_cleanup,
            )
            if (
                self._report_store is not store
                or manager is not current
                or disconnect_generation != self._disconnect_generation
                or owner_connection_generation != self._connection_generation
            ):
                return {}
            before = self._report_mounts.copy()
            identity_by_index = {
                identity.index: identity
                for identity in confirmed_identities
                if isinstance(identity, ClientIdentity) and identity.is_complete
            }
            if inventory_complete:
                for key in list(self._report_mounts):
                    if key[0] == client_type and (
                        key[1] not in identity_by_index or key[1] not in opened
                    ):
                        self._report_mounts.pop(key, None)
            for index, mount_id in opened.items():
                identity = identity_by_index.get(index)
                if identity is not None:
                    self._report_mounts[(client_type, index)] = (mount_id, identity.mac)
            for identity in identities:
                if (
                    isinstance(identity, ClientIdentity)
                    and identity.index >= 0
                    and (
                        not identity.is_complete
                        or (
                            confirmed_indices is not None
                            and identity.index not in confirmed_indices
                        )
                    )
                ):
                    self._report_mounts.pop((client_type, identity.index), None)
            self._rebind_cached_report_mounts_locked(client_type)
            if before != self._report_mounts:
                self._report_generation += 1
        return opened

    def state_snapshot(self) -> dict:
        with self._lock:
            return {
                "device_id": self.device_id,
                "connected": self.manager is not None,
                "host": self.host,
                "last_host": self.last_host,
                "username": self.username,
                "radios": [vars(r) | {"display_name": r.display_name} for r in self.radios],
                "max_stas": self.max_stas,
                "vif_compat_selection": True,
                "vif_indices": {k: list(v) for k, v in self.vif_indices.items()},
                "locks": {
                    "vif": self.vif_op_in_progress,
                    "wired": self.wired_op_in_progress,
                    "lan_ip": self._lan_ip_active,
                },
                "poll": {
                    "vif_interval": self.vif_interval_s,
                    "wired_interval": self.wired_interval_s,
                },
                "captures": self.capture_statuses(),
                "simulation_stop_errors": dict(self._simulation_stop_errors),
                "language": self.language,
                "default_save_dir": self.default_save_dir(),
                "default_save_dir_resolved": str(localfs.resolve_save_dir("")),
            }

    def publish_state(self) -> None:
        # Flat payload per the SSE contract (events.py header / events.ts
        # StateEvent): type plus AppState fields at the top level. A nested
        # {"state": {...}} reads as connected=False in the UI.
        self.events.publish({"type": "state", **self.state_snapshot()})

    def all_vif_indices(self) -> list[int]:
        return [idx for indices in self.vif_indices.values() for idx in indices]

    def vif_count_for_radio(self, radio_name: str) -> int:
        return len(self.vif_indices.get(radio_name, []))

    def _lan_ip_change_in_progress(self) -> bool:
        """True (logging a busy warning) while a LAN IP change runs."""
        if self._lan_ip_active:
            self.log("WARN", "lan_ip_busy")
            return True
        return False

    # ------------------------------------------------------------------
    # Polling (ports _start/_stop/_restart_polling + enrichment)
    # ------------------------------------------------------------------

    def _start_polling(self) -> None:
        indices = self.all_vif_indices()
        if self.manager and indices:
            self._poller = _VifPoller(self, indices)
            self._poller.set_interval(self.vif_interval_s)
            self._poller.start()

    def _stop_polling(self, poller: _VifPoller | None = None, *, use_current: bool = True) -> None:
        with self._lock:
            if poller is None:
                if not use_current:
                    return
                poller = self._poller
            if self._poller is poller:
                self._poller = None
        if poller:
            poller.stop()
            poller.wake()
            poller.join(timeout=2)

    def _restart_polling(self) -> None:
        self._stop_polling()
        self._start_polling()

    def _start_wired_polling(self) -> None:
        if self.wired_manager and not self._wired_poller:
            self._wired_poller = _WiredPoller(self)
            self._wired_poller.set_interval(self.wired_interval_s)
            self._wired_poller.start()

    def _stop_wired_polling(
        self, poller: _WiredPoller | None = None, *, use_current: bool = True
    ) -> None:
        with self._lock:
            if poller is None:
                if not use_current:
                    return
                poller = self._wired_poller
            if self._wired_poller is poller:
                self._wired_poller = None
        if poller:
            poller.stop()
            poller.wake()
            poller.join(timeout=2)

    def set_poll_interval(self, target: str, seconds: float) -> None:
        value = _coerce_poll_interval(seconds)
        if target == "vif":
            self.vif_interval_s = value
            if self._poller:
                self._poller.set_interval(value)
                self._poller.wake()
        elif target == "wired":
            self.wired_interval_s = value
            if self._wired_poller:
                self._wired_poller.set_interval(value)
                self._wired_poller.wake()
        self.publish_state()

    def _refresh_policy_routes(
        self, manager: WirelessManager, generation: int, *, force: bool = False
    ) -> None:
        # The wireless operation provisions routes after it finishes changing
        # interfaces. A polling-triggered network reload can interrupt setup.
        if self.vif_op_in_progress and not force:
            return
        # Serialize policy work, not the session: a stop/reconnect must not wait
        # for a slow device write. Ownership is rechecked before local commits.
        with self._policy_route_lock:
            with self._lock:
                if (
                    self._shutdown_done
                    or manager is not self.manager
                    or generation != self._disconnect_generation
                    or (self.vif_op_in_progress and not force)
                ):
                    return
            try:
                bindings = {
                    index: (binding["ip"], binding["gateway"])
                    for index, binding in manager.get_vif_bindings().items()
                }
                with self._lock:
                    if manager is not self.manager or generation != self._disconnect_generation:
                        return
                    if bindings == self._policy_binding_snapshot and not force:
                        return
                committed = manager.ensure_policy_routes(
                    force_commit=True,
                    bindings={
                        index: {"ip": ip, "gateway": gateway}
                        for index, (ip, gateway) in bindings.items()
                    },
                )
                with self._lock:
                    if (
                        committed
                        and manager is self.manager
                        and generation == self._disconnect_generation
                    ):
                        self._policy_binding_snapshot = bindings
            except Exception as e:  # noqa: BLE001 - route repair must not break polling
                with self._lock:
                    if manager is self.manager and generation == self._disconnect_generation:
                        self.log("WARN", "policy_route_failed", error=e)

    def poll_vif_statuses(self, indices: list[int]) -> None:
        """One polling tick: gather + enrich + publish."""
        with self._lock:
            manager = self.manager
            generation = self._disconnect_generation
            report_generation = self._report_generation
        if manager is None:
            return
        statuses: list[VifStatus] = []
        for idx in indices:
            with self._lock:
                if manager is not self.manager or generation != self._disconnect_generation:
                    return
            try:
                s = manager.get_vif_status(idx)
                if s:
                    statuses.append(s)
            except Exception:  # noqa: BLE001
                pass
        try:
            iface_statuses = manager.get_interface_statuses()
        except Exception:  # noqa: BLE001
            iface_statuses = {}
        try:
            associated = manager.get_associated_states([s.index for s in statuses])
        except Exception:  # noqa: BLE001
            associated = {}
        self._refresh_policy_routes(manager, generation)
        with self._lock:
            if (
                manager is not self.manager
                or generation != self._disconnect_generation
                or report_generation != self._report_generation
            ):
                return
            band_map = {r.name: r.band for r in self.radios}
        items = []
        for s in statuses:
            net_name = manager.get_vif_network_name(s.index)
            info = iface_statuses.get(net_name, {})
            ip = info.get("ip", "")
            if not associated.get(s.index, False):
                s.state = "disconnect"
                s.ip_address = ""
            elif ip:
                s.ip_address = ip
                s.state = "online"
            else:
                s.state = "offline"
            s.band = band_map.get(s.radio_name, "")
            items.append(_dc(s))
        # A tick that began before a delete can outlive it (_stop_polling
        # joins with a timeout): only indices the session still tracks may
        # reach the view, or deleted rows get pushed back.
        with self._lock:
            if (
                manager is not self.manager
                or generation != self._disconnect_generation
                or report_generation != self._report_generation
            ):
                return
            tracked = set(self.all_vif_indices())
            items = [row for row in items if row["index"] in tracked]
            for row in items:
                try:
                    index = int(row.get("index"))
                except (TypeError, ValueError):
                    continue
                binding = self._report_mounts.get(("wireless", index))
                mac = normalize_mac(row.get("macaddr"))
                if binding is not None and mac and mac != binding[1]:
                    self._report_mounts.pop(("wireless", index), None)
            self._vif_statuses = items
            self._rebind_cached_report_mounts_locked("wireless")
            public_items = [self._public_status(row) for row in items]
            self.events.publish(
                {"type": "vifs", "items": public_items, "device_id": self.device_id}
            )

    def publish_wired_statuses(
        self,
        statuses: list,
        *,
        owner: Any | None = None,
        generation: int | None = None,
        report_generation: int | None = None,
    ) -> bool:
        items = [_dc(s) for s in statuses]
        with self._lock:
            if owner is not None and (
                self.wired_manager is not owner
                or generation != self._disconnect_generation
                or report_generation != self._report_generation
            ):
                return False
            for row in items:
                try:
                    index = int(row.get("index"))
                except (TypeError, ValueError):
                    continue
                binding = self._report_mounts.get(("wired", index))
                mac = normalize_mac(row.get("macaddr"))
                if binding is not None and mac and mac != binding[1]:
                    self._report_mounts.pop(("wired", index), None)
            self._wired_statuses = items
            self._rebind_cached_report_mounts_locked("wired")
            public_items = [self._public_status(row) for row in items]
        self.events.publish({"type": "wired", "items": public_items, "device_id": self.device_id})
        return True

    def cached_vif_statuses(self) -> list[dict]:
        with self._lock:
            return [self._public_status(row) for row in self._vif_statuses]

    def _reconcile_vif_statuses(self) -> None:
        """Re-publish the cached client view against the tracked VIF indices.

        The poller stops for good when the last index disappears, so a delete
        has to correct the view itself (a delete-all must publish an empty
        client view); otherwise GET /api/vifs/status keeps serving
        rows the device no longer has.
        """
        tracked = set(self.all_vif_indices())
        items = [row for row in self._vif_statuses if row["index"] in tracked]
        self._vif_statuses = items
        self._rebind_cached_report_mounts_locked("wireless")
        public_items = [self._public_status(row) for row in items]
        self.events.publish({"type": "vifs", "items": public_items, "device_id": self.device_id})

    def cached_wired_statuses(self) -> list[dict]:
        with self._lock:
            return [self._public_status(row) for row in self._wired_statuses]

    # ------------------------------------------------------------------
    # Connect / disconnect (ports ConnectWorker + _on_connected/_on_disconnect)
    # ------------------------------------------------------------------

    def connect(self, host: str, username: str, password: str) -> Job:
        # Remember the last-entered address even if the login later fails.
        host = host.strip()
        if host:
            self.last_host = host
            i18n.save_last_host(host)
        return self.jobs.submit(
            "connect",
            lambda job: self._job_connect(job, host, username, password),
            device_id=self.device_id,
        )

    def _job_connect(self, job: Job, host: str, username: str, password: str) -> dict:
        with self._lock:
            generation = self._disconnect_generation
        if job.cancelled:
            raise JobCancelledError()
        self.log("INFO", "connecting_to", host=host)
        try:
            client = UbusClient(host=host)
            if not client.login(username, password):
                self.log("ERROR", "auth_failed")
                raise SessionError(self.tr("auth_failed"))
            wm = WirelessManager(client, username)
            radios = wm.get_radios()
        except SessionError:
            raise
        except Exception as e:  # noqa: BLE001
            self.log("ERROR", "connection_failed", error=e)
            raise SessionError(self.tr("connection_failed", error=e)) from e
        # A manual disconnect (or other cancellation) while the login was in
        # flight must not let the late success attach a live session.
        if job.cancelled:
            raise JobCancelledError()
        self._on_connected(wm, radios, host, username, password, generation=generation)
        if job.cancelled:
            # If the attach happened to win the race just before the cancel,
            # finish the teardown here; never disconnect a newer connect's
            # manager that may have replaced ours in the meantime.
            with self._lock:
                ours = self.manager is wm
            if ours:
                self.disconnect()
            raise JobCancelledError()
        return {"radios": len(radios)}

    def _on_connected(
        self,
        manager: WirelessManager,
        radios: list,
        host: str,
        username: str,
        password: str,
        *,
        generation: int | None = None,
    ) -> None:
        """Attach a freshly logged-in manager and start its workers.

        ``generation`` is the disconnect generation captured when the connect
        job started. The discovery / fan / policy-route work below blocks for
        seconds, and a manual disconnect (or a lifeline drop) may run in that
        window. Every attach stage re-checks the generation so a late success
        cannot re-create ``wired_manager`` / ``simulations`` / pollers after
        ``disconnect()`` already cleared them. Direct callers (LAN-IP success,
        tests) may omit it; once attached, a replacement manager also cancels
        the obsolete attach's remaining work.
        """

        attached = False
        attach_generation = self._disconnect_generation
        attach_connection_generation = self._connection_generation

        def stale() -> bool:
            with self._lock:
                return (
                    self._shutdown_done
                    or self._removal_in_progress
                    or self._removal_done
                    or (generation is not None and self._disconnect_generation != generation)
                    or (
                        attached
                        and (
                            self.manager is not manager
                            or self._disconnect_generation != attach_generation
                            or self._connection_generation != attach_connection_generation
                        )
                    )
                )

        def log(level: str, key: str, **params: Any) -> None:
            with self._lock:
                if not stale():
                    self.log(level, key, **params)

        if stale():
            return
        # This flow also runs on LAN-IP-change success: a simulation started
        # against the old address must be stopped before its session object
        # is replaced, or its poll thread + device downloads become
        # unstoppable and it keeps publishing phantom progress.
        self._stop_all_simulations()
        if stale():
            return
        with self._lock:
            attach_generation = self._disconnect_generation
            if stale():
                return
            retired_wired = self._pending_wired_manager
            if (
                self.wired_manager is not None
                and self._wired_connection_generation == self._connection_generation
            ):
                retired_wired = self.wired_manager
            if retired_wired is None:
                retired_wired = self._last_wired_manager
            self._pending_wired_manager = retired_wired
            self.wired_manager = None
            self._wired_connection_generation = None
            self._connection_generation += 1
            self.manager = manager
            self._last_wireless_manager = manager
            self._report_generation += 1
            self._report_mounts.clear()
            self._rebind_cached_report_mounts_locked()
            attached = True
            attach_connection_generation = self._connection_generation
            self._policy_binding_snapshot = None
            self._ever_connected = True
            self.radios = radios
            self.host = host
            self.username = username
            self._password = password
        log("INFO", "connected_found_radios", count=len(radios))
        self.max_stas = manager.get_max_stas()
        self._has_fan = manager.has_fan_hardware()
        if self._has_fan:
            # Auto thermal control as the initial fan mode after connect
            if manager.set_fan_mode("auto"):
                log("INFO", "fan_mode_set", mode="auto")
            else:
                log("ERROR", "fan_mode_failed")
        if stale():
            return

        # Discover residual VIFs from previous sessions. A disconnect may have
        # landed while discovery (or the route self-heal below) was blocking;
        # commit the discovered indices only once this attach is confirmed
        # current, under the same lock disconnect() uses to clear them. Writing
        # them earlier would leave a disconnected session exposing stale
        # vif_indices / next_vif_index (state_snapshot() and the UI client-count
        # fallback would then show phantom clients).
        existing = manager.discover_existing_vifs()
        if stale():
            return
        if existing:
            total = sum(len(v) for v in existing.values())
            log("INFO", "discovered_existing_vifs", count=total)
            next_vif_index = max(idx for indices in existing.values() for idx in indices) + 1
            self._refresh_policy_routes(manager, self._disconnect_generation, force=True)
        else:
            next_vif_index = 0
        with self._lock:
            if stale():
                return
            self.vif_indices = existing
            self.next_vif_index = next_vif_index
        self._observe_configured_mounts(
            "wireless",
            manager,
            source="discovered",
            observed_at=float(self._report_clock()),
            complete=True,
        )

        # Virtual wired clients: discover residuals and self-heal the wan
        # suppression only when no residual wcl_* clients remain.
        wired_manager = WiredManager(manager.client)
        existing_wired: dict = {}
        wired_statuses: list = []
        try:
            existing_wired = wired_manager.discover_existing()
            if not existing_wired:
                wired_manager.restore_wan_if_ours()
            else:
                wired_statuses = wired_manager.get_client_statuses()
                try:
                    wired_manager.ensure_policy_routes()
                except Exception as e:  # noqa: BLE001 - self-heal must not fail the connect
                    log("WARN", "policy_route_failed", error=e)
        except Exception:  # noqa: BLE001
            log("WARN", "wired_probe_failed")
            existing_wired, wired_statuses = {}, []
        if stale():
            return
        if existing_wired:
            with self._lock:
                if stale():
                    return
                self.wired_manager = wired_manager
                self._last_wired_manager = wired_manager
                self._pending_wired_manager = None
                self._wired_connection_generation = self._connection_generation
                self.publish_wired_statuses(wired_statuses)
                self._start_wired_polling()
        else:
            with self._lock:
                if stale():
                    return
                self.wired_manager = wired_manager
                self._last_wired_manager = wired_manager
                self._pending_wired_manager = None
                self._wired_connection_generation = self._connection_generation
                self.publish_wired_statuses([])
        self._observe_configured_mounts(
            "wired",
            wired_manager,
            source="discovered",
            observed_at=float(self._report_clock()),
            complete=True,
        )

        # Independent sessions per client type (spec §5.1): separate /tmp
        # state and PID files, queues and concurrency caps — never shared.
        with self._lock:
            if stale():
                return
            self.simulations = {
                "wired": SimulationSession(
                    self.host,
                    self.username,
                    self.events,
                    log=self.log,
                    status_path="/tmp/bpi-sim-wired-status",
                    pid_path="/tmp/bpi-sim-wired-pids",
                    client_type="wired",
                    device_id=self.device_id,
                    report_sink=self._report_business_attempts,
                    resolve_mount=self._resolve_report_mount,
                ),
                "wireless": SimulationSession(
                    self.host,
                    self.username,
                    self.events,
                    log=self.log,
                    status_path="/tmp/bpi-sim-wireless-status",
                    pid_path="/tmp/bpi-sim-wireless-pids",
                    client_type="wireless",
                    device_id=self.device_id,
                    report_sink=self._report_business_attempts,
                    resolve_mount=self._resolve_report_mount,
                ),
            }
            self._start_polling()
            self.publish_state()

    def disconnect(self) -> None:
        """Desktop _on_disconnect: drop the session view, keep device state.

        A running simulation is stopped as a disconnect safety boundary. This
        is separate from closing the browser tab, which defers automatic exit
        while simulations remain active.
        """
        # Invalidate ownership and publish the disconnected view atomically.
        # A replacement attach must wait until these events are ordered, but
        # must not wait behind (or be cleared by) the old workers' teardown.
        with self._lock:
            retired_wired = self._pending_wired_manager
            if (
                self.wired_manager is not None
                and self._wired_connection_generation == self._connection_generation
            ):
                retired_wired = self.wired_manager
            if retired_wired is None:
                retired_wired = self._last_wired_manager
            self._pending_wired_manager = retired_wired
            self._connection_generation += 1
            self._wired_connection_generation = None
            self._disconnect_generation += 1
            self._report_generation += 1
            self._report_mounts.clear()
            simulations = self.simulations
            self._retired_simulations.extend(simulations.values())
            self.simulations = {}
            poller = self._poller
            wired_poller = self._wired_poller
            self._poller = None
            self._wired_poller = None
            self.manager = None
            self.wired_manager = None
            self.radios = []
            self.vif_indices.clear()
            self.next_vif_index = 0
            self._vif_statuses = []
            self._wired_statuses = []
            self._rebind_cached_report_mounts_locked()
            self._policy_binding_snapshot = None
            self.events.publish({"type": "vifs", "items": [], "device_id": self.device_id})
            self.events.publish({"type": "wired", "items": [], "device_id": self.device_id})
            self.log("INFO", "disconnected_log")
            self.events.publish({"type": "state", **self.state_snapshot()})
        # All references belong to the invalidated session. Never look them up
        # again after yielding the lock: a new attach may already own new ones.
        for client_type, simulation in simulations.items():
            try:
                self._stop_simulation(client_type, simulation=simulation)
            finally:
                if not getattr(simulation, "active", getattr(simulation, "running", False)):
                    with self._lock:
                        self._retired_simulations = [
                            item for item in self._retired_simulations if item is not simulation
                        ]
        self._stop_polling(poller, use_current=False)
        self._stop_wired_polling(wired_poller, use_current=False)

    # ------------------------------------------------------------------
    # Scan (ports _on_scan)
    # ------------------------------------------------------------------

    def scan(self, radio_name: str) -> Job:
        return self.jobs.submit(
            "scan", lambda job: self._job_scan(job, radio_name), device_id=self.device_id
        )

    def _job_scan(self, job: Job, radio_name: str) -> dict:
        with self._vif_create_lock:
            return self._job_scan_locked(job, radio_name)

    def _job_scan_locked(self, _job: Job, radio_name: str) -> dict:
        if self._lan_ip_change_in_progress():
            raise SessionError(self.tr("lan_ip_busy"))
        with self._lock:
            manager = self.manager
            connection_generation = self._connection_generation
            disconnect_generation = self._disconnect_generation
        if not manager:
            raise SessionError(self.tr("not_connected"))
        if self.vif_op_in_progress:
            self.log("WARN", "vif_op_in_progress")
            raise SessionError(self.tr("vif_op_in_progress"))
        if self.vif_count_for_radio(radio_name) >= self.max_stas:
            # Desktop shows a modal; the frontend renders it from `code`.
            raise SessionError(self.tr("scan_blocked_max_vifs", max=self.max_stas))
        self.log("INFO", "scanning_on", radio=radio_name)
        try:
            aps = ops.run_scan(manager, radio_name)
        except Exception as e:  # noqa: BLE001
            self.log("ERROR", "scan_failed", error=e)
            raise SessionError(self.tr("scan_failed", error=e)) from e
        with self._lock:
            if (
                manager is not self.manager
                or connection_generation != self._connection_generation
                or disconnect_generation != self._disconnect_generation
            ):
                raise SessionError(self.tr("not_connected"))
        self.log("INFO", "scan_complete", count=len(aps))
        self.events.publish(
            {
                "type": "scan",
                "radio": radio_name,
                "aps": [_dc(a) for a in aps],
                "device_id": self.device_id,
            }
        )
        # Contract: job result is ApInfo[] (an array), not a wrapper object.
        return [_dc(a) for a in aps]

    # ------------------------------------------------------------------
    # Wireless VIF operations (ports _on_create_vif & friends)
    # ------------------------------------------------------------------

    def create_vifs(
        self,
        radio_name: str,
        ssid: str,
        bssid: str,
        encryption: str,
        key: str,
        count: int,
        *,
        compat_frequency: int | None = None,
    ) -> Job:
        credential_error = validate_wireless_credentials(encryption, key)
        if credential_error is not None:
            self.log("WARN", credential_error)
            raise SessionError(self.tr(credential_error), code=credential_error)
        return self.jobs.submit(
            "create_vifs",
            lambda job: self._job_create_vifs(
                job, radio_name, ssid, bssid, encryption, key, count, compat_frequency
            ),
            device_id=self.device_id,
        )

    def _job_create_vifs(
        self,
        job: Job,
        radio_name: str,
        ssid: str,
        bssid: str,
        encryption: str,
        key: str,
        count: int,
        compat_frequency: int | None = None,
    ) -> dict:
        with self._vif_create_lock:
            return self._job_create_vifs_locked(
                job, radio_name, ssid, bssid, encryption, key, count, compat_frequency
            )

    def _job_create_vifs_locked(
        self,
        job: Job,
        radio_name: str,
        ssid: str,
        bssid: str,
        encryption: str,
        key: str,
        count: int,
        compat_frequency: int | None = None,
    ) -> dict:
        self._raise_if_operations_closed()
        if self._lan_ip_change_in_progress():
            raise SessionError(self.tr("lan_ip_busy"))
        manager = self.manager
        if not manager:
            raise SessionError(self.tr("not_connected"))
        if compat_frequency is not None:
            is_5ghz_radio = any(
                radio.name == radio_name and radio.band == "5g" for radio in self.radios
            )
            valid_bssid = re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", bssid)
            if not is_5ghz_radio or not valid_bssid:
                raise SessionError(self.tr("vif_compat_invalid_target"))
            if not manager.supports_runtime_sta_profile():
                raise SessionError(self.tr("vif_compat_unsupported"))
        with self._lock:
            if (
                self._shutdown_done
                or self._removal_in_progress
                or self._removal_done
                or manager is not self.manager
            ):
                raise JobCancelledError()
            if self.vif_op_in_progress:
                self.log("WARN", "vif_op_in_progress")
                raise SessionError(self.tr("vif_op_in_progress"))
            existing = self.vif_count_for_radio(radio_name)
            if existing + count > self.max_stas:
                msg = self.tr(
                    "max_vifs_reached", requested=count, max=self.max_stas, existing=existing
                )
                self.log(
                    "WARN",
                    "max_vifs_reached",
                    requested=count,
                    max=self.max_stas,
                    existing=existing,
                )
                raise SessionError(msg)
            self.vif_op_in_progress = True

        # Creating VIFs restarts wireless/network: stop only the wireless
        # simulation (spec §5.6); a wired run keeps going.
        self._stop_simulation("wireless")

        configs: list[VifConfig] = []
        new_indices: list[int] = []
        for _ in range(count):
            idx = self.next_vif_index
            self.next_vif_index += 1
            configs.append(
                VifConfig(
                    index=idx,
                    radio_name=radio_name,
                    ssid=ssid,
                    bssid=bssid,
                    encryption=encryption,
                    key=key,
                    macaddr=ops.random_mac(),
                    compat_frequency=compat_frequency,
                )
            )
            new_indices.append(idx)
            self.vif_indices.setdefault(radio_name, []).append(idx)

        self.log("INFO", "batch_start", count=count, ssid=ssid, bssid=bssid)
        self._restart_polling()
        self.publish_state()
        created: list[int] = []
        batch_failed = True
        with self._lock:
            connection_generation = self._disconnect_generation

        def cancelled() -> bool:
            return job.cancelled or self._shutdown_done or manager is not self.manager

        def on_created(identity: ClientIdentity) -> None:
            self._record_created_mount("wireless", manager, connection_generation, identity)

        try:
            with self._policy_route_lock:
                if cancelled():
                    raise JobCancelledError()
                created = ops.run_create_vifs(
                    manager,
                    configs,
                    self.log,
                    self._on_vif_result,
                    cancelled=cancelled,
                    on_created=on_created,
                )
                if cancelled():
                    raise JobCancelledError()
            batch_failed = len(created) != count
            if len(created) != count:
                self.log("ERROR", "batch_create_incomplete", created=len(created), count=count)
                raise SessionError(
                    self.tr("batch_create_incomplete", created=len(created), count=count)
                )
            self.log("INFO", "batch_completed")
        finally:
            uncreated = set(new_indices) - set(created)
            with self._lock:
                still_connected = self.manager is manager
                if still_connected and uncreated:
                    indices = self.vif_indices[radio_name]
                    indices[:] = [index for index in indices if index not in uncreated]
                    if not indices:
                        del self.vif_indices[radio_name]
                self.vif_op_in_progress = False
            if still_connected and not self._shutdown_done:
                self._observe_configured_mounts(
                    "wireless",
                    manager,
                    source="discovered",
                    observed_at=float(self._report_clock()),
                    complete=not batch_failed,
                )
                self._restart_polling()
                if uncreated:
                    self._reconcile_vif_statuses()
                self.publish_state()
        return {"indices": created}

    def _on_vif_result(self, index: int, state: str, ip: str) -> None:
        if state == "online":
            self.log("INFO", "vif_online", index=index, ip=ip)
        elif state == "offline":
            self.log("WARN", "vif_offline", index=index)
        else:
            self.log("WARN", "vif_disconnect", index=index)
        if self._poller:
            self._poller.wake()

    def delete_vifs(self, indices: list[int]) -> Job:
        return self.jobs.submit(
            "delete_vifs",
            lambda job: self._job_delete_vifs(job, indices),
            device_id=self.device_id,
        )

    def _job_delete_vifs(self, _job: Job, indices: list[int]) -> dict:
        with self._vif_create_lock:
            return self._job_delete_vifs_locked(_job, indices)

    def _job_delete_vifs_locked(self, _job: Job, indices: list[int]) -> dict:
        self._raise_if_operations_closed()
        if self._lan_ip_change_in_progress():
            raise SessionError(self.tr("lan_ip_busy"))
        manager = self.manager
        if not manager or not indices:
            raise SessionError(self.tr("not_connected"))
        with self._lock:
            if self.vif_op_in_progress:
                self.log("WARN", "vif_op_in_progress")
                raise SessionError(self.tr("vif_op_in_progress"))
            self.vif_op_in_progress = True
        # Deleting VIFs tears down wireless interfaces: stop only the
        # wireless simulation (spec §5.6); a wired run keeps going.
        self._stop_simulation("wireless")
        self.log("INFO", "deleting_vifs", indices=", ".join(str(i) for i in indices))
        self._invalidate_report_mounts("wireless", indices)
        self.publish_state()
        operation_ok = False
        confirmed_absent: set[int] = set()
        try:
            operation_ok = ops.run_delete_vifs(manager, indices, self.log)
            if operation_ok:
                self.log("INFO", "vifs_deleted", indices=", ".join(str(i) for i in indices))
        finally:
            self.vif_op_in_progress = False
            with self._lock:
                still_connected = self.manager is manager
            if still_connected:
                device_absent, inventory_snapshot = self._confirmed_absent_indices(
                    "wireless", manager, indices
                )
                confirmed_absent.update(device_absent)
                self._observe_configured_mounts(
                    "wireless",
                    manager,
                    source="deleted",
                    observed_at=float(self._report_clock()),
                    complete=True,
                    absent_indices=confirmed_absent,
                    candidate_indices=indices,
                    inventory_snapshot=inventory_snapshot,
                )
                for index in confirmed_absent:
                    for radio_name, radio_indices in list(self.vif_indices.items()):
                        if index in radio_indices:
                            radio_indices.remove(index)
                            if not radio_indices and self._report_store is not None:
                                del self.vif_indices[radio_name]
                            break
                self._restart_polling()
                self._reconcile_vif_statuses()
                self.publish_state()
        if set(indices) != confirmed_absent:
            raise SessionError(
                self.tr("delete_vif_failed", error="device did not confirm deletion")
            )
        return {"deleted": indices}

    def delete_all_vifs(self) -> Job:
        return self.jobs.submit(
            "delete_all_vifs", self._job_delete_all_vifs, device_id=self.device_id
        )

    def _job_delete_all_vifs(self, _job: Job) -> dict:
        with self._vif_create_lock:
            return self._job_delete_all_vifs_locked(_job)

    def _job_delete_all_vifs_locked(self, _job: Job) -> dict:
        if self._lan_ip_change_in_progress():
            raise SessionError(self.tr("lan_ip_busy"))
        manager = self.manager
        if not manager or not self.all_vif_indices():
            raise SessionError(self.tr("not_connected"))
        with self._lock:
            if self.vif_op_in_progress:
                self.log("WARN", "vif_op_in_progress")
                raise SessionError(self.tr("vif_op_in_progress"))
            self.vif_op_in_progress = True
        self._stop_simulation("wireless")
        self.log("INFO", "deleting_all_vifs")
        indices = self.all_vif_indices()
        self._invalidate_report_mounts("wireless")
        self.publish_state()
        confirmed_absent: set[int] = set()
        try:
            manager.cleanup_all_vifs()
        finally:
            self.vif_op_in_progress = False
            with self._lock:
                still_connected = self.manager is manager
            if still_connected:
                device_absent, inventory_snapshot = self._confirmed_absent_indices(
                    "wireless", manager, indices
                )
                confirmed_absent.update(device_absent)
                self._observe_configured_mounts(
                    "wireless",
                    manager,
                    source="deleted",
                    observed_at=float(self._report_clock()),
                    complete=True,
                    absent_indices=confirmed_absent,
                    candidate_indices=indices,
                    inventory_snapshot=inventory_snapshot,
                )
                for index in confirmed_absent:
                    for radio_name, radio_indices in list(self.vif_indices.items()):
                        if index in radio_indices:
                            radio_indices.remove(index)
                            if not radio_indices:
                                del self.vif_indices[radio_name]
                            break
                if not self.all_vif_indices():
                    self.next_vif_index = 0
                self._restart_polling()
                self._reconcile_vif_statuses()
                self.publish_state()
        if set(indices) != confirmed_absent:
            raise SessionError(
                self.tr("delete_vif_failed", error="device did not confirm deletion")
            )
        self.log("INFO", "all_vifs_deleted")
        return {"deleted": "all"}

    def reconnect_vifs(self, indices: list[int]) -> Job:
        return self.jobs.submit(
            "reconnect_vifs",
            lambda job: self._job_reconnect_vifs(job, indices),
            device_id=self.device_id,
        )

    def _job_reconnect_vifs(self, job: Job, indices: list[int]) -> dict:
        with self._vif_create_lock:
            return self._job_reconnect_vifs_locked(job, indices)

    def _job_reconnect_vifs_locked(self, job: Job, indices: list[int]) -> dict:
        if self._lan_ip_change_in_progress():
            raise SessionError(self.tr("lan_ip_busy"))
        manager = self.manager
        if not manager or not indices:
            raise SessionError(self.tr("not_connected"))
        with self._lock:
            if self.vif_op_in_progress:
                self.log("WARN", "vif_op_in_progress")
                raise SessionError(self.tr("vif_op_in_progress"))
            self.vif_op_in_progress = True
        # Reconnect bounces wireless interfaces (restart/ifdown-ifup): stop
        # only the wireless simulation (spec §5.6).
        self._stop_simulation("wireless")
        self.log("INFO", "reconnecting_vifs", indices=", ".join(str(i) for i in indices))
        self.publish_state()
        try:
            ops.run_reconnect_vifs(manager, indices, self.log, cancelled=lambda: job.cancelled)
            self.log("INFO", "vifs_reconnect_done")
        except StaProfileError as exc:
            raise SessionError(self.tr("vif_compat_failed", error=exc)) from exc
        finally:
            self.vif_op_in_progress = False
            self._restart_polling()
            self.publish_state()
        return {"reconnected": indices}

    def refresh_clients(self) -> dict:
        """Port of _on_refresh_clients (re-discover VIFs from the device)."""
        manager = self.manager
        if not manager:
            raise SessionError(self.tr("not_connected"))
        if self.vif_op_in_progress:
            self.log("WARN", "vif_op_in_progress")
            raise SessionError(self.tr("vif_op_in_progress"))
        if self._lan_ip_active:
            self.log("WARN", "lan_change_busy_op")
            raise SessionError(self.tr("lan_change_busy_op"))
        with self._lock:
            connection_generation = self._disconnect_generation
            report_generation = self._report_generation
            observed_at = float(self._report_clock())
        existing = manager.discover_existing_vifs()
        with self._lock:
            if (
                manager is not self.manager
                or connection_generation != self._disconnect_generation
                or report_generation != self._report_generation
            ):
                raise SessionError(self.tr("not_connected"))
            self.vif_indices = existing
            if existing:
                self.next_vif_index = (
                    max(idx for indices in existing.values() for idx in indices) + 1
                )
            else:
                self.next_vif_index = 0
        self._restart_polling()
        total = sum(len(v) for v in existing.values())
        self.log("INFO", "clients_refreshed", count=total)
        self._observe_configured_mounts(
            "wireless",
            manager,
            source="absence_seen",
            observed_at=observed_at,
            complete=True,
        )
        self.publish_state()
        return {"vif_indices": {k: list(v) for k, v in existing.items()}}

    # ------------------------------------------------------------------
    # Virtual wired clients (ports _on_create_wired & friends)
    # ------------------------------------------------------------------

    @contextmanager
    def _wired_mutation(self) -> Iterator[WiredManager]:
        """Claim one wired operation without waiting behind another operation."""
        if not self._wired_mutation_lock.acquire(blocking=False):
            self.log("WARN", "wired_op_in_progress")
            raise SessionError(self.tr("wired_op_in_progress"))
        claimed = False
        try:
            with self._lock:
                closed_error = self._operation_closed_error_locked()
                if closed_error is not None:
                    raise closed_error
                if self._lan_ip_active:
                    self.log("WARN", "lan_change_busy_op")
                    raise SessionError(self.tr("lan_change_busy_op"))
                if not self.manager or not self.wired_manager:
                    raise SessionError(self.tr("not_connected"))
                wired_manager = self.wired_manager
                self.wired_op_in_progress = True
                claimed = True
            yield wired_manager
        finally:
            if claimed:
                with self._lock:
                    self.wired_op_in_progress = False
                try:
                    self.publish_state()
                except Exception:  # noqa: BLE001 - cleanup must release the operation gate
                    pass
            self._wired_mutation_lock.release()

    def _wired_operation_is_current(
        self, wired_manager: WiredManager, connection_generation: int
    ) -> bool:
        with self._lock:
            return (
                self.wired_manager is wired_manager
                and self._disconnect_generation == connection_generation
            )

    def create_wired(self, count: int, vlan_text: str) -> Job:
        return self.jobs.submit(
            "create_wired",
            lambda job: self._job_create_wired(job, count, vlan_text),
            device_id=self.device_id,
        )

    def _job_create_wired(self, _job: Job, count: int, vlan_text: str) -> dict:
        if not self.manager:
            raise SessionError(self.tr("not_connected"))
        if self._lan_ip_active:
            self.log("WARN", "lan_change_busy_op")
            raise SessionError(self.tr("lan_change_busy_op"))
        vlan_id: int | None = None
        text = (vlan_text or "").strip()
        if text:
            try:
                parsed = int(text)
            except ValueError:
                parsed = -1
            if not 1 <= parsed <= 4094:
                self.log("WARN", "wired_vlan_invalid")
                raise SessionError(self.tr("wired_vlan_invalid"))
            vlan_id = parsed
        with self._wired_mutation() as wired_manager:
            with self._lock:
                connection_generation = self._disconnect_generation
            # Creating wired clients reloads wired networking: stop only the
            # wired simulation (spec §5.6); a wireless run keeps going.
            if self._wired_operation_is_current(wired_manager, connection_generation):
                self._stop_simulation("wired")
            self.publish_state()
            created_identities: list[ClientIdentity] = []
            batch_failed = True

            def on_created(identity: ClientIdentity) -> None:
                created_identities.append(identity)
                self._record_created_mount("wired", wired_manager, connection_generation, identity)

            try:
                ok, total = ops.run_create_wired(
                    wired_manager, count, vlan_id, self.log, on_created=on_created
                )
                batch_failed = len(created_identities) != count
                self.log("INFO", "wired_created_done", ok=ok, total=total)
            finally:
                self._observe_configured_mounts(
                    "wired",
                    wired_manager,
                    source="discovered",
                    observed_at=float(self._report_clock()),
                    complete=not batch_failed,
                )
            # Recovery condition: restore wan suppression when the batch left no
            # residual wcl_* clients behind. A replacement connection is never
            # refreshed or repaired by this operation.
            try:
                if (
                    self._wired_operation_is_current(wired_manager, connection_generation)
                    and not wired_manager.discover_existing()
                ):
                    wired_manager.restore_wan_if_ours()
            except Exception:  # noqa: BLE001
                self.log("WARN", "wired_probe_failed")
            if self._wired_operation_is_current(wired_manager, connection_generation):
                self._refresh_wired_locked(
                    owner=wired_manager, connection_generation=connection_generation
                )
                self._start_wired_polling()
            return {"ok": ok, "total": total}

    def delete_wired(self, indices: list[int]) -> Job:
        return self.jobs.submit(
            "delete_wired",
            lambda job: self._job_delete_wired(job, indices),
            device_id=self.device_id,
        )

    def _job_delete_wired(self, _job: Job, indices: list[int]) -> dict:
        with self._wired_mutation() as wired_manager:
            return self._delete_wired_indices(wired_manager, indices)

    def _delete_wired_indices(self, wired_manager: WiredManager, indices: list[int]) -> dict:
        """Delete while the caller owns the wired mutation gate."""
        with self._lock:
            connection_generation = self._disconnect_generation
        if self._wired_operation_is_current(wired_manager, connection_generation):
            self._stop_simulation("wired")
            self._invalidate_report_mounts("wired", indices)
        self.publish_state()
        confirmed_absent: set[int] = set()
        try:
            ops.run_delete_wired(wired_manager, indices, self.log)
        finally:
            device_absent, inventory_snapshot = self._confirmed_absent_indices(
                "wired", wired_manager, indices
            )
            confirmed_absent.update(device_absent)
            self._observe_configured_mounts(
                "wired",
                wired_manager,
                source="deleted",
                observed_at=float(self._report_clock()),
                complete=True,
                absent_indices=confirmed_absent,
                candidate_indices=indices,
                inventory_snapshot=inventory_snapshot,
            )
        try:
            if (
                self._wired_operation_is_current(wired_manager, connection_generation)
                and not wired_manager.discover_existing()
            ):
                wired_manager.restore_wan_if_ours()
        except Exception:  # noqa: BLE001
            self.log("WARN", "wired_probe_failed")
        if self._wired_operation_is_current(wired_manager, connection_generation):
            self._refresh_wired_locked(
                owner=wired_manager, connection_generation=connection_generation
            )
        if set(indices) != confirmed_absent:
            raise SessionError(
                self.tr("wired_delete_failed", error="device did not confirm deletion")
            )
        return {"deleted": [index for index in indices if index in confirmed_absent]}

    def delete_all_wired(self) -> Job:
        return self.jobs.submit(
            "delete_all_wired", self._job_delete_all_wired, device_id=self.device_id
        )

    def _job_delete_all_wired(self, _job: Job) -> dict:
        with self._wired_mutation() as wired_manager:
            with self._lock:
                connection_generation = self._disconnect_generation
            if self._wired_operation_is_current(wired_manager, connection_generation):
                self._stop_simulation("wired")
            try:
                indices = sorted(wired_manager.discover_existing())
            except Exception:  # noqa: BLE001
                self.log("WARN", "wired_probe_failed")
                return {"deleted": []}
            if not indices:
                return {"deleted": []}
            return self._delete_wired_indices(wired_manager, indices)

    def refresh_wired(self) -> dict:
        if not self.wired_manager:
            raise SessionError(self.tr("not_connected"))
        return self._refresh_wired_locked()

    def _refresh_wired_locked(
        self,
        *,
        owner: WiredManager | None = None,
        connection_generation: int | None = None,
    ) -> dict:
        with self._lock:
            wired_manager = owner if owner is not None else self.wired_manager
            generation = (
                self._disconnect_generation
                if connection_generation is None
                else connection_generation
            )
            if wired_manager is None:
                return {"items": list(self._wired_statuses)}
            if self.wired_manager is not wired_manager or generation != self._disconnect_generation:
                return {"items": [] if owner is not None else list(self._wired_statuses)}
            report_generation = self._report_generation
            observed_at = float(self._report_clock())
        try:
            existing = wired_manager.discover_existing()
            statuses = wired_manager.get_client_statuses()
        except Exception:  # noqa: BLE001 - degrade to keeping the current view
            self.log("WARN", "wired_probe_failed")
            return {"items": list(self._wired_statuses)}
        published = self.publish_wired_statuses(
            statuses,
            owner=wired_manager,
            generation=generation,
            report_generation=report_generation,
        )
        if not published:
            return {"items": list(self._wired_statuses)}
        self.log("INFO", "wired_refreshed", count=len(existing))
        self._observe_configured_mounts(
            "wired",
            wired_manager,
            source="absence_seen",
            observed_at=observed_at,
            complete=True,
        )
        return {"items": [_dc(s) for s in statuses]}

    # ------------------------------------------------------------------
    # Business simulation (download) helpers
    # ------------------------------------------------------------------

    def sim_targets(
        self, client_type: str, indices: list[int] | Literal["all"]
    ) -> list[DownloadTarget]:
        """Resolve clients of one type to download targets.

        ``"all"`` selects every client of that type; a list selects by
        index. Wired targets without an IP are kept here — the runner
        counts them as skipped (a client without a lease cannot bind a
        source). Wireless works the same way (spec §5.2): ineligible
        clients (unassociated, no netdev, no valid IPv4) are passed
        through with an empty ``ip`` so the runner counts them as skipped
        and never launches them; a client that passes those checks but has
        vanished from the config (no status) is dropped instead.
        """
        if client_type not in ("wired", "wireless"):
            raise SessionError(self.tr("sim_unknown_type", type=client_type))
        if client_type == "wired":
            if not self.manager or not self.wired_manager:
                raise SessionError(self.tr("not_connected"))
            statuses = self.wired_manager.get_client_statuses()
            if indices != "all":
                wanted = set(indices)
                statuses = [s for s in statuses if s.index in wanted]
            return [
                DownloadTarget(s.index, f"wcl{s.index}", s.ip_address or "", s.macaddr or "")
                for s in statuses
            ]

        manager = self.manager
        if manager is None:
            raise SessionError(self.tr("not_connected"))
        if indices == "all":
            wanted = sorted(self.all_vif_indices())
        else:
            wanted = sorted(set(indices))
        netdevs = manager.get_vif_netdevs()
        associated = manager.get_associated_states(wanted)
        iface_statuses = manager.get_interface_statuses()
        targets: list[DownloadTarget] = []
        for idx in wanted:
            netdev = netdevs.get(idx, "")
            net_name = manager.get_vif_network_name(idx)
            ip = iface_statuses.get(net_name, {}).get("ip", "")
            if not (associated.get(idx, False) and netdev and _is_ipv4(ip)):
                # Ineligible: empty ip -> the runner counts it as skipped and
                # never queues it (same semantics as a wired client with no
                # lease). The status RPC is not worth firing for these.
                targets.append(DownloadTarget(idx, netdev, "", ""))
                continue
            status = manager.get_vif_status(idx)
            if status is None:
                continue  # client no longer configured: drop, like wired does
            targets.append(DownloadTarget(idx, netdev, ip, status.macaddr))
        return targets

    def simulation_start(
        self,
        client_type: str,
        url: str,
        rate_limit_mbps: float,
        indices: list[int] | Literal["all"],
        *,
        urls: Sequence[str] | None = None,
    ) -> dict:
        with self._lock:
            closed_error = self._operation_closed_error_locked()
            if closed_error is not None:
                raise closed_error
            reservation = _SimulationStartReservation(client_type)
            self._simulation_start_reservations.add(reservation)
        try:
            return self._simulation_start_reserved(
                client_type,
                url,
                rate_limit_mbps,
                indices,
                reservation=reservation,
                urls=urls,
            )
        finally:
            with self._lock:
                self._simulation_start_reservations.discard(reservation)
            reservation.finished.set()

    def _simulation_start_reserved(
        self,
        client_type: str,
        url: str,
        rate_limit_mbps: float,
        indices: list[int] | Literal["all"],
        *,
        reservation: _SimulationStartReservation,
        urls: Sequence[str] | None = None,
    ) -> dict:
        """Start one client type's simulation; return the runner's start result.

        Ported from the device route: LAN-IP-change guard, policy-route
        pre-flight for this client type, target resolution, start and logs.
        Failures raise :class:`SessionError` carrying the same ``code`` the
        route used to emit, so fleet fan-out records them per device and the
        device route keeps its error envelope.
        """
        self._raise_if_operations_closed()
        if not urls and not url.strip():
            raise SessionError(self.tr("sim_url_required"), code="sim_url_required")
        try:
            normalized_urls = normalize_download_urls(urls) if urls else None
        except ValueError as error:
            message = self.tr("sim_invalid_url", error=error)
            raise SessionError(message, code="sim_invalid_url") from error
        if self._lan_ip_change_in_progress():
            raise SessionError(self.tr("lan_ip_busy"))
        self._clear_retired_simulation_for_start(client_type)
        sim = self.simulations.get(client_type)
        if sim is None:
            raise SessionError(self.tr("not_connected"))
        # Pre-flight policy routes for THIS client type (spec §5.4): wired
        # uses WiredManager's 1000+N tables, wireless the wireless manager's
        # 2000+N. A failure only warns — it never blocks the start.
        preflight = self.wired_manager if client_type == "wired" else self.manager
        if preflight is not None:
            try:
                preflight.ensure_policy_routes()
            except Exception as e:  # noqa: BLE001 - pre-flight must not block the start
                self.log("WARN", "policy_route_failed", error=e)
        try:
            targets = self.sim_targets(client_type, indices)
            with self._lock:
                closed_error = self._operation_closed_error_locked()
                if closed_error is not None:
                    raise closed_error
                if reservation.cancelled.is_set():
                    raise SessionError(self.tr("server_stopping"), code="server_stopping")
            result = sim.start(
                targets,
                url,
                rate_limit_mbps,
                urls=normalized_urls,
                cancel_event=reservation.cancelled,
            )
        except SimulationBusyError as e:
            self.log("WARN", "sim_busy")
            raise SessionError(self.tr("sim_busy"), code="sim_busy") from e
        except SimulationToolError as e:
            self.log("ERROR", "sim_tool_missing")
            raise SessionError(self.tr("sim_tool_missing"), code="sim_tool_missing") from e
        except SimulationSshError as e:
            self.log("ERROR", "sim_ssh_unreachable")
            raise SessionError(self.tr("sim_ssh_unreachable"), code="sim_ssh_unreachable") from e
        except SimulationCapacityError as e:
            self.log(
                "WARN",
                "sim_capacity_exhausted",
                limit=e.limit,
                eligible=e.eligible,
                running=e.running,
            )
            raise SessionError(
                self.tr(
                    "sim_capacity_exhausted",
                    limit=e.limit,
                    eligible=e.eligible,
                    running=e.running,
                ),
                code="sim_capacity_exhausted",
            ) from e
        except SimulationStartCancelledError as e:
            raise SessionError(self.tr("sim_start_cancelled"), code="sim_start_cancelled") from e
        if normalized_urls:
            self.log(
                "INFO",
                "sim_started_continuous",
                count=result["started"],
                presets=len(normalized_urls),
            )
        else:
            self.log("INFO", "sim_started", count=result["started"], url=url)
        if result["queued"]:
            self.log("INFO", "sim_queued", count=result["queued"], cap=MAX_CONCURRENT)
        return result

    def simulation_stop(self, client_type: str) -> dict:
        """Stop one client type's simulation; no-op when none was ever started."""
        sim = self.simulations.get(client_type)
        retired = None
        with self._lock:
            retired_candidates = [
                item
                for item in self._retired_simulations
                if self._simulation_client_type(item, client_type) == client_type
            ]
            active_retired = next(
                (item for item in retired_candidates if self._simulation_is_active(item)),
                None,
            )
            retired = active_retired or (retired_candidates[0] if retired_candidates else None)
        if retired is not None and (
            sim is None or active_retired is not None or not self._simulation_is_active(sim)
        ):
            sim = retired
        elif sim is None:
            if retired is None:
                return {"stopped": 0}
            sim = retired
        try:
            result = sim.stop()
        except SimulationSshError as e:
            self._simulation_stop_errors[client_type] = str(e)
            self.log("ERROR", "sim_stop_unconfirmed", error=e)
            raise SessionError(
                self.tr("sim_stop_unconfirmed", error=e), code="sim_stop_unconfirmed"
            ) from e
        if self._simulation_is_active(sim):
            message = "simulation remains active after stop"
            self._simulation_stop_errors[client_type] = message
            self.log("ERROR", "sim_stop_unconfirmed", error=message)
            raise SessionError(
                self.tr("sim_stop_unconfirmed", error=message), code="sim_stop_unconfirmed"
            )
        if retired is not None:
            with self._lock:
                self._retired_simulations = [
                    item for item in self._retired_simulations if item is not retired
                ]
        self._simulation_stop_errors.pop(client_type, None)
        if result["stopped"]:
            self.log("INFO", "sim_stopped", count=result["stopped"])
        return result

    def simulation_status(self, client_type: str) -> dict:
        """Expose current and retired runs so a failed stop never looks idle."""
        current = self.simulations.get(client_type)
        with self._lock:
            retired = [
                item
                for item in self._retired_simulations
                if self._simulation_client_type(item, client_type) == client_type
            ]
            stop_error = self._simulation_stop_errors.get(client_type)
        active_retired = next((item for item in retired if self._simulation_is_active(item)), None)
        sim = active_retired or current or (retired[0] if retired else None)
        running = bool(sim and self._simulation_is_active(sim))
        return {
            "running": running,
            "rows": sim.rows() if sim is not None else [],
            "stop_error": stop_error,
        }

    def _clear_retired_simulation_for_start(self, client_type: str) -> None:
        """Require a failed old run to be confirmed stopped before replacement."""
        with self._lock:
            retired = [
                item
                for item in self._retired_simulations
                if self._simulation_client_type(item, client_type) == client_type
            ]
        for sim in retired:
            if not self._stop_simulation(client_type, simulation=sim):
                detail = self._simulation_stop_errors.get(
                    client_type, "previous simulation stop was not confirmed"
                )
                raise SessionError(
                    self.tr("sim_stop_unconfirmed", error=detail), code="sim_stop_unconfirmed"
                )
            with self._lock:
                self._retired_simulations = [
                    item for item in self._retired_simulations if item is not sim
                ]

    # ------------------------------------------------------------------
    # System (ports _refresh_system_info, fan, LAN IP, packages)
    # ------------------------------------------------------------------

    def get_system_info(self) -> dict:
        manager = self.manager
        if not manager:
            raise SessionError(self.tr("not_connected"))
        board: dict = {}
        info: dict = {}
        try:
            data = manager.get_system_info()
            board = data.get("board", {}) or {}
            info = data.get("info", {}) or {}
        except Exception:  # noqa: BLE001
            pass
        temperatures: dict = {}
        try:
            temperatures = manager.get_temperatures()
        except Exception:  # noqa: BLE001
            pass
        fan_status: dict = {}
        try:
            fan_status = manager.get_fan_status()
        except Exception:  # noqa: BLE001
            pass
        lan_ip = ""
        try:
            lan_ip = manager.get_interface_statuses().get("lan", {}).get("ip", "")
        except Exception:  # noqa: BLE001
            pass
        return {
            "board": board,
            "info": info,
            "temperatures": temperatures,
            "fan": {
                "visible": self._has_fan,
                "mode": _fan_mode_of(fan_status),
                "enable": fan_status.get("enable", 1),
                "pwm": fan_status.get("pwm", 0),
            },
            "lan_ip": lan_ip,
        }

    def set_fan_mode(self, mode: str) -> dict:
        if not self.manager:
            raise SessionError(self.tr("not_connected"))
        try:
            ok = self.manager.set_fan_mode(mode)
        except Exception as e:  # noqa: BLE001
            self.log("ERROR", "fan_mode_failed")
            raise SessionError(self.tr("fan_mode_failed")) from e
        if ok:
            self.log("INFO", "fan_mode_set", mode=mode)
            return {"mode": mode}
        self.log("ERROR", "fan_mode_failed")
        raise SessionError(self.tr("fan_mode_failed"))

    def apply_lan_ip(self, new_ip: str) -> Job:
        """Port of _on_apply_lan_ip: validates synchronously, then jobs."""

        def busy() -> None:
            self.log("WARN", "lan_ip_busy")
            raise SessionError(self.tr("lan_ip_busy"))

        def lan_busy() -> None:
            self.log("WARN", "lan_change_busy_op")
            raise SessionError(self.tr("lan_change_busy_op"))

        with self._lock:
            closed_error = self._operation_closed_error_locked()
            if closed_error is not None:
                raise closed_error
            if self._lan_ip_active or self._lan_ip_owner is not None:
                lan_busy()
            manager = self.manager
            if not manager:
                raise SessionError(self.tr("not_connected"))
            if (
                self.captures
                or self._capture_start_reservation is not None
                or self.vif_op_in_progress
                or self.wired_op_in_progress
                or any(sim.running for sim in self.simulations.values())
            ):
                busy()
        try:
            statuses = manager.get_interface_statuses()
            current = statuses.get("lan", {}).get("ip", "")
            validated = validate_lan_ip(new_ip, current)
        except ValueError as e:
            self.log("WARN", str(e))
            raise SessionError(str(e)) from e

        with self._lock:
            closed_error = self._operation_closed_error_locked()
            if closed_error is not None:
                raise closed_error
            if self._lan_ip_active or self._lan_ip_owner is not None:
                lan_busy()
            if self.manager is not manager:
                raise SessionError(self.tr("not_connected"))
            if (
                self.captures
                or self._capture_start_reservation is not None
                or self.vif_op_in_progress
                or self.wired_op_in_progress
                or any(sim.running for sim in self.simulations.values())
            ):
                busy()
            lan_owner = object()
            self._pending_lan_ip = validated
            self._lan_ip_active = True
            self._lan_ip_owner = lan_owner
        try:
            self._stop_polling()
            self._stop_wired_polling()
            self.publish_state()
            job = self.jobs.submit(
                "lan_ip",
                lambda j: self._job_lan_ip(j, validated, lan_owner),
                device_id=self.device_id,
            )
        except Exception:
            with self._lock:
                if self._lan_ip_owner is lan_owner:
                    self._lan_ip_active = False
                    self._lan_ip_owner = None
                    self._lan_ip_job = None
            raise
        with self._lock:
            if self._lan_ip_owner is lan_owner:
                self._lan_ip_job = job
        return job

    def _job_lan_ip(self, job: Job, new_ip: str, owner: object | None = None) -> dict:
        manager = self.manager
        assert manager is not None
        try:
            try:
                wm, radios = ops.run_lan_ip_change(
                    manager,
                    self.host,
                    self.username,
                    self._password,
                    new_ip,
                    self.log,
                    cancelled=lambda: job.cancelled,
                )
            except ops.LanIpStageError as e:
                self.disconnect()
                if e.stage == "write":
                    self.log("ERROR", "lan_ip_write_error", error=e.detail)
                else:
                    self.log("ERROR", "lan_ip_reconnect_error", ip=new_ip, error=e.detail)
                raise SessionError(str(e.detail)) from e
            self.log("INFO", "lan_ip_success", ip=new_ip)
            self._on_connected(wm, radios, new_ip, self.username, self._password)
            return {"ip": new_ip}
        finally:
            with self._lock:
                if owner is None or self._lan_ip_owner is owner:
                    self._lan_ip_active = False
                    self._lan_ip_owner = None
                    self._lan_ip_job = None

    def install_packages(self, apk_paths: list[Path]) -> Job:
        return self.jobs.submit(
            "install_packages",
            lambda job: self._job_install_packages(job, apk_paths),
            device_id=self.device_id,
        )

    def _job_install_packages(self, _job: Job, apk_paths: list[Path]) -> dict:
        self._raise_if_operations_closed()
        if not self.manager:
            raise SessionError(self.tr("not_connected"))
        if self._lan_ip_active:
            self.log("WARN", "lan_change_busy_op")
            raise SessionError(self.tr("lan_change_busy_op"))
        if not apk_paths:
            self.log("WARN", "pkg_no_apks", path="")
            raise SessionError(self.tr("pkg_no_apks", path=""))
        ok = ops.run_install_packages(self.host, self.username, apk_paths, self.log)
        if ok:
            self.log("INFO", "pkg_install_ok")
            return {"installed": [p.name for p in apk_paths]}
        self.log("ERROR", "pkg_install_failed")
        raise SessionError(self.tr("pkg_install_failed"))

    # ------------------------------------------------------------------
    # Capture (ports _on_start_capture / _on_stop_capture)
    # ------------------------------------------------------------------

    def capture_statuses(self) -> list[dict]:
        out = []
        # Capture threads pop from ``self.captures`` in _on_capture_done; a
        # snapshot avoids "dictionary changed size during iteration".
        with self._lock:
            captures = list(self.captures.items())
        for iface, run in captures:
            out.append(
                {
                    "iface": iface,
                    "state": getattr(run, "ui_state", "capturing"),
                    "channel": run.channel,
                    "bandwidth": run.bandwidth,
                    "packets": getattr(run, "ui_packets", 0),
                    "size_bytes": getattr(run, "ui_bytes", 0),
                }
            )
        return out

    def capture_start(self, save_dir: str, bands: dict) -> dict:
        with self._lock:
            closed_error = self._operation_closed_error_locked()
            if closed_error is not None:
                raise closed_error
            if self._lan_ip_active:
                self.log("WARN", "lan_ip_busy")
                raise SessionError(self.tr("lan_ip_busy"))
            if self.captures or self._capture_start_reservation is not None:
                self.log("WARN", "capture_in_progress")
                raise SessionError(self.tr("capture_in_progress"))
            if not self.manager:
                raise SessionError(self.tr("not_connected"))
            reservation = _CaptureStartReservation()
            self._capture_start_reservation = reservation
            host, username = self.host, self.username

        started_runs: list[ops.CaptureRun] = []
        ifaces: list[str] = []
        try:
            save_path = localfs.resolve_save_dir(save_dir)
            save_path.mkdir(parents=True, exist_ok=True)
            capture_mgr = CaptureManager(host, username)
            ts = time.strftime("%y_%m_%d_%H_%M_%S")
            for band, iface, phy in (("2g", "mon0", "phy0"), ("5g", "mon1", "phy1")):
                if not bands.get(band):
                    continue
                with self._lock:
                    if reservation.cancelled.is_set() or self._shutdown_done:
                        raise SessionError(self.tr("server_stopping"))
                cfg = bands[band]
                path = str(save_path / capture_filename(self.device_id, band, ts))
                run = self._spawn_capture(capture_mgr, iface, phy, cfg, path)
                if run is not None:
                    started_runs.append(run)
                ifaces.append(iface)
            with self._lock:
                if reservation.cancelled.is_set() or self._shutdown_done:
                    raise SessionError(self.tr("server_stopping"))
                self.publish_state()
            return {"ifaces": ifaces, "save_dir": str(save_path)}
        except Exception:
            # Remove only runs owned by this startup before canceling any thread.
            with self._lock:
                owned_runs = set(started_runs)
                reservation.draining = True
                reservation.pending_runs.update(started_runs)
                for iface, run in list(self.captures.items()):
                    if run in owned_runs:
                        self.captures.pop(iface, None)
            for run in started_runs:
                try:
                    run.cancel()
                except Exception:  # noqa: BLE001 - preserve the original startup failure
                    pass
            alive_runs = self._wait_for_capture_runs(started_runs)
            with self._lock:
                for run in started_runs:
                    if run not in alive_runs:
                        reservation.pending_runs.discard(run)
                if self._capture_start_reservation is reservation and not reservation.pending_runs:
                    self._capture_start_reservation = None
                    reservation.finished.set()
            try:
                with self._lock:
                    self.publish_state()
            except Exception:  # noqa: BLE001 - preserve the original startup failure
                pass
            raise
        finally:
            with self._lock:
                if self._capture_start_reservation is reservation and (
                    not reservation.draining or not reservation.pending_runs
                ):
                    self._capture_start_reservation = None
                    reservation.finished.set()

    def _wait_for_capture_runs(self, runs: list[Any], timeout: float = 2.0) -> list[Any]:
        deadline = time.monotonic() + timeout
        for run in runs:
            is_alive = getattr(run, "is_alive", None)
            if not callable(is_alive) or not is_alive():
                continue
            remaining = deadline - time.monotonic()
            if remaining > 0:
                run.join(timeout=remaining)
        alive: list[Any] = []
        for run in runs:
            is_alive = getattr(run, "is_alive", None)
            if callable(is_alive) and is_alive():
                alive.append(run)
        return alive

    def _capture_run_finished(self, owner: Any) -> None:
        if owner is None:
            return
        with self._lock:
            reservation = self._capture_start_reservation
            if reservation is None or not reservation.draining:
                return
            reservation.pending_runs.discard(owner)
            if not reservation.pending_runs and self._capture_start_reservation is reservation:
                self._capture_start_reservation = None
                reservation.finished.set()

    def _spawn_capture(
        self, capture_mgr: CaptureManager, iface: str, phy: str, cfg: dict, path: str
    ) -> ops.CaptureRun:
        run: ops.CaptureRun

        def on_stats(name: str, state: str, packets: int, size_bytes: int) -> None:
            self._on_capture_stats(name, state, packets, size_bytes, owner=run)

        def on_done(name: str) -> None:
            self._on_capture_done(name, owner=run)

        run = ops.CaptureRun(
            capture_mgr,
            iface,
            phy,
            int(cfg.get("channel", 1)),
            str(cfg.get("bandwidth", "HT20")),
            path,
            self.log,
            on_stats,
            on_done,
        )
        run.ui_state = "capturing"  # type: ignore[attr-defined]
        if cfg.get("follow_radio"):
            run.follow_radio = True
            run.channel = 0
            run.bandwidth = ""
        run.ui_packets = 0  # type: ignore[attr-defined]
        run.ui_bytes = 0  # type: ignore[attr-defined]
        with self._lock:
            reservation = self._capture_start_reservation
            if self._shutdown_done or (reservation is not None and reservation.cancelled.is_set()):
                raise SessionError(self.tr("server_stopping"))
            self.captures[iface] = run
        try:
            run.start()
        except Exception:
            with self._lock:
                if self.captures.get(iface) is run:
                    self.captures.pop(iface, None)
            try:
                run.cancel()
            except Exception:  # noqa: BLE001 - preserve the synchronous start failure
                pass
            raise
        return run

    def _on_capture_stats(
        self,
        iface: str,
        state: str,
        packets: int,
        size_bytes: int,
        *,
        owner: ops.CaptureRun | None = None,
    ) -> None:
        with self._lock:
            run = self.captures.get(iface)
            if owner is not None and run is not owner:
                return
            if run is not None:
                run.ui_state = state  # type: ignore[attr-defined]
                run.ui_packets = packets  # type: ignore[attr-defined]
                run.ui_bytes = size_bytes  # type: ignore[attr-defined]
            if run is not None:
                event: dict[str, Any] = {
                    "type": "capture-stats",
                    "iface": iface,
                    "state": state,
                    "packets": packets,
                    "size_bytes": size_bytes,
                    "device_id": self.device_id,
                }
                # Carry the capture parameters too: a stats frame can beat the
                # GET /capture/status response, and the UI should not have to guess the
                # row's channel/bandwidth from this event. Only include them while the
                # run is still tracked: a final frame can arrive after captures were
                # cleared (shutdown / removal), and a 0/"" fallback would flip the row's
                # real channel and bandwidth. Omitting the keys lets the UI keep its
                # current values.
                event["channel"] = getattr(run, "channel", 0)
                event["bandwidth"] = getattr(run, "bandwidth", "")
            else:
                event = {
                    "type": "capture-stats",
                    "iface": iface,
                    "state": state,
                    "packets": packets,
                    "size_bytes": size_bytes,
                    "device_id": self.device_id,
                }
            self.events.publish(event)

    def _on_capture_done(self, iface: str, *, owner: ops.CaptureRun | None = None) -> None:
        self._capture_run_finished(owner)
        with self._lock:
            run = self.captures.get(iface)
            if owner is not None and run is not owner:
                return
            if run is not None:
                self.captures.pop(iface, None)
            self.publish_state()

    def capture_stop(self, iface: str | None = None, stop_all: bool = False) -> dict:
        stopped: list[str] = []
        with self._lock:
            if stop_all:
                reservation = self._capture_start_reservation
                if reservation is not None:
                    reservation.cancelled.set()
                captures = list(self.captures.items())
            elif iface and iface in self.captures:
                captures = [(iface, self.captures[iface])]
            else:
                captures = []
        for name, run in captures:
            cancel_ok = True
            try:
                run.cancel()
            except Exception:  # noqa: BLE001 - stop the remaining runs too
                cancel_ok = False
            is_alive = getattr(run, "is_alive", None)
            if callable(is_alive) and not is_alive():
                with self._lock:
                    if self.captures.get(name) is run:
                        self.captures.pop(name, None)
                self._capture_run_finished(run)
                stopped.append(name)
            elif cancel_ok:
                stopped.append(name)
        return {"stopped": stopped}

    # ------------------------------------------------------------------
    # Shutdown (ports closeEvent cleanup semantics)
    # ------------------------------------------------------------------

    def _stop_and_wait_capture_start(self, *, for_removal: bool) -> None:
        with self._lock:
            reservation = self._capture_start_reservation
            if reservation is not None:
                reservation.cancelled.set()
        if reservation is not None and not reservation.finished.wait(timeout=5.0):
            error = SessionError(self.tr("cleanup_failed", error="capture startup did not finish"))
            raise error

    def _cancel_and_wait_simulation_starts(self) -> None:
        with self._lock:
            reservations = list(self._simulation_start_reservations)
            simulations = list(self.simulations.values()) + list(self._retired_simulations)
        for reservation in reservations:
            reservation.cancelled.set()
        for sim in simulations:
            cancel_start = getattr(sim, "cancel_start", None)
            if callable(cancel_start):
                cancel_start()
        for reservation in reservations:
            reservation.finished.wait()

    def shutdown(self) -> None:
        with self._lock:
            if self._cleanup_completed:
                return
            self._shutdown_done = True
        self._cancel_and_wait_simulation_starts()
        # A creation already committing UCI must finish its current client
        # before cleanup. The shutdown flag stops it before the next client.
        with self._vif_create_lock:
            pass
        with self._wired_mutation_lock:
            pass
        self._stop_and_wait_capture_start(for_removal=False)
        self._cleanup(for_removal=False)
        with self._lock:
            self._cleanup_completed = True

    def cleanup_for_removal(self) -> None:
        """Clean the device before its fleet inventory record is deleted.

        Runs the exact same cleanup as :meth:`shutdown` (same residual guard and
        LAN-IP-in-flight handling), but reports failure as :class:`SessionError`
        instead of swallowing it, so the fleet can keep the record.
        """
        with self._lock:
            if self._removal_done:
                raise SessionError(self.tr("device_removed", id=self.device_id))
            if self._removal_in_progress:
                raise SessionError(self.tr("device_removal_in_progress", id=self.device_id))
            self._removal_in_progress = True
        self._cancel_and_wait_simulation_starts()
        try:
            with self._vif_create_lock:
                pass
            with self._wired_mutation_lock:
                pass
            self._stop_and_wait_capture_start(for_removal=True)
            self._cleanup(for_removal=True)
            with self._lock:
                self._removal_done = True
        finally:
            with self._lock:
                self._removal_in_progress = False

    def _cleanup(self, *, for_removal: bool) -> None:
        """Shared exit/removal cleanup (ports closeEvent cleanup semantics).

        A LAN IP change may be in flight: cancel it first (the probe loop aborts
        within one attempt) and skip device cleanup when the address being
        changed to may make the old manager unreachable. Local workers always
        stop. Device cleanup only runs when residuals actually exist (wireless
        VIFs, wired clients or the WAN marker) — ``cleanup_all_vifs`` and
        ``cleanup_all`` are not idempotent no-ops on the device.

        ``for_removal=False`` is exit cleanup: failures are swallowed and a
        skipped cleanup is now reported as a failure. ``for_removal=True`` raises
        :class:`SessionError` so removal keeps the inventory record.
        """
        cleanup_errors: list[str] = []

        def record_cleanup_error(error: object) -> None:
            cleanup_errors.append(str(error))
            self.log("WARN", "cleanup_failed", error=error)

        # Snapshot the live objects before any blocking cleanup call: a
        # concurrent disconnect() (e.g. during removal or exit) must not make
        # a later decision see manager/wired_manager/vif_indices as None and
        # skip the required wired cleanup while the record is still deleted.
        with self._lock:
            manager = self.manager
            wired_manager = self._owned_wired_manager_locked(
                allow_last_wired=not for_removal,
                allow_retired_cleanup=not for_removal,
            )
            vif_indices = {k: list(v) for k, v in self.vif_indices.items()}
            wireless_cleanup = manager or (self._last_wireless_manager if not for_removal else None)
            cleanup_observed_at = float(self._report_clock())
            capture_reservation = self._capture_start_reservation
            if capture_reservation is not None:
                capture_reservation.cancelled.set()
            captures = list(self.captures.items())
        lan_change_in_flight = self._lan_ip_active
        if lan_change_in_flight and self._lan_ip_job is not None:
            self._lan_ip_job.cancel()
            for _ in range(100):
                if self._lan_ip_job.state not in ("queued", "running"):
                    break
                time.sleep(0.1)
        self._stop_polling()
        self._stop_wired_polling()
        for _, run in captures:
            try:
                run.cancel()
            except Exception:  # noqa: BLE001 - a stuck capture must not block cleanup
                pass
        alive_capture_runs = self._wait_for_capture_runs([run for _, run in captures])
        alive_ids = {id(run) for run in alive_capture_runs}
        with self._lock:
            # A timed-out run still owns its interface, including on a removal retry.
            for iface, run in captures:
                if id(run) not in alive_ids and self.captures.get(iface) is run:
                    self.captures.pop(iface)
        if alive_capture_runs:
            error = SessionError(self.tr("cleanup_failed", error="capture cleanup timed out"))
            if for_removal:
                raise error
            record_cleanup_error(error)
        self._stop_all_simulations()
        if for_removal and manager is None:
            raise SessionError(self.tr("not_connected"))
        # Cleanup covers both kinds of residuals: wireless VIFs and wired
        # clients. A failing wired probe must never abort shutdown.
        try:
            wired_residuals = bool(wired_manager and wired_manager.discover_existing())
            marker_present = bool(wired_manager and wired_manager.has_wan_marker())
        except Exception as exc:  # noqa: BLE001
            wired_residuals = False
            marker_present = False
            if wired_manager is not None:
                record_cleanup_error(f"wired cleanup could not be confirmed: {exc}")
        wireless_residuals = bool(manager and vif_indices)
        if wireless_cleanup is not None and not wireless_residuals and not lan_change_in_flight:
            try:
                wireless_residuals = bool(wireless_cleanup.discover_existing_vifs())
            except Exception as exc:
                record_cleanup_error(f"wireless cleanup could not be confirmed: {exc}")
        needs_cleanup = wireless_residuals or wired_residuals or marker_present
        if needs_cleanup and not lan_change_in_flight:
            self.log("INFO", "cleanup_vifs")
            if wireless_cleanup and wireless_residuals:
                try:
                    with self._policy_route_lock:
                        wireless_cleanup.cleanup_all_vifs()
                    self._observe_configured_mounts(
                        "wireless",
                        wireless_cleanup,
                        source="cleanup",
                        observed_at=cleanup_observed_at,
                        complete=True,
                        allow_last_wireless=not for_removal,
                    )
                except Exception as e:  # noqa: BLE001 - exit swallows, removal reports
                    if for_removal:
                        raise SessionError(self.tr("cleanup_failed", error=e)) from e
                    record_cleanup_error(e)
            if wired_manager is not None:
                try:
                    wired_manager.cleanup_all()
                    self._observe_configured_mounts(
                        "wired",
                        wired_manager,
                        source="cleanup",
                        observed_at=cleanup_observed_at,
                        complete=True,
                        allow_last_wired=not for_removal,
                        allow_retired_wired_cleanup=not for_removal,
                    )
                except Exception as e:  # noqa: BLE001 - exit swallows, removal reports
                    if for_removal:
                        raise SessionError(self.tr("cleanup_failed", error=e)) from e
                    record_cleanup_error(e)
        elif needs_cleanup:
            # A LAN change is still settling: the old manager may be unreachable
            # and cleanup could hit the wrong address. Exit only warns; removal
            # refuses so the record is kept. No residuals → nothing to skip.
            self.log("WARN", "cleanup_skipped_lan_change")
            if for_removal:
                raise SessionError(self.tr("cleanup_skipped_lan_change"))
            record_cleanup_error("device cleanup skipped during LAN IP change")

        with self._lock:
            simulation_errors = dict(self._simulation_stop_errors)
        if simulation_errors or cleanup_errors:
            details = [
                f"{client_type}: {message}"
                for client_type, message in sorted(simulation_errors.items())
            ] + cleanup_errors
            detail = "; ".join(details)
            code = (
                "sim_stop_unconfirmed"
                if simulation_errors and not cleanup_errors
                else "cleanup_failed"
            )
            raise SessionError(self.tr("cleanup_failed", error=detail), code=code)


def _dc(obj: Any) -> dict:
    """Dataclass -> plain dict (snake_case fields as-is)."""
    if hasattr(obj, "__dataclass_fields__"):
        return {k: getattr(obj, k) for k in obj.__dataclass_fields__}
    return dict(obj)


def _fan_mode_of(status: dict) -> str:
    """Derive the fan mode label from device state."""
    enable = status.get("enable", 1)
    if enable == 1:
        return "auto"
    if enable == 2:
        # PWM polarity on BPi-R3 Mini is inverted: pwm=0 -> full speed ("on")
        return "on" if status.get("pwm", 0) == 0 else "off"
    return "auto"


def _is_ipv4(value: str) -> bool:
    """True when *value* parses as a dotted-quad IPv4 address."""
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return True

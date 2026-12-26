"""DeviceSession state-machine tests (parity semantics from main_window.py)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from bpi_vif_manager.models import ApInfo
from bpi_vif_manager.simulation import DownloadTarget
from bpi_vif_manager.sta_compat import StaProfileError
from bpi_vif_manager.ubus_client import UbusError
from bpi_vif_manager.webapp import ops
from bpi_vif_manager.webapp import session as session_mod
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.jobs import JobManager
from bpi_vif_manager.webapp.monitor import MonitorStore
from bpi_vif_manager.webapp.report_model import ClientIdentity, ConfiguredInventory
from bpi_vif_manager.webapp.session import SessionError
from bpi_vif_manager.webapp.simulation import SimulationSession, SimulationSshError
from bpi_vif_manager.wireless_manager import WirelessManager
from tests.test_web_simulation import BlockingFakeSsh, FakeSsh
from tests.web_fakes import FakeUbusClient, FakeWiredManager, FakeWirelessManager

# Sessions created by make_session are registered here so the autouse
# teardown can kill any simulation poll thread a test left running
# (otherwise leaked threads run real ssh every 2 s after monkeypatch
# reverts).
_sessions: list = []


def make_session(monkeypatch) -> session_mod.DeviceSession:
    events = EventBus()
    s = session_mod.DeviceSession(events, JobManager(events))
    s.language = "en"
    monkeypatch.setattr(session_mod, "WirelessManager", FakeWirelessManager)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    _sessions.append(s)
    return s


def wait_job(job, timeout: float = 5.0):
    deadline = time.time() + timeout
    while job.state in ("queued", "running") and time.time() < deadline:
        time.sleep(0.02)
    assert job.state in ("done", "error"), f"job stuck in {job.state}"
    return job


def log_texts(s) -> list[str]:
    return [e["text"] for e in s.events.history() if e.get("type") == "log"]


@pytest.fixture()
def no_sleep(monkeypatch):
    monkeypatch.setattr(ops.time, "sleep", lambda _s: None)


@pytest.fixture(autouse=True)
def _stop_simulations_after_test():
    yield
    for s in _sessions:
        # Both sessions: wired via the compat alias, wireless when present.
        for sim in (s.simulation, getattr(s, "wireless_simulation", None)):
            if sim is not None and sim.running:
                sim._running = False  # bypass ssh: deterministic thread death
                sim._wake.set()
                if sim._thread is not None:
                    sim._thread.join(timeout=5)
    _sessions.clear()


def make_connected(monkeypatch) -> session_mod.DeviceSession:
    """Connected session with fake device managers (no SSH connect job)."""
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    return s


def fake_ssh(monkeypatch) -> FakeSsh:
    fs = FakeSsh()
    monkeypatch.setattr("bpi_vif_manager.webapp.simulation.ssh_exec", fs)
    return fs


def start_sim(s, client_type: str) -> None:
    """Launch one download on the given session (fake ssh underneath)."""
    iface = "wcl0" if client_type == "wired" else "phy1-sta0"
    ip = "10.0.0.2" if client_type == "wired" else "10.0.1.2"
    target = DownloadTarget(0, iface, ip, "02:00:00:00:00:01")
    s.simulations[client_type].start([target], "http://mirror/f", 1.0)


def start_both(s) -> None:
    start_sim(s, "wired")
    start_sim(s, "wireless")


# ---------------------------------------------------------------------------
# Connect / disconnect
# ---------------------------------------------------------------------------


def test_connect_discovers_residual_vifs(monkeypatch):
    class ResidualManager(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.residuals = {"radio0": [3, 4]}

    s = make_session(monkeypatch)
    monkeypatch.setattr(session_mod, "WirelessManager", ResidualManager)
    s.connect("192.168.1.1", "root", "pw")
    wait_job(_last(s))
    assert s.state_snapshot()["connected"] is True
    assert s.vif_indices == {"radio0": [3, 4]}
    assert s.next_vif_index == 5
    assert any("Discovered 2" in t for t in log_texts(s))


def test_connect_auth_failure(monkeypatch):
    class NoLogin(FakeUbusClient):
        def login(self, username: str, password: str) -> bool:
            return False

    s = make_session(monkeypatch)
    monkeypatch.setattr(session_mod, "UbusClient", NoLogin)
    s.connect("192.168.1.1", "root", "bad")
    job = wait_job(_last(s))
    assert job.state == "error"
    assert "Authentication failed" in job.error["message"]
    assert s.state_snapshot()["connected"] is False


def test_connect_transport_failure_is_not_auth_failure(monkeypatch):
    """A dead link must report a connection failure, NOT 'check your password'.

    Regression: UbusClient.login used to swallow every UbusError into False,
    so an unreachable device was reported as an authentication failure
    (reproduced live: connecting to a nonexistent host said 认证失败).
    """
    from bpi_vif_manager.ubus_client import UbusClient as RealUbusClient
    from bpi_vif_manager.ubus_client import UbusError

    class DeadLinkClient(RealUbusClient):
        def _raw_call(self, *args, **kwargs):
            raise UbusError(10, "Connection failed: timed out")

    s = make_session(monkeypatch)
    monkeypatch.setattr(session_mod, "UbusClient", DeadLinkClient)
    s.connect("192.168.199.1", "root", "")
    job = wait_job(_last(s))
    assert job.state == "error"
    assert "Authentication failed" not in job.error["message"]
    assert "Connection failed" in job.error["message"]


def _last(s) -> object:
    jobs = [j for j in s.jobs._jobs.values()]  # noqa: SLF001
    return jobs[-1]


def test_disconnect_keeps_device_state(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    s._on_connected(manager, manager.get_radios(), "1.2.3.4", "root", "pw")
    s.disconnect()
    snap = s.state_snapshot()
    assert snap["connected"] is False
    assert snap["vif_indices"] == {}
    assert manager.cleanup_calls == 0  # disconnect never touches device
    assert any("Disconnected" in t for t in log_texts(s))


def test_disconnect_keeps_simulation_visible_until_remote_stop_finishes(monkeypatch):
    s = make_session(monkeypatch)
    stop_entered = threading.Event()
    stop_release = threading.Event()

    class BlockingSimulation:
        active = True
        running = True

        def stop(self):
            stop_entered.set()
            stop_release.wait(timeout=2)
            self.active = False
            self.running = False

    sim = BlockingSimulation()
    s.simulations = {"wired": sim}
    worker = threading.Thread(target=s.disconnect)
    worker.start()
    try:
        assert stop_entered.wait(timeout=1)
        assert s.has_active_or_pending_simulation() is True
    finally:
        stop_release.set()
        worker.join(timeout=2)
    assert s.has_active_or_pending_simulation() is False
    assert s.simulations == {}


def test_disconnect_accepts_unhashable_legacy_simulation(monkeypatch):
    s = make_session(monkeypatch)
    legacy = SimpleNamespace(running=False, active=False, stop=lambda: None)
    s.simulations = {"wired": legacy}

    s.disconnect()

    assert s.simulations == {}
    assert s._retired_simulations == []


def test_shutdown_waits_for_admitted_simulation_start_and_cancels_launch(monkeypatch):
    s = make_connected(monkeypatch)
    target_entered = threading.Event()
    target_release = threading.Event()
    shutdown_done = threading.Event()
    start_errors: list[BaseException] = []

    class TrackingSimulation:
        running = False
        active = False
        start_calls = 0
        stop_calls = 0

        def start(self, *_args, **_kwargs):
            self.start_calls += 1
            self.running = True
            self.active = True
            return {"started": 1, "queued": 0, "skipped": 0}

        def stop(self):
            self.stop_calls += 1
            self.running = False
            self.active = False
            return {"stopped": 1}

    sim = TrackingSimulation()
    s.simulations["wired"] = sim

    def blocked_targets(*_args):
        target_entered.set()
        target_release.wait(timeout=2)
        return [DownloadTarget(0, "wcl0", "10.0.0.2")]

    monkeypatch.setattr(s, "sim_targets", blocked_targets)

    def start():
        try:
            s.simulation_start("wired", "", 1.0, "all", urls=["https://a.test/file"])
        except BaseException as error:
            start_errors.append(error)

    starter = threading.Thread(target=start)
    shutdown = threading.Thread(target=lambda: (s.shutdown(), shutdown_done.set()))
    starter.start()
    assert target_entered.wait(timeout=1)
    assert s.has_active_or_pending_simulation() is True
    shutdown.start()
    try:
        assert not shutdown_done.wait(timeout=0.05), (
            "cleanup concluded before startup admission finished"
        )
    finally:
        target_release.set()
        starter.join(timeout=2)
        shutdown.join(timeout=2)

    assert start_errors
    assert sim.start_calls == 0
    assert sim.running is False
    assert sim.stop_calls == 0


def test_failed_stop_remains_stoppable_and_blocks_replacement_start(monkeypatch):
    s = make_connected(monkeypatch)
    fake_ssh(monkeypatch)

    class FailingSimulation:
        client_type = "wired"
        running = True
        active = True
        stop_error = True
        stop_calls = 0

        def stop(self):
            self.stop_calls += 1
            if self.stop_error:
                raise SimulationSshError("remote stop failed")
            self.running = False
            self.active = False
            return {"stopped": 1}

    old = FailingSimulation()
    s.simulations = {"wired": old}
    s.disconnect()

    with pytest.raises(SessionError, match="remote stop failed"):
        s.simulation_stop("wired")

    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    with pytest.raises(SessionError, match="remote stop failed"):
        s.simulation_start("wired", "", 1.0, "all", urls=["https://a.test/file"])
    assert s.simulations["wired"].running is False

    old.stop_error = False
    assert s.simulation_stop("wired") == {"stopped": 1}
    assert old not in s._retired_simulations


def test_device_shutdown_retries_after_simulation_stop_failure(monkeypatch):
    s = make_connected(monkeypatch)
    fake = fake_ssh(monkeypatch)
    sim = SimulationSession(
        "h",
        "root",
        s.events,
        poll_interval=3600,
        client_type="wired",
        device_id=s.device_id,
    )
    sim._running = True
    s.simulations = {"wired": sim}
    fake.fail_stop = True

    with pytest.raises(SessionError, match="not confirmed|stop was not confirmed"):
        s.shutdown()
    assert sim.running is True

    fake.fail_stop = False
    s.shutdown()

    assert sim.running is False


def test_device_shutdown_surfaces_wireless_cleanup_failure(monkeypatch):
    s = make_connected(monkeypatch)
    s.vif_indices = {"radio0": [0]}

    def fail_cleanup():
        raise RuntimeError("offline VIF cleanup failed")

    monkeypatch.setattr(s.manager, "cleanup_all_vifs", fail_cleanup)

    with pytest.raises(SessionError, match="offline VIF cleanup failed"):
        s.shutdown()


def test_retired_wireless_stop_does_not_affect_wired_control(monkeypatch):
    s = make_connected(monkeypatch)
    fake_ssh(monkeypatch)
    wireless = SimulationSession(
        "h",
        "root",
        s.events,
        poll_interval=3600,
        client_type="wireless",
        device_id=s.device_id,
    )
    wireless._running = True
    s.simulations = {"wireless": wireless}
    monkeypatch.setattr(
        wireless,
        "stop",
        lambda: (_ for _ in ()).throw(SimulationSshError("wireless stop failed")),
    )
    s.disconnect()

    assert s.simulation_stop("wired") == {"stopped": 0}
    assert wireless.running is True


def test_shutdown_propagates_cancel_into_running_simulation_start(monkeypatch):
    s = make_connected(monkeypatch)
    fake = BlockingFakeSsh()
    monkeypatch.setattr("bpi_vif_manager.webapp.simulation.ssh_exec", fake)
    sim = SimulationSession(
        "h",
        "root",
        s.events,
        poll_interval=3600,
        client_type="wired",
        device_id=s.device_id,
    )
    s.simulations = {"wired": sim}
    errors: list[BaseException] = []
    monkeypatch.setattr(
        s,
        "sim_targets",
        lambda *_args: [DownloadTarget(0, "wcl0", "10.0.0.2")],
    )

    def start():
        try:
            s.simulation_start("wired", "", 1.0, "all", urls=["https://a.test/file"])
        except BaseException as error:
            errors.append(error)

    starter = threading.Thread(target=start)
    shutdown = threading.Thread(target=s.shutdown)
    starter.start()
    assert fake.start_entered.wait(timeout=1)
    shutdown.start()
    try:
        deadline = time.monotonic() + 1
        while not sim._start_cancelled and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sim._start_cancelled is True
    finally:
        fake.start_release.set()
        starter.join(timeout=2)
        shutdown.join(timeout=2)

    assert errors
    assert not any("--interface" in call for call in fake.calls)
    assert sim.running is False


def test_simulation_status_exposes_retired_stop_failure(monkeypatch):
    s = make_connected(monkeypatch)
    wireless = SimulationSession(
        "h",
        "root",
        s.events,
        poll_interval=3600,
        client_type="wireless",
        device_id=s.device_id,
    )
    wireless._running = True
    s.simulations = {"wireless": wireless}
    monkeypatch.setattr(
        wireless,
        "stop",
        lambda: (_ for _ in ()).throw(SimulationSshError("wireless stop failed")),
    )
    s.disconnect()

    status = s.simulation_status("wireless")

    assert status["running"] is True
    assert "wireless stop failed" in status["stop_error"]


# ---------------------------------------------------------------------------
# VIF creation: locks, limits, batch rhythm
# ---------------------------------------------------------------------------


def test_create_vifs_refused_while_locked(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.vif_op_in_progress = True
    s.create_vifs("radio0", "ssid", "aa", "psk2", "test-pass", 1)
    job = wait_job(_last(s))
    assert job.state == "error"
    assert "Another VIF operation" in job.error["message"]
    assert manager.created == []


def test_scan_refused_while_vif_operation_is_in_progress(monkeypatch):
    s = make_connected(monkeypatch)
    s.vif_op_in_progress = True

    def unexpected_scan(_manager, _radio):
        raise AssertionError("scan must not run during a VIF operation")

    monkeypatch.setattr(ops, "run_scan", unexpected_scan)
    s.scan("radio0")
    job = wait_job(_last(s))

    assert job.state == "error"
    assert "Another VIF operation" in job.error["message"]


def test_scan_serializes_with_entire_create_operation(monkeypatch, no_sleep):
    s = make_connected(monkeypatch)
    manager = s.manager
    create_entered = threading.Event()
    create_release = threading.Event()
    scan_entered = threading.Event()
    original_create = manager.create_vif

    def blocked_create(config):
        create_entered.set()
        create_release.wait(timeout=2)
        original_create(config)

    def scan(_manager, _radio):
        scan_entered.set()
        return []

    monkeypatch.setattr(manager, "create_vif", blocked_create)
    monkeypatch.setattr(ops, "run_scan", scan)
    create_job = s.create_vifs("radio0", "home", "aa:bb", "psk2", "test-secret", 1)
    assert create_entered.wait(timeout=1)
    scan_job = s.scan("radio0")
    try:
        assert not scan_entered.wait(timeout=0.05), "scan ran while VIF creation was active"
    finally:
        create_release.set()
        wait_job(create_job)
        wait_job(scan_job)

    assert create_job.state == "done"
    assert scan_job.state == "done"


def test_scan_result_is_discarded_after_connection_generation_changes(monkeypatch):
    s = make_connected(monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    def blocked_scan(_manager, _radio):
        entered.set()
        release.wait(timeout=2)
        return []

    monkeypatch.setattr(ops, "run_scan", blocked_scan)
    job = s.scan("radio0")
    assert entered.wait(timeout=1)
    s.disconnect()
    release.set()
    wait_job(job)

    assert job.state == "error"
    assert "Not connected" in job.error["message"]


def test_create_vifs_enforces_max_stas(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": list(range(19))}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.create_vifs("radio0", "ssid", "aa", "psk2", "test-pass", 1)
    job = wait_job(_last(s))
    assert job.state == "error"
    assert "Cannot create 1 VIFs" in job.error["message"]
    assert manager.created == []


def test_create_vifs_batch_success(monkeypatch, no_sleep):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.iface_statuses = {
        f"vif{i}_net": {"up": True, "ip": f"192.168.50.{i + 2}"} for i in range(10)
    }
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.create_vifs("radio0", "home", "aa:bb", "psk2", "test-secret", 10)
    job = wait_job(_last(s))
    assert job.state == "done"
    assert job.result == {"indices": list(range(10))}
    assert [c.index for c in manager.created] == list(range(10))
    assert all(c.macaddr.startswith("02:") for c in manager.created)
    assert all(c.radio_name == "radio0" and c.ssid == "home" for c in manager.created)
    assert s.vif_indices == {"radio0": list(range(10))}
    texts = log_texts(s)
    assert any("VIF-0 online, IP: 192.168.50.2" in t for t in texts)
    assert any("VIF-9 online, IP: 192.168.50.11" in t for t in texts)
    assert any("Batch creation completed." in t for t in texts)
    assert s.vif_op_in_progress is False


def test_create_vifs_continues_after_fourth_client_profile_failure(monkeypatch, no_sleep):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.iface_statuses = {
        f"vif{i}_net": {"up": True, "ip": f"192.168.50.{i + 2}"} for i in range(10)
    }
    attempted = []

    def create(config):
        attempted.append(config.index)
        assert config.compat_frequency == 5220
        if config.index == 3:
            raise StaProfileError("SSH timed out for vif3_net")
        manager.created.append(config)

    monkeypatch.setattr(manager, "create_vif", create)
    monkeypatch.setattr(manager, "supports_runtime_sta_profile", lambda: True, raising=False)
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")

    job = wait_job(
        s.create_vifs(
            "radio1", "home", "8c:86:dd:48:93:fa", "psk2", "test-secret", 10, compat_frequency=5220
        )
    )

    assert attempted == list(range(10))
    assert s.vif_indices == {"radio1": [0, 1, 2, 4, 5, 6, 7, 8, 9]}
    assert job.state == "error"
    assert "9/10" in job.error["message"]
    texts = log_texts(s)
    assert any("VIF-3 creation failed: SSH timed out" in t for t in texts)
    assert not any("Batch creation completed." in t for t in texts)
    assert s.vif_op_in_progress is False


def test_create_vifs_assoc_timeout_marks_disconnect(monkeypatch, no_sleep):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()  # iface never comes up
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.create_vifs("radio0", "home", "aa:bb", "none", "", 1)
    job = wait_job(_last(s))
    assert job.state == "done"
    texts = log_texts(s)
    assert any("association timeout (30s)" in t for t in texts)
    assert any("wireless association failed" in t for t in texts)


def test_create_vifs_rf_associated_without_lease_reports_offline(monkeypatch, no_sleep):
    """Phase 1 gates on RF association, not on iface `up`.

    `up` only flips once netifd reaches IFS_UP (DHCP lease bound), so a STA
    that associates in seconds but gets a slow lease used to burn the whole
    30s window and report 'association timeout' + disconnect even though the
    RF link was up (reproduced live: AP showed the client connected, tool
    logged association timeout).
    """
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.associated = {0: True}  # RF link up...
    manager.iface_statuses = {}  # ...but no lease yet: iface never `up`
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.create_vifs("radio0", "home", "aa:bb", "psk2", "test-secret", 1)
    job = wait_job(_last(s))
    assert job.state == "done"
    texts = log_texts(s)
    assert not any("association timeout" in t for t in texts)
    # DHCP was retried against the associated link and reported as no-lease,
    # not as an association failure.
    assert manager.renewed == ["vif0_net", "vif0_net", "vif0_net"]
    assert any("associated but no IP" in t for t in texts)


# ---------------------------------------------------------------------------
# Delete / reconnect / refresh
# ---------------------------------------------------------------------------


def test_delete_all_vifs_resets_state(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [7, 8]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.delete_all_vifs()
    job = wait_job(_last(s))
    assert job.state == "done"
    assert manager.cleanup_calls == 1
    assert s.vif_indices == {}
    assert s.next_vif_index == 0
    assert any("All VIFs deleted." in t for t in log_texts(s))


def test_delete_vifs_removes_indices(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0, 1, 2]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.delete_vifs([1, 2])
    job = wait_job(_last(s))
    assert job.state == "done", job.error
    assert manager.deleted == [[1, 2]]
    assert s.vif_indices == {"radio0": [0]}


def test_delete_all_vifs_clears_status_view(monkeypatch):
    """Regression: after Delete All the status view must empty.

    The poller stops for good once no indices remain, so nothing else ever
    corrects GET /api/vifs/status or pushes a `vifs` event — the web table
    kept showing deleted clients (delete-all must publish an empty view).
    """
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [7, 8]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._stop_polling()  # deterministic: no background tick races the assertions
    s.poll_vif_statuses([7, 8])
    assert len(s.cached_vif_statuses()) == 2

    published: list = []
    original = s.events.publish

    def spy(event):
        published.append(event)
        return original(event)

    s.events.publish = spy  # type: ignore[method-assign]

    s.delete_all_vifs()
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.cached_vif_statuses() == []
    assert any(e.get("type") == "vifs" and e["items"] == [] for e in published)


def test_delete_every_selected_vif_clears_status_view(monkeypatch):
    """Selecting all rows and deleting them has the same dead-poller gap."""
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [7, 8]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._stop_polling()
    s.poll_vif_statuses([7, 8])
    s.delete_vifs([7, 8])
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.vif_indices == {"radio0": []}
    assert s.cached_vif_statuses() == []


def test_in_flight_poll_tick_cannot_resurrect_deleted_rows(monkeypatch):
    """A tick that captured pre-delete indices must not push rows back.

    _stop_polling joins with a 2s timeout, so a slow tick can outlive the
    delete; the publish path must re-check which indices are still tracked.
    """
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [7, 8]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._stop_polling()
    s.poll_vif_statuses([7, 8])
    s.delete_all_vifs()
    wait_job(_last(s))
    s.poll_vif_statuses([7, 8])  # the old poller's late tick
    assert s.cached_vif_statuses() == []


def test_reconnect_redo_dhcp_when_associated(monkeypatch, no_sleep):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    manager.associated = {0: True}
    manager.iface_statuses = {"vif0_net": {"up": True, "ip": ""}}  # no IP yet
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    # DHCP succeeds on second probe: renew_dhcp fills the IP
    calls = {"n": 0}

    def renew(net):
        calls["n"] += 1
        manager.iface_statuses["vif0_net"]["ip"] = "10.0.0.9"
        return True

    manager.renew_dhcp = renew
    s.reconnect_vifs([0])
    job = wait_job(_last(s))
    assert job.state == "done"
    assert calls["n"] == 1
    assert manager.restarted == []  # association kept -> no interface bounce
    texts = log_texts(s)
    assert any("redoing DHCP" in t for t in texts)
    assert any("Reconnect finished." in t for t in texts)


def test_reconnect_reassociates_when_disconnected(monkeypatch, no_sleep):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    manager.associated = {0: False}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")

    def restart(net):
        manager.associated[0] = True
        return True

    manager.restart_interface = restart
    manager.renew_dhcp = lambda net: (
        manager.iface_statuses.update({"vif0_net": {"up": True, "ip": "10.0.0.5"}}) or True
    )
    s.reconnect_vifs([0])
    job = wait_job(_last(s))
    assert job.state == "done"
    texts = log_texts(s)
    assert any("not associated, re-associating" in t for t in texts)


def test_refresh_clients_resyncs_indices(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio1": [9]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    manager.residuals = {"radio1": [9, 10]}
    result = s.refresh_clients()
    assert result["vif_indices"] == {"radio1": [9, 10]}
    assert s.next_vif_index == 11
    assert any("Client list refreshed: 2" in t for t in log_texts(s))


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------


def test_scan_blocked_at_hardware_limit(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": list(range(19))}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.scan("radio0")
    job = wait_job(_last(s))
    assert job.state == "error"
    assert "hardware limit" in job.error["message"]


def test_scan_success(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.scan_aps = [ApInfo("home", "aa:bb:cc:dd:ee:ff", 6, -45, "WPA2-PSK", 2437, "psk2")]
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.scan("radio0")
    job = wait_job(_last(s))
    assert job.state == "done"
    # Contract: job result is ApInfo[] (an array)
    assert job.result[0]["ssid"] == "home"
    assert any("Scan complete. Found 1 AP(s)." in t for t in log_texts(s))


# ---------------------------------------------------------------------------
# Poll enrichment (assoclist truth + interface IP)
# ---------------------------------------------------------------------------


def test_poll_enrichment_states(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0, 1, 2]}
    manager.associated = {0: True, 1: True, 2: False}
    manager.iface_statuses = {
        "vif0_net": {"up": True, "ip": "10.0.0.2"},
        "vif1_net": {"up": True, "ip": ""},
        "vif2_net": {"up": True, "ip": "10.0.0.4"},  # stale IP, but not associated
    }
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.poll_vif_statuses([0, 1, 2])
    items = {i["index"]: i for i in s.cached_vif_statuses()}
    assert items[0]["state"] == "online" and items[0]["ip_address"] == "10.0.0.2"
    assert items[1]["state"] == "offline" and items[1]["ip_address"] == ""
    assert items[2]["state"] == "disconnect" and items[2]["ip_address"] == ""
    assert items[0]["band"] == "2g"


# ---------------------------------------------------------------------------
# Wired clients
# ---------------------------------------------------------------------------


def test_wired_vlan_validation(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.create_wired(1, "abc")
    job = wait_job(_last(s))
    assert job.state == "error"
    assert "VLAN ID" in job.error["message"]
    assert s.wired_manager.created == []


def test_wired_create_restores_wan_when_no_residuals(monkeypatch, no_sleep):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    restores_after_connect = s.wired_manager.restore_calls  # connect self-heal
    s.create_wired(2, "")
    job = wait_job(_last(s))
    assert job.state == "done"
    assert job.result == {"ok": 0, "total": 2}  # no DHCP in fake
    assert s.wired_manager.suppress_calls == 1
    assert s.wired_manager.apply_calls == 2
    assert len(s.wired_manager.created) == 2
    assert all(c[2].startswith("02:") for c in s.wired_manager.created)
    # after the batch: no residual wcl_* -> wan suppression restored exactly once
    assert s.wired_manager.restore_calls == restores_after_connect + 1


def test_wired_probe_failure_degrades(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.wired_manager.fail_probe = True
    result = s.refresh_wired()  # soft-degrades: keeps the current view
    assert result["items"] == []
    assert any("probe failed" in t for t in log_texts(s))


class _AllocatingWiredManager(FakeWiredManager):
    def create_client(self, index: int, vlan_id, macaddr: str) -> None:
        super().create_client(index, vlan_id, macaddr)
        self.residuals[index] = {"macaddr": macaddr, "vlan_id": vlan_id}


def _make_allocating_connected(monkeypatch, residuals=None):
    s = make_session(monkeypatch)
    wired = _AllocatingWiredManager()
    if residuals:
        wired.residuals = residuals
    monkeypatch.setattr(session_mod, "WiredManager", lambda client: wired)
    s._on_connected(FakeWirelessManager(), [], "h", "root", "pw")
    s._stop_wired_polling()
    return s, wired


def _start_blocked_wired_create(s, monkeypatch):
    wired = s.wired_manager
    assert wired is not None
    entered = threading.Event()
    release = threading.Event()
    first_probe = [True]
    probe_calls: list[int] = []
    original_discover = wired.discover_existing

    def discover_existing():
        probe_calls.append(1)
        existing = original_discover()
        if first_probe[0]:
            first_probe[0] = False
            entered.set()
            assert release.wait(timeout=2.0)
        return existing

    monkeypatch.setattr(wired, "discover_existing", discover_existing)
    job = s.create_wired(1, "")
    assert entered.wait(timeout=1.0)
    return job, release, wired, probe_calls


def test_overlapping_wired_creates_do_not_allocate_same_index(monkeypatch, no_sleep):
    s, wired = _make_allocating_connected(monkeypatch)
    blocked_job, release, _, _ = _start_blocked_wired_create(s, monkeypatch)
    try:
        second_job = s.create_wired(1, "")
        second = wait_job(second_job)
        assert second.state == "error"
        assert second.error == {"message": "Another wired operation is in progress."}
        assert wired.created == []
    finally:
        release.set()
        first = wait_job(blocked_job)

    assert first.state == "done"
    assert [entry[0] for entry in wired.created] == [0]
    third = wait_job(s.create_wired(1, ""))
    assert third.state == "done"
    assert [entry[0] for entry in wired.created] == [0, 1]
    s._stop_wired_polling()


def test_wired_create_failure_releases_busy_state(monkeypatch, no_sleep):
    s, wired = _make_allocating_connected(monkeypatch)
    original_stop = s._stop_simulation
    failed_once = [False]

    def fail_first_preparation(client_type: str, **kwargs) -> None:
        if client_type == "wired" and not failed_once[0]:
            failed_once[0] = True
            raise session_mod.SessionError("preparation failed")
        original_stop(client_type, **kwargs)

    monkeypatch.setattr(s, "_stop_simulation", fail_first_preparation)

    failed = wait_job(s.create_wired(1, ""))

    assert failed.state == "error"
    assert failed.error == {"message": "preparation failed"}
    assert s.wired_op_in_progress is False
    succeeded = wait_job(s.create_wired(1, ""))
    assert succeeded.state == "done"
    assert len(wired.created) == 1
    s._stop_wired_polling()


def test_wired_delete_all_uses_same_guard(monkeypatch, no_sleep):
    s, wired = _make_allocating_connected(
        monkeypatch,
        {
            0: {"macaddr": "02:00:00:00:00:00", "vlan_id": None},
            1: {"macaddr": "02:00:00:00:00:01", "vlan_id": None},
        },
    )
    initial_apply_calls = wired.apply_calls
    blocked_job, release, _, probe_calls = _start_blocked_wired_create(s, monkeypatch)
    try:
        result = wait_job(s.delete_all_wired())
        assert result.state == "error"
        assert result.error == {"message": "Another wired operation is in progress."}
        assert probe_calls == [1], "delete-all read the old wired index list"
        assert wired.deleted == []
        assert wired.apply_calls == initial_apply_calls
    finally:
        release.set()
        created = wait_job(blocked_job)
    assert created.state == "done"
    s._stop_wired_polling()


def test_disconnect_during_wired_create_does_not_refresh_new_connection(monkeypatch, no_sleep):
    s, _old_wired = _make_allocating_connected(monkeypatch)
    blocked_job, release, old_wired, _ = _start_blocked_wired_create(s, monkeypatch)
    new_wired = _AllocatingWiredManager()
    try:
        s.disconnect()
        monkeypatch.setattr(session_mod, "WiredManager", lambda client: new_wired)
        s._on_connected(FakeWirelessManager(), [], "new-h", "root", "pw")
        s._stop_wired_polling()
        restores_after_connect = new_wired.restore_calls
        new_discover_calls: list[int] = []
        original_discover = new_wired.discover_existing

        def discover_existing():
            new_discover_calls.append(1)
            return original_discover()

        monkeypatch.setattr(new_wired, "discover_existing", discover_existing)
    finally:
        release.set()
        result = wait_job(blocked_job)

    assert result.state == "done"
    assert old_wired.created and old_wired.created[0][0] == 0
    assert new_discover_calls == []
    assert new_wired.restore_calls == restores_after_connect
    s._stop_wired_polling()


def test_shutdown_waits_for_wired_operation_before_cleanup(monkeypatch, no_sleep):
    s, wired = _make_allocating_connected(
        monkeypatch, {0: {"macaddr": "02:00:00:00:00:00", "vlan_id": None}}
    )
    blocked_job, release, _, _ = _start_blocked_wired_create(s, monkeypatch)
    cleanup_started = threading.Event()
    cleanup_calls: list[int] = []
    original_cleanup = wired.cleanup_all

    def cleanup_all() -> None:
        cleanup_calls.append(1)
        cleanup_started.set()
        original_cleanup()

    monkeypatch.setattr(wired, "cleanup_all", cleanup_all)
    shutdown_finished = threading.Event()
    shutdown_thread = threading.Thread(target=lambda: (s.shutdown(), shutdown_finished.set()))
    try:
        shutdown_thread.start()
        deadline = time.time() + 1.0
        while not s._shutdown_done and time.time() < deadline:
            time.sleep(0.005)
        assert s._shutdown_done is True
        assert not cleanup_started.wait(timeout=0.1), (
            "cleanup ran while wired create still owned the device"
        )
        assert not shutdown_finished.is_set()
        assert cleanup_calls == []
    finally:
        release.set()
        first = wait_job(blocked_job)
        shutdown_thread.join(timeout=2.0)

    assert first.state == "done"
    assert not shutdown_thread.is_alive()
    assert shutdown_finished.is_set()
    assert cleanup_calls == [1]


def test_removal_waits_for_inflight_wired_mutation(monkeypatch, no_sleep):
    s, _wired = _make_allocating_connected(monkeypatch)
    blocked_job, release, wired, _ = _start_blocked_wired_create(s, monkeypatch)
    removal_finished = threading.Event()
    removal_errors = []

    def remove():
        try:
            s.cleanup_for_removal()
        except Exception as error:  # noqa: BLE001 - returned to the test thread
            removal_errors.append(error)
        finally:
            removal_finished.set()

    removal = threading.Thread(target=remove)
    removal.start()
    try:
        with pytest.raises(session_mod.SessionError):
            s.capture_start("", {})
        assert not removal_finished.wait(timeout=0.1), (
            "removal finished before the wired mutation released the device"
        )
    finally:
        release.set()
        created = wait_job(blocked_job)
        removal.join(timeout=2.0)

    assert created.state == "done"
    assert not removal.is_alive()
    assert removal_errors == []
    assert [entry[0] for entry in wired.created] == [0]


def test_successful_removal_blocks_new_configuration(monkeypatch, no_sleep):
    s, wired = _make_allocating_connected(monkeypatch)

    s.cleanup_for_removal()

    result = wait_job(s.create_wired(1, ""))
    assert result.state == "error"
    assert wired.created == []
    with pytest.raises(session_mod.SessionError):
        s.capture_start("", {})


@pytest.mark.parametrize("action", ["create", "delete", "delete_all"])
def test_wired_mutations_refuse_configuration_when_shutting_down(monkeypatch, no_sleep, action):
    s, wired = _make_allocating_connected(
        monkeypatch, {0: {"macaddr": "02:00:00:00:00:00", "vlan_id": None}}
    )
    s._shutdown_done = True

    if action == "create":
        job = s.create_wired(1, "")
    elif action == "delete":
        job = s.delete_wired([0])
    else:
        job = s.delete_all_wired()
    result = wait_job(job)

    assert result.state == "error"
    assert result.error == {"message": "Shutting down: cleaning up device..."}
    assert wired.created == []
    assert wired.deleted == []
    assert wired.apply_calls == 0


# ---------------------------------------------------------------------------
# LAN IP change & shutdown
# ---------------------------------------------------------------------------


def test_lan_ip_changes_are_exclusive(monkeypatch):
    s = make_connected(monkeypatch)
    submitted = []
    monkeypatch.setattr(
        s.jobs,
        "submit",
        lambda kind, fn, device_id="": (
            submitted.append((kind, fn)) or SimpleNamespace(state="queued", cancel=lambda: None)
        ),
    )

    s.apply_lan_ip("192.168.1.2")
    with pytest.raises(session_mod.SessionError, match="LAN IP change is in progress"):
        s.apply_lan_ip("192.168.1.3")

    assert len(submitted) == 1


def test_lan_ip_refused_after_shutdown_claim(monkeypatch):
    s = make_connected(monkeypatch)
    s._shutdown_done = True
    submitted = []
    monkeypatch.setattr(
        s.jobs,
        "submit",
        lambda kind, fn, device_id="": (
            submitted.append((kind, fn)) or SimpleNamespace(state="queued", cancel=lambda: None)
        ),
    )

    with pytest.raises(session_mod.SessionError, match="Shutting down"):
        s.apply_lan_ip("192.168.1.2")

    assert submitted == []


def test_lan_ip_active_until_reconnect_commit_finishes(monkeypatch):
    s = make_connected(monkeypatch)
    new_manager = FakeWirelessManager()
    monkeypatch.setattr(
        ops,
        "run_lan_ip_change",
        lambda *args, **kwargs: (new_manager, new_manager.get_radios()),
    )
    commit_entered = threading.Event()
    release_commit = threading.Event()
    original_on_connected = s._on_connected

    def blocking_on_connected(*args, **kwargs):
        commit_entered.set()
        assert release_commit.wait(timeout=2.0)
        original_on_connected(*args, **kwargs)

    monkeypatch.setattr(s, "_on_connected", blocking_on_connected)
    job = s.apply_lan_ip("192.168.1.2")
    try:
        assert commit_entered.wait(timeout=1.0)
        assert s._lan_ip_active is True
    finally:
        release_commit.set()
        wait_job(job)
        s._stop_polling()
        s._stop_wired_polling()


def test_lan_ip_invalid_rejected(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.lan_ip = "192.168.1.1"
    s._on_connected(manager, manager.get_radios(), "192.168.1.1", "root", "pw")
    with pytest.raises(session_mod.SessionError):
        s.apply_lan_ip("192.168.1.1")  # same as current -> rejected


def test_shutdown_cleans_up_residuals(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.shutdown()
    assert manager.cleanup_calls == 1
    assert any("Cleaning up VIFs on the device..." in t for t in log_texts(s))
    s.shutdown()  # idempotent
    assert manager.cleanup_calls == 1


def test_shutdown_cleans_wireless_after_session_disconnect(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio1": [0]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s.disconnect()
    assert manager.cleanup_calls == 0

    s.shutdown()

    assert manager.cleanup_calls == 1


@pytest.mark.parametrize(("has_clients", "has_wan_marker"), [(True, True), (False, True)])
def test_shutdown_cleans_wired_after_session_disconnect(monkeypatch, has_clients, has_wan_marker):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    wired = s.wired_manager
    assert wired is not None
    if has_clients:
        wired.residuals = {0: {"macaddr": "02:00:00:00:00:01", "vlan_id": None}}
    if has_wan_marker:
        monkeypatch.setattr(wired, "has_wan_marker", lambda: True)

    s.disconnect()
    assert wired.cleanup_calls == 0
    assert s.wired_manager is None

    s.shutdown()

    assert wired.cleanup_calls == 1


def test_shutdown_skips_cleanup_during_lan_change(monkeypatch):
    s = make_session(monkeypatch)
    manager = FakeWirelessManager()
    manager.residuals = {"radio0": [0]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._lan_ip_active = True
    with pytest.raises(SessionError, match="cleanup skipped during LAN IP change"):
        s.shutdown()
    assert manager.cleanup_calls == 0
    assert any("Skipping VIF cleanup" in t for t in log_texts(s))


# ---------------------------------------------------------------------------
# Language
# ---------------------------------------------------------------------------


def test_logs_follow_language_switch(monkeypatch):
    s = make_session(monkeypatch)
    s.log("INFO", "connecting_to", host="1.2.3.4")
    s.set_language("zh")
    s.log("INFO", "connecting_to", host="1.2.3.4")
    texts = log_texts(s)
    assert texts[0] == "Connecting to 1.2.3.4..."
    assert texts[1] == "正在连接 1.2.3.4..."


# ---------------------------------------------------------------------------
# SSE state event contract
# ---------------------------------------------------------------------------


def test_publish_state_event_is_flat(monkeypatch):
    """`{"type": "state", ...AppState}` at the top level (events.py header,
    events.ts StateEvent). A nested `{"state": {...}}` payload reads as
    connected=False in the UI, so the rail flickers to "disconnected"
    during VIF operations and only recovers on the next GET /api/state."""
    s = make_session(monkeypatch)
    seen: list[dict] = []
    monkeypatch.setattr(s.events, "publish", lambda ev: seen.append(ev))

    s.publish_state()

    assert len(seen) == 1
    ev = seen[0]
    assert ev["type"] == "state"
    assert "state" not in ev, "state payload must be flat per the SSE contract"
    assert ev["connected"] is False
    assert {"connected", "host", "radios", "locks", "poll", "captures"} <= set(ev)


def test_connect_ensures_policy_routes_for_existing(monkeypatch):
    class ResidualManager(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.residuals = {"radio0": [3, 4]}

    class ResidualWired(FakeWiredManager):
        def __init__(self, client=None) -> None:
            super().__init__(client)
            self.residuals = {0: {"macaddr": "02:00:00:00:00:01", "vlan_id": None}}

    s = make_session(monkeypatch)
    monkeypatch.setattr(session_mod, "WirelessManager", ResidualManager)
    monkeypatch.setattr(session_mod, "WiredManager", ResidualWired)
    s.connect("192.168.1.1", "root", "pw")
    wait_job(_last(s))
    assert s.state_snapshot()["connected"] is True
    assert s.manager.policy_route_calls == 1
    assert s.wired_manager.policy_route_calls == 1


# ---------------------------------------------------------------------------
# Independent wired/wireless simulation sessions (Task 3)
# ---------------------------------------------------------------------------


class LeaseUbus(FakeUbusClient):
    """Stateful device transport; real managers own binding parsing and UCI staging."""

    def __init__(self) -> None:
        super().__init__()
        self.ip = "192.168.88.10"
        self.gateway = "192.168.88.1"
        self.bound = True
        self.network = {"vif0_net": {".type": "interface", "metric": "2000"}}
        self.wireless = {
            "vif_0": {
                ".type": "wifi-iface",
                ".name": "vif_0",
                "device": "radio0",
                "ssid": "lease-ap",
                "bssid": "02:00:00:00:00:01",
                "macaddr": "02:00:00:00:00:02",
                "mode": "sta",
                "network": "vif0_net",
                "disabled": "0",
                "encryption": "psk2",
                "key": "test",
            }
        }
        self.fail_policy_write = False
        self.commits = 0
        self.reloads = 0

    def set_lease(self, ip: str, gateway: str) -> None:
        self.ip, self.gateway, self.bound = ip, gateway, True

    def fail_next_policy_write(self) -> None:
        self.fail_policy_write = True

    def uci_get(self, config, section=None, option=None):
        return self.call("uci", "get", {"config": config})

    def call(self, obj: str, method: str, params=None):
        if obj == "uci" and method == "get":
            values = self.network if params["config"] == "network" else self.wireless
            return {"values": {name: dict(section) for name, section in values.items()}}
        if obj == "network.interface" and method == "dump":
            return {
                "interface": [
                    {
                        "interface": "vif0_net",
                        "up": self.bound,
                        "pending": False,
                        "available": True,
                        "autostart": True,
                        "dynamic": False,
                        "uptime": 30,
                        "device": "phy1-sta0",
                        "l3_device": "phy1-sta0",
                        "ipv6-address": [],
                        "ipv4-address": [{"address": self.ip, "mask": 24}] if self.bound else [],
                        "route": [
                            {
                                "target": "0.0.0.0",
                                "mask": 0,
                                "nexthop": self.gateway,
                                "metric": 2000,
                            }
                        ]
                        if self.bound
                        else [],
                    }
                ]
            }
        if obj == "iwinfo" and method == "assoclist":
            return {"results": [{"mac": "02:00:00:00:00:01", "signal": -40}] if self.bound else []}
        if obj == "rc" and method == "init":
            assert params == {"name": "network", "action": "reload"}
            self.reloads += 1
            return {}
        raise AssertionError(f"unexpected device call: {obj}/{method} {params}")

    def uci_add(self, config, type_, name, values=None):
        assert config == "network"
        self.network[name] = {".type": type_, **values}
        return name

    def uci_set(self, config, section, values):
        assert config == "network"
        if (
            section == "vif0_rule"
            and values.get("src") == f"{self.ip}/32"
            and self.fail_policy_write
        ):
            self.fail_policy_write = False
            raise UbusError(10, "temporary policy write failure")
        self.network[section] = {**self.network[section], **values}
        return True

    def uci_commit(self, config):
        assert config == "network"
        self.commits += 1
        return True


def make_lease_policy_session(monkeypatch):
    session = make_session(monkeypatch)
    client = LeaseUbus()
    manager = WirelessManager(client)
    manager._cached_max_stas = 19  # Avoid the production SSH hardware probe in this test.
    manager.has_fan_hardware = lambda: False
    session._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    session._stop_polling()
    client.commits = client.reloads = 0  # Count repairs after the connection checkpoint.
    return session, client, manager


def test_poll_retries_policy_route_after_transient_ubus_failure(monkeypatch):
    session, client, manager = make_lease_policy_session(monkeypatch)
    client.set_lease("192.168.88.12", "192.168.88.1")
    client.fail_next_policy_write()

    session.poll_vif_statuses([0])
    assert session._vif_statuses[0]["ip_address"] == "192.168.88.12"
    session.poll_vif_statuses([0])

    assert client.network["vif0_rule"]["src"] == "192.168.88.12/32"
    assert client.network["vif0_rt"]["gateway"] == "192.168.88.1"
    assert client.commits == 1
    assert client.reloads == 1
    session.poll_vif_statuses([0])
    assert client.reloads == 1


def test_policy_repair_uses_the_requested_binding_snapshot(monkeypatch):
    session, client, manager = make_lease_policy_session(monkeypatch)
    client.network.pop("vif0_rule")
    client.network.pop("vif0_rt")
    client.set_lease("192.168.88.12", "192.168.88.2")

    assert manager.ensure_policy_routes(
        bindings={
            0: {"ip": "192.168.88.10", "gateway": "192.168.88.1"},
        }
    )
    assert client.network["vif0_rule"]["src"] == "192.168.88.10/32"
    assert client.network["vif0_rt"]["gateway"] == "192.168.88.1"
    assert client.commits == 1
    assert client.reloads == 1


def test_poll_repairs_gateway_only_lease_change(monkeypatch):
    session, client, manager = make_lease_policy_session(monkeypatch)
    client.set_lease("192.168.88.10", "192.168.88.2")
    session.poll_vif_statuses([0])

    assert client.network["vif0_rule"]["src"] == "192.168.88.10/32"
    assert client.network["vif0_rt"]["gateway"] == "192.168.88.2"
    assert client.commits == 1
    assert client.reloads == 1


def test_connect_backfills_policy_metrics_before_dhcp_binding(monkeypatch):
    session, client, manager = make_lease_policy_session(monkeypatch)
    client.bound = False
    client.network = {"vif0_net": {".type": "interface"}}
    session._on_connected(manager, [], "h", "root", "pw")
    session._stop_polling()

    assert client.network["vif0_net"]["metric"] == "2000"
    assert "vif0_rule" not in client.network
    assert "vif0_rt" not in client.network
    assert client.commits == 1
    client.set_lease("192.168.88.12", "192.168.88.1")
    session.poll_vif_statuses([0])
    assert client.network["vif0_rule"]["src"] == "192.168.88.12/32"
    assert client.network["vif0_rt"]["gateway"] == "192.168.88.1"


def test_poll_refreshes_policy_route_only_when_dhcp_binding_changes(monkeypatch):
    """A new lease must not leave the previous IP's source rule active."""

    class LeaseManager(FakeWirelessManager):
        def __init__(self, client=None, username: str = "root") -> None:
            super().__init__(client, username)
            self.associated = {0: True}
            self.iface_statuses = {"vif0_net": {"up": True, "ip": "192.168.1.5"}}
            self.policy_bindings = {0: {"ip": "192.168.1.5", "gateway": "192.168.1.1"}}

        def get_vif_bindings(self):
            return self.policy_bindings

    s = make_session(monkeypatch)
    manager = LeaseManager()
    manager.residuals = {"radio0": [0]}
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._stop_polling()
    assert manager.policy_route_calls == 1  # connection already installed the rule

    s.poll_vif_statuses([0])
    s.poll_vif_statuses([0])
    assert manager.policy_route_calls == 1  # unchanged binding does not reload network

    manager.iface_statuses["vif0_net"]["ip"] = "192.168.1.2"
    manager.policy_bindings[0]["ip"] = "192.168.1.2"
    s.poll_vif_statuses([0])
    assert manager.policy_route_calls == 2  # lease change repairs stale source rule

    s.poll_vif_statuses([0])
    assert manager.policy_route_calls == 2


def test_sessions_have_independent_state_and_pid_paths(monkeypatch):
    s = make_connected(monkeypatch)
    assert set(s.simulations) == {"wired", "wireless"}
    assert s.simulation is s.wired_simulation is s.simulations["wired"]
    assert s.wireless_simulation is s.simulations["wireless"]
    assert s.wired_simulation._client_type == "wired"
    assert s.wireless_simulation._client_type == "wireless"
    # Spec §5.1: never share /tmp state or PID files between the types.
    assert s.wired_simulation._status_path == "/tmp/bpi-sim-wired-status"
    assert s.wired_simulation._pid_path == "/tmp/bpi-sim-wired-pids"
    assert s.wireless_simulation._status_path == "/tmp/bpi-sim-wireless-status"
    assert s.wireless_simulation._pid_path == "/tmp/bpi-sim-wireless-pids"
    paths = {
        s.wired_simulation._status_path,
        s.wired_simulation._pid_path,
        s.wireless_simulation._status_path,
        s.wireless_simulation._pid_path,
    }
    assert len(paths) == 4  # every path distinct


def test_delete_vifs_stops_wireless_sim_only(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_both(s)
    s.delete_vifs([0])
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.wireless_simulation.running is False
    assert s.wired_simulation.running is True


def test_reconnect_vifs_stops_wireless_sim_only(monkeypatch, no_sleep):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    manager = s.manager
    manager.residuals = {"radio0": [0]}
    manager.associated = {0: True}
    manager.iface_statuses = {"vif0_net": {"up": True, "ip": ""}}
    start_both(s)
    s.reconnect_vifs([0])
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.wireless_simulation.running is False
    assert s.wired_simulation.running is True


def test_create_vifs_stops_wireless_sim_only(monkeypatch, no_sleep):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_both(s)
    s.create_vifs("radio0", "ssid", "aa", "psk2", "test-pass", 1)
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.wireless_simulation.running is False
    assert s.wired_simulation.running is True


def test_delete_all_vifs_stops_wireless_sim_only(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    s.vif_indices = {"radio0": [0]}
    start_both(s)
    s.delete_all_vifs()
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.wireless_simulation.running is False
    assert s.wired_simulation.running is True


def test_delete_wired_stops_wired_sim_only(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_both(s)
    s.delete_wired([0])
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.wired_simulation.running is False
    assert s.wireless_simulation.running is True


def test_create_wired_stops_wired_sim_only(monkeypatch, no_sleep):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_both(s)
    s.create_wired(1, "")
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.wired_simulation.running is False
    assert s.wireless_simulation.running is True


def test_delete_all_wired_stops_wired_sim_only(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    s.wired_manager.residuals = {0: {"macaddr": "02:00:00:00:00:01", "vlan_id": None}}
    start_both(s)
    s.delete_all_wired()
    job = wait_job(_last(s))
    assert job.state == "done"
    assert s.wired_simulation.running is False
    assert s.wireless_simulation.running is True


def test_disconnect_stops_both_simulations(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_both(s)
    wired, wireless = s.wired_simulation, s.wireless_simulation
    s.disconnect()
    assert wired.running is False
    assert wireless.running is False
    assert s.simulations == {}
    assert s.simulation is None  # compat alias: absent when not connected


def test_shutdown_stops_both_simulations(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_both(s)
    s.shutdown()
    assert s.wired_simulation.running is False
    assert s.wireless_simulation.running is False


def test_apply_lan_ip_refused_while_wired_sim_running(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_sim(s, "wired")
    with pytest.raises(session_mod.SessionError, match="Stop capture"):
        s.apply_lan_ip("10.9.9.9")


def test_apply_lan_ip_refused_while_wireless_sim_running(monkeypatch):
    fake_ssh(monkeypatch)
    s = make_connected(monkeypatch)
    start_sim(s, "wireless")
    with pytest.raises(session_mod.SessionError, match="Stop capture"):
        s.apply_lan_ip("10.9.9.9")


# ---------------------------------------------------------------------------
# Round-2 review fixes: M6 poll interval, M7 capture snapshot, M8 stale wired
# tick, M14 capture-stats channel/bandwidth
# ---------------------------------------------------------------------------


def test_poll_interval_clamps_non_finite_and_huge_values(monkeypatch):
    """M6: inf / nan / 1e309 can never poison state serialization or Event.wait."""
    import json

    s = make_session(monkeypatch)
    for bad in (float("inf"), 1e309, float("-inf"), float("nan")):
        s.set_poll_interval("vif", bad)
        s.set_poll_interval("wired", bad)
        snap = s.state_snapshot()
        assert snap["poll"]["vif_interval"] in (
            session_mod.MIN_POLL_INTERVAL_S,
            session_mod.MAX_POLL_INTERVAL_S,
        )
        assert snap["poll"]["wired_interval"] in (
            session_mod.MIN_POLL_INTERVAL_S,
            session_mod.MAX_POLL_INTERVAL_S,
        )
        json.dumps(snap, allow_nan=False)  # must be strict JSON

    s.set_poll_interval("vif", 1e309)
    assert s.vif_interval_s == session_mod.MAX_POLL_INTERVAL_S
    s.set_poll_interval("vif", 0.001)
    assert s.vif_interval_s == session_mod.MIN_POLL_INTERVAL_S
    s.set_poll_interval("vif", 3)
    assert s.vif_interval_s == 3.0

    vif_poller = session_mod._VifPoller(s, [0])
    vif_poller.set_interval(float("inf"))
    assert vif_poller.interval_s == session_mod.MAX_POLL_INTERVAL_S
    wired_poller = session_mod._WiredPoller(s)
    wired_poller.set_interval(float("inf"))
    assert wired_poller.interval_s == session_mod.MAX_POLL_INTERVAL_S
    vif_poller.set_interval(float("nan"))
    assert vif_poller.interval_s == session_mod.MIN_POLL_INTERVAL_S


def test_capture_statuses_survives_concurrent_done_pop(monkeypatch):
    """M7: capture_statuses iterates a snapshot, not the live captures dict."""
    s = make_session(monkeypatch)
    popped = {"done": False}

    class PoppingRun:
        channel = 1
        bandwidth = "HT20"
        ui_packets = 0
        ui_bytes = 0

        @property
        def ui_state(self) -> str:
            if not popped["done"]:
                popped["done"] = True
                # Simulates a capture thread finishing (pop in _on_capture_done)
                # while the status list is being built.
                s.captures.pop("mon1", None)
            return "capturing"

    s.captures["mon0"] = PoppingRun()
    s.captures["mon1"] = SimpleNamespace(
        channel=6, bandwidth="HT20", ui_state="capturing", ui_packets=0, ui_bytes=0
    )
    statuses = s.capture_statuses()
    assert {row["iface"] for row in statuses} == {"mon0", "mon1"}
    assert statuses[1]["channel"] == 6


def test_wired_poller_tick_started_before_disconnect_does_not_republish(monkeypatch):
    """M8: a wired tick in flight during disconnect() must not resurrect rows."""
    s = make_connected(monkeypatch)
    seen: list[dict] = []
    original_publish = s.events.publish

    def recording(event: dict) -> None:
        seen.append(event)
        original_publish(event)

    monkeypatch.setattr(s.events, "publish", recording)
    started = threading.Event()
    release = threading.Event()

    class SlowWired(FakeWiredManager):
        def get_client_statuses(self):
            started.set()
            assert release.wait(2.0)
            return [{"index": 0, "state": "online", "ip_address": "10.0.1.2"}]

    manager = SlowWired()
    s.wired_manager = manager
    poller = session_mod._WiredPoller(s)
    poller.set_interval(5.0)
    s._wired_poller = poller
    poller.start()
    assert started.wait(2.0), "wired poller never entered get_client_statuses"
    threading.Timer(0.05, release.set).start()
    s.disconnect()
    poller.join(timeout=2.0)

    assert not poller.is_alive()
    assert s.wired_manager is None
    # disconnect() publishes the cleared view; the stale tick never republishes.
    wired_events = [e for e in seen if e.get("type") == "wired"]
    assert wired_events and wired_events[-1]["items"] == []
    assert [e for e in wired_events if e["items"]] == []
    assert s.cached_wired_statuses() == []


def test_capture_stats_event_carries_channel_and_bandwidth(monkeypatch):
    """M14: a stats frame that beats GET /capture/status includes capture params."""
    s = make_connected(monkeypatch)
    seen: list[dict] = []
    original_publish = s.events.publish

    def recording(event: dict) -> None:
        seen.append(event)
        original_publish(event)

    monkeypatch.setattr(s.events, "publish", recording)
    s.captures["mon0"] = SimpleNamespace(
        channel=36, bandwidth="HT40", ui_state="capturing", ui_packets=0, ui_bytes=0
    )
    s._on_capture_stats("mon0", "capturing", 9, 1800)
    event = [e for e in seen if e.get("type") == "capture-stats"][-1]
    assert event["iface"] == "mon0"
    assert event["channel"] == 36 and event["bandwidth"] == "HT40"
    assert event["packets"] == 9 and event["size_bytes"] == 1800
    assert event["device_id"] == s.device_id
    run = s.captures["mon0"]
    assert run.ui_state == "capturing" and run.ui_packets == 9 and run.ui_bytes == 1800


def test_capture_stats_event_without_live_run_omits_channel_and_bandwidth(monkeypatch):
    """M14 follow-up: a final frame after the run was cleared must not send 0/\"\"."""
    s = make_connected(monkeypatch)
    seen: list[dict] = []
    original_publish = s.events.publish

    def recording(event: dict) -> None:
        seen.append(event)
        original_publish(event)

    monkeypatch.setattr(s.events, "publish", recording)
    assert s.captures == {}  # run already cleared (shutdown / removal)
    s._on_capture_stats("mon0", "stopped", 12, 4096)
    event = [e for e in seen if e.get("type") == "capture-stats"][-1]
    assert event["iface"] == "mon0"
    assert event["state"] == "stopped"
    assert event["packets"] == 12 and event["size_bytes"] == 4096
    assert event["device_id"] == s.device_id
    # No channel/bandwidth keys at all: the UI keeps the row's real values
    # instead of adopting a 0 / "" fallback and flipping the channel to 0.
    assert "channel" not in event and "bandwidth" not in event


def _install_capture_run_doubles(monkeypatch, fail_ifaces=()):
    runs = []
    start_calls = []
    failures = set(fail_ifaces)

    class CaptureRunDouble:
        def __init__(
            self,
            capture_mgr,
            iface,
            phy,
            channel,
            bandwidth,
            local_path,
            log,
            on_stats,
            on_done,
        ):
            self.capture_mgr = capture_mgr
            self.iface = iface
            self.phy = phy
            self.channel = channel
            self.bandwidth = bandwidth
            self.local_path = local_path
            self.on_stats = on_stats
            self.on_done = on_done
            self.ui_state = "capturing"
            self.ui_packets = 0
            self.ui_bytes = 0
            self.cancel_calls = 0
            runs.append(self)

        def start(self):
            start_calls.append((getattr(self.capture_mgr, "host", ""), self.iface))
            if self.iface in failures:
                raise RuntimeError(f"start failed for {self.iface}")

        def cancel(self):
            self.cancel_calls += 1

    monkeypatch.setattr(session_mod.ops, "CaptureRun", CaptureRunDouble)
    monkeypatch.setattr(
        session_mod,
        "CaptureManager",
        lambda host, username="root": SimpleNamespace(host=host, username=username),
    )
    return runs, start_calls, failures


def _capture_session(monkeypatch, tmp_path, device_id):
    from bpi_vif_manager.webapp import localfs

    s = make_session(monkeypatch)
    s.device_id = device_id
    s.host = device_id
    s.manager = object()
    monkeypatch.setattr(localfs, "tool_folder", lambda: tmp_path)
    return s


def test_concurrent_capture_starts_only_open_one_run(monkeypatch, tmp_path):
    from bpi_vif_manager.webapp import localfs

    _install_capture_run_doubles(monkeypatch)
    first_session = _capture_session(monkeypatch, tmp_path, "device-a")
    second_session = _capture_session(monkeypatch, tmp_path, "device-b")
    entered = threading.Event()
    release = threading.Event()
    blocked_once = [False]
    original_resolve = localfs.resolve_save_dir

    def blocking_resolve(save_dir):
        if not blocked_once[0]:
            blocked_once[0] = True
            entered.set()
            assert release.wait(timeout=2.0)
        return original_resolve(save_dir)

    monkeypatch.setattr(localfs, "resolve_save_dir", blocking_resolve)
    first_result = []
    first_errors = []

    def start_first():
        try:
            first_result.append(
                first_session.capture_start("", {"2g": {"channel": 1, "bandwidth": "HT20"}})
            )
        except Exception as error:  # noqa: BLE001 - reported to the test thread
            first_errors.append(error)

    first_thread = threading.Thread(target=start_first)
    first_thread.start()
    try:
        assert entered.wait(timeout=1.0)
        with pytest.raises(session_mod.SessionError, match="Capture already in progress"):
            first_session.capture_start("", {"2g": {"channel": 1, "bandwidth": "HT20"}})

        other = second_session.capture_start("", {"2g": {"channel": 1, "bandwidth": "HT20"}})
        assert other["ifaces"] == ["mon0"]
    finally:
        release.set()
        first_thread.join(timeout=2.0)

    assert not first_thread.is_alive()
    assert first_errors == []
    assert first_result and first_result[0]["ifaces"] == ["mon0"]
    first_session.capture_stop(stop_all=True)
    second_session.capture_stop(stop_all=True)


def test_stale_capture_stats_keeps_current_owner(monkeypatch, tmp_path):
    s = _capture_session(monkeypatch, tmp_path, "device-a")
    runs, _, _ = _install_capture_run_doubles(monkeypatch)
    cfg = {"channel": 1, "bandwidth": "HT20"}
    s._spawn_capture(object(), "mon0", "phy0", cfg, "old.pcap")
    s._spawn_capture(object(), "mon0", "phy0", cfg, "new.pcap")
    old_run, new_run = runs
    new_run.ui_packets = 9
    new_run.ui_bytes = 1800

    old_run.on_stats("mon0", "capturing", 1, 100)

    assert new_run.ui_packets == 9
    assert new_run.ui_bytes == 1800
    assert s.captures["mon0"] is new_run


def test_stale_capture_done_keeps_current_owner(monkeypatch, tmp_path):
    s = _capture_session(monkeypatch, tmp_path, "device-a")
    runs, _, _ = _install_capture_run_doubles(monkeypatch)
    cfg = {"channel": 1, "bandwidth": "HT20"}
    s._spawn_capture(object(), "mon0", "phy0", cfg, "old.pcap")
    s._spawn_capture(object(), "mon0", "phy0", cfg, "new.pcap")
    old_run, new_run = runs

    old_run.on_done("mon0")

    assert s.captures["mon0"] is new_run


def test_capture_stats_publish_order_matches_owner_changes(monkeypatch, tmp_path):
    s = _capture_session(monkeypatch, tmp_path, "device-a")
    runs, _, _ = _install_capture_run_doubles(monkeypatch)
    cfg = {"channel": 1, "bandwidth": "HT20"}
    s._spawn_capture(object(), "mon0", "phy0", cfg, "old.pcap")
    old_run = runs[0]
    old_publish_entered = threading.Event()
    release_old_publish = threading.Event()
    old_blocked = [False]
    seen = []
    original_publish = s.events.publish

    def recording_publish(event):
        if (
            event.get("type") == "capture-stats"
            and event.get("packets") == 1
            and not old_blocked[0]
        ):
            old_blocked[0] = True
            old_publish_entered.set()
            assert release_old_publish.wait(timeout=2.0)
        seen.append(event)
        original_publish(event)

    monkeypatch.setattr(s.events, "publish", recording_publish)
    old_thread = threading.Thread(target=old_run.on_stats, args=("mon0", "capturing", 1, 100))
    new_done = threading.Event()
    new_errors = []

    def install_new_and_publish():
        try:
            new_run = s._spawn_capture(object(), "mon0", "phy0", cfg, "new.pcap")
            new_run.on_stats("mon0", "capturing", 9, 1800)
        except Exception as error:  # noqa: BLE001 - returned to the test thread
            new_errors.append(error)
        finally:
            new_done.set()

    new_thread = threading.Thread(target=install_new_and_publish)
    old_thread.start()
    try:
        assert old_publish_entered.wait(timeout=1.0)
        new_thread.start()
        new_finished_before_release = new_done.wait(timeout=0.1)
    finally:
        release_old_publish.set()
        old_thread.join(timeout=2.0)
        if new_thread.ident is not None:
            new_thread.join(timeout=2.0)

    assert not old_thread.is_alive() and not new_thread.is_alive()
    assert new_errors == []
    assert not new_finished_before_release
    packets = [event["packets"] for event in seen if event.get("type") == "capture-stats"]
    assert packets == [1, 9]


def test_second_band_start_failure_releases_capture_reservation(monkeypatch, tmp_path):
    s = _capture_session(monkeypatch, tmp_path, "device-a")
    runs, _, failures = _install_capture_run_doubles(monkeypatch, fail_ifaces={"mon1"})
    bands = {
        "2g": {"channel": 1, "bandwidth": "HT20"},
        "5g": {"channel": 36, "bandwidth": "HT80"},
    }

    with pytest.raises(RuntimeError, match="start failed for mon1"):
        s.capture_start("", bands)

    first_run, failed_run = runs
    assert first_run.cancel_calls == 1
    assert failed_run.cancel_calls == 1
    assert s.captures == {}

    failures.clear()
    result = s.capture_start("", bands)
    assert result["ifaces"] == ["mon0", "mon1"]
    new_first = s.captures["mon0"]
    assert new_first is not first_run
    new_first.ui_packets = 7
    new_first.ui_bytes = 1400
    first_run.on_stats("mon0", "capturing", 1, 100)
    first_run.on_done("mon0")
    assert s.captures["mon0"] is new_first
    assert new_first.ui_packets == 7
    assert new_first.ui_bytes == 1400
    s.capture_stop(stop_all=True)


def test_capture_stop_only_cancels_requested_interface(monkeypatch, tmp_path):
    s = _capture_session(monkeypatch, tmp_path, "device-a")
    runs, _, _ = _install_capture_run_doubles(monkeypatch)
    cfg = {"channel": 1, "bandwidth": "HT20"}
    s._spawn_capture(object(), "mon0", "phy0", cfg, "one.pcap")
    s._spawn_capture(object(), "mon1", "phy1", cfg, "two.pcap")
    mon0, mon1 = runs

    assert s.capture_stop(iface="mon0") == {"stopped": ["mon0"]}
    assert mon0.cancel_calls == 1
    assert mon1.cancel_calls == 0
    s.captures.pop("mon0")
    assert s.capture_stop(stop_all=True) == {"stopped": ["mon1"]}
    assert mon1.cancel_calls == 1


def test_capture_stop_removes_dead_run(monkeypatch):
    s = make_session(monkeypatch)

    class DeadRun:
        def __init__(self):
            self.cancel_calls = 0

        def cancel(self):
            self.cancel_calls += 1

        def is_alive(self):
            return False

    run = DeadRun()
    s.captures["mon0"] = run

    assert s.capture_stop(stop_all=True) == {"stopped": ["mon0"]}
    assert run.cancel_calls == 1
    assert s.captures == {}


def test_removal_retry_keeps_timed_out_capture_tracked(monkeypatch, tmp_path):
    s = make_session(monkeypatch)
    s.manager = FakeWirelessManager()
    alive = True
    cancel_calls = []
    run = SimpleNamespace(
        cancel=lambda: cancel_calls.append("mon0"),
        is_alive=lambda: alive,
        join=lambda *, timeout: None,
    )
    s.captures["mon0"] = run

    for _ in range(2):
        with pytest.raises(session_mod.SessionError, match="capture cleanup timed out"):
            s.cleanup_for_removal()
        assert s.captures.get("mon0") is run

    with pytest.raises(session_mod.SessionError) as error:
        s.capture_start(str(tmp_path), {"2g": {"channel": 1}})
    assert str(error.value) == s.tr("capture_in_progress")

    alive = False
    s.cleanup_for_removal()
    assert s.captures == {}
    assert cancel_calls == ["mon0", "mon0", "mon0"]


def test_capture_start_reservation_blocks_lan_ip_change(monkeypatch, tmp_path):
    s = _capture_session(monkeypatch, tmp_path, "device-a")
    s.manager = FakeWirelessManager()
    _install_capture_run_doubles(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    submitted = []
    original_manager_factory = session_mod.CaptureManager

    def blocking_capture_manager(host, username="root"):
        entered.set()
        assert release.wait(timeout=2.0)
        return original_manager_factory(host, username)

    monkeypatch.setattr(session_mod, "CaptureManager", blocking_capture_manager)
    monkeypatch.setattr(
        s.jobs,
        "submit",
        lambda kind, fn, device_id="": (
            submitted.append(kind) or SimpleNamespace(state="done", cancel=lambda: None)
        ),
    )
    started = threading.Thread(
        target=lambda: s.capture_start("", {"2g": {"channel": 1, "bandwidth": "HT20"}})
    )
    started.start()
    try:
        assert entered.wait(timeout=1.0)
        with pytest.raises(session_mod.SessionError, match="Stop capture"):
            s.apply_lan_ip("192.168.1.2")
        assert submitted == []
    finally:
        release.set()
        started.join(timeout=2.0)
        s.capture_stop(stop_all=True)

    assert not started.is_alive()


def test_second_band_failure_drains_old_capture_before_new_start(monkeypatch, tmp_path):
    from bpi_vif_manager.webapp import localfs

    s = _capture_session(monkeypatch, tmp_path, "device-a")
    first_channel_entered = threading.Event()
    release_first_channel = threading.Event()
    old_delete_entered = threading.Event()
    release_old_delete = threading.Event()
    new_start_entered = threading.Event()
    release_new_start = threading.Event()
    set_channel_calls = [0]
    delete_calls = [0]
    first_runs = []
    original_capture_run = ops.CaptureRun

    class FakeCaptureManager:
        def create_monitor(self, phy: str, iface: str) -> bool:
            return True

        def set_channel(self, iface: str, channel: int, bandwidth: str) -> bool:
            set_channel_calls[0] += 1
            if set_channel_calls[0] == 1:
                first_channel_entered.set()
                assert release_first_channel.wait(timeout=2.0)
            return True

        def start_capture(self, iface: str):
            new_start_entered.set()
            assert release_new_start.wait(timeout=2.0)
            return None

        def delete_monitor(self, iface: str) -> None:
            delete_calls[0] += 1
            if delete_calls[0] == 1:
                old_delete_entered.set()
                assert release_old_delete.wait(timeout=2.0)

    class FailingStartRun:
        def __init__(self, *args):
            self.iface = args[1]
            self.ui_state = "capturing"
            self.ui_packets = 0
            self.ui_bytes = 0
            self.cancel_calls = 0

        def start(self):
            raise RuntimeError("second band failed")

        def cancel(self):
            self.cancel_calls += 1

    def run_factory(*args):
        if args[1] == "mon0":
            run = original_capture_run(*args)
            first_runs.append(run)
            return run
        return FailingStartRun(*args)

    manager = FakeCaptureManager()
    monkeypatch.setattr(localfs, "resolve_save_dir", lambda value: tmp_path)
    monkeypatch.setattr(session_mod, "CaptureManager", lambda host, username="root": manager)
    monkeypatch.setattr(ops, "CaptureRun", run_factory)
    bands = {
        "2g": {"channel": 1, "bandwidth": "HT20"},
        "5g": {"channel": 36, "bandwidth": "HT80"},
    }

    with pytest.raises(RuntimeError, match="second band failed"):
        s.capture_start("", bands)
    assert first_channel_entered.wait(timeout=1.0)
    release_first_channel.set()
    assert old_delete_entered.wait(timeout=1.0)

    new_start_errors = []
    new_start_thread = threading.Thread(
        target=lambda: _capture_start_result(
            s, new_start_errors, {"2g": {"channel": 1, "bandwidth": "HT20"}}
        )
    )
    new_start_thread.start()
    try:
        assert not new_start_entered.wait(timeout=0.2), (
            "new capture started before the old thread finished remote cleanup"
        )
    finally:
        release_old_delete.set()
        release_new_start.set()
        new_start_thread.join(timeout=2.0)
        first_runs[0].join(timeout=2.0)

    assert not new_start_thread.is_alive()
    assert not first_runs[0].is_alive()
    assert s.capture_start("", {})["ifaces"] == []


def _capture_start_result(s, errors, bands):
    try:
        s.capture_start("", bands)
    except Exception as error:  # noqa: BLE001 - returned to the test thread
        errors.append(error)


@pytest.fixture
def blocked_lease_poll(monkeypatch):
    session, client, manager = make_lease_policy_session(monkeypatch)
    # The blocked tick must differ from the successful initial policy checkpoint.
    client.set_lease("192.168.88.12", "192.168.88.1")
    entered, release = threading.Event(), threading.Event()
    original_bindings = manager.get_vif_bindings

    def blocked_bindings():
        bindings = original_bindings()
        entered.set()
        assert release.wait(5), "test did not release the old binding read"
        return bindings

    monkeypatch.setattr(manager, "get_vif_bindings", blocked_bindings)
    vif_events = []
    original_publish = session.events.publish

    def record_vif_events(event):
        if event.get("type") == "vifs":
            vif_events.append((threading.get_ident(), event))
        original_publish(event)

    monkeypatch.setattr(session.events, "publish", record_vif_events)
    cleanup_threads = []
    poller = session_mod._VifPoller(session, [0])
    session._poller = poller
    poller.start()
    try:
        assert entered.wait(2), "poll never reached the binding read"
        yield SimpleNamespace(
            session=session,
            client=client,
            manager=manager,
            entered=entered,
            release=release,
            poller=poller,
            vif_events=vif_events,
            cleanup_threads=cleanup_threads,
        )
    finally:
        release.set()
        for owned_thread in cleanup_threads:
            owned_thread.join(timeout=5)
            assert not owned_thread.is_alive(), "test-owned connection thread leaked"
        poller.stop()
        poller.wake()
        poller.join(timeout=5)
        assert not poller.is_alive(), "blocked lease poll leaked after test cleanup"


def policy_warning_count(session):
    return sum("route refresh failed" in text for text in log_texts(session))


def test_blocked_binding_dump_cannot_restore_snapshot_after_disconnect(blocked_lease_poll):
    old = blocked_lease_poll
    old.session.disconnect()
    assert old.poller.is_alive(), "disconnect must exercise the two-second join timeout"
    events_before_release = old.session.events.history()

    old.release.set()
    old.poller.join(timeout=2)

    assert old.session.manager is None
    assert old.session._policy_binding_snapshot is None
    assert old.session._vif_statuses == []
    latest_vifs = old.vif_events[-1][1]
    assert latest_vifs["items"] == []
    assert policy_warning_count(old.session) == sum(
        "route refresh failed" in event.get("text", "") for event in events_before_release
    )


def test_old_policy_poll_cannot_overwrite_reconnected_snapshot(blocked_lease_poll, monkeypatch):
    old = blocked_lease_poll
    old.client.set_lease("192.168.88.12", "192.168.88.1")
    old.session.disconnect()
    new_client = LeaseUbus()
    new_manager = WirelessManager(new_client)
    new_manager._cached_max_stas = 19
    new_manager.has_fan_hardware = lambda: False
    attach_entered = threading.Event()
    attach_errors = []
    original_discovery = new_manager.discover_existing_vifs

    def discover_new_connection():
        discovered = original_discovery()
        attach_entered.set()
        return discovered

    def attach_new_connection():
        try:
            old.session._on_connected(new_manager, [], "new-host", "root", "pw")
        except BaseException as error:
            attach_errors.append(error)

    new_manager.discover_existing_vifs = discover_new_connection
    attachment = threading.Thread(target=attach_new_connection)
    old.cleanup_threads.append(attachment)
    attachment.start()
    try:
        assert attach_entered.wait(2), "new connection never attached its manager"
    except BaseException:
        old.release.set()
        raise
    old.release.set()
    old.poller.join(timeout=2)
    attachment.join(timeout=2)
    assert not attachment.is_alive(), "new connection remained blocked by the old policy read"
    assert not attach_errors
    old.session._stop_polling()

    assert old.session.manager is new_manager
    assert old.session.host == "new-host"
    assert old.session._policy_binding_snapshot == {
        0: ("192.168.88.10", "192.168.88.1"),
    }
    assert new_client.commits == 1  # Only the new connection's initial policy checkpoint.
    assert new_client.reloads == 1
    old_thread_events = [
        event for thread_id, event in old.vif_events if thread_id == old.poller.ident
    ]
    assert len(old_thread_events) == 0, "old poller published on behalf of the new connection"
    old.session.poll_vif_statuses([0])
    assert old.session._vif_statuses[0]["ip_address"] == "192.168.88.10"


def test_failed_policy_repair_after_disconnect_does_not_log(blocked_lease_poll):
    old = blocked_lease_poll
    repair_entered, repair_release = threading.Event(), threading.Event()

    def failed_repair(*, bindings=None, force_commit=False):
        repair_entered.set()
        assert repair_release.wait(5), "test did not release the failed repair"
        raise UbusError(10, "late policy failure")

    old.manager.ensure_policy_routes = failed_repair
    old.client.set_lease("192.168.88.12", "192.168.88.1")
    old.release.set()
    try:
        assert repair_entered.wait(2), "poll never reached the policy repair"
        old.session.disconnect()
        warnings_before_release = policy_warning_count(old.session)
        repair_release.set()
        old.poller.join(timeout=2)

        assert old.session.manager is None
        assert old.session._policy_binding_snapshot is None
        assert policy_warning_count(old.session) == warnings_before_release
    finally:
        repair_release.set()


def test_vif_publication_cannot_follow_disconnect_clear(monkeypatch):
    session, client, manager = make_lease_policy_session(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original_publish = session.events.publish
    vif_events = []
    errors = []

    def slow_publish(event):
        if event.get("type") == "vifs" and event.get("items"):
            entered.set()
            assert release.wait(5), "test did not release VIF publication"
        if event.get("type") == "vifs":
            vif_events.append(event)
        original_publish(event)

    def poll():
        try:
            session.poll_vif_statuses([0])
        except BaseException as error:
            errors.append(error)

    def disconnect():
        try:
            session.disconnect()
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(session.events, "publish", slow_publish)
    polling = threading.Thread(target=poll)
    teardown = threading.Thread(target=disconnect)
    polling.start()
    try:
        assert entered.wait(2), "poll never reached VIF publication"
        teardown.start()
        release.set()
        polling.join(timeout=5)
        teardown.join(timeout=5)
    finally:
        release.set()
        polling.join(timeout=5)
        teardown.join(timeout=5)
        assert not polling.is_alive() and not teardown.is_alive()

    assert not errors
    assert session.manager is None
    assert session.cached_vif_statuses() == []
    assert vif_events[-1]["items"] == []


# ---------------------------------------------------------------------------
# Client monitoring report: confirmed mount lifecycle
# ---------------------------------------------------------------------------


class _ReportWirelessManager(FakeWirelessManager):
    def __init__(self) -> None:
        super().__init__()
        self.configured: dict[int, ClientIdentity] = {}
        self.inventory_complete = True
        self.inventory_fail = False
        self.create_errors: dict[int, bool] = {}
        self.delete_errors: set[int] = set()
        self.delete_stages_absence_on_error = False

    def get_configured_clients(self) -> ConfiguredInventory | None:
        if self.inventory_fail:
            return None
        return ConfiguredInventory(list(self.configured.values()), self.inventory_complete)

    def discover_existing_vifs(self) -> dict[str, list[int]]:
        result: dict[str, list[int]] = {}
        for index in self.configured:
            result.setdefault("radio0", []).append(index)
        return result

    def create_vif(self, cfg) -> None:
        self.created.append(cfg)
        identity = ClientIdentity(
            cfg.index,
            cfg.macaddr,
            radio=cfg.radio_name,
            ssid=cfg.ssid,
            bssid=cfg.bssid,
        )
        residual_on_error = self.create_errors.get(cfg.index)
        if residual_on_error is not None:
            if residual_on_error:
                self.configured[cfg.index] = identity
            raise RuntimeError(f"create {cfg.index} failed after staging")
        self.configured[cfg.index] = identity

    def delete_vifs(self, indices) -> None:
        self.deleted.append(list(indices))
        for index in indices:
            if index in self.delete_errors:
                if self.delete_stages_absence_on_error:
                    self.configured.pop(index, None)
                raise RuntimeError(f"delete {index} failed")
            self.configured.pop(index, None)

    def cleanup_all_vifs(self) -> None:
        self.cleanup_calls += 1
        self.configured.clear()
        self.residuals.clear()

    def get_vif_status(self, index: int):
        identity = self.configured.get(index)
        if identity is None:
            return None
        status = super().get_vif_status(index)
        status.macaddr = identity.mac
        return status


class _ReportWiredManager(FakeWiredManager):
    def __init__(self) -> None:
        super().__init__()
        self.configured: dict[int, ClientIdentity] = {}
        self.inventory_complete = True
        self.inventory_fail = False
        self.delete_errors: set[int] = set()
        self.fail_apply = False
        self.staged_empty_on_error = False

    def get_configured_clients(self) -> ConfiguredInventory | None:
        if self.inventory_fail:
            return None
        return ConfiguredInventory(list(self.configured.values()), self.inventory_complete)

    def discover_existing(self) -> dict[int, dict]:
        if self.fail_probe:
            raise RuntimeError("unreachable")
        return {
            index: {"macaddr": identity.mac, "vlan_id": identity.vlan_id}
            for index, identity in self.configured.items()
        }

    def create_client(self, index: int, vlan_id, macaddr: str) -> None:
        super().create_client(index, vlan_id, macaddr)
        self.configured[index] = ClientIdentity(index, macaddr, vlan_id=vlan_id)

    def delete_client(self, index: int) -> None:
        self.deleted.append(index)
        if index in self.delete_errors:
            if self.staged_empty_on_error:
                self.configured.pop(index, None)
            raise RuntimeError(f"delete {index} failed")
        self.configured.pop(index, None)

    def apply(self) -> None:
        if self.fail_apply:
            raise RuntimeError("commit failed")
        self.apply_calls += 1

    def cleanup_all(self) -> None:
        self.cleanup_calls += 1
        self.configured.clear()
        self.residuals.clear()


def _report_rows(store: MonitorStore) -> list[dict]:
    with store.report_snapshot() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM client_mounts")]


def test_shutdown_uses_new_wired_manager_after_reconnect(monkeypatch, tmp_path):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    clock = {"now": 100.0}
    s.set_report_store(store)
    s._report_clock = lambda: clock["now"]
    old_wired = _ReportWiredManager()
    old_wired.configured = {0: ClientIdentity(0, "02:00:00:00:00:0a")}
    new_wired = _ReportWiredManager()
    new_wired.configured = {1: ClientIdentity(1, "02:00:00:00:00:0b")}
    wired_managers = iter([old_wired, new_wired])
    monkeypatch.setattr(session_mod, "WiredManager", lambda client: next(wired_managers))
    try:
        old_manager = _ReportWirelessManager()
        s._on_connected(old_manager, old_manager.get_radios(), "h", "root", "pw")
        assert s.wired_manager is old_wired
        old_mount_id = store.find_mount_id("dev-a", "wired", 0, "02:00:00:00:00:0a", 100.0)
        assert old_mount_id is not None
        s.disconnect()

        clock["now"] = 110.0
        new_manager = _ReportWirelessManager()
        s._on_connected(new_manager, new_manager.get_radios(), "new-h", "root", "pw")
        assert s.wired_manager is new_wired
        new_mount_id = store.find_mount_id("dev-a", "wired", 1, "02:00:00:00:00:0b", 110.0)
        assert new_mount_id is not None
        s.disconnect()
        assert old_wired.cleanup_calls == 0
        assert new_wired.cleanup_calls == 0

        clock["now"] = 120.0
        s.shutdown()

        assert old_wired.cleanup_calls == 0
        assert new_wired.cleanup_calls == 1
        rows = {row["mount_id"]: row for row in _report_rows(store)}
        assert rows[new_mount_id]["ended_at"] == 120.0
        assert rows[new_mount_id]["end_source"] == "cleanup"
    finally:
        s._stop_polling()
        s._stop_wired_polling()
        store.close()


def test_stale_wired_observation_does_not_rebind_after_reconnect(monkeypatch, tmp_path):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    clock = {"now": 100.0}
    s.set_report_store(store)
    s._report_clock = lambda: clock["now"]
    old_wired = _ReportWiredManager()
    old_wired.configured = {0: ClientIdentity(0, "02:00:00:00:00:0a")}
    new_wired = _ReportWiredManager()
    new_wired.configured = {1: ClientIdentity(1, "02:00:00:00:00:0b")}
    wired_managers = iter([old_wired, new_wired])
    monkeypatch.setattr(session_mod, "WiredManager", lambda client: next(wired_managers))
    try:
        old_manager = _ReportWirelessManager()
        s._on_connected(old_manager, old_manager.get_radios(), "h", "root", "pw")
        s.disconnect()
        clock["now"] = 110.0
        new_manager = _ReportWirelessManager()
        s._on_connected(new_manager, new_manager.get_radios(), "new-h", "root", "pw")
        # Model the reconnect window after the new wireless manager is owned but
        # before its wired discovery commits. A stale last-wired reference must
        # not become current merely because this is an exit observation.
        with s._lock:
            s.wired_manager = None
            s._last_wired_manager = old_wired
        before = _report_rows(store)

        opened = s._observe_configured_mounts(
            "wired",
            old_wired,
            observed_at=111.0,
            source="cleanup",
            complete=True,
            allow_last_wired=True,
        )

        assert opened == {}
        assert _report_rows(store) == before
    finally:
        s._stop_polling()
        s._stop_wired_polling()
        store.close()


def test_replacement_connection_rejects_stale_wired_observation(monkeypatch, tmp_path):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    clock = {"now": 100.0}
    s.set_report_store(store)
    s._report_clock = lambda: clock["now"]
    old_wired = _ReportWiredManager()
    old_wired.configured = {0: ClientIdentity(0, "02:00:00:00:00:0a")}
    discovery_entered = threading.Event()
    discovery_release = threading.Event()

    class BlockingNewWired(_ReportWiredManager):
        def discover_existing(self):
            discovery_entered.set()
            assert discovery_release.wait(timeout=2.0)
            return super().discover_existing()

    new_wired = BlockingNewWired()
    wired_managers = iter([old_wired, new_wired])
    monkeypatch.setattr(session_mod, "WiredManager", lambda client: next(wired_managers))
    try:
        old_manager = _ReportWirelessManager()
        s._on_connected(old_manager, old_manager.get_radios(), "h", "root", "pw")
        s._stop_wired_polling()
        old_mount_id = store.find_mount_id("dev-a", "wired", 0, "02:00:00:00:00:0a", 100.0)
        assert old_mount_id is not None
        old_wired.configured.clear()
        new_manager = _ReportWirelessManager()
        replacement = threading.Thread(
            target=s._on_connected,
            args=(new_manager, new_manager.get_radios(), "new-h", "root", "pw"),
        )
        replacement.start()
        assert discovery_entered.wait(timeout=1.0)
        assert s.manager is new_manager

        s._observe_configured_mounts(
            "wired",
            old_wired,
            observed_at=105.0,
            source="cleanup",
            complete=True,
            allow_last_wired=True,
        )

        rows = {row["mount_id"]: row for row in _report_rows(store)}
        assert rows[old_mount_id]["ended_at"] is None
    finally:
        discovery_release.set()
        if "replacement" in locals():
            replacement.join(timeout=2.0)
        s._stop_polling()
        s._stop_wired_polling()
        store.close()


def test_shutdown_cleans_retired_wired_during_replacement(monkeypatch, tmp_path, request):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    request.addfinalizer(store.close)
    s.set_report_store(store)
    clock = {"now": 100.0}
    s._report_clock = lambda: clock["now"]
    old_wired = _ReportWiredManager()
    old_wired.configured = {0: ClientIdentity(0, "02:00:00:00:00:0a")}
    monkeypatch.setattr(session_mod, "WiredManager", lambda client: old_wired)
    s._on_connected(_ReportWirelessManager(), [], "h", "root", "pw")
    s._stop_wired_polling()
    s.disconnect()
    discovery_entered = threading.Event()
    discovery_release = threading.Event()

    class BlockingNewWired(_ReportWiredManager):
        def discover_existing(self):
            discovery_entered.set()
            assert discovery_release.wait(timeout=2.0)
            return super().discover_existing()

    new_wired = BlockingNewWired()
    monkeypatch.setattr(session_mod, "WiredManager", lambda client: new_wired)
    replacement = threading.Thread(
        target=s._on_connected,
        args=(_ReportWirelessManager(), [], "new-h", "root", "pw"),
    )
    replacement.start()
    try:
        assert discovery_entered.wait(timeout=1.0)
        clock["now"] = 200.0
        s.shutdown()
    finally:
        discovery_release.set()
        replacement.join(timeout=2.0)

    assert not replacement.is_alive()
    assert old_wired.cleanup_calls == 1
    assert new_wired.cleanup_calls == 0
    [mount] = _report_rows(store)
    assert mount["ended_at"] == 200.0
    assert mount["end_source"] == "cleanup"


def test_create_observes_mount_before_dhcp(monkeypatch, no_sleep, tmp_path):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    manager = _ReportWirelessManager()
    manager.iface_statuses = {"vif0_net": {"up": True, "ip": "10.0.0.2"}}
    s.set_report_store(store)
    s._report_clock = lambda: 100.0
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._stop_polling()
    s._stop_wired_polling()
    observed_before_dhcp: list[list[dict]] = []
    created_on_device = {"ready": False}
    create_vif = manager.create_vif

    def tracked_create(config):
        create_vif(config)
        created_on_device["ready"] = True

    monkeypatch.setattr(manager, "create_vif", tracked_create)

    def associated(indices):
        if created_on_device["ready"]:
            observed_before_dhcp.append(_report_rows(store))
        return {index: True for index in indices}

    monkeypatch.setattr(manager, "get_associated_states", associated)
    try:
        job = s.create_vifs("radio0", "lab", "aa:bb:cc:dd:ee:ff", "psk2", "password123", 1)
        wait_job(job)
        assert job.state == "done"
        assert observed_before_dhcp and observed_before_dhcp[0]
        mount = observed_before_dhcp[0][0]
        assert mount["device_id"] == "dev-a" and mount["client_type"] == "wireless"
        assert mount["index"] == 0 and mount["mac"] == manager.created[0].macaddr
        assert mount["start_source"] == "created" and mount["ended_at"] is None
    finally:
        s._stop_polling()
        s._stop_wired_polling()
        store.close()


def test_create_batch_reconciles_committed_residuals(monkeypatch, no_sleep, tmp_path):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    manager = _ReportWirelessManager()
    manager.create_errors = {1: True, 2: False}
    s.set_report_store(store)
    s._report_clock = lambda: 100.0
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    s._stop_polling()
    s._stop_wired_polling()
    try:
        job = s.create_vifs("radio0", "lab", "aa:bb:cc:dd:ee:ff", "none", "", 3)
        wait_job(job)
        assert job.state == "error"
        rows = sorted(_report_rows(store), key=lambda row: row["index"])
        assert [(row["index"], row["start_source"]) for row in rows] == [
            (0, "created"),
            (1, "discovered"),
        ]
    finally:
        s._stop_polling()
        s._stop_wired_polling()
        store.close()


def test_delete_reconciles_only_confirmed_absence(monkeypatch, tmp_path):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    manager = _ReportWiredManager()
    manager.configured = {
        0: ClientIdentity(0, "02:00:00:00:00:0a"),
        1: ClientIdentity(1, "02:00:00:00:00:0b"),
    }
    clock = {"now": 100.0}
    s.set_report_store(store)
    s._report_clock = lambda: clock["now"]
    s._on_connected(_ReportWirelessManager(), [], "h", "root", "pw")
    s.wired_manager = manager
    s._observe_configured_mounts(
        "wired", manager, observed_at=100.0, source="discovered", complete=True
    )
    original = {
        row["index"]: row["mount_id"]
        for row in _report_rows(store)
        if row["client_type"] == "wired"
    }
    try:
        clock["now"] = 200.0
        manager.delete_errors = {1}
        job = s.delete_wired([0, 1])
        wait_job(job)
        assert store.find_mount_id("dev-a", "wired", 0, "02:00:00:00:00:0a", 200.0) is None
        assert store.find_mount_id("dev-a", "wired", 1, "02:00:00:00:00:0b", 200.0) == original[1]

        # A staged empty view plus failed commit is not a confirmed absence.
        clock["now"] = 210.0
        manager.delete_errors = set()
        manager.fail_apply = True
        manager.staged_empty_on_error = True
        manager.inventory_complete = False
        job = s.delete_wired([1])
        wait_job(job)
        assert store.find_mount_id("dev-a", "wired", 1, "02:00:00:00:00:0b", 220.0) == original[1]

        # A read failure likewise preserves the existing boundary.
        manager.inventory_fail = True
        s.refresh_wired()
        assert store.find_mount_id("dev-a", "wired", 1, "02:00:00:00:00:0b", 230.0) == original[1]
    finally:
        s._stop_polling()
        s._stop_wired_polling()
        store.close()


def test_reconnect_refresh_and_stale_inventory_do_not_split_mount(monkeypatch, tmp_path):
    s = make_session(monkeypatch)
    s.device_id = "dev-a"
    store = MonitorStore(tmp_path / "monitor.sqlite")
    identity = ClientIdentity(0, "02:00:00:00:00:0a", radio="radio0", ssid="lab")
    old_manager = _ReportWirelessManager()
    old_manager.configured = {0: identity}
    old_manager.associated = {0: True}
    old_manager.iface_statuses = {"vif0_net": {"up": True, "ip": "10.0.0.2"}}
    clock = {"now": 100.0}
    s.set_report_store(store)
    s._report_clock = lambda: clock["now"]
    s._on_connected(old_manager, old_manager.get_radios(), "h", "root", "pw")
    s._stop_polling()
    s._stop_wired_polling()
    s.poll_vif_statuses([0])
    mount_id = store.find_mount_id("dev-a", "wireless", 0, identity.mac, 100.0)
    assert mount_id is not None
    assert s.report_sample_snapshot()[0][0]["report_mount_id"] == mount_id
    try:
        clock["now"] = 102.0
        old_manager.iface_statuses["vif0_net"]["ip"] = "10.0.0.9"
        s.poll_vif_statuses([0])
        assert store.find_mount_id("dev-a", "wireless", 0, identity.mac, 102.0) == mount_id

        entered, release = threading.Event(), threading.Event()

        def blocked_inventory():
            entered.set()
            assert release.wait(5.0)
            return ConfiguredInventory([], True)

        monkeypatch.setattr(old_manager, "get_configured_clients", blocked_inventory)
        stale = threading.Thread(
            target=s._observe_configured_mounts,
            args=("wireless", old_manager),
            kwargs={"observed_at": 115.0, "source": "absence_seen", "complete": True},
        )
        stale.start()
        assert entered.wait(2.0)
        s.disconnect()
        assert store.find_mount_id("dev-a", "wireless", 0, identity.mac, 105.0) == mount_id

        new_manager = _ReportWirelessManager()
        new_manager.configured = {0: identity}
        new_manager.associated = {0: True}
        new_manager.iface_statuses = {"vif0_net": {"up": True, "ip": "10.0.0.10"}}
        clock["now"] = 110.0
        s._on_connected(new_manager, new_manager.get_radios(), "new-h", "root", "pw")
        s._stop_polling()
        s._stop_wired_polling()
        assert store.find_mount_id("dev-a", "wireless", 0, identity.mac, 110.0) == mount_id
        release.set()
        stale.join(timeout=2.0)
        assert not stale.is_alive()
        assert store.find_mount_id("dev-a", "wireless", 0, identity.mac, 115.0) == mount_id

        clock["now"] = 120.0
        new_manager.configured = {}
        s.refresh_clients()
        assert store.find_mount_id("dev-a", "wireless", 0, identity.mac, 120.0) is None
        old_row = next(row for row in _report_rows(store) if row["mount_id"] == mount_id)
        assert old_row["ended_at"] == 120.0 and old_row["end_source"] == "absence_seen"

        clock["now"] = 130.0
        new_manager.configured = {0: identity}
        s.refresh_clients()
        recreated = store.find_mount_id("dev-a", "wireless", 0, identity.mac, 130.0)
        assert recreated is not None and recreated != mount_id
        clock["now"] = 140.0
        s.shutdown()
        recreated_row = next(row for row in _report_rows(store) if row["mount_id"] == recreated)
        assert recreated_row["ended_at"] == 140.0 and recreated_row["end_source"] == "cleanup"
    finally:
        release.set() if "release" in locals() else None
        s._stop_polling()
        s._stop_wired_polling()
        store.close()

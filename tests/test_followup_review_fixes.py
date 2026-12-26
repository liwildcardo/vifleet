"""Regressions for the post-merge independent review."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import bpi_vif_manager.webapp.monitor as monitor_module
import bpi_vif_manager.webapp.simulation as simulation_module
from bpi_vif_manager.models import WiredClientStatus
from bpi_vif_manager.simulation import DownloadTarget
from bpi_vif_manager.ubus_client import UbusError
from bpi_vif_manager.webapp import session as session_module
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.jobs import JobManager
from bpi_vif_manager.webapp.monitor import MonitorSampler, MonitorStore
from bpi_vif_manager.webapp.monitor_report import ReportRequest, write_monitor_report
from bpi_vif_manager.webapp.report_model import ClientIdentity, ConfiguredInventory
from bpi_vif_manager.webapp.session import DeviceSession, SessionError
from bpi_vif_manager.webapp.simulation import SimulationSession
from bpi_vif_manager.wireless_manager import WirelessManager
from tests.web_fakes import FakeWirelessManager

MAC_A = "02:00:00:00:00:0a"
MAC_B = "02:00:00:00:00:0b"


def _session(monkeypatch):
    monkeypatch.setattr(session_module.i18n, "load_language", lambda: "en")
    monkeypatch.setattr(session_module.i18n, "load_last_host", lambda: "")
    events = EventBus()
    return DeviceSession(events, JobManager(events), device_id="A")


def _request(**overrides):
    values = {
        "device_ids": ("A",),
        "device_names": {"A": "设备A"},
        "client_type": "wireless",
        "start": 100.0,
        "end": 200.0,
        "accepted_at": 300.0,
        "expected_interval_s": 5.0,
    }
    values.update(overrides)
    return ReportRequest(**values)


def _sample(ts, observed_at, mount_id, **overrides):
    row = {
        "ts": ts,
        "device_id": "A",
        "device_name": "设备A",
        "client_type": "wireless",
        "index": 0,
        "iface": "phy1-sta0",
        "mac": MAC_A,
        "state": "online",
        "report_mount_id": mount_id,
        "report_observed_at": observed_at,
    }
    row.update(overrides)
    return row


def test_conflicting_equal_time_complete_inventory_is_rejected(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity_a = ClientIdentity(0, MAC_A)
        identity_b = ClientIdentity(0, MAC_B)
        store.observe_mounts(
            "A", "wireless", [identity_a], observed_at=100.0, source="created", complete=False
        )
        opened_b, accepted_b = store.reconcile_mounts(
            "A",
            "wireless",
            [identity_b],
            observed_at=110.0,
            source="discovered",
            complete=True,
            observation_token="owner:2",
        )
        assert accepted_b is True
        mount_b = opened_b[0]
        opened_a, accepted_a = store.reconcile_mounts(
            "A",
            "wireless",
            [identity_a],
            observed_at=110.0,
            source="discovered",
            complete=True,
            observation_token="owner:1",
        )
        assert accepted_a is False and opened_a == {}
        assert store.find_mount_id("A", "wireless", 0, MAC_B, 110.0) == mount_b
        assert store.find_mount_id("A", "wireless", 0, MAC_A, 110.0) is None
    finally:
        store.close()


def test_delayed_wired_status_cannot_rebind_same_connection_remount(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC_A)
        old_id = store.observe_mounts(
            "A", "wired", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        manager = FakeWirelessManager()
        session = _session(monkeypatch)
        session.wired_manager = manager
        session._report_store = store
        session._report_mounts = {("wired", 0): (old_id, MAC_A)}
        old_disconnect_generation = session._disconnect_generation
        old_report_generation = session._report_generation
        store.observe_mounts("A", "wired", [], observed_at=110.0, source="deleted", complete=True)
        new_id = store.observe_mounts(
            "A", "wired", [identity], observed_at=120.0, source="created", complete=False
        )[0]
        session._report_generation += 1
        session._report_mounts = {("wired", 0): (new_id, MAC_A)}
        session._wired_statuses = [
            {
                "index": 0,
                "macaddr": MAC_A,
                "ip_address": "203.0.113.9",
                "state": "online",
                "report_mount_id": new_id,
            }
        ]
        published = session.publish_wired_statuses(
            [WiredClientStatus(0, MAC_A, None, "198.51.100.1", "online", None)],
            owner=manager,
            generation=old_disconnect_generation,
            report_generation=old_report_generation,
        )
        assert published is False
        assert session.cached_wired_statuses()[0]["ip_address"] == "203.0.113.9"
        assert session.report_sample_snapshot()[1][0]["report_mount_id"] == new_id
    finally:
        store.close()


def test_delayed_wireless_poll_cannot_rebind_same_connection_remount(monkeypatch, tmp_path):
    from bpi_vif_manager.models import VifStatus

    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC_A)
        old_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        entered, release = threading.Event(), threading.Event()

        class DelayedWireless(FakeWirelessManager):
            def get_vif_status(self, index):
                return VifStatus(
                    index=0,
                    radio_name="radio0",
                    ssid="lab",
                    bssid="",
                    ip_address="",
                    state="",
                    macaddr=MAC_A,
                )

            def get_interface_statuses(self):
                return {"vif0_net": {"up": True, "ip": "198.51.100.1"}}

            def get_associated_states(self, indices):
                entered.set()
                assert release.wait(3)
                return {0: True}

        manager = DelayedWireless()
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (old_id, MAC_A)}
        session.vif_indices = {"radio0": [0]}
        session._vif_statuses = [
            {
                "index": 0,
                "macaddr": MAC_A,
                "ip_address": "198.51.100.1",
                "state": "online",
            }
        ]
        worker = threading.Thread(target=lambda: session.poll_vif_statuses([0]))
        worker.start()
        assert entered.wait(2)
        store.observe_mounts(
            "A", "wireless", [], observed_at=110.0, source="deleted", complete=True
        )
        new_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=120.0, source="created", complete=False
        )[0]
        session._report_generation += 1
        session._report_mounts = {("wireless", 0): (new_id, MAC_A)}
        session._vif_statuses = [
            {
                "index": 0,
                "macaddr": MAC_A,
                "ip_address": "203.0.113.9",
                "state": "online",
                "report_mount_id": new_id,
            }
        ]
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert session.cached_vif_statuses()[0]["ip_address"] == "203.0.113.9"
        assert session.report_sample_snapshot()[0][0]["report_mount_id"] == new_id
    finally:
        store.close()


def test_new_create_with_new_token_starts_new_generation(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC_A)
        opened1, accepted1 = store.reconcile_mounts(
            "A",
            "wireless",
            [identity],
            observed_at=100.0,
            source="created",
            complete=False,
            observation_token="owner:1",
        )
        first = opened1[0]
        opened2, accepted2 = store.reconcile_mounts(
            "A",
            "wireless",
            [identity],
            observed_at=110.0,
            source="created",
            complete=False,
            observation_token="owner:2",
        )
        second = opened2[0]
        assert accepted1 and accepted2 and second != first
        assert store.find_mount_id("A", "wireless", 0, MAC_A, 100.0) == first
        assert store.find_mount_id("A", "wireless", 0, MAC_A, 110.0) == second
        replay, replay_accepted = store.reconcile_mounts(
            "A",
            "wireless",
            [identity],
            observed_at=110.0,
            source="created",
            complete=False,
            observation_token="owner:2",
        )
        assert replay_accepted is True and replay[0] == second
    finally:
        store.close()


def test_real_wireless_delete_error_is_not_success(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        client = MagicMock()
        client.uci_get.return_value = {
            "values": {
                "vif_0": {
                    ".name": "vif_0",
                    ".type": "wifi-iface",
                    "device": "radio0",
                    "macaddr": MAC_A,
                }
            }
        }
        client.uci_delete.side_effect = UbusError(1, "UCI delete failed")
        manager = WirelessManager(client)
        identity = ClientIdentity(0, MAC_A)
        mount_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC_A)}
        session.vif_indices = {"radio0": [0]}
        job = session.delete_vifs([0])
        deadline = time.time() + 3
        while job.state in ("queued", "running") and time.time() < deadline:
            time.sleep(0.01)
        assert job.state == "error"
        assert session.vif_indices == {"radio0": [0]}
        assert store.find_mount_id("A", "wireless", 0, MAC_A, 200.0) == mount_id
    finally:
        store.close()


class _DelayedQueueSsh:
    def __init__(self):
        self.launch_codes = iter([0, 0])
        self.poll_output = f"{simulation_module.POLL_SEP}\n0:0\n"

    def __call__(self, host, username, cmd, timeout=15, *, script=None):
        executed = script if script is not None else cmd
        if executed.startswith("command -v"):
            return SimpleNamespace(returncode=0, stdout="/usr/bin/curl\n", stderr="")
        if "/proc/net/dev" in executed:
            return SimpleNamespace(returncode=0, stdout=self.poll_output, stderr="")
        if "--interface" in executed:
            return SimpleNamespace(returncode=next(self.launch_codes), stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_delayed_queue_is_projected_as_of_cutoff(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        fake = _DelayedQueueSsh()
        monkeypatch.setattr(simulation_module, "ssh_exec", fake)
        monkeypatch.setattr(simulation_module, "MAX_CONCURRENT", 1)
        sim = SimulationSession(
            "192.0.2.10",
            "root",
            EventBus(),
            poll_interval=3600,
            device_id="A",
            client_type="wireless",
            report_sink=lambda attempts: store.write_business_attempts(attempts),
        )
        now = {"value": 90.0}
        sim._wall_clock = lambda: now["value"]
        sim.start(
            [
                DownloadTarget(0, "wcl0", "198.51.100.2", MAC_A),
                DownloadTarget(1, "wcl1", "198.51.100.3", MAC_B),
            ],
            "http://x/f",
            1.0,
        )
        now["value"] = 210.0
        sim._tick(now=210.0)
        with store.report_snapshot() as conn:
            second = conn.execute(
                'SELECT attempt_id FROM business_attempts WHERE "index" = 1'
            ).fetchone()
        result = write_monitor_report(
            store, _request(start=100.0, end=200.0), tmp_path / "reports", cancelled=lambda: False
        )
        text = open(result.path, encoding="utf-8").read()
        line = next(line for line in text.splitlines() if second["attempt_id"] in line)
        assert "排队中" in line and "截止后才观测到结果" in line
        assert "1970-01-01T00:03:30Z" not in line
    finally:
        store.close()


def test_missing_middle_and_long_gap_do_not_create_counter_traffic(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        mount_id = store.observe_mounts(
            "A",
            "wireless",
            [ClientIdentity(0, MAC_A)],
            observed_at=100.0,
            source="created",
            complete=False,
        )[0]
        store.insert(
            [
                _sample(100.0, 100.0, mount_id, rx_bytes=100, tx_bytes=0),
                _sample(105.0, 105.0, mount_id, rx_bytes=None, tx_bytes=None),
                _sample(110.0, 110.0, mount_id, rx_bytes=160, tx_bytes=10),
            ]
        )
        result = write_monitor_report(
            store, _request(), tmp_path / "reports", cancelled=lambda: False
        )
        text = open(result.path, encoding="utf-8").read()
        assert "接口 RX 增量" in text and "—" in text

        class Session:
            device_id = "A"
            host = "192.0.2.10"
            username = "root"
            manager = SimpleNamespace(get_vif_netdevs=lambda: {0: "phy1-sta0"})
            wired_manager = None

            def report_sample_snapshot(self):
                return [dict(row) for row in self.statuses], []

            def is_report_mount_current(self, client_type, index, candidate):
                return candidate == mount_id

        session = Session()
        session.statuses = [
            {
                "index": 0,
                "macaddr": MAC_A,
                "state": "online",
                "ip_address": "198.51.100.2",
                "report_mount_id": mount_id,
            }
        ]
        counters = iter([(100, 0), (200, 100)])
        fleet = SimpleNamespace(
            scope=lambda: ["A"],
            session=lambda device_id: session,
            get=lambda device_id: SimpleNamespace(host="192.0.2.10", name="设备A"),
            events=SimpleNamespace(publish=lambda event: None),
        )
        sampler = MonitorSampler(
            fleet,
            store,
            interval_s=5.0,
            probe_fn=lambda *args: {
                "phy1-sta0": {"rx_bytes": next(counters)[0], "tx_bytes": next(iter([0, 100]))}
            },
        )
        monkeypatch.setattr(monitor_module.time, "time", lambda: 100.0)
        first = sampler.sample_once(100.0)[0]
        assert first["rx_bps"] is None
        second = sampler.sample_once(130.0)[0]
        assert second["rx_bps"] is None and second["tx_bps"] is None
    finally:
        store.close()


def test_wireless_credentials_validate_every_offered_mode(monkeypatch):
    session = _session(monkeypatch)
    for mode in ("wep", "psk", "psk2", "psk-mixed", "sae", "sae-mixed"):
        with pytest.raises(SessionError) as error:
            session.create_vifs("radio0", "ssid", "bssid", mode, "x", 1)
        expected = "invalid_vif_wep_key" if mode == "wep" else "invalid_vif_psk"
        assert error.value.code == expected
    with pytest.raises(SessionError) as error:
        session.create_vifs("radio0", "ssid", "bssid", "none", "unexpected", 1)
    assert error.value.code == "invalid_vif_open_key"


def test_legacy_observation_preserves_token_ownership(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity_a = ClientIdentity(0, MAC_A)
        identity_b = ClientIdentity(0, MAC_B)
        store.reconcile_mounts(
            "A",
            "wireless",
            [identity_a],
            observed_at=100.0,
            source="created",
            complete=False,
            observation_token="owner:1",
        )
        store.reconcile_mounts(
            "A",
            "wireless",
            [identity_b],
            observed_at=110.0,
            source="discovered",
            complete=True,
            observation_token="owner:2",
        )
        store.observe_mounts(
            "A", "wireless", [identity_a], observed_at=111.0, source="discovered", complete=True
        )
        opened, accepted = store.reconcile_mounts(
            "A",
            "wireless",
            [identity_b],
            observed_at=112.0,
            source="discovered",
            complete=True,
            observation_token="owner:2",
        )
        assert accepted is False and opened == {}
        assert store.find_mount_id("A", "wireless", 0, MAC_A, 112.0) is not None
        assert store.find_mount_id("A", "wireless", 0, MAC_B, 112.0) is None
    finally:
        store.close()


def test_cross_owner_equal_time_created_is_rejected(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity_a = ClientIdentity(0, MAC_A)
        identity_b = ClientIdentity(0, MAC_B)
        store.reconcile_mounts(
            "A",
            "wireless",
            [identity_a],
            observed_at=100.0,
            source="created",
            complete=False,
            observation_token="owner1:1",
        )
        store.reconcile_mounts(
            "A",
            "wireless",
            [identity_b],
            observed_at=110.0,
            source="discovered",
            complete=True,
            observation_token="owner2:1",
        )
        opened, accepted = store.reconcile_mounts(
            "A",
            "wireless",
            [identity_a],
            observed_at=110.0,
            source="created",
            complete=False,
            observation_token="owner1:2",
        )
        assert accepted is False and opened == {}
        assert store.find_mount_id("A", "wireless", 0, MAC_B, 110.0) is not None
        assert store.find_mount_id("A", "wireless", 0, MAC_A, 110.0) is None
    finally:
        store.close()


def test_delayed_refresh_cannot_restore_deleted_tracking(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC_A)
        entered, release = threading.Event(), threading.Event()

        class DelayedRefreshManager(FakeWirelessManager):
            def __init__(self):
                super().__init__()
                self.present = True

            def discover_existing_vifs(self):
                entered.set()
                assert release.wait(3)
                return {"radio0": [0]}

                def get_configured_clients(self):
                    if not self.present:
                        return ConfiguredInventory([], True)

                return ConfiguredInventory([identity], True)

            def delete_vifs(self, indices):
                self.present = False

        manager = DelayedRefreshManager()
        mount_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC_A)}
        session.vif_indices = {"radio0": [0]}
        errors = []

        def refresh():
            try:
                session.refresh_clients()
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=refresh)
        worker.start()
        assert entered.wait(2)
        deleted = session.delete_vifs([0])
        deadline = time.time() + 3
        while deleted.state in ("queued", "running") and time.time() < deadline:
            time.sleep(0.01)
        assert deleted.state == "done", deleted.error
        assert session.vif_indices == {}
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert errors
        assert session.vif_indices == {}
        with store.report_snapshot() as conn:
            ended_at = conn.execute(
                "SELECT ended_at FROM client_mounts WHERE mount_id = ?", (mount_id,)
            ).fetchone()[0]
        assert ended_at is not None
        assert store.find_mount_id("A", "wireless", 0, MAC_A, ended_at) is None
    finally:
        store.close()


def test_not_found_delete_requires_confirmed_absence(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        client = MagicMock()
        client.uci_get.return_value = {
            "values": {
                "vif_0": {
                    ".name": "vif_0",
                    ".type": "wifi-iface",
                    "device": "radio0",
                    "macaddr": MAC_A,
                }
            }
        }
        client.uci_delete.side_effect = UbusError(4, "not found")
        manager = WirelessManager(client)
        identity = ClientIdentity(0, MAC_A)
        mount_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC_A)}
        session.vif_indices = {"radio0": [0]}
        job = session.delete_vifs([0])
        deadline = time.time() + 3
        while job.state in ("queued", "running") and time.time() < deadline:
            time.sleep(0.01)
        assert job.state == "error"
        assert session.vif_indices == {"radio0": [0]}
        assert store.find_mount_id("A", "wireless", 0, MAC_A, 200.0) == mount_id
    finally:
        store.close()


class _BlockingLaunchSsh:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, host, username, cmd, timeout=15, *, script=None):
        executed = script if script is not None else cmd
        if executed.startswith("command -v"):
            return SimpleNamespace(returncode=0, stdout="/usr/bin/curl\n", stderr="")
        if "/proc/net/dev" in executed:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "--interface" in executed:
            self.entered.set()
            assert self.release.wait(3)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_blocked_initial_launch_is_running_in_report(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        fake = _BlockingLaunchSsh()
        monkeypatch.setattr(simulation_module, "ssh_exec", fake)
        sim = SimulationSession(
            "192.0.2.10",
            "root",
            EventBus(),
            poll_interval=3600,
            device_id="A",
            client_type="wireless",
            report_sink=lambda attempts: store.write_business_attempts(attempts),
        )
        sim._wall_clock = lambda: 90.0
        errors = []

        def start():
            try:
                sim.start(
                    [DownloadTarget(0, "phy1-sta0", "198.51.100.2", MAC_A)], "http://x/f", 1.0
                )
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=start)
        worker.start()
        assert fake.entered.wait(2)
        with store.report_snapshot() as conn:
            attempt_id = conn.execute("SELECT attempt_id FROM business_attempts").fetchone()[0]
        result = write_monitor_report(
            store, _request(start=80.0, end=200.0), tmp_path / "reports", cancelled=lambda: False
        )
        fake.release.set()
        worker.join(timeout=2)
        assert not worker.is_alive() and not errors
        text = open(result.path, encoding="utf-8").read()
        line = next(line for line in text.splitlines() if attempt_id in line and "wireless" in line)
        assert "运行中" in line and "排队中" not in line
    finally:
        store.close()


def test_long_gap_rates_are_not_averaged_from_stored_input(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        mount_id = store.observe_mounts(
            "A",
            "wireless",
            [ClientIdentity(0, MAC_A)],
            observed_at=100.0,
            source="created",
            complete=False,
        )[0]
        store.insert(
            [
                _sample(100.0, 100.0, mount_id, rx_bytes=100, tx_bytes=0, rx_bps=8000000, tx_bps=0),
                _sample(105.0, 105.0, mount_id, rx_bytes=None, tx_bytes=None),
                _sample(
                    130.0,
                    130.0,
                    mount_id,
                    rx_bytes=200,
                    tx_bytes=100,
                    rx_bps=8000000,
                    tx_bps=8000000,
                ),
            ]
        )
        result = write_monitor_report(
            store,
            _request(start=100.0, end=140.0, accepted_at=200.0),
            tmp_path / "reports",
            cancelled=lambda: False,
        )
        text = open(result.path, encoding="utf-8").read()
        assert "接收速率" in text and "发送速率" in text and "—" in text
        assert "64 Mbps" not in text
    finally:
        store.close()


def test_wep_rejects_non_ascii_keys_on_server(monkeypatch):
    session = _session(monkeypatch)
    for key in ("中文中文中", "ééééé"):
        with pytest.raises(SessionError) as error:
            session.create_vifs("radio0", "ssid", "bssid", "wep", key, 1)
        assert error.value.code == "invalid_vif_wep_key"


def test_email_is_wrapped_as_inline_code_for_gfm():
    from bpi_vif_manager.webapp.monitor_report import _md

    assert _md("person@evil.example") == "`person@evil.example`"


def test_refresh_tracking_assignment_is_atomic(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC_A)
        entered, release = threading.Event(), threading.Event()

        class Manager(FakeWirelessManager):
            def __init__(self):
                super().__init__()
                self.present = True

            def discover_existing_vifs(self):
                entered.set()
                assert release.wait(3)
                return {"radio0": [0]}

            def get_configured_clients(self):
                if not self.present:
                    return ConfiguredInventory([], True)
                return ConfiguredInventory([identity], True)

            def delete_vifs(self, indices):
                self.present = False

        class LockProbe:
            def __init__(self, real):
                self.real = real
                self.armed = False
                self.callback = None

            def __enter__(self):
                self.real.acquire()
                return self

            def __exit__(self, exc_type, exc, tb):
                self.real.release()
                if self.armed:
                    self.armed = False
                    self.callback()

        manager = Manager()
        mount_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC_A)}
        session.vif_indices = {"radio0": [0]}
        probe = LockProbe(session._lock)
        session._lock = probe
        errors = []

        def refresh():
            try:
                session.refresh_clients()
            except BaseException as error:
                errors.append(error)

        def delete_during_refresh():
            job = session.delete_vifs([0])
            deadline = time.time() + 3
            while job.state in ("queued", "running") and time.time() < deadline:
                time.sleep(0.01)
            assert job.state == "done", job.error

        worker = threading.Thread(target=refresh)
        worker.start()
        assert entered.wait(2)
        probe.callback = delete_during_refresh
        probe.armed = True
        release.set()
        worker.join(timeout=3)
        assert not worker.is_alive() and not errors
        assert session.vif_indices == {}
    finally:
        store.close()


def test_delete_all_and_bare_delete_require_confirmed_absence(monkeypatch, tmp_path):
    client = MagicMock()
    client.uci_get.return_value = {
        "values": {
            "vif_0": {
                ".name": "vif_0",
                ".type": "wifi-iface",
                "device": "radio0",
                "macaddr": MAC_A,
            }
        }
    }
    client.uci_delete.side_effect = UbusError(4, "not found")
    manager = WirelessManager(client)
    session = _session(monkeypatch)
    session.manager = manager
    session.vif_indices = {"radio0": [0]}
    job = session.delete_all_vifs()
    deadline = time.time() + 3
    while job.state in ("queued", "running") and time.time() < deadline:
        time.sleep(0.01)
    assert job.state == "error"
    assert session.vif_indices == {"radio0": [0]}

    identity = ClientIdentity(0, MAC_A)

    class NoOpDelete(FakeWirelessManager):
        def get_configured_clients(self):
            return ConfiguredInventory([identity], True)

        def delete_vifs(self, indices):
            pass

    bare = _session(monkeypatch)
    bare.manager = NoOpDelete()
    bare.vif_indices = {"radio0": [0]}
    job = bare.delete_vifs([0])
    deadline = time.time() + 3
    while job.state in ("queued", "running") and time.time() < deadline:
        time.sleep(0.01)
    assert job.state == "error"
    assert bare.vif_indices == {"radio0": [0]}


def test_report_store_failure_does_not_override_confirmed_device_absence(monkeypatch, tmp_path):
    import sqlite3

    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC_A)
        mount_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]

        class Manager(FakeWirelessManager):
            def __init__(self):
                super().__init__()
                self.present = True

            def get_configured_clients(self):
                if not self.present:
                    return ConfiguredInventory([], True)
                return ConfiguredInventory([identity], True)

            def delete_vifs(self, indices):
                self.present = False

        manager = Manager()
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC_A)}
        session.vif_indices = {"radio0": [0]}
        monkeypatch.setattr(
            store,
            "reconcile_mounts",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                sqlite3.OperationalError("database is locked")
            ),
        )
        job = session.delete_vifs([0])
        deadline = time.time() + 3
        while job.state in ("queued", "running") and time.time() < deadline:
            time.sleep(0.01)
        assert job.state == "done", job.error
        assert session.vif_indices == {}
    finally:
        store.close()


def test_duplicate_present_indices_cannot_be_marked_absent_by_report_reconcile(
    monkeypatch, tmp_path
):
    client = MagicMock()
    client.uci_get.return_value = {
        "values": {
            "first": {
                ".name": "vif_0",
                ".type": "wifi-iface",
                "device": "radio0",
                "macaddr": MAC_A,
            },
            "second": {
                ".name": "vif_0",
                ".type": "wifi-iface",
                "device": "radio0",
                "macaddr": MAC_B,
            },
            "valid": {
                ".name": "vif_1",
                ".type": "wifi-iface",
                "device": "radio0",
                "macaddr": "02:00:00:00:00:0c",
            },
        }
    }
    client.uci_delete.side_effect = UbusError(4, "not found")
    manager = WirelessManager(client)

    for delete_all in (False, True):
        store = MonitorStore(tmp_path / f"duplicate-{delete_all}.sqlite")
        try:
            session = _session(monkeypatch)
            session.manager = manager
            session._report_store = store
            session.vif_indices = {"radio0": [0, 1]}
            job = session.delete_all_vifs() if delete_all else session.delete_vifs([0, 1])
            deadline = time.time() + 3
            while job.state in ("queued", "running") and time.time() < deadline:
                time.sleep(0.01)
            assert job.state == "error"
            assert session.vif_indices == {"radio0": [0, 1]}
        finally:
            store.close()

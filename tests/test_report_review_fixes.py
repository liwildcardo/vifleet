"""Regression tests for the independent whole-branch report review."""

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
from bpi_vif_manager.webapp import session as session_module
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.jobs import JobManager
from bpi_vif_manager.webapp.monitor import MonitorSampler, MonitorStore
from bpi_vif_manager.webapp.monitor_report import ReportRequest, write_monitor_report
from bpi_vif_manager.webapp.report_model import (
    BusinessAttempt,
    ClientIdentity,
    ConfiguredInventory,
)
from bpi_vif_manager.webapp.session import DeviceSession
from bpi_vif_manager.webapp.simulation import SimulationSession
from bpi_vif_manager.wireless_manager import WirelessManager
from tests.web_fakes import FakeWirelessManager

MAC = "02:00:00:00:00:0a"


def _sample(ts, observed_at, mount_id, **overrides):
    row = {
        "ts": ts,
        "device_id": "A",
        "device_host": "192.0.2.10",
        "device_name": "设备A",
        "client_type": "wireless",
        "index": 0,
        "iface": "phy1-sta0",
        "mac": MAC,
        "state": "online",
        "ip": "198.51.100.2",
        "report_mount_id": mount_id,
        "report_observed_at": observed_at,
    }
    row.update(overrides)
    return row


def _request(**overrides):
    values = {
        "device_ids": ("A",),
        "device_names": {"A": "设备A"},
        "client_type": "wireless",
        "start": 100.0,
        "end": 150.0,
        "accepted_at": 200.0,
        "expected_interval_s": 5.0,
    }
    values.update(overrides)
    return ReportRequest(**values)


def _session(monkeypatch):
    monkeypatch.setattr(session_module.i18n, "load_language", lambda: "en")
    monkeypatch.setattr(session_module.i18n, "load_last_host", lambda: "")
    events = EventBus()
    return DeviceSession(events, JobManager(events), device_id="A")


def _wait(job):
    deadline = time.time() + 3
    while job.state in ("queued", "running") and time.time() < deadline:
        time.sleep(0.01)
    return job


def _mount_section(text, mount_id):
    return [line for line in text.splitlines() if mount_id in line][-1]


def test_wired_sampler_keeps_confirmed_mount_in_markdown(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        mount_id = store.observe_mounts(
            "A",
            "wired",
            [ClientIdentity(0, MAC, vlan_id=100)],
            observed_at=100.0,
            source="created",
            complete=False,
        )[0]

        class Session:
            device_id = "A"
            host = "192.0.2.10"
            username = "root"
            manager = SimpleNamespace()
            wired_manager = SimpleNamespace(get_client_bindings=lambda: {})

            def report_sample_snapshot(self):
                return [], [
                    {
                        "index": 0,
                        "macaddr": MAC,
                        "vlan_id": 100,
                        "ip_address": "198.51.100.2",
                        "state": "online",
                        "link_speed": 1000,
                        "report_mount_id": mount_id,
                    }
                ]

            def is_report_mount_current(self, client_type, index, candidate):
                return client_type == "wired" and index == 0 and candidate == mount_id

        session = Session()
        fleet = SimpleNamespace(
            scope=lambda: ["A"],
            session=lambda device_id: session,
            get=lambda device_id: SimpleNamespace(host="192.0.2.10", name="设备A"),
            events=SimpleNamespace(publish=lambda event: None),
        )
        sampler = MonitorSampler(
            fleet,
            store,
            probe_fn=lambda *args: {"wcl0": {"rx_bytes": 100, "tx_bytes": 200}},
        )
        monkeypatch.setattr(monitor_module.time, "time", lambda: 120.0)
        rows = sampler.sample_once(119.0)
        assert rows[0]["report_mount_id"] == mount_id
        assert rows[0]["report_observed_at"] == 120.0
        result = write_monitor_report(
            store,
            _request(client_type="wired", start=100.0, end=130.0),
            tmp_path / "reports",
            cancelled=lambda: False,
        )
        text = open(result.path, encoding="utf-8").read()
        assert result.raw_samples == 1 and "历史 0，未归属 0" in text
        assert "样本数" in text and "| 1 |" in _mount_section(text, mount_id)
    finally:
        store.close()


def test_pending_empty_uci_does_not_refresh_confirmation(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        client = MagicMock()
        client.uci_get.return_value = {
            "values": {
                "vif_0": {
                    ".name": "vif_0",
                    ".type": "wifi-iface",
                    "device": "radio0",
                    "ssid": "lab",
                    "macaddr": MAC,
                }
            }
        }
        wm = WirelessManager(client)
        mount_id = store.observe_mounts(
            "A",
            "wireless",
            [ClientIdentity(0, MAC)],
            observed_at=100.0,
            source="created",
            complete=False,
        )[0]
        session = _session(monkeypatch)
        session.manager = wm
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC)}
        session._observe_configured_mounts(
            "wireless", wm, observed_at=100.0, source="discovered", complete=True
        )
        client.uci_get.return_value = {"values": {}}
        client.uci_commit.side_effect = RuntimeError("UCI commit failed")
        with pytest.raises(RuntimeError, match="UCI commit failed"):
            wm.delete_vifs([0])
        opened = session._observe_configured_mounts(
            "wireless", wm, observed_at=200.0, source="deleted", complete=True
        )
        assert opened == {}
        with store.report_snapshot() as conn:
            row = conn.execute(
                "SELECT last_confirmed_at, ended_at FROM client_mounts WHERE mount_id = ?",
                (mount_id,),
            ).fetchone()
        assert tuple(row) == (100.0, None)
        assert store.find_mount_id("A", "wireless", 0, MAC, 100.0) == mount_id
        assert session.is_report_mount_current("wireless", 0, mount_id) is False
    finally:
        store.close()


def test_delayed_wired_refresh_cannot_publish_into_new_generation(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC)
        old_id = store.observe_mounts(
            "A", "wired", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        entered, release = threading.Event(), threading.Event()

        class DelayedWired(FakeWirelessManager):
            def __init__(self):
                super().__init__()

            def discover_existing(self):
                return {0: {"macaddr": MAC, "vlan_id": None}}

            def get_configured_clients(self):
                return ConfiguredInventory([identity], True)

            def get_client_bindings(self):
                return {}

            def get_client_statuses(self):
                entered.set()
                assert release.wait(3)
                return [WiredClientStatus(0, MAC, None, "198.51.100.1", "online", None)]

        old_wired = DelayedWired()
        session = _session(monkeypatch)
        session.manager = FakeWirelessManager()
        session.wired_manager = old_wired
        session._report_store = store
        session._report_mounts = {("wired", 0): (old_id, MAC)}
        session._wired_statuses = [
            {"index": 0, "macaddr": MAC, "ip_address": "198.51.100.1", "state": "online"}
        ]
        worker = threading.Thread(target=session._refresh_wired_locked)
        worker.start()
        assert entered.wait(2)
        old_generation = session._disconnect_generation
        session.disconnect()
        store.observe_mounts("A", "wired", [], observed_at=105.0, source="deleted", complete=True)
        new_id = store.observe_mounts(
            "A", "wired", [identity], observed_at=110.0, source="created", complete=False
        )[0]
        session.manager = FakeWirelessManager()
        session.wired_manager = DelayedWired()
        session._report_generation += 1
        session._report_mounts = {("wired", 0): (new_id, MAC)}
        new_row = {"index": 0, "macaddr": MAC, "ip_address": "203.0.113.9", "state": "online"}
        session._wired_statuses = [dict(new_row, report_mount_id=new_id)]
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert session.cached_wired_statuses()[0]["ip_address"] == "203.0.113.9"
        assert session.report_sample_snapshot()[1][0]["report_mount_id"] == new_id
        assert (
            session.publish_wired_statuses(
                [WiredClientStatus(0, MAC, None, "198.51.100.1", "online", None)],
                owner=old_wired,
                generation=old_generation,
            )
            is False
        )
        assert session.cached_wired_statuses()[0]["ip_address"] == "203.0.113.9"
    finally:
        store.close()


def test_stale_empty_observation_keeps_binding_and_equal_time_replay_keeps_new_mount(
    monkeypatch, tmp_path
):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC)
        mount_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        manager = FakeWirelessManager()
        manager.get_configured_clients = lambda: ConfiguredInventory([], True)
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC)}
        session._observe_configured_mounts(
            "wireless", manager, observed_at=90.0, source="absence_seen", complete=True
        )
        assert store.find_mount_id("A", "wireless", 0, MAC, 110.0) == mount_id
        assert session.is_report_mount_current("wireless", 0, mount_id) is True

        replay_store = MonitorStore(tmp_path / "replay.sqlite")
        try:
            original = replay_store.observe_mounts(
                "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
            )[0]
            replay_store.observe_mounts(
                "A", "wireless", [], observed_at=120.0, source="deleted", complete=True
            )
            recreated = replay_store.observe_mounts(
                "A", "wireless", [identity], observed_at=120.0, source="created", complete=False
            )[0]
            assert recreated != original
            replay_store.observe_mounts(
                "A", "wireless", [], observed_at=120.0, source="deleted", complete=True
            )
            assert replay_store.find_mount_id("A", "wireless", 0, MAC, 120.0) == recreated
        finally:
            replay_store.close()
    finally:
        store.close()


def test_failed_delete_job_keeps_tracking_and_mount(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC)

        class FailingDelete(FakeWirelessManager):
            def get_configured_clients(self):
                return ConfiguredInventory([identity], True)

            def delete_vifs(self, indices):
                raise RuntimeError("UCI commit failed")

            def discover_existing_vifs(self):
                return {"radio0": [0]}

        manager = FailingDelete()
        mount_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        session = _session(monkeypatch)
        session.manager = manager
        session._report_store = store
        session._report_mounts = {("wireless", 0): (mount_id, MAC)}
        session.vif_indices = {"radio0": [0]}
        session._vif_statuses = [{"index": 0, "macaddr": MAC, "state": "online"}]
        job = _wait(session.delete_vifs([0]))
        assert job.state == "error"
        assert session.vif_indices == {"radio0": [0]}
        assert store.find_mount_id("A", "wireless", 0, MAC, 200.0) == mount_id
    finally:
        store.close()


class _LaunchSsh:
    def __init__(self, launch_codes):
        self.launch_codes = iter(launch_codes)
        self.poll_output = ""

    def __call__(self, host, username, cmd, timeout=15, *, script=None):
        executed = script if script is not None else cmd
        if executed.startswith("command -v"):
            return SimpleNamespace(returncode=0, stdout="/usr/bin/curl\n", stderr="")
        if "/proc/net/dev" in executed:
            return SimpleNamespace(returncode=0, stdout=self.poll_output, stderr="")
        if "--interface" in executed:
            return SimpleNamespace(
                returncode=next(self.launch_codes), stdout="", stderr="launch failed"
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_nonzero_initial_and_queued_launches_are_failed(monkeypatch, tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        fake = _LaunchSsh([1])
        monkeypatch.setattr(simulation_module, "ssh_exec", fake)
        sim = SimulationSession(
            "192.0.2.10",
            "root",
            EventBus(),
            poll_interval=3600,
            device_id="A",
            report_sink=lambda attempts: store.write_business_attempts(attempts),
        )
        with pytest.raises(RuntimeError):
            sim.start([DownloadTarget(0, "wcl0", "198.51.100.2", MAC)], "http://x/f", 1.0)
        with store.report_snapshot() as conn:
            initial = conn.execute("SELECT status, finished_at FROM business_attempts").fetchone()
        assert initial["status"] == "failed" and initial["finished_at"] is not None

        monkeypatch.setattr(simulation_module, "MAX_CONCURRENT", 1)
        fake = _LaunchSsh([0, 1])
        fake.poll_output = f"{simulation_module.POLL_SEP}\n0:0\n"
        monkeypatch.setattr(simulation_module, "ssh_exec", fake)
        queued = SimulationSession(
            "192.0.2.10",
            "root",
            EventBus(),
            poll_interval=3600,
            device_id="A",
            report_sink=lambda attempts: store.write_business_attempts(attempts),
        )
        queued.start(
            [
                DownloadTarget(0, "wcl0", "198.51.100.2", MAC),
                DownloadTarget(1, "wcl1", "198.51.100.3", "02:00:00:00:00:0b"),
            ],
            "http://x/f",
            1.0,
        )
        queued._tick(now=100.0)
        rows = {row["index"]: row for row in queued.rows()}
        assert rows[1]["state"] == "failed"
        with store.report_snapshot() as conn:
            statuses = dict(conn.execute('SELECT "index", status FROM business_attempts'))
        assert statuses[1] == "failed"
    finally:
        store.close()


def test_business_window_cutoff_and_rx_visibility(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        mount_id = store.observe_mounts(
            "A",
            "wireless",
            [ClientIdentity(0, MAC)],
            observed_at=100.0,
            source="created",
            complete=False,
        )[0]
        store.write_business_attempts(
            [
                BusinessAttempt(
                    attempt_id="late-success",
                    run_id="run",
                    device_id="A",
                    client_type="wireless",
                    index=0,
                    mac=MAC,
                    mount_id=mount_id,
                    queued_at=110.0,
                    started_at=110.0,
                    finished_at=220.0,
                    observed_at=220.0,
                    status="success",
                    exit_code=0,
                    rx_bytes_delta=12345,
                ),
                BusinessAttempt(
                    attempt_id="clipped-queued",
                    run_id="run",
                    device_id="A",
                    client_type="wireless",
                    index=0,
                    mac=MAC,
                    mount_id=mount_id,
                    queued_at=90.0,
                    started_at=100.0,
                    finished_at=150.0,
                    observed_at=150.0,
                    status="success",
                    exit_code=0,
                    rx_bytes_delta=55,
                ),
                BusinessAttempt(
                    attempt_id="boundary-finished",
                    run_id="run",
                    device_id="A",
                    client_type="wireless",
                    index=0,
                    mac=MAC,
                    mount_id=mount_id,
                    queued_at=90.0,
                    started_at=95.0,
                    finished_at=100.0,
                    observed_at=100.0,
                    status="success",
                    exit_code=0,
                    rx_bytes_delta=44,
                ),
            ]
        )
        result = write_monitor_report(
            store, _request(start=100.0, end=200.0), tmp_path / "reports", cancelled=lambda: False
        )
        text = open(result.path, encoding="utf-8").read()
        assert "12345" not in text
        clipped_line = next(
            line for line in text.splitlines() if "clipped-queued" in line and "wireless" in line
        )
        assert "窗口裁切" in clipped_line
        assert "boundary-finished" not in text
        assert "接口 RX 增量" in text
    finally:
        store.close()


def test_mount_report_shows_provenance_observation_boundary_and_cutoff(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC)
        deleted = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        store.observe_mounts(
            "A", "wireless", [], observed_at=120.0, source="deleted", complete=True
        )
        open_id = store.observe_mounts(
            "A", "wireless", [identity], observed_at=200.0, source="created", complete=False
        )[0]
        store.insert([_sample(210.0, 210.0, open_id, state="disconnect")])
        cutoff_identity = ClientIdentity(1, "02:00:00:00:00:0b")
        cutoff_id = store.observe_mounts(
            "A",
            "wireless",
            [cutoff_identity],
            observed_at=300.0,
            source="created",
            complete=False,
        )[1]
        store.observe_mounts(
            "A",
            "wireless",
            [identity],
            observed_at=320.0,
            source="deleted",
            complete=True,
        )
        import sqlite3

        conn = sqlite3.connect(store.path)
        try:
            conn.execute(
                "UPDATE client_mounts SET ended_at = NULL, end_source = NULL WHERE mount_id = ?",
                (open_id,),
            )
            conn.commit()
        finally:
            conn.close()
        result = write_monitor_report(
            store,
            _request(start=100.0, end=320.0, accepted_at=400.0),
            tmp_path / "reports",
            cancelled=lambda: False,
        )
        text = open(result.path, encoding="utf-8").read()
        assert "deleted（删除）" in text and "观察边界" in text
        assert "尚未确认结束" in _mount_section(text, open_id)
        assert "尚未确认结束" not in _mount_section(text, cutoff_id)
        assert deleted in text
    finally:
        store.close()


def test_business_rows_include_generation_specific_mount_ids(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        identity = ClientIdentity(0, MAC)
        first = store.observe_mounts(
            "A", "wireless", [identity], observed_at=100.0, source="created", complete=False
        )[0]
        store.observe_mounts(
            "A", "wireless", [], observed_at=120.0, source="deleted", complete=True
        )
        second = store.observe_mounts(
            "A", "wireless", [identity], observed_at=120.0, source="created", complete=False
        )[0]
        store.observe_mounts(
            "A", "wireless", [], observed_at=140.0, source="deleted", complete=True
        )
        store.write_business_attempts(
            [
                BusinessAttempt(
                    attempt_id="first-attempt",
                    run_id="run",
                    device_id="A",
                    client_type="wireless",
                    index=0,
                    mac=MAC,
                    mount_id=first,
                    target_host="example.com",
                    queued_at=105.0,
                    started_at=105.0,
                    finished_at=110.0,
                    observed_at=110.0,
                    status="success",
                    exit_code=0,
                ),
                BusinessAttempt(
                    attempt_id="second-attempt",
                    run_id="run",
                    device_id="A",
                    client_type="wireless",
                    index=0,
                    mac=MAC,
                    mount_id=second,
                    target_host="example.com",
                    queued_at=125.0,
                    started_at=125.0,
                    finished_at=130.0,
                    observed_at=130.0,
                    status="success",
                    exit_code=0,
                ),
            ]
        )
        result = write_monitor_report(
            store, _request(), tmp_path / "reports", cancelled=lambda: False
        )
        lines = open(result.path, encoding="utf-8").read().splitlines()
        assert "| 挂载ID |" in "\n".join(lines)
        assert any(first in line and "first-attempt" in line for line in lines)
        assert any(second in line and "second-attempt" in line for line in lines)
    finally:
        store.close()


def test_dynamic_markdown_is_inert_without_raw_sample_detail(tmp_path):
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        ssid = "[open](https://evil.example/) **bold** ![image](https://evil.example/x) # heading"
        mount_id = store.observe_mounts(
            "A",
            "wireless",
            [ClientIdentity(0, MAC, ssid=ssid)],
            observed_at=100.0,
            source="created",
            complete=False,
        )[0]
        store.insert([_sample(110.0, 110.0, mount_id)])
        result = write_monitor_report(
            store,
            _request(device_names={"A": "[device](https://evil.example/) **bold**"}),
            tmp_path / "reports",
            cancelled=lambda: False,
        )
        lines = open(result.path, encoding="utf-8").read().splitlines()
        text = "\n".join(lines)
        assert "原始采样明细" not in text
        assert "| 设备观察时间 |" not in text
        assert "](https://evil.example/)" not in text
        assert "**bold**" not in text
        assert "\\[open\\]" in text and "\\# heading" in text
    finally:
        store.close()

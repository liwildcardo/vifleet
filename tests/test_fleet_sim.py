"""Task 7 tests: fleet simulation fan-out + device-tagged capture filenames.

Fleet tests drive the HTTP API against a real FleetManager (EventBus /
JobManager / DeviceStore(tmp_path)); only the per-device session is replaced by
a fake that records simulation calls. Capture tests exercise the real
DeviceSession with only the capture/SSH layer stubbed.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bpi_vif_manager.webapp import i18n
from bpi_vif_manager.webapp import session as session_mod
from bpi_vif_manager.webapp.app import create_app
from bpi_vif_manager.webapp.devices import DeviceStore
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.fleet import FleetManager
from bpi_vif_manager.webapp.jobs import Job, JobManager
from tests.test_web_api import wait_job

SIM_URL = "http://mirror/f"


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path, monkeypatch):
    """Never read/write the real ~/.bpi-vif-manager.json from these tests."""
    monkeypatch.setattr(i18n, "config_path", lambda: tmp_path / "bpi-vif-manager.json")


class FakeSimSession:
    """Device session stand-in: records simulation calls, no SSH or threads."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.language = "en"
        self.start_calls: list[tuple] = []
        self.url_pools: list[list[str] | None] = []
        self.stop_calls: list[str] = []
        self.start_error: Exception | None = None

    def set_language(self, lang: str) -> None:
        self.language = lang

    def simulation_start(self, client_type, url, rate_limit_mbps, indices, *, urls=None) -> dict:
        self.start_calls.append((client_type, url, rate_limit_mbps, indices))
        self.url_pools.append(urls)
        if self.start_error is not None:
            raise self.start_error
        return {"started": 1, "queued": 0}

    def simulation_stop(self, client_type: str) -> dict:
        self.stop_calls.append(client_type)
        return {"stopped": 2}


class FleetApi:
    """HTTP client + real fleet + the fake sessions created for its devices."""

    def __init__(
        self,
        client: TestClient,
        fleet: FleetManager,
        sessions: dict[str, FakeSimSession],
    ) -> None:
        self.client = client
        self.fleet = fleet
        self.ids: list[str] = []
        self.sessions = sessions

    def session(self, device_id: str) -> FakeSimSession:
        return self.sessions[device_id]


@pytest.fixture
def api(tmp_path) -> FleetApi:
    events = EventBus()
    jobs = JobManager(events)
    store = DeviceStore(
        path=tmp_path / "devices.json",
        encrypt=lambda password: "enc:" + password,
        decrypt=lambda cipher: cipher.removeprefix("enc:"),
    )
    created: dict[str, FakeSimSession] = {}

    def factory(device_id: str, _events: EventBus, _jobs: JobManager) -> FakeSimSession:
        session = FakeSimSession(device_id)
        created[device_id] = session
        return session

    fleet = FleetManager(
        events,
        jobs,
        store,
        probe=lambda host: False,
        session_factory=factory,  # type: ignore[arg-type]
    )
    bundle = FleetApi(TestClient(create_app(fleet)), fleet, created)
    for host in ("10.0.0.1", "10.0.0.2"):
        body = bundle.client.post("/api/devices", json={"host": host, "name": host}).json()
        assert body["ok"] is True, body
        bundle.ids.append(body["data"]["id"])
    return bundle


def start_sim(api: FleetApi, **overrides) -> dict:
    payload: dict = {
        "client_type": "wired",
        "url": SIM_URL,
        "rate_limit_mbps": 1.0,
        "indices": "all",
    }
    payload.update(overrides)
    return api.client.post("/api/fleet/sim/start", json=payload).json()


def stop_sim(api: FleetApi, **overrides) -> dict:
    payload: dict = {"client_type": "wired"}
    payload.update(overrides)
    return api.client.post("/api/fleet/sim/stop", json=payload).json()


# ---------------------------------------------------------------------------
# Fleet simulation fan-out
# ---------------------------------------------------------------------------


def test_fleet_sim_start_records_per_device_started_at(api: FleetApi):
    before = time.time()
    body = start_sim(api)
    assert body["ok"] is True, body
    assert set(body["data"]) == {"job_id"}

    job = wait_job(api.client, body["data"]["job_id"])
    assert job["state"] == "done", job
    assert job["kind"] == "fleet_sim_start"
    result = job["result"]
    assert result["done"] == 2 and result["total"] == 2
    assert set(result["per_device"]) == set(api.ids)
    for device_id in api.ids:
        entry = result["per_device"][device_id]
        assert entry["state"] == "done", entry
        assert entry["error"] is None
        assert entry["result"]["started"] == 1
        assert entry["result"]["queued"] == 0
        assert isinstance(entry["result"]["started_at"], float)
        assert before <= entry["result"]["started_at"] <= time.time()
        assert api.session(device_id).start_calls == [("wired", SIM_URL, 1.0, "all")]


def test_fleet_sim_start_forwards_payload_to_each_device(api: FleetApi):
    body = start_sim(
        api,
        client_type="wireless",
        url="http://mirror/other",
        rate_limit_mbps=2.5,
        indices=[0, 2],
    )
    assert body["ok"] is True, body
    job = wait_job(api.client, body["data"]["job_id"])
    assert job["state"] == "done", job
    for device_id in api.ids:
        assert api.session(device_id).start_calls == [
            ("wireless", "http://mirror/other", 2.5, [0, 2])
        ]


def test_fleet_sim_start_forwards_url_pool_to_each_device(api: FleetApi):
    urls = ["https://a.test/file-a", "https://b.test/file-b"]
    body = start_sim(api, url="", urls=urls)
    assert body["ok"] is True, body
    job = wait_job(api.client, body["data"]["job_id"])
    assert job["state"] == "done", job
    for device_id in api.ids:
        assert api.session(device_id).url_pools == [urls]


def test_fleet_sim_start_rejects_empty_url_and_pool(api: FleetApi):
    body = start_sim(api, url="", urls=[])
    assert body["ok"] is False
    assert body["error"]["code"] == "sim_url_required"


def test_fleet_sim_start_partial_failure_is_per_device(api: FleetApi):
    failed_id, ok_id = api.ids
    api.fleet.session(failed_id)  # materialise the fake before fan-out uses it
    api.session(failed_id).start_error = RuntimeError("ssh unreachable")
    body = start_sim(api)
    assert body["ok"] is True, body

    job = wait_job(api.client, body["data"]["job_id"])
    assert job["state"] == "done", job
    result = job["result"]
    assert result["done"] == 2 and result["total"] == 2
    failed = result["per_device"][failed_id]
    succeeded = result["per_device"][ok_id]
    assert failed["state"] == "error"
    assert failed["error"] == "ssh unreachable"
    assert failed["result"] is None
    assert isinstance(failed["started_at"], float)
    assert succeeded["state"] == "done"
    assert succeeded["result"]["started"] == 1
    assert isinstance(succeeded["result"]["started_at"], float)


def test_fleet_sim_start_respects_current_scope(api: FleetApi):
    api.fleet.set_scope([api.ids[1]])
    body = start_sim(api)
    assert body["ok"] is True, body

    job = wait_job(api.client, body["data"]["job_id"])
    assert job["state"] == "done", job
    assert job["result"]["done"] == 1 and job["result"]["total"] == 1
    assert list(job["result"]["per_device"]) == [api.ids[1]]
    assert api.ids[1] in api.sessions
    assert api.ids[0] not in api.sessions  # out-of-scope device was never touched


def test_fleet_sim_stop_fans_out(api: FleetApi):
    body = stop_sim(api, client_type="wireless")
    assert body["ok"] is True, body
    assert set(body["data"]) == {"job_id"}

    job = wait_job(api.client, body["data"]["job_id"])
    assert job["state"] == "done", job
    assert job["kind"] == "fleet_sim_stop"
    result = job["result"]
    assert result["done"] == 2 and result["total"] == 2
    assert set(result["per_device"]) == set(api.ids)
    for device_id in api.ids:
        entry = result["per_device"][device_id]
        assert entry["state"] == "done", entry
        assert entry["result"] == {"stopped": 2}
        assert api.session(device_id).stop_calls == ["wireless"]


@pytest.mark.parametrize("submit", [start_sim, stop_sim], ids=["start", "stop"])
def test_fleet_sim_explicit_targets_override_unconfirmed_scope(api: FleetApi, submit):
    old, chosen = api.ids
    api.fleet.set_scope([old])
    response = submit(api, device_ids=[chosen, chosen])
    assert response["ok"], response
    job = wait_job(api.client, response["data"]["job_id"])
    assert job["state"] == "done"
    assert list(job["result"]["per_device"]) == [chosen]
    assert old not in api.sessions
    assert api.fleet.scope() == [old]


def _defer_fleet_jobs(api: FleetApi, monkeypatch, kind: str):
    """Capture the submitted fan-out job so the test can run it later."""
    pending: list[tuple[Job, object]] = []
    real_submit = api.fleet.jobs.submit

    def defer(job_kind, fn, device_id=""):
        if job_kind != kind:
            return real_submit(job_kind, fn, device_id)
        job = Job(job_kind, device_id=device_id)
        pending.append((job, fn))
        return job

    monkeypatch.setattr(api.fleet.jobs, "submit", defer)
    return pending


def test_fleet_sim_start_snapshots_scope_at_request(api: FleetApi, monkeypatch):
    """Narrowing the scope after acceptance must not change the fan-out targets."""
    pending = _defer_fleet_jobs(api, monkeypatch, "fleet_sim_start")
    body = start_sim(api)
    assert body["ok"] is True, body
    assert len(pending) == 1
    job, fn = pending[0]
    assert job.id == body["data"]["job_id"]

    # Scope narrows after the request was accepted but before the job runs.
    api.fleet.set_scope([api.ids[1]])
    result = fn(job)
    assert result["done"] == 2 and result["total"] == 2
    assert set(result["per_device"]) == set(api.ids)
    assert api.session(api.ids[0]).start_calls == [("wired", SIM_URL, 1.0, "all")]
    assert api.session(api.ids[1]).start_calls == [("wired", SIM_URL, 1.0, "all")]


def test_fleet_sim_stop_snapshots_scope_at_request(api: FleetApi, monkeypatch):
    """The stop fan-out also uses the request-time scope, not a later one."""
    pending = _defer_fleet_jobs(api, monkeypatch, "fleet_sim_stop")
    body = stop_sim(api, client_type="wired")
    assert body["ok"] is True, body
    assert len(pending) == 1
    job, fn = pending[0]

    api.fleet.set_scope([api.ids[1]])
    result = fn(job)
    assert result["done"] == 2 and result["total"] == 2
    assert set(result["per_device"]) == set(api.ids)
    assert api.session(api.ids[0]).stop_calls == ["wired"]
    assert api.session(api.ids[1]).stop_calls == ["wired"]


# ---------------------------------------------------------------------------
# Device-tagged capture filenames
# ---------------------------------------------------------------------------


def test_capture_filename_includes_device_token():
    from bpi_vif_manager.webapp.session import capture_filename

    assert capture_filename("dev0123456789", "2g", "123") == "capture_dev012_2g_123.pcap"


def test_capture_filename_same_second_two_devices_differ():
    from bpi_vif_manager.webapp.session import capture_filename

    ts = "26_08_30_15_42_30"
    first = capture_filename("dev0123456789", "2g", ts)
    second = capture_filename("deadbeef0000", "2g", ts)
    assert first != second
    assert first == f"capture_dev012_2g_{ts}.pcap"
    assert second == f"capture_deadbe_2g_{ts}.pcap"
    # The two bands still get distinct files for one device in the same second.
    assert capture_filename("dev0123456789", "5g", ts) != first


def test_capture_start_uses_device_tagged_filenames(monkeypatch, tmp_path):
    from bpi_vif_manager.webapp import localfs

    events = EventBus()
    session = session_mod.DeviceSession(events, JobManager(events), device_id="dev0123456789")
    session.manager = object()  # satisfy the connected check
    monkeypatch.setattr(localfs, "tool_folder", lambda: tmp_path)
    monkeypatch.setattr(session_mod, "CaptureManager", lambda *args, **kwargs: object())
    spawned: list[str] = []
    monkeypatch.setattr(
        session_mod.DeviceSession,
        "_spawn_capture",
        lambda self, mgr, iface, phy, cfg, path: spawned.append(path),
    )
    bands = {
        "2g": {"channel": 1, "bandwidth": "HT20"},
        "5g": {"channel": 36, "bandwidth": "HT80"},
    }
    result = session.capture_start("", bands)
    assert result["ifaces"] == ["mon0", "mon1"]
    names = [Path(path).name for path in spawned]
    assert len(names) == 2
    assert names[0].startswith("capture_dev012_2g_")
    assert names[1].startswith("capture_dev012_5g_")
    assert all(name.endswith(".pcap") for name in names)


def test_cancelled_capture_start_cleans_created_monitor(tmp_path):
    from bpi_vif_manager.webapp.ops import CaptureRun

    entered = threading.Event()
    release = threading.Event()
    deleted = threading.Event()
    done: list[str] = []
    start_capture_calls: list[str] = []

    class FakeCaptureManager:
        def create_monitor(self, phy: str, iface: str) -> bool:
            return True

        def set_channel(self, iface: str, channel: int, bandwidth: str) -> None:
            entered.set()
            assert release.wait(timeout=2.0)

        def start_capture(self, iface: str):
            start_capture_calls.append(iface)
            return None

        def delete_monitor(self, iface: str) -> None:
            deleted.set()

    run = CaptureRun(
        FakeCaptureManager(),
        "mon0",
        "phy0",
        1,
        "HT20",
        str(tmp_path / "capture.pcap"),
        lambda *args, **kwargs: None,
        lambda *args, **kwargs: None,
        lambda iface: done.append(iface),
    )
    run.start()
    try:
        assert entered.wait(timeout=1.0)
        run.cancel()
    finally:
        release.set()
        run.join(timeout=2.0)

    assert not run.is_alive()
    assert start_capture_calls == []
    assert deleted.is_set()
    assert done == ["mon0"]


def test_capture_worker_tracks_the_actual_channel_in_follow_mode(tmp_path):
    from io import BytesIO
    from types import SimpleNamespace

    from bpi_vif_manager.webapp.ops import CaptureRun

    def fail_retune(*args):
        pytest.fail("follow mode must not change the channel")

    manager = SimpleNamespace(
        create_monitor=lambda phy, iface: True,
        get_active_channel=lambda phy: (44, "80MHz"),
        set_channel=fail_retune,
        start_capture=lambda iface: SimpleNamespace(stdout=BytesIO(b"pcap fixture")),
        stop_capture=lambda proc: None,
        delete_monitor=lambda iface: None,
    )
    path = tmp_path / "capture.pcap"
    stats = []
    run = CaptureRun(
        manager,
        "mon1",
        "phy1",
        36,
        "HT20",
        str(path),
        lambda *args, **kwargs: None,
        lambda *_: stats.append((run.channel, run.bandwidth)),
        lambda _: None,
    )
    run.follow_radio = True
    run.run()

    assert stats and set(stats) == {(44, "80MHz")}
    assert path.read_bytes() == b"pcap fixture"


@pytest.mark.parametrize("channel_result", [False, RuntimeError("channel failed")])
def test_capture_run_channel_failure_cleans_and_notifies_once(tmp_path, channel_result):
    from bpi_vif_manager.webapp.ops import CaptureRun

    deleted: list[str] = []
    done: list[str] = []
    start_capture_calls: list[str] = []

    class FakeCaptureManager:
        def create_monitor(self, phy: str, iface: str) -> bool:
            return True

        def set_channel(self, iface: str, channel: int, bandwidth: str) -> bool:
            if isinstance(channel_result, Exception):
                raise channel_result
            return channel_result

        def start_capture(self, iface: str):
            start_capture_calls.append(iface)
            return None

        def delete_monitor(self, iface: str) -> None:
            deleted.append(iface)

    run = CaptureRun(
        FakeCaptureManager(),
        "mon1",
        "phy1",
        36,
        "HT80",
        str(tmp_path / "capture.pcap"),
        lambda *args, **kwargs: None,
        lambda *args, **kwargs: None,
        lambda iface: done.append(iface),
    )

    run.run()

    assert start_capture_calls == []
    assert deleted == ["mon1"]
    assert done == ["mon1"]

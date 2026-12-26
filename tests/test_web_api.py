"""REST API tests (envelope, validation, job flows) with faked device layer."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from bpi_vif_manager.models import ApInfo
from bpi_vif_manager.webapp import i18n as web_i18n
from bpi_vif_manager.webapp import session as session_mod
from bpi_vif_manager.webapp.app import create_app
from bpi_vif_manager.webapp.devices import DeviceStore
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.fleet import FleetManager
from bpi_vif_manager.webapp.jobs import JobManager
from tests.web_fakes import FakeUbusClient, FakeWiredManager, FakeWirelessManager

# The device fixed by make_client(); every device-level URL below is built from
# it. Global routes (/api/jobs, /api/events, /api/language, /api/fs/dirs, ...)
# stay unprefixed.
BASE = ""


def make_client(monkeypatch, tmp_path) -> TestClient:
    global BASE
    # Isolate the persisted language/last-host config before FleetManager
    # __init__ reads it (i18n.load_language).
    monkeypatch.setattr(web_i18n, "config_path", lambda: tmp_path / "bpi-vif-manager.json")
    events = EventBus()
    jobs = JobManager(events)
    store = DeviceStore(
        path=tmp_path / "devices.json",
        encrypt=lambda password: "enc:" + password,
        decrypt=lambda cipher: cipher.removeprefix("enc:"),
    )
    fleet = FleetManager(events, jobs, store, probe=lambda host: False)
    monkeypatch.setattr(session_mod, "WirelessManager", FakeWirelessManager)
    monkeypatch.setattr(session_mod, "WiredManager", FakeWiredManager)
    monkeypatch.setattr(session_mod, "UbusClient", FakeUbusClient)
    app = create_app(fleet)
    client = TestClient(app)
    body = client.post(
        "/api/devices", json={"host": "192.168.1.1", "username": "root", "password": "pw"}
    ).json()
    assert body["ok"] is True, body
    device_id = body["data"]["id"]
    BASE = f"/api/devices/{device_id}"
    s = fleet.session(device_id)
    s.language = "en"
    client.device_id_under_test = device_id  # type: ignore[attr-defined]
    client.base_url_under_test = BASE  # type: ignore[attr-defined]
    client.session_under_test = s  # type: ignore[attr-defined]
    return client


def wait_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    data = {}
    while time.time() < deadline:
        r = client.get(f"/api/jobs/{job_id}").json()
        assert r["ok"], r
        data = r["data"]
        if data["state"] in ("done", "error"):
            return data
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} stuck: {data}")


def test_state_envelope_shape(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.get(f"{BASE}/state").json()
    assert body["ok"] is True
    snap = body["data"]
    assert snap["connected"] is False
    assert set(snap["locks"]) == {"vif", "wired", "lan_ip"}
    assert snap["poll"] == {"vif_interval": 10.0, "wired_interval": 10.0}
    assert snap["language"] in ("en", "zh")
    assert snap["default_save_dir"]


def test_language_switch(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.post("/api/language", json={"lang": "zh"}).json()
    assert body["ok"] and body["data"]["language"] == "zh"
    assert client.get(f"{BASE}/state").json()["data"]["language"] == "zh"


def test_connect_job_flow(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.post(f"{BASE}/connect").json()
    assert body["ok"]
    job = wait_job(client, body["data"]["job_id"])
    assert job["state"] == "done"
    snap = client.get(f"{BASE}/state").json()["data"]
    assert snap["connected"] is True
    assert snap["radios"][0]["display_name"] == "radio0 (2.4G ch6)"


def test_system_info_after_connect(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    client.post(f"{BASE}/connect")
    # job runs in a thread; poll until connected
    for _ in range(100):
        if client.get(f"{BASE}/state").json()["data"]["connected"]:
            break
        time.sleep(0.02)
    body = client.get(f"{BASE}/system/info").json()
    assert body["ok"]
    assert body["data"]["board"]["model"] == "BPI-R3-Mini"
    assert body["data"]["temperatures"]["cpu"] == 45.0
    assert body["data"]["fan"]["visible"] is False


def test_system_info_requires_connection(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.get(f"{BASE}/system/info").json()
    assert body["ok"] is False
    assert "Not connected" in body["error"]["message"]


def test_vif_delete_validation(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.post(f"{BASE}/vifs/delete", json={"indices": []}).json()
    assert body["ok"] is False
    assert body["error"]["code"] == "bad_request"


@pytest.mark.parametrize(
    ("encryption", "key"), [("none", ""), ("sae-mixed", "test1234"), ("psk2", "a1" * 32)]
)
def test_create_vifs_applies_compatibility_only_when_requested(
    monkeypatch, tmp_path, encryption, key
):
    client = make_client(monkeypatch, tmp_path)
    session = client.session_under_test
    manager = FakeWirelessManager()
    manager.iface_statuses = {
        f"vif{index}_net": {"up": True, "ip": f"192.168.1.{index + 2}"} for index in range(2)
    }
    monkeypatch.setattr(manager, "supports_runtime_sta_profile", lambda: False, raising=False)
    session._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    assert client.get(f"{BASE}/state").json()["data"]["vif_compat_selection"] is True
    payload = {
        "radio_name": "radio1",
        "ssid": "MixMesh",
        "bssid": "02:aa:bb:cc:dd:ee",
        "encryption": encryption,
        "key": key,
    }

    def create(data):
        response = client.post(f"{BASE}/vifs", json=data).json()
        return wait_job(client, response["data"]["job_id"])

    assert create(payload)["state"] == "done"
    assert create({**payload, "compat_frequency": 5220})["state"] == "error"
    assert [cfg.compat_frequency for cfg in manager.created] == [None]
    monkeypatch.setattr(manager, "supports_runtime_sta_profile", lambda: True)
    assert create({**payload, "compat_frequency": 5220})["state"] == "done"
    assert [cfg.compat_frequency for cfg in manager.created] == [None, 5220]


@pytest.mark.parametrize("key", ["", "test123", "z" * 64])
def test_create_vifs_rejects_invalid_psk_before_starting_batch(monkeypatch, tmp_path, key):
    client = make_client(monkeypatch, tmp_path)
    session = client.session_under_test
    manager = FakeWirelessManager()
    monkeypatch.setattr(manager, "supports_runtime_sta_profile", lambda: False, raising=False)
    session._on_connected(manager, manager.get_radios(), "h", "root", "pw")

    body = client.post(
        f"{BASE}/vifs",
        json={
            "radio_name": "radio1",
            "ssid": "MixMesh",
            "bssid": "02:aa:bb:cc:dd:ee",
            "encryption": "sae-mixed",
            "key": key,
            "count": 10,
            "compat_frequency": 5220,
        },
    ).json()

    assert body["ok"] is False
    assert body["error"]["code"] == "invalid_vif_psk"
    assert "8–63" in body["error"]["message"]
    assert manager.created == []
    assert session.next_vif_index == 0


def test_wired_vlan_invalid_job(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    s = client.session_under_test
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    body = client.post(f"{BASE}/wired", json={"count": 1, "vlan_id": 5000}).json()
    assert body["ok"]
    job = wait_job(client, body["data"]["job_id"])
    assert job["state"] == "error"
    assert "VLAN ID" in job["error"]["message"]


def test_capture_start_requires_connection(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.post(
        f"{BASE}/capture/start",
        json={"save_dir": "", "bands": {"2g": {"channel": 1, "bandwidth": "HT20"}}},
    ).json()
    assert body["ok"] is False


def test_fan_requires_connection(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.post(f"{BASE}/system/fan", json={"mode": "auto"}).json()
    assert body["ok"] is False


def test_poll_interval(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.post(f"{BASE}/poll/interval", json={"target": "vif", "seconds": 3}).json()
    assert body["ok"] and body["data"] == {"vif_interval": 3.0, "wired_interval": 10.0}
    # clamped to >= 1 s
    body = client.post(f"{BASE}/poll/interval", json={"target": "vif", "seconds": 0.1}).json()
    assert body["data"]["vif_interval"] == 1.0
    # M6: JSON 1e309 parses to inf; it must be clamped to a finite upper bound
    # instead of poisoning the state snapshot / poller wait.
    body = client.post(
        f"{BASE}/poll/interval",
        content='{"target": "vif", "seconds": 1e309}',
        headers={"Content-Type": "application/json"},
    ).json()
    assert body["ok"] is True, body
    assert body["data"]["vif_interval"] == session_mod.MAX_POLL_INTERVAL_S
    state = client.get(f"{BASE}/state").json()
    assert state["ok"] is True and state["data"]["poll"]["vif_interval"] == (
        session_mod.MAX_POLL_INTERVAL_S
    )


def test_unknown_job(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.get("/api/jobs/nope").json()
    assert body["ok"] is False and body["error"]["code"] == "not_found"


def test_packages_upload_starts_job(monkeypatch, tmp_path):
    # Fake the ops-level ssh layer: the intent is "job ran and reported",
    # not a real upload — a real ssh subprocess here correlates with the
    # known TestClient-portal flake (see ledger).
    import subprocess as sp

    from bpi_vif_manager.webapp import ops as ops_mod

    fake_cp = lambda *a, **k: sp.CompletedProcess(  # noqa: E731
        args="", returncode=0, stdout="", stderr=""
    )
    monkeypatch.setattr(ops_mod, "upload_file", fake_cp)
    monkeypatch.setattr(ops_mod, "ssh_exec", fake_cp)
    client = make_client(monkeypatch, tmp_path)
    s = client.session_under_test
    manager = FakeWirelessManager()
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    body = client.post(
        f"{BASE}/system/packages",
        files=[("files", ("libpcap.apk", b"\x00\x01", "application/octet-stream"))],
    ).json()
    assert body["ok"] and body["data"]["files"] == ["libpcap.apk"]
    job = wait_job(client, body["data"]["job_id"])
    assert job["state"] == "done"
    # The upload runs against the device resolved from the URL prefix.
    assert job["device_id"] == client.device_id_under_test


def test_shutdown_returns_ok(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.post("/api/shutdown").json()
    assert body["ok"] is True


def test_sse_replays_history(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    s = client.session_under_test
    s.log("INFO", "connecting_to", host="1.2.3.4")
    with client.stream("GET", "/api/events") as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        first = ""
        for line in resp.iter_lines():
            if line.startswith("data:"):
                first = line
                break
    assert "Connecting to 1.2.3.4..." in first


def test_sse_stream_counts_clients(monkeypatch, tmp_path):
    """The SSE generator must feed ShutdownGuard's client count (multi-tab guard)."""
    client = make_client(monkeypatch, tmp_path)
    guard = client.app.state.shutdown_guard
    s = client.session_under_test
    s.log("INFO", "connecting_to", host="1.2.3.4")
    assert guard.active_clients == 0

    with client.stream("GET", "/api/events") as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith("data:"):
                break
        assert guard.active_clients == 1

    deadline = time.time() + 2
    while guard.active_clients != 0 and time.time() < deadline:
        time.sleep(0.02)
    assert guard.active_clients == 0


def test_scan_job_result_is_ap_array(monkeypatch, tmp_path):
    """Regression: the scan job result must be ApInfo[] (contract), so the UI
    table fills. A wrapper object like {"aps": [...]} silently emptied it."""
    from tests.web_fakes import FakeWirelessManager

    client = make_client(monkeypatch, tmp_path)
    s = client.session_under_test
    manager = FakeWirelessManager()
    manager.residuals = {"radio1": [0]}  # one VIF keeps scan below the limit
    s._on_connected(manager, manager.get_radios(), "h", "root", "pw")
    manager.scan_aps = [
        ApInfo("home", "aa:bb:cc:dd:ee:ff", 36, -45, "WPA2-PSK", 5180, "psk2"),
        ApInfo("office", "aa:bb:cc:dd:ee:00", 40, -60, "WPA2-PSK", 5200, "psk2"),
    ]
    body = client.get(f"{BASE}/scan?radio=radio1").json()
    assert body["ok"]
    job = wait_job(client, body["data"]["job_id"])
    assert job["state"] == "done"
    result = job["result"]
    assert isinstance(result, list), f"scan result must be an array, got {type(result)}"
    assert [ap["ssid"] for ap in result] == ["home", "office"]
    assert set(result[0]) == {
        "ssid",
        "bssid",
        "channel",
        "signal",
        "encryption",
        "frequency",
        "uci_encryption",
    }


# ── Capture save path: default resolution + directory browsing ──


def test_state_default_save_dir_pair(monkeypatch, tmp_path):
    from bpi_vif_manager.webapp import localfs

    client = make_client(monkeypatch, tmp_path)
    monkeypatch.setattr(localfs, "tool_folder", lambda: tmp_path)
    snap = client.get(f"{BASE}/state").json()["data"]
    assert snap["default_save_dir"] == "captures"
    assert snap["default_save_dir_resolved"] == str(tmp_path / "captures")


def test_fs_dirs_roots(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    body = client.get("/api/fs/dirs").json()
    assert body["ok"] and body["data"]["roots"]
    assert all(isinstance(r, str) for r in body["data"]["roots"])


def test_fs_dirs_lists_subdirs_only(monkeypatch, tmp_path):
    (tmp_path / "b_dir").mkdir()
    (tmp_path / "a_dir").mkdir()
    (tmp_path / "f.txt").write_text("x")
    client = make_client(monkeypatch, tmp_path)
    body = client.get("/api/fs/dirs", params={"path": str(tmp_path)}).json()
    assert body["ok"]
    assert body["data"]["dirs"] == ["a_dir", "b_dir"]
    assert body["data"]["parent"] == str(tmp_path.parent)


def test_fs_dirs_file_path_is_error(monkeypatch, tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("x")
    client = make_client(monkeypatch, tmp_path)
    resp = client.get("/api/fs/dirs", params={"path": str(f)})
    assert resp.status_code == 404
    assert resp.json()["ok"] is False
    assert resp.json()["error"]["message"]


def test_fs_dirs_missing_dir_is_error(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    resp = client.get("/api/fs/dirs", params={"path": str(tmp_path / "nope")})
    assert resp.status_code == 404
    assert resp.json()["ok"] is False


def test_capture_start_resolves_save_dir(monkeypatch, tmp_path):
    from bpi_vif_manager.webapp import localfs

    client = make_client(monkeypatch, tmp_path)
    s = client.session_under_test
    s.manager = object()  # satisfy connected check
    monkeypatch.setattr(localfs, "tool_folder", lambda: tmp_path)
    monkeypatch.setattr(session_mod, "CaptureManager", lambda *a, **k: object())
    spawned = []
    monkeypatch.setattr(
        session_mod.DeviceSession,
        "_spawn_capture",
        lambda self, mgr, iface, phy, cfg, path: spawned.append(path),
    )
    bands = {"2g": {"channel": 1, "bandwidth": "HT20"}}
    cases = [
        ("", tmp_path / "captures"),
        ("sub/2026", tmp_path / "sub" / "2026"),
        (str(tmp_path / "abs"), tmp_path / "abs"),
    ]
    for raw, expected in cases:
        spawned.clear()
        res = s.capture_start(raw, bands)
        assert res["save_dir"] == str(expected)
        assert expected.is_dir()
        assert spawned and spawned[0].startswith(str(expected))
        s.captures.clear()  # allow the next round


# ----------------------------------------------------------------------
# Shutdown lifecycle routes (ping / hello / goodbye)
# ----------------------------------------------------------------------


def _swap_guard(client, grace: float = 0.05):
    from threading import Event

    from bpi_vif_manager.webapp.shutdown_guard import ShutdownGuard

    fired = Event()
    guard = ShutdownGuard(fired.set, grace=grace)
    client.app.state.shutdown_guard = guard
    return fired, guard


def _install_blocking_shutdown(client, monkeypatch):
    from threading import Event

    cleanup_started = Event()
    duplicate_cleanup = Event()
    release_cleanup = Event()
    stopped = Event()
    cleanup_calls: list[str] = []
    stop_calls: list[str] = []

    def shutdown_all():
        cleanup_calls.append("cleanup")
        if len(cleanup_calls) == 1:
            cleanup_started.set()
            assert release_cleanup.wait(timeout=2.0)
        else:
            duplicate_cleanup.set()

    def stop_hook():
        stop_calls.append("stop")
        stopped.set()

    monkeypatch.setattr(client.app.state.fleet, "shutdown_all", shutdown_all)
    client.app.state.on_shutdown_hook = stop_hook
    return cleanup_started, duplicate_cleanup, release_cleanup, stopped, cleanup_calls, stop_calls


def test_ping_identity_cancels_pending(monkeypatch, tmp_path):
    from bpi_vif_manager.webapp.single_instance import APP_ID

    client = make_client(monkeypatch, tmp_path)
    # Generous grace so a loaded host has time to deliver the cancel request
    # before the guard fires; the negative wait is longer than the grace.
    fired, guard = _swap_guard(client, grace=0.25)

    body = client.get("/api/ping").json()
    assert body["ok"] is True
    assert body["data"]["app"] == APP_ID

    guard.schedule()
    assert client.get("/api/ping").status_code == 200
    assert not fired.wait(timeout=0.5)


def test_hello_cancels_pending(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    fired, guard = _swap_guard(client, grace=0.25)

    guard.schedule()
    body = client.post("/api/hello").json()
    assert body["ok"] is True
    assert not fired.wait(timeout=0.5)


def test_goodbye_schedules_fire(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    fired, _ = _swap_guard(client)

    body = client.post("/api/goodbye").json()
    assert body["ok"] is True
    assert body["data"] == {"scheduled": True}
    assert fired.wait(timeout=1.0)


def test_goodbye_defers_cleanup_while_simulation_is_active(monkeypatch, tmp_path):
    from threading import Event

    client = make_client(monkeypatch, tmp_path)
    guard = client.app.state.shutdown_guard
    guard._grace = 0.03
    active = [True]
    cleanup_calls: list[str] = []
    stopped = Event()
    monkeypatch.setattr(
        client.app.state.fleet,
        "has_active_or_pending_simulation",
        lambda: active[0],
        raising=False,
    )
    monkeypatch.setattr(
        client.app.state.fleet,
        "shutdown_all",
        lambda: cleanup_calls.append("cleanup"),
    )
    client.app.state.on_shutdown_hook = stopped.set

    assert client.post("/api/goodbye").json()["ok"] is True
    assert not stopped.wait(timeout=0.12)
    assert cleanup_calls == []
    assert guard.stopping is False

    active[0] = False
    assert stopped.wait(timeout=1.0)
    assert cleanup_calls == ["cleanup"]


def test_explicit_shutdown_stops_even_when_simulation_is_active(monkeypatch, tmp_path):
    from threading import Event

    client = make_client(monkeypatch, tmp_path)
    cleanup_calls: list[str] = []
    stopped = Event()
    monkeypatch.setattr(
        client.app.state.fleet,
        "has_active_or_pending_simulation",
        lambda: True,
        raising=False,
    )
    monkeypatch.setattr(
        client.app.state.fleet,
        "shutdown_all",
        lambda: cleanup_calls.append("cleanup"),
    )
    client.app.state.on_shutdown_hook = stopped.set

    assert client.post("/api/shutdown").json()["ok"] is True
    assert stopped.wait(timeout=1.0)
    assert cleanup_calls == ["cleanup"]


def test_shutdown_route_still_stops(monkeypatch, tmp_path):
    from threading import Event

    client = make_client(monkeypatch, tmp_path)
    stopped = Event()
    client.app.state.on_shutdown_hook = stopped.set

    body = client.post("/api/shutdown").json()
    assert body["ok"] is True
    assert body["data"] == {"stopping": False, "cleaned": True}
    assert stopped.wait(timeout=1.0)


def test_shutdown_reports_success_only_after_cleanup_finishes(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    cleanup_started, _duplicate, release, stopped, cleanup_calls, _stop_calls = (
        _install_blocking_shutdown(client, monkeypatch)
    )
    responses = []

    request = threading.Thread(target=lambda: responses.append(client.post("/api/shutdown").json()))
    request.start()
    try:
        assert cleanup_started.wait(timeout=1)
        assert not responses, "shutdown acknowledged cleanup before it finished"
    finally:
        release.set()
        request.join(timeout=2)

    assert responses and responses[0]["ok"] is True
    assert responses[0]["data"]["cleaned"] is True
    assert cleanup_calls == ["cleanup"]
    assert stopped.wait(timeout=1)


def test_shutdown_reports_cleanup_error_and_allows_retry(monkeypatch, tmp_path):
    from threading import Event

    client = make_client(monkeypatch, tmp_path)
    attempts = []
    stopped = Event()

    def shutdown_all():
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise RuntimeError("simulation stop unconfirmed")

    monkeypatch.setattr(client.app.state.fleet, "shutdown_all", shutdown_all)
    client.app.state.on_shutdown_hook = stopped.set

    first = client.post("/api/shutdown").json()
    assert first["ok"] is False
    assert first["error"]["code"] == "cleanup_failed"
    assert "simulation stop unconfirmed" in first["error"]["message"]
    assert not stopped.is_set()

    second = client.post("/api/shutdown").json()
    assert second["ok"] is True
    assert second["data"]["cleaned"] is True
    assert attempts == [1, 2]
    assert stopped.wait(timeout=1)


def test_ping_reports_stopping_once_shutdown_started(monkeypatch, tmp_path):
    """A dying instance must not be handed to a double-click as reusable."""
    from bpi_vif_manager.webapp.single_instance import APP_ID

    client = make_client(monkeypatch, tmp_path)
    _, guard = _swap_guard(client)

    body = client.get("/api/ping").json()
    assert body["data"]["app"] == APP_ID
    assert not body["data"].get("stopping")

    guard.begin_stopping()

    body = client.get("/api/ping").json()
    assert body["data"]["stopping"] is True


def test_shutdown_route_marks_stopping(monkeypatch, tmp_path):
    from threading import Event

    client = make_client(monkeypatch, tmp_path)
    guard = client.app.state.shutdown_guard
    stopped = Event()
    client.app.state.on_shutdown_hook = stopped.set

    body = client.post("/api/shutdown").json()
    assert body["ok"] is True

    deadline = time.time() + 2
    while not guard.stopping and time.time() < deadline:
        time.sleep(0.02)
    assert guard.stopping is True
    assert stopped.wait(timeout=2)


def test_duplicate_shutdown_waits_for_first_cleanup(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    cleanup_started, duplicate_cleanup, release_cleanup, stopped, cleanup_calls, stop_calls = (
        _install_blocking_shutdown(client, monkeypatch)
    )

    responses = []
    first_request = threading.Thread(
        target=lambda: responses.append(client.post("/api/shutdown").json())
    )
    second_request = threading.Thread(
        target=lambda: responses.append(client.post("/api/shutdown").json())
    )
    try:
        first_request.start()
        assert cleanup_started.wait(timeout=1.0)
        second_request.start()
        assert not duplicate_cleanup.wait(timeout=0.1), "second request started another cleanup"
        assert cleanup_calls == ["cleanup"]
        assert len(responses) < 2
    finally:
        release_cleanup.set()
        first_request.join(timeout=2)
        second_request.join(timeout=2)

    assert stopped.wait(timeout=1.0)
    assert cleanup_calls == ["cleanup"]
    assert stop_calls == ["stop"]
    assert len(responses) == 2
    assert all(response["ok"] and response["data"]["cleaned"] for response in responses)


def test_goodbye_and_shutdown_share_one_cleanup(monkeypatch, tmp_path):
    client = make_client(monkeypatch, tmp_path)
    guard = client.app.state.shutdown_guard
    guard._grace = 0.01
    cleanup_started, duplicate_cleanup, release_cleanup, stopped, cleanup_calls, stop_calls = (
        _install_blocking_shutdown(client, monkeypatch)
    )

    responses = []
    try:
        assert client.post("/api/goodbye").json() == {"ok": True, "data": {"scheduled": True}}
        assert cleanup_started.wait(timeout=1.0), "automatic shutdown did not start cleanup"
        explicit_request = threading.Thread(
            target=lambda: responses.append(client.post("/api/shutdown").json())
        )
        explicit_request.start()
        assert not stopped.wait(timeout=0.1), "stop hook ran before the first cleanup finished"
        assert not duplicate_cleanup.is_set()
        assert cleanup_calls == ["cleanup"]
    finally:
        release_cleanup.set()
        if "explicit_request" in locals():
            explicit_request.join(timeout=2)

    assert stopped.wait(timeout=1.0)
    assert cleanup_calls == ["cleanup"]
    assert stop_calls == ["stop"]
    assert responses and responses[0]["data"]["cleaned"] is True

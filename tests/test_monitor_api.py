"""Monitor API, persisted config, sampler wiring and periodic prune tests (Task 5).

The fleet, inventory, monitor SQLite store and sampler are real (all on
``tmp_path``); only the network/device layer is bypassed. HTTP tests drive the
FastAPI app end to end; the launcher test swaps in tmp stores and a fake
uvicorn server so no server is started and no user file is touched.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict

import pytest
from fastapi.testclient import TestClient

from bpi_vif_manager.webapp import app as app_module
from bpi_vif_manager.webapp import i18n, launcher
from bpi_vif_manager.webapp.app import create_app
from bpi_vif_manager.webapp.devices import DeviceStore
from bpi_vif_manager.webapp.events import EventBus
from bpi_vif_manager.webapp.fleet import FleetManager
from bpi_vif_manager.webapp.jobs import JobManager
from bpi_vif_manager.webapp.monitor import SAMPLE_COLUMNS, MonitorSampler, MonitorStore
from bpi_vif_manager.webapp.probes import ProbeTargets

# The API defaults must equal ProbeTargets() exactly: dns is a domain name to
# resolve through the router's default resolver, not a DNS server address.
DEFAULT_TARGETS = {"dut": "", "wan": "223.5.5.5", "dns": "www.baidu.com", "http_url": ""}
DEFAULT_CONFIG = {"interval_s": 5.0, "targets": DEFAULT_TARGETS}


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _config(interval_s: float = 5.0, **targets) -> dict:
    merged = dict(DEFAULT_TARGETS)
    merged.update(targets)
    return {"interval_s": interval_s, "targets": merged}


def _sample(device_id: str, ts: float, **overrides) -> dict:
    row = {
        "ts": ts,
        "device_id": device_id,
        "device_host": "10.0.0.1",
        "device_name": "router-a",
        "client_type": "wireless",
        "index": 0,
        "iface": "phy1-sta0",
        "mac": "02:00:00:00:00:01",
        "state": "online",
        "ip": "10.0.0.2",
    }
    row.update(overrides)
    return row


def _make_device_store(tmp_path) -> DeviceStore:
    return DeviceStore(
        path=tmp_path / "devices.json",
        encrypt=lambda password: "enc:" + password.encode("utf-8").hex(),
        decrypt=lambda cipher: bytes.fromhex(cipher.removeprefix("enc:")).decode("utf-8"),
    )


def _bare_fleet(tmp_path) -> FleetManager:
    """A real fleet with no monitor attached and a probe that never dials out."""
    events = EventBus()
    return FleetManager(
        events, JobManager(events), _make_device_store(tmp_path), probe=lambda host: False
    )


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


class MonitorApi:
    """Bundle handed to tests: test client + attached monitor components."""

    def __init__(
        self,
        client: TestClient,
        fleet: FleetManager,
        monitor_store: MonitorStore,
        sampler: MonitorSampler,
        device_a: str,
        device_b: str,
    ) -> None:
        self.client = client
        self.fleet = fleet
        self.monitor_store = monitor_store
        self.sampler = sampler
        self.device_a = device_a
        self.device_b = device_b


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path, monkeypatch):
    """Never read/write the real ~/.bpi-vif-manager.json from these tests."""
    monkeypatch.setattr(i18n, "config_path", lambda: tmp_path / "bpi-vif-manager.json")


@pytest.fixture
def api(tmp_path) -> MonitorApi:
    fleet = _bare_fleet(tmp_path)
    monitor_store = MonitorStore(tmp_path / "monitor.sqlite")
    sampler = MonitorSampler(fleet, monitor_store)
    fleet.attach_monitor(monitor_store, sampler)
    client = TestClient(create_app(fleet))
    created = client.post("/api/devices", json={"host": "10.0.0.1", "name": "router-a"}).json()
    assert created["ok"] is True, created
    device_a = created["data"]["id"]
    created = client.post("/api/devices", json={"host": "10.0.0.2", "name": "router-b"}).json()
    assert created["ok"] is True, created
    device_b = created["data"]["id"]
    try:
        yield MonitorApi(client, fleet, monitor_store, sampler, device_a, device_b)
    finally:
        sampler.stop()
        monitor_store.close()


# ---------------------------------------------------------------------------
# Config API
# ---------------------------------------------------------------------------


def test_monitor_config_defaults_match_probe_targets(api):
    assert api.fleet.monitor_store is api.monitor_store
    assert api.fleet.sampler is api.sampler

    body = api.client.get("/api/monitor/config").json()
    assert body == {"ok": True, "data": DEFAULT_CONFIG}
    assert DEFAULT_TARGETS == asdict(ProbeTargets())
    assert body["data"]["targets"]["dns"] == "www.baidu.com"
    assert api.sampler.interval_s == 5.0
    assert api.sampler.targets == ProbeTargets()
    # Reading the config must not persist anything.
    assert api.monitor_store.get_meta("monitor_config") == ""


def test_monitor_config_roundtrip(api):
    config = {
        "interval_s": 7.5,
        "targets": {
            "dut": "10.0.0.254",
            "wan": "1.1.1.1",
            "dns": "example.com",
            "http_url": "http://192.168.1.1/health",
        },
    }
    posted = api.client.post("/api/monitor/config", json=config)
    assert posted.json() == {"ok": True, "data": config}
    assert api.client.get("/api/monitor/config").json() == {"ok": True, "data": config}
    # The live sampler attributes are updated in place.
    assert api.sampler.interval_s == 7.5
    assert api.sampler.targets == ProbeTargets(**config["targets"])
    # Persisted as JSON in the MonitorStore meta key "monitor_config".
    stored = api.monitor_store.get_meta("monitor_config")
    assert json.loads(stored) == config


def test_monitor_config_persists_across_restart(api, tmp_path):
    config = {
        "interval_s": 12.5,
        "targets": {
            "dut": "10.0.0.254",
            "wan": "8.8.8.8",
            "dns": "example.org",
            "http_url": "http://203.0.113.10/health",
        },
    }
    assert api.client.post("/api/monitor/config", json=config).json()["ok"] is True

    # A fresh fleet + store + sampler on the same SQLite file (a restart).
    fleet = _bare_fleet(tmp_path)
    store = MonitorStore(tmp_path / "monitor.sqlite")
    sampler = MonitorSampler(fleet, store)
    try:
        fleet.attach_monitor(store, sampler)
        assert sampler.interval_s == 12.5
        assert sampler.targets == ProbeTargets(**config["targets"])
        client = TestClient(create_app(fleet))
        assert client.get("/api/monitor/config").json() == {"ok": True, "data": config}
    finally:
        sampler.stop()
        store.close()


@pytest.mark.parametrize(
    ("interval", "expected"),
    [(0.0, 1.0), (0.5, 1.0), (0.999, 1.0), (-5.0, 1.0), (1.0, 1.0), (2.25, 2.25)],
)
def test_monitor_config_interval_floor_of_one(api, interval, expected):
    body = api.client.post("/api/monitor/config", json=_config(interval)).json()
    assert body == {"ok": True, "data": _config(expected)}
    assert api.client.get("/api/monitor/config").json()["data"] == _config(expected)
    assert api.sampler.interval_s == expected
    persisted = json.loads(api.monitor_store.get_meta("monitor_config"))
    assert persisted["interval_s"] == expected


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_monitor_config_rejects_non_finite_interval(api, literal):
    content = (
        '{"interval_s": '
        + literal
        + ', "targets": {"dut": "", "wan": "223.5.5.5", '
        '"dns": "www.baidu.com", "http_url": ""}}'
    )
    response = api.client.post(
        "/api/monitor/config",
        content=content,
        headers={"content-type": "application/json"},
    )
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "invalid_config"
    assert api.sampler.interval_s == 5.0
    assert api.monitor_store.get_meta("monitor_config") == ""


def test_monitor_config_partial_body_fills_defaults(api):
    body = api.client.post("/api/monitor/config", json={}).json()
    assert body == {"ok": True, "data": DEFAULT_CONFIG}
    body = api.client.post("/api/monitor/config", json={"interval_s": 9}).json()
    assert body == {"ok": True, "data": _config(9.0)}
    body = api.client.post("/api/monitor/config", json={"targets": {"wan": "8.8.8.8"}}).json()
    assert body == {"ok": True, "data": _config(5.0, wan="8.8.8.8")}


def test_attach_monitor_sanitizes_persisted_config(tmp_path):
    fleet = _bare_fleet(tmp_path)
    store = MonitorStore(tmp_path / "monitor.sqlite")
    try:
        # Corrupt JSON is ignored: the sampler keeps its defaults.
        store.set_meta("monitor_config", "{not json")
        sampler = MonitorSampler(fleet, store)
        fleet.attach_monitor(store, sampler)
        assert sampler.interval_s == 5.0
        assert sampler.targets == ProbeTargets()
        assert fleet.monitor_config == DEFAULT_CONFIG

        # A valid blob is clamped/per-field defaulted like the API would.
        store.set_meta(
            "monitor_config",
            json.dumps({"interval_s": 0.25, "targets": {"wan": "8.8.8.8", "dns": 7}}),
        )
        sampler2 = MonitorSampler(fleet, store)
        fleet.attach_monitor(store, sampler2)
        assert sampler2.interval_s == 1.0
        assert sampler2.targets == ProbeTargets(wan="8.8.8.8")
        assert fleet.monitor_config == _config(1.0, wan="8.8.8.8")
    finally:
        store.close()


def test_monitor_routes_handle_missing_monitor(tmp_path):
    fleet = _bare_fleet(tmp_path)
    assert fleet.monitor_store is None
    assert fleet.sampler is None
    client = TestClient(create_app(fleet))

    # Config defaults are static contract and never need a store.
    assert client.get("/api/monitor/config").json() == {"ok": True, "data": DEFAULT_CONFIG}

    samples = client.get("/api/monitor/samples?devices=anything").json()
    assert samples["ok"] is False
    assert samples["error"]["code"] == "monitor_unavailable"

    posted = client.post("/api/monitor/config", json=DEFAULT_CONFIG).json()
    assert posted["ok"] is False
    assert posted["error"]["code"] == "monitor_unavailable"


# ---------------------------------------------------------------------------
# Samples API
# ---------------------------------------------------------------------------


def test_monitor_samples_endpoint_returns_inserted_rows(api):
    t0 = 1_700_000_000.0
    api.monitor_store.insert(
        [
            _sample(
                api.device_a,
                t0,
                ping_wan_rtt=12.5,
                ping_wan_loss=0.0,
                dns_ok=True,
                dns_ms=8.0,
                rx_bytes=1000,
                tx_bytes=2000,
            ),
            _sample(
                api.device_a,
                t0 + 5.0,
                client_type="wired",
                index=1,
                iface="wcl1",
                mac="02:00:00:00:00:02",
                ip="10.0.0.3",
                ping_wan_loss=1.0,
            ),
            _sample(api.device_b, t0, device_host="10.0.0.2", device_name="router-b"),
        ]
    )
    query = (
        f"/api/monitor/samples?devices={api.device_a}"
        f"&from={t0 - 10}&to={t0 + 100}&bucket=5"
    )
    body = api.client.get(query).json()
    assert set(body) == {"ok", "data"} and body["ok"] is True
    rows = body["data"]
    assert [row["ts"] for row in rows] == [t0, t0 + 5.0]
    assert all(row["device_id"] == api.device_a for row in rows)
    assert set(rows[0]) == set(SAMPLE_COLUMNS)
    assert rows[0]["ping_wan_rtt"] == 12.5
    assert rows[0]["ping_wan_loss"] == 0.0
    assert rows[0]["dns_ok"] is True and rows[0]["dns_ms"] == 8.0
    assert rows[0]["rx_bytes"] == 1000 and rows[0]["tx_bytes"] == 2000
    assert rows[1]["client_type"] == "wired" and rows[1]["iface"] == "wcl1"
    assert rows[1]["ping_wan_loss"] == 1.0
    assert rows[1]["dns_ok"] is None

    # Comma-separated device ids are accepted: both devices come back.
    both = api.client.get(
        f"/api/monitor/samples?devices={api.device_a},{api.device_b}"
        f"&from={t0 - 10}&to={t0 + 100}&bucket=5"
    ).json()
    assert both["ok"] is True
    assert {(row["device_id"], row["ts"]) for row in both["data"]} == {
        (api.device_a, t0),
        (api.device_a, t0 + 5.0),
        (api.device_b, t0),
    }


def test_monitor_samples_unknown_device_ignored(api, monkeypatch):
    t0 = 1_700_000_100.0
    api.monitor_store.insert([_sample(api.device_a, t0)])
    calls: list[tuple] = []
    real_query = api.monitor_store.query

    def spy(device_ids, start, end, bucket_s=5.0, *, limit=None):
        calls.append((list(device_ids), start, end, bucket_s, limit))
        return real_query(device_ids, start, end, bucket_s, limit=limit)

    monkeypatch.setattr(api.monitor_store, "query", spy)
    body = api.client.get(
        f"/api/monitor/samples?devices={api.device_a},ghost,{api.device_a}"
        f"&from={t0 - 10}&to={t0 + 10}&bucket=5"
    ).json()
    assert body["ok"] is True
    assert [row["device_id"] for row in body["data"]] == [api.device_a]
    # Unknown/duplicate ids are dropped before the bounded store query: only
    # known ids, with explicit from/to/bucket, ever reach SQLite.
    assert calls == [
        ([api.device_a], t0 - 10.0, t0 + 10.0, 5.0, app_module.MONITOR_SAMPLES_MAX_ROWS)
    ]

    # Unknown-only or empty `devices` never queries everything.
    calls.clear()
    for devices in ("ghost", ",,", ""):
        body = api.client.get(
            f"/api/monitor/samples?devices={devices}&from={t0 - 10}&to={t0 + 10}&bucket=5"
        ).json()
        assert body == {"ok": True, "data": []}
    body = api.client.get("/api/monitor/samples").json()
    assert body == {"ok": True, "data": []}
    assert calls == []


def test_monitor_samples_defaults_to_last_300_seconds(api):
    now = time.time()
    old_ts = now - 1000.0
    recent_ts = now - 120.0
    api.monitor_store.insert(
        [
            _sample(api.device_a, old_ts, index=0),
            _sample(
                api.device_a,
                recent_ts,
                index=1,
                iface="phy1-sta1",
                mac="02:00:00:00:00:09",
            ),
        ]
    )
    body = api.client.get(f"/api/monitor/samples?devices={api.device_a}").json()
    assert body["ok"] is True
    rows = body["data"]
    assert [row["index"] for row in rows] == [1]
    # bucket defaults to 5 s: the raw row is returned unchanged (not rolled up).
    assert rows[0]["ts"] == pytest.approx(recent_ts, abs=1e-6)

    # Explicit from/to reaches rows outside the default recent window.
    wider = api.client.get(
        f"/api/monitor/samples?devices={api.device_a}&from={now - 2000}&to={now}"
    ).json()
    assert wider["ok"] is True
    assert [row["ts"] for row in wider["data"]] == pytest.approx(
        [old_ts, recent_ts], abs=1e-6
    )


@pytest.mark.parametrize(
    "query",
    [
        "from=inf",
        "from=-inf",
        "from=nan",
        "from=1e309",
        "to=inf",
        "to=nan",
        "bucket=inf",
        "bucket=nan",
        "bucket=1e309",
    ],
)
def test_monitor_samples_rejects_non_finite_from_to_bucket(api, query):
    """M12: non-finite from/to/bucket is an invalid_query, never reaches SQLite."""
    calls: list[tuple] = []
    real_query = api.monitor_store.query

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real_query(*args, **kwargs)

    api.monitor_store.query = spy  # type: ignore[method-assign]
    body = api.client.get(
        f"/api/monitor/samples?devices={api.device_a}&{query}"
    ).json()
    assert body == {
        "ok": False,
        "error": {
            "message": "from, to and bucket must be finite numbers",
            "code": "invalid_query",
        },
    }
    assert calls == []


def test_monitor_samples_caps_oversized_results(api, monkeypatch):
    """The samples API keeps only the most recent N rows (bounded response)."""
    monkeypatch.setattr(app_module, "MONITOR_SAMPLES_MAX_ROWS", 5)
    t0 = time.time() - 100.0
    api.monitor_store.insert(
        [
            _sample(api.device_a, t0 + i * 5.0, index=i, iface=f"phy1-sta{i}")
            for i in range(12)
        ]
    )
    base = (
        f"/api/monitor/samples?devices={api.device_a}"
        f"&from={t0 - 60.0}&to={t0 + 200.0}&bucket=5"
    )

    body = api.client.get(base).json()
    assert body["ok"] is True
    rows = body["data"]
    assert len(rows) == 5
    # Most recent rows are kept, returned in ascending time order.
    assert [row["index"] for row in rows] == [7, 8, 9, 10, 11]
    assert [row["ts"] for row in rows] == pytest.approx(
        [t0 + i * 5.0 for i in (7, 8, 9, 10, 11)]
    )

    # An explicit limit may ask for fewer...
    smaller = api.client.get(f"{base}&limit=3").json()
    assert smaller["ok"] is True
    assert [row["index"] for row in smaller["data"]] == [9, 10, 11]
    # ...but can never exceed the server cap.
    oversized = api.client.get(f"{base}&limit=9999").json()
    assert oversized["ok"] is True
    assert len(oversized["data"]) == 5


# ---------------------------------------------------------------------------
# Running sampler: config application, pruning, shutdown
# ---------------------------------------------------------------------------


class _RecordingSampler(MonitorSampler):
    """Sampler whose rounds are counted instead of probing real sessions."""

    def __init__(self, fleet, store):
        super().__init__(fleet, store)
        self.rounds = 0

    def sample_once(self, now=None):
        self.rounds += 1
        return []


def test_monitor_config_wakes_running_sampler(api):
    sampler = _RecordingSampler(api.fleet, api.monitor_store)
    api.fleet.attach_monitor(api.monitor_store, sampler)
    sampler.start()
    try:
        assert _wait_for(lambda: sampler.rounds >= 1)
        config = _config(60.0, dut="10.0.0.254", wan="8.8.8.8", dns="example.com")
        body = api.client.post("/api/monitor/config", json=config).json()
        assert body == {"ok": True, "data": config}
        # The new 60 s interval must not wait for the old 5 s sleep to elapse:
        # applying the config wakes the sampler loop so it takes effect now.
        assert _wait_for(lambda: sampler.rounds >= 2, timeout=1.5)
        assert sampler.interval_s == 60.0
        assert sampler.targets == ProbeTargets(**config["targets"])
    finally:
        sampler.stop()
        sampler.join(timeout=2.0)


def test_sampler_survives_absurd_interval(api):
    """Any finite interval is accepted, but Event.wait() overflows past the platform limit."""
    sampler = _RecordingSampler(api.fleet, api.monitor_store)
    sampler.interval_s = 1e300
    sampler.start()
    try:
        assert _wait_for(lambda: sampler.rounds >= 1)
        time.sleep(0.05)
        assert sampler.is_alive(), "a huge finite interval crashed the sampler loop"
    finally:
        sampler.stop()
        sampler.join(timeout=2.0)
    assert not sampler.is_alive()


def test_sampler_prunes_at_startup_then_at_most_hourly(api, monkeypatch):
    calls: list[float | None] = []

    def fake_prune(now=None):
        calls.append(now)
        return {"raw_deleted": 0}

    monkeypatch.setattr(api.monitor_store, "prune", fake_prune)
    sampler = MonitorSampler(api.fleet, api.monitor_store)
    assert sampler.prune_interval_s == 3600.0

    # The first call is the startup prune; the next one is only due after an hour.
    assert sampler.maybe_prune(now=1000.0) is True
    assert sampler.maybe_prune(now=1000.0) is False
    assert sampler.maybe_prune(now=4599.999) is False
    assert sampler.maybe_prune(now=4600.0) is True
    assert calls == [None, None]

    sampler.prune_interval_s = 60.0
    assert sampler.maybe_prune(now=4601.0) is False
    assert sampler.maybe_prune(now=4660.0) is True
    assert len(calls) == 3


def test_prune_failure_is_swallowed_and_waits_full_interval(api, monkeypatch):
    calls: list[int] = []

    def failing_prune():
        calls.append(1)
        raise RuntimeError("database is locked")

    monkeypatch.setattr(api.monitor_store, "prune", failing_prune)
    sampler = MonitorSampler(api.fleet, api.monitor_store)

    # A prune failure must not escape (the run loop keeps sampling) and must not
    # trigger a retry on every 5 s tick.
    assert sampler.maybe_prune(now=100.0) is True
    assert sampler.maybe_prune(now=200.0) is False
    assert len(calls) == 1
    assert sampler.maybe_prune(now=3700.0) is True
    assert len(calls) == 2


def test_sampler_run_loop_prunes_periodically(api, monkeypatch):
    calls: list[float] = []
    real_prune = api.monitor_store.prune

    def counting_prune(now=None):
        calls.append(time.monotonic())
        return real_prune(now)

    monkeypatch.setattr(api.monitor_store, "prune", counting_prune)
    sampler = MonitorSampler(api.fleet, api.monitor_store, interval_s=0.01)
    sampler.prune_interval_s = 0.03
    sampler.start()
    try:
        assert _wait_for(lambda: len(calls) >= 2), "sampler never re-pruned while running"
    finally:
        sampler.stop()
        sampler.join(timeout=2.0)
    assert not sampler.is_alive()


def test_shutdown_endpoint_stops_sampler(api):
    api.sampler.start()
    try:
        assert _wait_for(api.sampler.is_alive, timeout=2.0)
        body = api.client.post("/api/shutdown").json()
        assert body == {"ok": True, "data": {"stopping": False, "cleaned": True}}
        assert _wait_for(lambda: not api.sampler.is_alive(), timeout=3.0)
        assert _wait_for(
            lambda: api.client.get("/api/ping").json()["data"]["stopping"] is True
        )
    finally:
        api.sampler.stop()
        api.sampler.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Launcher wiring
# ---------------------------------------------------------------------------


def test_launcher_wires_monitor_and_stops_sampler_on_exit(monkeypatch, tmp_path):
    persisted = _config(
        30.0,
        dut="10.0.0.254",
        wan="8.8.8.8",
        dns="example.com",
        http_url="http://example.com/health",
    )
    seed = MonitorStore(tmp_path / "monitor.sqlite")
    seed.set_meta("monitor_config", json.dumps(persisted))
    seed.close()

    created: list[MonitorSampler] = []
    starts: list[MonitorSampler] = []
    stops: list[MonitorSampler] = []
    alive_at_server_start: list[bool] = []

    class RecordingSampler(MonitorSampler):
        def __init__(self, fleet, store):
            super().__init__(fleet, store)
            created.append(self)

        def start(self):
            starts.append(self)
            super().start()

        def stop(self):
            stops.append(self)
            super().stop()

    def _tmp_device_store():
        return _make_device_store(tmp_path)

    def _tmp_fleet(events, jobs, store):
        return FleetManager(events, jobs, store, probe=lambda host: False)

    class FakeServer:
        def __init__(self, config):
            fleet = config.app.state.fleet
            alive_at_server_start.append(bool(fleet.sampler and fleet.sampler.is_alive()))

        def run(self):
            pass

    monkeypatch.setattr(launcher, "DeviceStore", _tmp_device_store)
    monkeypatch.setattr(launcher, "FleetManager", _tmp_fleet)
    monkeypatch.setattr(launcher, "MonitorStore", lambda: MonitorStore(tmp_path / "monitor.sqlite"))
    monkeypatch.setattr(launcher, "MonitorSampler", RecordingSampler)
    monkeypatch.setattr(launcher, "find_running_instance", lambda host: None)
    monkeypatch.setattr(launcher.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(launcher, "find_free_port", lambda host, start, tries=20: start)
    monkeypatch.setattr(launcher, "_ensure_logging", lambda: None)

    assert launcher.main(["--no-browser"]) is None

    assert len(created) == 1
    sampler = created[0]
    fleet = sampler.fleet
    assert fleet.monitor_store is sampler.store
    assert fleet.monitor_store is not None
    assert fleet.monitor_store.path == tmp_path / "monitor.sqlite"
    assert fleet.sampler is sampler
    assert starts == [sampler]
    # The sampler is already running when uvicorn.Server is constructed.
    assert alive_at_server_start == [True]
    # attach_monitor() applied the persisted config to the sampler.
    assert sampler.interval_s == 30.0
    assert sampler.targets == ProbeTargets(**persisted["targets"])
    # The launcher's exit cleanup stopped the sampler.
    assert stops, "sampler.stop() was never called on launcher shutdown"
    assert _wait_for(lambda: not sampler.is_alive(), timeout=2.0)

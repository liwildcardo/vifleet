"""FastAPI application: fleet/global REST routes, SSE event stream, static UI.

Per-device operations live in :mod:`bpi_vif_manager.webapp.device_api` and are
mounted under ``/api/devices/{device_id}``; this module keeps the fleet-level
and global routes. Every response is enveloped as ``{"ok": true, "data": ...}``
or ``{"ok": false, "error": {"message": ..., "code": ...}}``. Long operations
return ``{"job_id": ...}`` and report through ``/api/events``.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
import webbrowser
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from bpi_vif_manager.webapp import exporter, i18n, localfs, monitor
from bpi_vif_manager.webapp.device_api import build_device_router, err, ok
from bpi_vif_manager.webapp.devices import DeviceRecord
from bpi_vif_manager.webapp.fleet import (
    DEFAULT_MONITOR_INTERVAL_S,
    DeviceNotFound,
    FleetManager,
)
from bpi_vif_manager.webapp.localfs import open_local_report
from bpi_vif_manager.webapp.monitor_report import ReportRequest, write_monitor_report
from bpi_vif_manager.webapp.probes import ProbeTargets
from bpi_vif_manager.webapp.session import SessionError
from bpi_vif_manager.webapp.shutdown_guard import ShutdownGuard
from bpi_vif_manager.webapp.single_instance import APP_ID

MONITOR_DEFAULT_WINDOW_S = 300.0
MONITOR_DEFAULT_BUCKET_S = 5.0
# Upper bound for one ``GET /api/monitor/samples`` response (most recent rows
# kept). Sized to hold the design point's 30-minute raw window (10 devices ×
# 20 clients × 30 min / 5 s = 72,000 rows) with headroom, while a multi-day
# raw query can never materialise tens of millions of rows.
MONITOR_SAMPLES_MAX_ROWS = 100_000

# ---------------------------------------------------------------------------
# Request bodies (fleet-level routes)
# ---------------------------------------------------------------------------


class LanguageBody(BaseModel):
    lang: str


class ScopeBody(BaseModel):
    ids: list[str]


class DeviceCreateBody(BaseModel):
    host: str
    username: str = "root"
    password: str = ""
    name: str = ""


class DeviceUpdateBody(BaseModel):
    host: str | None = None
    username: str | None = None
    password: str | None = None
    name: str | None = None


class DeviceTestBody(BaseModel):
    host: str
    username: str = "root"
    password: str = ""


_PROBE_TARGET_DEFAULTS = ProbeTargets()


class MonitorTargetsBody(BaseModel):
    """Probe targets; defaults mirror probes.ProbeTargets() exactly.

    ``dns`` is a domain name resolved through the router's default resolver,
    not a DNS server address.
    """

    dut: str = _PROBE_TARGET_DEFAULTS.dut
    wan: str = _PROBE_TARGET_DEFAULTS.wan
    dns: str = _PROBE_TARGET_DEFAULTS.dns
    http_url: str = _PROBE_TARGET_DEFAULTS.http_url


class MonitorConfigBody(BaseModel):
    interval_s: float = DEFAULT_MONITOR_INTERVAL_S
    targets: MonitorTargetsBody = Field(default_factory=MonitorTargetsBody)


class FleetExportBody(BaseModel):
    """Body of ``POST /api/fleet/export``: one scope-wide CSV export."""

    kind: str
    from_: float = Field(alias="from")
    to: float
    client_type: str = "all"


class FleetScopedActionBody(BaseModel):
    device_ids: list[str] | None = None


class FleetMonitorReportBody(FleetScopedActionBody):
    """Body of ``POST /api/fleet/monitor-report`` (optional lifetime range)."""

    client_type: str = "all"
    from_: float | None = Field(default=None, alias="from")
    to: float | None = None


class FleetMonitorReportOpenBody(BaseModel):
    """Body of ``POST /api/fleet/monitor-report/open``."""

    path: str


class FleetSimStartBody(FleetScopedActionBody):
    """Body of ``POST /api/fleet/sim/start``: fan out one simulation start."""

    client_type: Literal["wired", "wireless"] = "wired"
    url: str = ""
    urls: list[str] = Field(default_factory=list)
    rate_limit_mbps: float = Field(default=1.0, ge=0.1)
    indices: list[int] | Literal["all"] = "all"


class FleetSimStopBody(FleetScopedActionBody):
    """Body of ``POST /api/fleet/sim/stop``: one client type across the scope."""

    client_type: Literal["wired", "wireless"] = "wired"


# ---------------------------------------------------------------------------
# Inventory views
# ---------------------------------------------------------------------------


def _device_view(fleet: FleetManager, rec: DeviceRecord) -> dict:
    """Device row returned by the inventory routes (never includes the password).

    ``online`` is read from the fleet's probe cache (kept warm by the launcher),
    so listing devices never blocks on a socket.
    """
    return {
        "id": rec.id,
        "host": rec.host,
        "username": rec.username,
        "name": rec.name,
        "online": fleet.online_cached(rec.id),
    }


def _iter_export_rows(
    store: Any,
    device_ids: list[str],
    start: float,
    end: float,
    client_type: str,
    *,
    now: float | None = None,
) -> Iterator[dict]:
    """Yield export rows oldest-first across the raw/rollup retention split.

    Raw 5 s samples only exist for the last ``RAW_RETENTION_S`` (7 days); older
    data lives in the 60 s ``samples_1m`` rollup up to 30 days. The recent part
    is read raw to keep full 5 s resolution; older data is read from the
    rollup. The split is aligned to whole minute buckets: the bucket containing
    the retention floor is emitted from the rollup (it aggregates the whole
    minute) and the raw part starts at the NEXT minute boundary, so no minute
    is counted twice (even when the floor falls mid-minute).

    Every yielded row is tagged with ``_bucket_s`` (60 for rollup rows, 5 for
    raw rows) so the summary accumulator can weight them by elapsed time. The
    CSV writer ignores the extra key.
    """
    current = time.time() if now is None else float(now)
    raw_floor = current - monitor.RAW_RETENTION_S
    filter_type = None if client_type == "all" else client_type
    if start < raw_floor:
        # Older part: 1-minute rollup through the bucket containing the floor.
        # If the range starts inside that boundary bucket, include the bucket
        # (rollup granularity) rather than dropping its pre-start rows.
        boundary = math.floor(raw_floor / monitor.ROLLUP_BUCKET_S) * monitor.ROLLUP_BUCKET_S
        # Rollup rows are stamped with their bucket start: floor a non-aligned
        # start to its bucket so the first partial minute is not dropped.
        start_bucket = math.floor(start / monitor.ROLLUP_BUCKET_S) * monitor.ROLLUP_BUCKET_S
        rollup_start = min(start_bucket, boundary)
        rollup_end = min(end, boundary)
        if rollup_start <= rollup_end:
            for row in store.iter_query(
                device_ids,
                rollup_start,
                rollup_end,
                bucket_s=monitor.ROLLUP_BUCKET_S,
                client_type=filter_type,
                chunk_size=monitor.EXPORT_CHUNK_SIZE,
            ):
                yield {**row, "_bucket_s": monitor.ROLLUP_BUCKET_S}
        # Recent part starts at the next minute boundary (the boundary bucket
        # already covers its raw rows).
        raw_start = max(start, boundary + monitor.ROLLUP_BUCKET_S)
    else:
        raw_start = start
    # Recent part: raw 5 s samples for full resolution.
    if raw_start <= end:
        for row in store.iter_query(
            device_ids,
            raw_start,
            end,
            bucket_s=monitor.DEFAULT_BUCKET_S,
            client_type=filter_type,
            chunk_size=monitor.EXPORT_CHUNK_SIZE,
        ):
            yield {**row, "_bucket_s": monitor.DEFAULT_BUCKET_S}


def _history_events(
    events: list[dict], scope: set[str], start: float, end: float
) -> Iterator[dict]:
    """In-memory log-history fallback for a fleet without a monitor store."""
    for event in events:
        if event.get("type") != "log" or event.get("device_id") not in scope:
            continue
        try:
            ts = float(event.get("ts"))
        except (TypeError, ValueError):
            continue
        if start <= ts <= end:
            yield event


def _export_samples(
    fleet: FleetManager,
    store: Any,
    device_ids: list[str],
    start: float,
    end: float,
    client_type: str,
) -> dict:
    """Stream the sample CSV and accumulate the summary CSV for one export.

    Rows are pulled in bounded chunks from SQLite and written straight to the
    file; the per-client summary is folded in the same pass. Nothing keeps the
    whole result set or the whole CSV string in memory.
    """
    # Export-time name snapshot: device_id stays the stable key, while the
    # device_name column shows the device's CURRENT name rather than the name
    # that was stored with the sample when it was recorded. Look each name up
    # once per export so all rows of a device agree.
    names: dict[str, str] = {}
    for device_id in device_ids:
        try:
            names[device_id] = fleet.get(device_id).name
        except DeviceNotFound:
            continue  # removed since the request snapshot: keep the stored name
    summary = exporter.SummaryAccumulator()
    path, handle = exporter.open_export_file("samples")
    try:
        with handle:
            writer = exporter.SampleCsvWriter(handle)
            for row in _iter_export_rows(store, device_ids, start, end, client_type):
                item = dict(row)
                stored_name = item.get("device_name", "")
                item["device_name"] = names.get(str(item.get("device_id", "")), stored_name)
                writer.write(item)
                summary.add(item)
            rows_written = writer.rows
        summary_path = exporter.export_summary(path, summary.csv())
    except Exception:
        # A failed write OR summary must not leave a truncated detail CSV that
        # looks complete.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {"path": str(path), "rows": rows_written, "summary_path": str(summary_path)}


def _export_events(
    fleet: FleetManager,
    device_ids: list[str],
    start: float,
    end: float,
) -> dict:
    """Stream persisted log events for the export scope + range to CSV.

    Events are read from the monitor SQLite ``events`` table (survives
    restarts and is not bounded by the 500-entry in-memory SSE ring). Only a
    fleet without a monitor store falls back to the live history ring.
    """
    store = fleet.monitor_store
    path, handle = exporter.open_export_file("events")
    try:
        with handle:
            writer = exporter.EventCsvWriter(handle)
            if store is not None:
                for event in store.iter_events(
                    device_ids, start, end, chunk_size=monitor.EXPORT_CHUNK_SIZE
                ):
                    writer.write(event)
            else:
                for event in _history_events(fleet.events.history(), set(device_ids), start, end):
                    writer.write(event)
            rows_written = writer.rows
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {"path": str(path), "rows": rows_written, "summary_path": None}


def _default_monitor_report_range(
    store: Any,
    device_ids: list[str],
    client_type: str,
    earliest: float,
    accepted_at: float,
) -> tuple[float, float] | None:
    """Validate store access and return the full available lifetime window.

    Mount intervals are applied per mount while rendering. Keeping the request
    window at the available-history boundary preserves legacy and unassigned
    evidence even when a current mount exists.
    """
    if not device_ids:
        return earliest, accepted_at
    try:
        with store.report_snapshot() as conn:
            conn.execute("SELECT mount_id FROM client_mounts LIMIT 1").fetchone()
    except Exception:
        return None
    return earliest, accepted_at


def create_app(fleet: FleetManager) -> FastAPI:
    app = FastAPI(title="VIFLEET", docs_url=None, redoc_url=None)
    app.state.fleet = fleet
    app.state.on_shutdown_hook = None  # set by the launcher to stop uvicorn

    def guarded(fn, *args, **kwargs):
        """Run a fleet call, mapping expected failures to the error envelope."""
        try:
            return ok(fn(*args, **kwargs))
        except DeviceNotFound as e:
            return err(str(e), code="not_found")
        except SessionError as e:
            return err(str(e))
        except Exception as e:  # noqa: BLE001
            return err(str(e) or e.__class__.__name__)

    # ------------------------------------------------------------------
    # Fleet state, scope & language
    # ------------------------------------------------------------------

    @app.get("/api/fleet/state")
    def fleet_state() -> JSONResponse:
        return guarded(fleet.state_snapshot)

    @app.post("/api/fleet/scope")
    def fleet_scope(body: ScopeBody) -> JSONResponse:
        return guarded(fleet.set_scope, body.ids)

    @app.post("/api/language")
    def language(body: LanguageBody) -> JSONResponse:
        fleet.set_language(body.lang)
        return ok({"language": fleet.language})

    @app.get("/api/jobs/{job_id}")
    def job_status(job_id: str) -> JSONResponse:
        job = fleet.jobs.get(job_id)
        if job is None:
            return err("unknown job", code="not_found")
        return ok(job.snapshot())

    # ------------------------------------------------------------------
    # Device inventory
    # ------------------------------------------------------------------

    def _list_devices() -> list[dict]:
        return [_device_view(fleet, rec) for rec in fleet.records()]

    def _add_device(body: DeviceCreateBody) -> dict:
        rec = fleet.add_device(
            host=body.host.strip(),
            username=body.username.strip(),
            password=body.password,
            name=body.name,
        )
        return _device_view(fleet, rec)

    def _update_device(device_id: str, changes: dict[str, Any]) -> dict:
        rec = fleet.update_device(device_id, **changes)
        return _device_view(fleet, rec)

    def _remove_device(device_id: str) -> dict:
        return {"job_id": fleet.remove_device(device_id).id}

    def _test_device(body: DeviceTestBody) -> dict:
        job = fleet.test_connection(body.host.strip(), body.username.strip(), body.password)
        return {"job_id": job.id}

    @app.get("/api/devices")
    def list_devices() -> JSONResponse:
        return guarded(_list_devices)

    @app.post("/api/devices")
    def create_device(body: DeviceCreateBody) -> JSONResponse:
        return guarded(_add_device, body)

    @app.post("/api/devices/test")
    def test_device(body: DeviceTestBody) -> JSONResponse:
        return guarded(_test_device, body)

    @app.patch("/api/devices/{device_id}")
    def update_device(device_id: str, body: DeviceUpdateBody) -> JSONResponse:
        changes = body.model_dump(exclude_unset=True)
        # Keep the old connect form's trimming for the stored credentials too.
        for key in ("host", "username"):
            if changes.get(key) is not None:
                changes[key] = changes[key].strip()
        return guarded(_update_device, device_id, changes)

    @app.delete("/api/devices/{device_id}")
    def delete_device(device_id: str) -> JSONResponse:
        return guarded(_remove_device, device_id)

    # ------------------------------------------------------------------
    # Per-device operations (mounted under /api/devices/{device_id})
    # ------------------------------------------------------------------

    app.include_router(build_device_router(fleet))

    # ------------------------------------------------------------------
    # Scope action: fleet-wide simulation fan-out (bounded at four devices)
    # ------------------------------------------------------------------

    @app.post("/api/fleet/sim/start")
    def fleet_sim_start(body: FleetSimStartBody) -> JSONResponse:
        if not body.urls and not body.url.strip():
            return err(i18n.tr("sim_url_required", fleet.language), code="sim_url_required")

        # Fanout snapshots the explicit selection (or the legacy shared scope) before queuing.
        def _start() -> dict:
            job = fleet.fanout(
                "fleet_sim_start",
                lambda s: {
                    **s.simulation_start(
                        body.client_type,
                        body.url,
                        body.rate_limit_mbps,
                        body.indices,
                        urls=body.urls,
                    ),
                    "started_at": time.time(),
                },
                device_ids=body.device_ids,
            )
            return {"job_id": job.id}

        return guarded(_start)

    @app.post("/api/fleet/sim/stop")
    def fleet_sim_stop(body: FleetSimStopBody) -> JSONResponse:
        def _stop() -> dict:
            job = fleet.fanout(
                "fleet_sim_stop",
                lambda s: s.simulation_stop(body.client_type),
                device_ids=body.device_ids,
            )
            return {"job_id": job.id}

        return guarded(_stop)

    # ------------------------------------------------------------------
    # Fleet-level monitor: config + historical samples
    # ------------------------------------------------------------------

    def _monitor_unavailable() -> JSONResponse:
        return err("monitor is not available", code="monitor_unavailable")

    @app.get("/api/monitor/config")
    def get_monitor_config() -> JSONResponse:
        return guarded(lambda: fleet.monitor_config)

    @app.post("/api/monitor/config")
    def post_monitor_config(body: MonitorConfigBody) -> JSONResponse:
        if fleet.monitor_store is None or fleet.sampler is None:
            return _monitor_unavailable()
        if not math.isfinite(body.interval_s):
            return err("interval_s must be a finite number", code="invalid_config")
        targets = ProbeTargets(
            dut=body.targets.dut.strip(),
            wan=body.targets.wan.strip(),
            dns=body.targets.dns.strip(),
            http_url=body.targets.http_url.strip(),
        )
        # fleet clamps interval_s to >= 1 s, persists it and applies it live.
        return guarded(fleet.set_monitor_config, body.interval_s, targets)

    @app.get("/api/monitor/samples")
    def monitor_samples(
        devices: str = "",
        from_: float | None = Query(default=None, alias="from"),
        to: float | None = None,
        bucket: float = MONITOR_DEFAULT_BUCKET_S,
        limit: int | None = None,
    ) -> JSONResponse:
        store = fleet.monitor_store
        if store is None:
            return _monitor_unavailable()
        known_ids = {rec.id for rec in fleet.records()}
        requested: list[str] = []
        for raw in devices.split(","):
            device_id = raw.strip()
            if device_id and device_id in known_ids and device_id not in requested:
                requested.append(device_id)
        if not requested:
            # Never fall back to "all devices": an explicit, known device list
            # is required so one request can never read every sample point.
            return ok([])
        now = time.time()
        start = now - MONITOR_DEFAULT_WINDOW_S if from_ is None else from_
        end = now if to is None else to
        if not (math.isfinite(start) and math.isfinite(end) and math.isfinite(bucket)):
            return err("from, to and bucket must be finite numbers", code="invalid_query")
        # Bound the response: keep at most MONITOR_SAMPLES_MAX_ROWS most-recent
        # rows (the store orders/limits in SQL, so huge ranges are never
        # materialised). An explicit `limit` may ask for fewer, never more.
        cap = MONITOR_SAMPLES_MAX_ROWS
        effective_limit = cap if limit is None else max(1, min(int(limit), cap))
        try:
            rows = store.query(requested, start, end, bucket, limit=effective_limit)
        except Exception as e:  # noqa: BLE001
            return err(str(e) or e.__class__.__name__)
        return ok(rows)

    # ------------------------------------------------------------------
    # Unified export (scope action): samples CSV + summary CSV, events CSV
    # ------------------------------------------------------------------

    @app.post("/api/fleet/export")
    def fleet_export(body: FleetExportBody) -> JSONResponse:
        if body.kind not in ("samples", "events"):
            return err("kind must be 'samples' or 'events'", code="invalid_export")
        if body.client_type not in ("all", "wired", "wireless"):
            return err("client_type must be 'all', 'wired' or 'wireless'", code="invalid_export")
        start = float(body.from_)
        end = float(body.to)
        if not (math.isfinite(start) and math.isfinite(end)):
            return err("from and to must be finite numbers", code="invalid_export")
        if start > end:
            return err("from must not be greater than to", code="invalid_export")
        # Scope is snapshotted once, while handling the request: a later scope
        # change must not alter an export whose job was already accepted.
        device_ids = fleet.scope()
        kind = body.kind
        client_type = body.client_type
        store = fleet.monitor_store
        if kind == "samples" and store is None:
            return _monitor_unavailable()

        def _submit_export() -> dict:
            if kind == "samples":
                job = fleet.jobs.submit(
                    "export",
                    lambda _job: _export_samples(fleet, store, device_ids, start, end, client_type),
                )
            else:
                job = fleet.jobs.submit(
                    "export",
                    lambda _job: _export_events(fleet, device_ids, start, end),
                )
            return {"job_id": job.id}

        return guarded(_submit_export)

    @app.post("/api/fleet/monitor-report")
    def fleet_monitor_report(body: FleetMonitorReportBody) -> JSONResponse:
        store = fleet.monitor_store
        if store is None:
            return _monitor_unavailable()
        if body.client_type not in ("all", "wired", "wireless"):
            return err(
                "client_type must be 'all', 'wired' or 'wireless'",
                code="invalid_report_request",
            )
        if (body.from_ is None) != (body.to is None):
            return err("from and to must be provided together", code="invalid_report_range")
        if body.from_ is not None and body.to is not None:
            if not (math.isfinite(float(body.from_)) and math.isfinite(float(body.to))):
                return err("from and to must be finite numbers", code="invalid_report_range")
            if float(body.from_) >= float(body.to):
                return err("from must be earlier than to", code="invalid_report_range")
        if body.device_ids is None:
            device_ids = fleet.scope()
        else:
            device_ids = list(dict.fromkeys(body.device_ids))
            try:
                for device_id in device_ids:
                    fleet.get(device_id)
            except DeviceNotFound as error:
                return err(str(error), code="not_found")
        if not device_ids:
            return err("no devices are in scope", code="empty_report_scope")

        # Everything below is fixed at acceptance, not when the worker starts.
        accepted_at = time.time()
        earliest = accepted_at - monitor.ROLLUP_RETENTION_S
        if body.from_ is None or body.to is None:
            default_range = _default_monitor_report_range(
                store, device_ids, body.client_type, earliest, accepted_at
            )
            if default_range is None:
                return _monitor_unavailable()
            start, end = default_range
        else:
            start = max(float(body.from_), earliest)
            end = min(float(body.to), accepted_at)
        if not (math.isfinite(start) and math.isfinite(end) and start < end):
            return err(
                "the report range has no available intersection",
                code="invalid_report_range",
            )
        device_names: dict[str, str] = {}
        for device_id in device_ids:
            try:
                device_names[device_id] = fleet.get(device_id).name or device_id
            except DeviceNotFound:
                device_names[device_id] = device_id
        monitor_config: dict = {}
        try:
            monitor_config = fleet.monitor_config
            interval = float(monitor_config.get("interval_s", DEFAULT_MONITOR_INTERVAL_S))
        except Exception:
            interval = DEFAULT_MONITOR_INTERVAL_S
        if not math.isfinite(interval) or interval <= 0:
            interval = DEFAULT_MONITOR_INTERVAL_S
        try:
            probe_targets = ProbeTargets(**dict(monitor_config.get("targets") or {}))
        except (TypeError, ValueError):
            return err("invalid monitor probe targets", code="invalid_report_request")
        try:
            request = ReportRequest(
                tuple(device_ids),
                device_names,
                body.client_type,
                start,
                end,
                accepted_at,
                interval,
                "custom" if body.from_ is not None else "lifetime",
                probe_targets,
            )
        except ValueError as error:
            return err(str(error), code="invalid_report_range")

        def _submit_report() -> dict:
            job = fleet.jobs.submit(
                "monitor_report",
                lambda current_job: asdict(
                    write_monitor_report(
                        store,
                        request,
                        exporter._export_dir(),
                        cancelled=lambda: current_job.cancelled,
                    )
                ),
            )
            return {"job_id": job.id}

        return guarded(_submit_report)

    @app.post("/api/fleet/monitor-report/open")
    def fleet_monitor_report_open(body: FleetMonitorReportOpenBody) -> JSONResponse:
        try:
            raw = body.path.strip()
            if not raw:
                raise ValueError("invalid report path")
            opened = open_local_report(Path(raw))
            if not opened:
                return err("could not open report", code="open_failed", status_code=400)
        except webbrowser.Error as error:
            return err(str(error), code="open_failed", status_code=400)
        except (OSError, ValueError) as error:
            return err(str(error), code="invalid_report_path", status_code=400)
        return ok({"opened": True})

    # ------------------------------------------------------------------
    # Local filesystem browsing (global)
    # ------------------------------------------------------------------

    @app.get("/api/fs/dirs")
    def fs_dirs(path: str | None = None) -> JSONResponse:
        if path is None or not path.strip():
            return ok({"roots": localfs.list_roots()})
        try:
            return ok(localfs.list_dirs(path.strip()))
        except OSError as e:
            return err(str(e) or e.__class__.__name__, code="fs_dirs", status_code=404)

    # ------------------------------------------------------------------
    # Shutdown lifecycle (explicit exit + tab-close goodbye guard)
    # ------------------------------------------------------------------

    shutdown_done = threading.Event()
    shutdown_done.set()
    app.state.shutdown_status = {"state": "idle", "errors": {}}
    app.state.explicit_shutdown_requested = False
    app.state.shutdown_hook_dispatched = False

    def _run_shutdown_hook_once() -> None:
        if app.state.shutdown_hook_dispatched:
            return
        app.state.shutdown_hook_dispatched = True
        hook = getattr(app.state, "on_shutdown_hook", None)
        if hook is not None:
            hook()

    def _cleanup_and_stop() -> None:
        # Device cleanup can block on network I/O and must never hang the
        # request or the graceful-shutdown sequence (callers run this in a
        # background thread). Shutdown ownership was claimed before this thread
        # started, so only this owner may run cleanup and stop the server.
        sampler = fleet.sampler
        if sampler is not None:
            try:
                sampler.stop()
            except Exception:  # noqa: BLE001 - cleanup must continue
                pass
        errors: dict[str, str] = {}
        try:
            result = fleet.shutdown_all()
            if isinstance(result, dict):
                errors.update(result.get("errors", {}))
        except Exception as error:  # noqa: BLE001 - explicit exit must report cleanup failures
            errors["fleet"] = str(error)
        if errors:
            app.state.shutdown_status = {"state": "error", "errors": errors}
            shutdown_done.set()
            return
        app.state.shutdown_status = {"state": "done", "errors": {}}
        shutdown_done.set()
        if not app.state.explicit_shutdown_requested:
            _run_shutdown_hook_once()

    def _begin_shutdown() -> bool:
        if not app.state.shutdown_guard.begin_stopping():
            return False
        app.state.shutdown_status = {"state": "running", "errors": {}}
        shutdown_done.clear()
        threading.Thread(target=_cleanup_and_stop, daemon=True).start()
        return True

    app.state.shutdown_guard = ShutdownGuard(
        _begin_shutdown,
        can_auto_shutdown=lambda: not fleet.has_active_or_pending_simulation(),
    )

    @app.post("/api/shutdown")
    def shutdown() -> JSONResponse:
        app.state.explicit_shutdown_requested = True
        status = app.state.shutdown_status
        if status["state"] == "error":
            app.state.shutdown_guard.reset_for_retry()
            app.state.explicit_shutdown_requested = True
        if status["state"] != "running":
            _begin_shutdown()
        finished = shutdown_done.wait(timeout=30.0)
        if not finished:
            return err("device cleanup is still running", code="cleanup_pending")
        status = app.state.shutdown_status
        if status["state"] != "done":
            errors = status.get("errors", {})
            detail = "; ".join(f"{key}: {value}" for key, value in errors.items())
            return err(detail or "device cleanup failed", code="cleanup_failed")

        threading.Timer(0.2, _run_shutdown_hook_once).start()
        return ok({"stopping": False, "cleaned": True})

    @app.get("/api/ping")
    def ping() -> JSONResponse:
        # Instance discovery (launcher reuse check) and a (re)loading page
        # both mean "this instance is wanted": abort any pending auto-shutdown.
        guard = app.state.shutdown_guard
        guard.cancel()
        return ok({"app": APP_ID, "stopping": guard.stopping})

    @app.post("/api/hello")
    def hello() -> JSONResponse:
        app.state.shutdown_guard.cancel()
        return ok({"hello": True})

    @app.post("/api/goodbye")
    def goodbye() -> JSONResponse:
        app.state.shutdown_guard.schedule()
        return ok({"scheduled": True})

    # ------------------------------------------------------------------
    # SSE event stream (one aggregated stream for the whole fleet)
    # ------------------------------------------------------------------

    @app.get("/api/events")
    async def events() -> StreamingResponse:
        q = fleet.events.subscribe()
        guard = app.state.shutdown_guard

        async def gen():
            guard.client_connected()
            try:
                for past in fleet.events.history():
                    yield f"data: {json_dumps(past)}\n\n"
                while True:
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield f"data: {json_dumps(item)}\n\n"
            finally:
                # GeneratorExit (client disconnect) or server stop lands here.
                guard.client_disconnected()
                fleet.events.unsubscribe(q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ------------------------------------------------------------------
    # Static frontend (mounted last so /api routes win)
    # ------------------------------------------------------------------

    static_dir = Path(__file__).parent / "static"
    if (static_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    else:

        @app.get("/", response_class=HTMLResponse)
        def index() -> str:
            return (
                "<html><body style='font-family:sans-serif;padding:2em'>"
                "<h2>VIFLEET</h2>"
                "<p>Frontend bundle missing: build <code>webui/</code> "
                "(<code>pnpm build</code>) into "
                "<code>src/bpi_vif_manager/webapp/static/</code>.</p>"
                "</body></html>"
            )

    return app


def json_dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, default=str)

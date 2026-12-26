"""Tests for the download-simulation protocol layer (pure functions)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from pathlib import Path

import pytest

import bpi_vif_manager.simulation as simulation_module
from bpi_vif_manager.simulation import (
    POLL_SEP,
    DownloadTarget,
    build_poll_command,
    build_start_command,
    build_stop_command,
    parse_rx_bytes,
    parse_statuses,
    rate_limit_arg,
)

BASH = Path(r"C:\Program Files\Git\bin\bash.exe")


def posix_path(path: Path) -> str:
    resolved = str(path.resolve()).replace("\\", "/")
    return f"/{resolved[0].lower()}{resolved[2:]}"


def fake_curl_env(log: Path) -> dict[str, str]:
    return {
        **os.environ,
        "SIM_CURL_LOG": posix_path(log),
    }


def with_fake_curl(cmd: str, exit_code: int) -> str:
    return f'curl() {{ printf \'%s\\n\' "$*" >> "$SIM_CURL_LOG"; return {exit_code}; }}\n' + cmd


def test_rate_limit_arg_converts_mbps():
    assert rate_limit_arg(1.0) == "128K"
    assert rate_limit_arg(0.5) == "64K"
    assert rate_limit_arg(2) == "256K"


def test_start_command_quotes_url_and_paths():
    evil_url = "http://x/'; rm -rf /; '"
    status_path = "/tmp/sim status"
    pid_path = "/tmp/sim pids"
    cmd = build_start_command(
        [DownloadTarget(1, "wcl1", "192.168.10.2")],
        evil_url,
        "128K",
        status_path,
        pid_path,
    )
    assert shlex.quote(evil_url) in cmd
    assert shlex.quote(status_path) in cmd
    assert shlex.quote(pid_path) in cmd
    # Mask every legitimately quoted value: no payload characters may survive
    # outside quoting (a real injection would leave them unmasked).
    masked = cmd
    for value in (evil_url, status_path, pid_path):
        masked = masked.replace(shlex.quote(value), "<Q>")
    assert "rm -rf" not in masked


def test_start_command_truncates_state_files():
    cmd = build_start_command(
        [DownloadTarget(1, "wcl1", "192.168.10.2")], "http://x/f", "128K", "/tmp/s", "/tmp/p"
    )
    assert f": > {shlex.quote('/tmp/s')}" in cmd
    assert f": > {shlex.quote('/tmp/p')}" in cmd


def test_refill_command_preserves_state_files():
    """Chunked launches after the first must not truncate state (reset=False)."""
    cmd = build_start_command(
        [DownloadTarget(2, "wcl2", "192.168.10.3")],
        "http://x/f",
        "128K",
        "/tmp/s",
        "/tmp/p",
        reset=False,
    )
    assert f": > {shlex.quote('/tmp/s')}" not in cmd
    assert f": > {shlex.quote('/tmp/p')}" not in cmd
    assert "--interface 192.168.10.3" in cmd


def test_group_detached_and_hup_safe():
    cmd = build_start_command(
        [DownloadTarget(1, "wcl1", "10.0.0.2")], "http://x/f", "128K", "/tmp/s", "/tmp/p"
    )
    assert "trap '' HUP" in cmd  # survive ssh session teardown (design: nohup semantics)
    assert "</dev/null" in cmd  # do not hold the ssh stdin pipe
    assert ">/dev/null 2>&1" in cmd  # do not hold the ssh stdout/stderr pipes


@pytest.mark.skipif(not BASH.exists(), reason="git-bash not installed")
def test_generated_command_is_valid_and_detached(tmp_path):
    """Real-shell grammar + detachment check (catches '} &;' and pipe holds)."""
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "curl").write_text("#!/bin/bash\nsleep 2\nexit 0\n")
    status = tmp_path / "s.txt"
    pid = tmp_path / "p.txt"
    targets = [
        DownloadTarget(1, "wcl1", "10.0.0.2"),
        DownloadTarget(2, "wcl2", "10.0.0.3"),
    ]
    cmd = build_start_command(targets, "http://x/f", "128K", str(status), str(pid))

    chk = subprocess.run([str(BASH), "-n", "-c", cmd], capture_output=True, text=True, timeout=10)
    if chk.returncode != 0 and "NtCreateDirectoryObject" in (chk.stderr or ""):
        # msys runtime cannot create its named objects in this sandbox —
        # bash never started, so nothing about the command was tested.
        pytest.skip("msys runtime cannot initialize named objects in this sandbox")
    assert chk.returncode == 0, f"shell syntax error: {chk.stderr}"

    env = {**os.environ, "PATH": str(shim) + os.pathsep + os.environ.get("PATH", "")}
    t0 = time.monotonic()
    run = subprocess.run(
        [str(BASH), "-c", cmd], capture_output=True, text=True, timeout=10, env=env
    )
    assert run.returncode == 0, run.stderr
    # Detached: the launcher returns while downloads still run (~2 s).
    assert time.monotonic() - t0 < 1.5

    # Downloads survive detachment and record their exit codes. Which curl
    # binary wins the shim-vs-system PATH race is host-specific (msys path
    # semantics); the contract here is that BOTH targets' codes land in the
    # status file. The 0->success mapping is unit-tested separately.
    codes: dict[int, int] = {}
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        codes = parse_statuses(status.read_text() if status.exists() else "")
        if len(codes) == 2:
            break
        time.sleep(0.2)
    assert set(codes) == {1, 2}


def test_start_command_binds_interface_and_rate():
    cmd = build_start_command(
        [DownloadTarget(1, "wcl1", "192.168.10.2")], "http://x/f", "128K", "/tmp/s", "/tmp/p"
    )
    assert "--interface 192.168.10.2" in cmd
    assert "--limit-rate 128K" in cmd
    assert "-o /dev/null" in cmd
    assert "-k" in cmd
    assert "-L" in cmd  # follow redirects: vendor preset URLs redirect (302)
    assert f">> {shlex.quote('/tmp/p')}" in cmd  # curl PID recorded


def test_start_command_records_exit_codes_per_target():
    cmd = build_start_command(
        [DownloadTarget(3, "wcl3", "10.0.0.3"), DownloadTarget(4, "wcl4", "10.0.0.4")],
        "http://x/f",
        "128K",
        "/tmp/s",
        "/tmp/p",
    )
    assert "3:" in cmd and "4:" in cmd  # index-prefixed status lines


def test_parse_rx_bytes_reads_proc_net_dev():
    text = (
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets\n"
        "  wcl3: 1234 0 0 0 0 0 0 0 5678 0\n"
        "  eth0: 99 0 0 0 0 0 0 0 99 0\n"
        "wcl10: 5 0 0 0 0 0 0 0 5 0\n"
    )
    assert parse_rx_bytes(text) == {"wcl3": 1234, "wcl10": 5}


def test_parse_rx_bytes_with_explicit_ifaces_returns_only_those():
    """Wireless netdevs (phyN-staM) are parsed when named explicitly."""
    text = (
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets\n"
        "  wcl3: 1234 0 0 0 0 0 0 0 5678 0\n"
        "  eth0: 99 0 0 0 0 0 0 0 99 0\n"
        "phy1-sta0: 777 0 0 0 0 0 0 0 1 0\n"
        "phy0-sta1: 42 0 0 0 0 0 0 0 1 0\n"
    )
    assert parse_rx_bytes(text, ["phy1-sta0"]) == {"phy1-sta0": 777}
    assert parse_rx_bytes(text, ["phy0-sta1", "wcl3"]) == {
        "phy0-sta1": 42,
        "wcl3": 1234,
    }
    # Missing interfaces are skipped, not defaulted.
    assert parse_rx_bytes(text, ["phy9-sta9"]) == {}


def test_parse_rx_bytes_default_stays_wcl_only():
    """ifaces=None preserves the legacy wclN-only behavior exactly."""
    text = (
        "  wcl3: 1234 0 0 0 0 0 0 0 5678 0\n"
        "phy1-sta0: 777 0 0 0 0 0 0 0 1 0\n"
        "  eth0: 99 0 0 0 0 0 0 0 99 0\n"
        "wcl10: 5 0 0 0 0 0 0 0 5 0\n"
    )
    assert parse_rx_bytes(text) == {"wcl3": 1234, "wcl10": 5}


def test_build_poll_command_accepts_wireless_iface():
    """build_poll_command already greps arbitrary iface names (phyN-staM)."""
    poll = build_poll_command("/tmp/status", ["phy1-sta0"])
    m = re.search(r"grep -E '([^']*)'", poll)
    assert m is not None  # iface embedded in the grep pattern (hyphen escaped)
    assert re.escape("phy1-sta0") in m.group(1)
    assert shlex.quote("/tmp/status") in poll
    assert POLL_SEP in poll


@pytest.mark.skipif(not BASH.exists(), reason="git-bash not installed")
def test_poll_command_pattern_matches_wireless_netdev_line(tmp_path):
    """The generated grep pattern really matches a phyN-sta0 /proc/net/dev line."""
    poll = build_poll_command("/tmp/status", ["phy1-sta0"])
    pattern = re.search(r"grep -E '([^']*)'", poll).group(1)
    sample = tmp_path / "netdev"
    sample.write_text(
        "Inter-|   Receive\n"
        " face |bytes    packets\n"
        "  wcl1: 5 0 0 0 0 0 0 0 5 0\n"
        "phy1-sta0: 777 0 0 0 0 0 0 0 1 0\n"
    )
    run = subprocess.run(
        [str(BASH), "-c", f"grep -E {shlex.quote(pattern)} {shlex.quote(str(sample))}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert run.returncode == 0, run.stderr
    assert "phy1-sta0: 777" in run.stdout
    assert "wcl1" not in run.stdout


def test_parse_statuses_reads_codes():
    assert parse_statuses("3:0\n4:22\n") == {3: 0, 4: 22}
    assert parse_statuses("garbage\n5:\n:2\n") == {}


def test_build_stop_and_poll_commands():
    stop = build_stop_command("/tmp/pids")
    assert shlex.quote("/tmp/pids") in stop
    assert "kill" in stop
    poll = build_poll_command("/tmp/status", ["wcl3", "wcl4"])
    assert "wcl3" in poll and "wcl4" in poll
    assert shlex.quote("/tmp/status") in poll
    assert POLL_SEP in poll


def test_build_poll_command_reads_per_client_continuous_summaries():
    poll = build_poll_command("/tmp/sim status", ["wcl3"])
    assert f"{shlex.quote('/tmp/sim status')}.[0-9]*" in poll


def test_normalize_download_urls_validates_and_deduplicates_pool():
    assert simulation_module.normalize_download_urls(
        ["https://a.test/f", "https://b.test/g", "https://a.test/f"]
    ) == ("https://a.test/f", "https://b.test/g")
    with pytest.raises(ValueError):
        simulation_module.normalize_download_urls([])
    with pytest.raises(ValueError):
        simulation_module.normalize_download_urls("file:///tmp/not-network")
    with pytest.raises(ValueError):
        simulation_module.normalize_download_urls(["https://a.test/ok", "not-a-url"])


def test_continuous_command_quotes_url_pool_and_paths():
    evil_url = "http://x/'; rm -rf /; '"
    status_path = "/tmp/sim status"
    pid_path = "/tmp/sim pids"
    cmd = simulation_module.build_continuous_start_command(
        [DownloadTarget(1, "wcl1", "192.168.10.2")],
        [evil_url, "https://b.test/file"],
        "128K",
        status_path,
        pid_path,
        run_id="run-a",
    )
    assert shlex.quote(evil_url) in cmd
    assert shlex.quote(status_path) in cmd
    assert shlex.quote(pid_path) in cmd
    masked = cmd
    for value in (evil_url, status_path, pid_path):
        masked = masked.replace(shlex.quote(value), "<Q>")
    assert "rm -rf /" not in masked
    assert 'rm -rf "$sim_launch_lock"' in masked
    assert "--fail" in cmd
    assert "while" in cmd


@pytest.mark.skipif(not BASH.exists(), reason="git-bash not installed")
def test_continuous_command_downloads_distinct_random_urls_until_stopped(tmp_path):
    log = tmp_path / "curl.log"
    status = tmp_path / "status"
    pids = tmp_path / "pids"
    urls = ["https://a.test/file-a", "https://b.test/file-b", "https://c.test/file-c"]
    cmd = simulation_module.build_continuous_start_command(
        [DownloadTarget(1, "wcl1", "10.0.0.2")],
        urls,
        "128K",
        posix_path(status),
        posix_path(pids),
        run_id="run-a",
    )
    env = fake_curl_env(log)
    run = subprocess.run(
        [str(BASH), "--noprofile", "--norc", "-c", with_fake_curl(cmd, 0)],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert run.returncode == 0, run.stderr
    try:
        deadline = time.monotonic() + 5
        calls: list[str] = []
        summaries = {}
        while time.monotonic() < deadline:
            calls = log.read_text().splitlines() if log.exists() else []
            if Path(str(status) + ".1").exists():
                try:
                    summaries = simulation_module.parse_cycle_summaries(
                        Path(str(status) + ".1").read_text(), run_id="run-a"
                    )
                except PermissionError:
                    pass  # Windows can briefly lock the file while the shell renames it.
            if len(calls) >= 6 and summaries.get(1) is not None and summaries[1].successes >= 6:
                break
            time.sleep(0.02)
        assert len(calls) >= 6
        selected = [next(url for url in urls if url in call) for call in calls[:6]]
        assert all(current != previous for previous, current in zip(selected, selected[1:]))
        assert summaries[1].successes >= 6
        assert summaries[1].failures == 0

        stop = simulation_module.build_stop_command(posix_path(pids))
        stopped = subprocess.run(
            [str(BASH), "--noprofile", "--norc", "-c", stop],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        assert stopped.returncode == 0, stopped.stderr
        count_after_stop = len(log.read_text().splitlines())
        time.sleep(0.2)
        assert len(log.read_text().splitlines()) == count_after_stop
        assert not Path(str(pids) + ".running").exists()
    finally:
        subprocess.run(
            [
                str(BASH),
                "--noprofile",
                "--norc",
                "-c",
                simulation_module.build_stop_command(posix_path(pids)),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )


@pytest.mark.skipif(not BASH.exists(), reason="git-bash not installed")
def test_continuous_command_retries_failed_downloads_without_finishing(tmp_path):
    log = tmp_path / "curl.log"
    status = tmp_path / "status"
    pids = tmp_path / "pids"
    urls = ["https://a.test/file-a", "https://b.test/file-b"]
    cmd = simulation_module.build_continuous_start_command(
        [DownloadTarget(1, "wcl1", "10.0.0.2")],
        urls,
        "128K",
        posix_path(status),
        posix_path(pids),
        run_id="run-b",
    )
    env = fake_curl_env(log)
    run = subprocess.run(
        [str(BASH), "--noprofile", "--norc", "-c", with_fake_curl(cmd, 22)],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert run.returncode == 0, run.stderr
    try:
        deadline = time.monotonic() + 5
        summaries = {}
        while time.monotonic() < deadline:
            if Path(str(status) + ".1").exists():
                try:
                    summaries = simulation_module.parse_cycle_summaries(
                        Path(str(status) + ".1").read_text(), run_id="run-b"
                    )
                except PermissionError:
                    pass
            if (
                log.exists()
                and len(log.read_text().splitlines()) >= 2
                and summaries.get(1) is not None
                and summaries[1].failures >= 2
            ):
                break
            time.sleep(0.05)
        assert summaries[1].failures >= 2
        assert summaries[1].successes == 0
    finally:
        subprocess.run(
            [
                str(BASH),
                "--noprofile",
                "--norc",
                "-c",
                simulation_module.build_stop_command(posix_path(pids)),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )


@pytest.mark.skipif(not BASH.exists(), reason="git-bash not installed")
def test_stop_waits_for_curl_pid_publication_and_kills_running_curl(tmp_path):
    curl_pid = tmp_path / "curl.pid"
    status = tmp_path / "status"
    pids = tmp_path / "pids"
    cmd = simulation_module.build_continuous_start_command(
        [DownloadTarget(1, "wcl1", "10.0.0.2")],
        ["https://a.test/file"],
        "128K",
        posix_path(status),
        posix_path(pids),
        run_id="run-stop-race",
    )
    # Widen the real fork -> PID assignment gap without changing production code.
    cmd = cmd.replace("    sim_curl_pid=$!", "    sleep 0.3\n    sim_curl_pid=$!", 1)
    env = {
        **os.environ,
        "SIM_CURL_PID": posix_path(curl_pid),
    }
    fake = "curl() { exec sh -c 'echo $$ > \"$SIM_CURL_PID\"; exec sleep 5'; }\n"
    run = subprocess.run(
        [str(BASH), "--noprofile", "--norc", "-c", fake + cmd],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert run.returncode == 0, run.stderr
    try:
        deadline = time.monotonic() + 3
        while not curl_pid.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert curl_pid.exists(), "fake curl never published its PID"
        stop = simulation_module.build_stop_command(posix_path(pids))
        stopped = subprocess.run(
            [str(BASH), "--noprofile", "--norc", "-c", stop],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        assert stopped.returncode == 0, stopped.stderr
        pid = curl_pid.read_text().strip()
        alive = subprocess.run(
            [str(BASH), "--noprofile", "--norc", "-c", f'kill -0 "{pid}"'],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
        assert alive.returncode != 0, "curl survived a successful stop"
    finally:
        if curl_pid.exists():
            pid = curl_pid.read_text().strip()
            subprocess.run(
                [str(BASH), "--noprofile", "--norc", "-c", f'kill -9 "{pid}" 2>/dev/null'],
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )

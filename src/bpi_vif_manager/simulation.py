"""Download-simulation protocol layer: build device-side shell commands and
parse their output. Pure functions (standard library only).

The device-side contract (busybox ash on OpenWrt):

* ``build_start_command`` truncates the state files, then for every target
  runs a *backgrounded group* holding one ``curl`` bound to that client's
  IP. The group records curl's own PID (so ``build_stop_command`` kills the
  downloads, not their wrappers) and appends ``<index>:<exit code>`` to the
  status file when curl finishes.
* ``build_poll_command`` prints the filtered ``/proc/net/dev`` lines, a
  separator, then the status file contents.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

# Browser UA: some mirrors reject embedded-client UAs (anti-leech).
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

POLL_SEP = "---sim-status---"

_RX_RE = re.compile(r"^\s*(\S+):\s+(\d+)")
_STATUS_RE = re.compile(r"^(\d+):(\d+)$")
_WCL_RE = re.compile(r"^wcl\d+$")


@dataclass
class DownloadTarget:
    """One simulated client: download bound to *ip* on interface *iface*."""

    index: int
    iface: str
    ip: str
    mac: str = ""


@dataclass(frozen=True)
class DownloadCycleSummary:
    """Latest atomic counters for one continuous device-side worker."""

    run_id: str
    index: int
    cycles: int
    successes: int
    failures: int
    last_exit_code: int
    current_url_index: int


def normalize_download_urls(urls: str | Sequence[str]) -> tuple[str, ...]:
    """Validate and deduplicate a download pool without changing its order."""
    values = [urls] if isinstance(urls, str) else list(urls)
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError("download URLs must be strings")
        url = value.strip()
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or "\r" in url
            or "\n" in url
        ):
            raise ValueError(f"invalid download URL: {url}")
        if url not in seen:
            seen.add(url)
            normalized.append(url)
    if not normalized:
        raise ValueError("at least one download URL is required")
    return tuple(normalized)


def rate_limit_arg(mbps: float) -> str:
    """Mbps -> curl ``--limit-rate`` argument (1.0 Mbps -> ``128K``)."""
    return f"{max(1, round(mbps * 128))}K"


def build_start_command(
    targets: list[DownloadTarget],
    url: str,
    rate_arg: str,
    status_path: str,
    pid_path: str,
    reset: bool = True,
) -> str:
    """Shell command launching every target's download concurrently.

    ``reset=True`` (first chunk of a run) truncates the state files first;
    refill chunks pass ``reset=False`` so finished clients' exit codes and
    recorded PIDs survive.

    Each target runs in a background group that is *detached from the ssh
    session*: the group's stdio is redirected to /dev/null (otherwise the
    ssh session's pipes stay open until every download ends and the ssh
    call blocks/超时) and SIGHUP is ignored (dropbear HUPs the session on
    disconnect; ``trap '' HUP`` gives the same survival guarantee as nohup
    while keeping every user value single-quoted). Groups are joined with
    spaces: ``"&"`` is itself a command separator, so ``"; "`` after it
    would be a shell syntax error.
    """
    q = shlex.quote
    head = []
    if reset:
        head += [f": > {q(status_path)}", f": > {q(pid_path)}"]
    groups = []
    for t in targets:
        curl = (
            f"curl -k -L -A {q(USER_AGENT)} --interface {q(t.ip)} "
            f"--limit-rate {q(rate_arg)} -o /dev/null {q(url)}"
        )
        groups.append(
            f"{{ trap '' HUP; {curl} >/dev/null 2>&1 & echo $! >> {q(pid_path)}; "
            f"wait $!; echo {q(str(t.index))}:$? >> {q(status_path)}; "
            f"}} >/dev/null 2>&1 </dev/null &"
        )
    tail = " ".join(groups)
    return f"{'; '.join(head)}; {tail}" if head else tail


def build_stop_command(pid_path: str) -> str:
    """Kill every recorded curl PID; tolerant of dead PIDs and empty file."""
    running_path = f"{pid_path}.running"
    q = shlex.quote
    launch_lock_glob = f"{q(pid_path)}.curl.[0-9]*.launch"
    wait_for_launch_locks = "; ".join(
        [
            "launch_wait_failed=0",
            "for attempt in 1 2 3 4 5; do launch_pending=0; "
            f'for d in {launch_lock_glob}; do [ -d "$d" ] && launch_pending=1; done; '
            '[ "$launch_pending" -eq 0 ] && break; sleep 1; done',
            f'for d in {launch_lock_glob}; do if [ -d "$d" ]; then launch_wait_failed=1; fi; done',
            'if [ "$launch_wait_failed" -ne 0 ]; then exit 1; fi',
        ]
    )

    def kill_recorded(signal: str, check_alive: bool) -> str:
        check = 'if kill -0 "$p" 2>/dev/null; then stop_failed=1; fi; ' if check_alive else ""
        pid_loop = (
            f"if [ -f {q(pid_path)} ]; then "
            "while read p; do "
            "case \"$p\" in ''|*[!0-9]*|0|1) continue;; esac; "
            f'{signal} "$p" 2>/dev/null; {check}'
            f"done < {q(pid_path)}; fi"
        )
        curl_loop = (
            f"for f in {q(pid_path)}.curl.[0-9]*; do "
            '[ -f "$f" ] || continue; p=; read p < "$f"; '
            "case \"$p\" in ''|*[!0-9]*|0|1) continue;; esac; "
            f'{signal} "$p" 2>/dev/null; {check}'
            "done"
        )
        return f"{pid_loop}; {curl_loop}"

    return "; ".join(
        [
            f"rm -f {q(running_path)} || exit 1",
            wait_for_launch_locks,
            kill_recorded("kill", False),
            "sleep 1",
            "stop_failed=0",
            kill_recorded("kill -9", True),
            f": > {q(pid_path)} || exit 1",
            'exit "$stop_failed"',
        ]
    )


def build_poll_command(status_path: str, ifaces: list[str]) -> str:
    q = shlex.quote
    pattern = "|".join(re.escape(i) for i in ifaces) or r"wcl[0-9]+"
    return (
        f"grep -E {q('^[[:space:]]*(' + pattern + '):')} /proc/net/dev; "
        f"echo {q(POLL_SEP)}; "
        f"cat {q(status_path)} {q(status_path)}.[0-9]* 2>/dev/null"
    )


def build_continuous_start_command(
    targets: list[DownloadTarget],
    urls: str | Sequence[str],
    rate_arg: str,
    status_path: str,
    pid_path: str,
    reset: bool = True,
    *,
    run_id: str = "run",
) -> str:
    """Launch one detached random-download loop per target.

    The URL table and worker functions are defined once for the whole script.
    Each worker owns its summary and active curl PID files, so stopping can
    cancel both the supervisor and its current download without stale run data.
    """
    pool = normalize_download_urls(urls)
    q = shlex.quote
    running_path = f"{pid_path}.running"
    lines: list[str] = []
    if reset:
        lines.extend(
            [
                f": > {q(status_path)}",
                f": > {q(pid_path)}",
                f"printf '%s\\n' {q(run_id)} > {q(running_path)}",
            ]
        )
    lines.extend(
        [
            f"sim_url_count={len(pool)}",
            "sim_url_at() {",
            '  case "$1" in',
        ]
    )
    for index, url in enumerate(pool, 1):
        lines.append(f"    {index}) printf '%s' {q(url)} ;;")
    lines.extend(
        [
            "  esac",
            "}",
            "sim_write_state() {",
            '  local sim_ws_run_id="$1" sim_ws_index="$2" sim_ws_path="$3"',
            '  local sim_ws_cycles="$4" sim_ws_successes="$5" sim_ws_failures="$6"',
            '  local sim_ws_last_code="$7" sim_ws_last_idx="$8"',
            '  local sim_ws_tmp="${sim_ws_path}.tmp.${sim_ws_index}.$$"',
            '  printf \'%s:%s:%s:%s:%s:%s:%s\\n\' "$sim_ws_run_id" "$sim_ws_index" '
            '"$sim_ws_cycles" "$sim_ws_successes" "$sim_ws_failures" '
            '"$sim_ws_last_code" "$sim_ws_last_idx" > "$sim_ws_tmp"',
            '  mv -f "$sim_ws_tmp" "$sim_ws_path"',
            "}",
            "sim_run_client() {",
            '  local sim_index="$1" sim_ip="$2" sim_status_file="$3"',
            '  local sim_curl_pid_file="$4" sim_run_id="$5" sim_running_file="$6"',
            "  local sim_curl_pid= sim_cycles=0 sim_successes=0 sim_failures=0",
            '  local sim_launch_lock="${sim_curl_pid_file}.launch"',
            "  local sim_last_code=-1 sim_last_idx=0 sim_round=0",
            "  local sim_seed sim_random sim_choice sim_url sim_code",
            "  local sim_state_run sim_state_index sim_state_path",
            '  trap \'if [ -n "$sim_curl_pid" ]; then kill "$sim_curl_pid" 2>/dev/null; fi; '
            'if [ -n "$sim_launch_lock" ]; then rm -rf "$sim_launch_lock" 2>/dev/null; fi; '
            "exit 0' TERM INT",
            "  trap '' HUP",
            '  : > "$sim_curl_pid_file"',
            "  sim_seed=$(( ( $(date +%s 2>/dev/null || echo 1) + $$ + sim_index * 17 ) % 65537 ))",
            '  sim_state_run="$sim_run_id"; sim_state_index="$sim_index"; '
            'sim_state_path="$sim_status_file"',
            '  sim_write_state "$sim_state_run" "$sim_state_index" "$sim_state_path" 0 0 0 -1 0',
            '  while [ "$(cat "$sim_running_file" 2>/dev/null)" = "$sim_run_id" ]; do',
            "    sim_round=$((sim_round + 1))",
            "    sim_seed=$(( (sim_seed * 75 + 74 + sim_round) % 65537 ))",
            "    sim_random=$(od -An -N2 -tu2 /dev/urandom 2>/dev/null)",
            "    case \"$sim_random\" in ''|*[!0-9]*) sim_random=$sim_seed ;; esac",
            "    sim_choice=$((sim_random % sim_url_count + 1))",
            '    if [ "$sim_url_count" -gt 1 ] && [ "$sim_choice" -eq "$sim_last_idx" ]; then',
            "      sim_choice=$((sim_choice % sim_url_count + 1))",
            "    fi",
            '    sim_url=$(sim_url_at "$sim_choice")',
            "    sim_last_idx=$sim_choice",
            '    sim_write_state "$sim_run_id" "$sim_index" "$sim_status_file" "$sim_cycles" '
            '"$sim_successes" "$sim_failures" "$sim_last_code" "$sim_last_idx"',
            "    sim_code=125",
            '    if mkdir "$sim_launch_lock" 2>/dev/null; then',
            '      if [ "$(cat "$sim_running_file" 2>/dev/null)" = "$sim_run_id" ]; then',
            f'        curl -k -L --fail -A {q(USER_AGENT)} --interface "$sim_ip" '
            "--connect-timeout 15 --speed-limit 1 --speed-time 30 "
            f'--limit-rate {q(rate_arg)} -o /dev/null "$sim_url" >/dev/null 2>&1 &',
            "        sim_curl_pid=$!",
            '        printf \'%s\\n\' "$sim_curl_pid" > "$sim_curl_pid_file"',
            "      fi",
            '      rmdir "$sim_launch_lock" 2>/dev/null || rm -rf "$sim_launch_lock"',
            "    fi",
            '    if [ -n "$sim_curl_pid" ]; then',
            '      wait "$sim_curl_pid"',
            "      sim_code=$?",
            "      sim_curl_pid=",
            '      : > "$sim_curl_pid_file"',
            "    fi",
            "    sim_cycles=$((sim_cycles + 1))",
            '    if [ "$sim_code" -eq 0 ]; then sim_successes=$((sim_successes + 1)); '
            "else sim_failures=$((sim_failures + 1)); fi",
            "    sim_last_code=$sim_code",
            '    sim_write_state "$sim_run_id" "$sim_index" "$sim_status_file" "$sim_cycles" '
            '"$sim_successes" "$sim_failures" "$sim_last_code" "$sim_last_idx"',
            '    [ "$(cat "$sim_running_file" 2>/dev/null)" = "$sim_run_id" ] || break',
            '    if [ "$sim_code" -ne 0 ]; then sleep 1; fi',
            "  done",
            '  : > "$sim_curl_pid_file"',
            "}",
        ]
    )
    for target in targets:
        state_file = f"{status_path}.{target.index}"
        curl_pid_file = f"{pid_path}.curl.{target.index}"
        lines.append(
            f"sim_run_client {q(str(target.index))} {q(target.ip)} {q(state_file)} "
            f"{q(curl_pid_file)} {q(run_id)} {q(running_path)} "
            f">/dev/null 2>&1 </dev/null & echo $! >> {q(pid_path)}"
        )
    return "\n".join(lines)


def parse_rx_bytes(
    proc_net_dev_text: str,
    ifaces: list[str] | None = None,
) -> dict[str, int]:
    """``/proc/net/dev`` RX bytes per interface.

    ``ifaces=None`` preserves the legacy behavior: only ``wclN`` wired
    interfaces are parsed. With an explicit list, exactly the named
    interfaces present in the text are returned (``phyN-staM`` wireless
    netdevs included); interfaces missing from the text are skipped.
    """
    out: dict[str, int] = {}
    wanted = set(ifaces) if ifaces is not None else None
    for line in proc_net_dev_text.splitlines():
        m = _RX_RE.match(line)
        if not m:
            continue
        name, nbytes = m.group(1), int(m.group(2))
        if wanted is None:
            if _WCL_RE.match(name):
                out[name] = nbytes
        elif name in wanted:
            out[name] = nbytes
    return out


def parse_statuses(status_text: str) -> dict[int, int]:
    """``<index>:<exit code>`` lines -> {index: exit_code}; junk ignored."""
    out: dict[int, int] = {}
    for line in status_text.splitlines():
        m = _STATUS_RE.match(line.strip())
        if m:
            out[int(m.group(1))] = int(m.group(2))
    return out


_CYCLE_RE = re.compile(r"^([A-Za-z0-9_-]+):(\d+):(\d+):(\d+):(\d+):(-?\d+):(\d+)$")


def parse_cycle_summaries(
    status_text: str, *, run_id: str | None = None
) -> dict[int, DownloadCycleSummary]:
    """Parse the latest atomic continuous counters, optionally for one run."""
    out: dict[int, DownloadCycleSummary] = {}
    for line in status_text.splitlines():
        match = _CYCLE_RE.match(line.strip())
        if match is None:
            continue
        summary = DownloadCycleSummary(
            run_id=match.group(1),
            index=int(match.group(2)),
            cycles=int(match.group(3)),
            successes=int(match.group(4)),
            failures=int(match.group(5)),
            last_exit_code=int(match.group(6)),
            current_url_index=int(match.group(7)),
        )
        if run_id is not None and summary.run_id != run_id:
            continue
        out[summary.index] = summary
    return out

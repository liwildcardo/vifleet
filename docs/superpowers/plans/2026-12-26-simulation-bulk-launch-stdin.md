# 业务仿真批量启动标准输入修复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 避免批量下载仿真把超过 Dropbear 限制的完整启动脚本放入 SSH 的远程 exec 参数，并保留现有仿真行为。

**Architecture:** `SimulationSession._launch` 保留 `build_start_command` 生成的设备端脚本，但改为执行固定短命令 `sh -s`，由现有 `ssh_exec(..., script=...)` 经标准输入传输脚本。回归测试同时覆盖调用边界和受限 SSH 传输下的真实本地 Shell 执行。

**Tech Stack:** Python 3.10+、标准库 subprocess、pytest、现有 POSIX Shell 测试能力。

**Spec:** `docs/superpowers/specs/2026-12-26-simulation-bulk-launch-stdin-design.md`

## Global Constraints

- 不修改无线关联、DHCP、策略路由、下载 URL、并发上限 200、排队、停止、进度事件和历史记录语义。
- SSH 远程 exec 命令固定为 `sh -s`，启动脚本以 UTF-8 标准输入传输。
- 不增加依赖，不修改固件，不连接当前无法访问的 BPI。
- 保留用户已有的未提交报告相关改动，不执行提交操作，不修改分发产物。
- 本地测试不能替代 BPI 真机验证，最终报告须明确这一限制。

## Review Focus

- 2.4 GHz + 5 GHz 共 36 个客户端：实际脚本超过 9000 字节时，远端 exec 参数仍短且完整脚本不丢失。Task 1 的调用边界测试覆盖。
- 受限 SSH 传输模拟 Dropbear 9000 字节拒绝：修复前复现启动超时，修复后经真实 Shell 启动并写入 36 条成功状态。Task 1 的本地集成测试覆盖。
- 队列补位 `reset=False`：不得为了初始启动修复而把补位命令重新放进 exec 参数。Task 1 同时覆盖初始和补位调用。
- 无法访问的设备或真正超时：仍需报错，不得为了消除页面错误而把失败伪装成成功。现有 `test_launch_failure_marks_rows_failed` 和 `test_internal_error_returns_envelope` 回归。
- Shell 后台进程与状态记录：启动调用必须返回、退出码须记录且不改变 stdout/stderr 隔离。Task 1 的真实 Shell 测试和现有 `test_generated_command_is_valid_and_detached` 覆盖。

---

### Task 1: 批量启动回归测试与最小修复

**Files:**
- Modify: `src/bpi_vif_manager/webapp/simulation.py:322-332`
- Modify: `tests/test_web_simulation.py`
- Test: `tests/test_web_simulation.py::test_bulk_launch_sends_long_script_over_stdin`
- Test: `tests/test_web_simulation.py::test_bulk_launch_runs_through_dropbear_limit_and_shell`

**Interfaces:**
- Consumes: `build_start_command(targets, url, rate_arg, status_path, pid_path, reset) -> str`。
- Consumes: `ssh_exec(host, username, cmd, timeout=15, *, script=None) -> CompletedProcess[str]`。
- Produces: `SimulationSession._launch(chunk, reset)` 的可观察行为不变；对设备传输层固定使用 `cmd="sh -s"`、`script=<完整脚本 + 换行>`、`timeout=15`。

- [x] **Step 1: 写调用边界的失败测试**

在 `tests/test_web_simulation.py` 的 `FakeSsh` 中增加 `exec_calls: list[tuple[str, str | None, float]]`，每次调用记录真实的远程 exec、标准输入脚本和超时；原有 `calls` 继续保存实际执行的 Shell 文本以保持现有断言有意义。Fake 必须接受 `script: str | None = None`，不能吞掉或忽略真实调用参数。

新增 `test_bulk_launch_sends_long_script_over_stdin`：创建 36 个唯一 IP 的 `phy0-sta0`…`phy1-sta17` 目标，使用无线状态/PID 路径启动仿真。断言启动结果包含 `started == 36`；实际 exec 仅为 `sh -s`；完整脚本位于 `script` 中、编码后超过 9000 字节、包含全部 36 个 IP；首次调用 `reset=True` 清空状态文件。随后调用一个补位目标的 `_launch(..., reset=False)`，断言补位同样使用 `sh -s` 和标准输入，且不清空状态/PID 文件。

- [x] **Step 2: 写受限 SSH 与真实 Shell 的失败测试**

新增 `test_bulk_launch_runs_through_dropbear_limit_and_shell`，使用 pytest `tmp_path` 和已有 Git Cygwin bash 路径，不访问网络或设备。测试传输替身仅替换 `subprocess.run` 的 SSH 进程边界：远程 exec 大于 9000 UTF-8 字节时抛出带实际 argv 的 `subprocess.TimeoutExpired`，小于等于限制时把收到的脚本作为输入交给真实 bash 执行。`command -v curl`、状态轮询、启动和停止均走同一传输边界，不能对启动单独硬编码成功。

在临时目录创建 `#!/bin/sh\nsleep 0.2\nexit 0\n` 的 curl 替身，并确保 PATH 只优先解析该替身。临时状态/PID 路径转换为此 Cygwin bash 可用的 POSIX 路径。用真实 `SimulationSession.start` 启动相同 36 个目标，断言不抛启动超时、`started == 36`，在有限条件等待内状态文件出现 `0:0` 至 `35:0` 共 36 项，并记录到 PID 文件；随后 `stop()` 停止该测试运行。测试的长脚本必须真正超过 9000 字节，避免错误地只测短命令。

- [x] **Step 3: 运行测试并确认 RED**

Run: `python -m pytest tests/test_web_simulation.py -q -k 'bulk_launch' -v`

Expected: 新测试因为生产代码仍把长命令作为 SSH exec 参数而失败，错误指向 `sh -s`/标准输入契约或受限传输的 `TimeoutExpired`，不是夹具、路径或导入错误。先修正任何测试自身问题，再保留生产实现未修改状态下的失败输出。

- [x] **Step 4: 实施最小修复**

修改 `SimulationSession._launch` 的现有 `ssh_exec` 调用：远程命令为 `sh -s`，`script=cmd + "\n"`，保留 `timeout=15` 以及现有退出码处理。不要改动其他生成脚本、状态和轮询代码。

- [x] **Step 5: 运行新测试和相关回归**

Run: `python -m pytest tests/test_web_simulation.py -q`

Expected: 全部通过，原有启动、排队、停止、进度和历史测试保持通过。

Run: `python -m pytest tests/test_simulation.py tests/test_web_simulation.py tests/test_web_sim_routes.py tests/test_ssh_utils.py -q`

Expected: 全部通过；记录现有依赖弃用警告，不把它们误报为本次新增失败。

- [x] **Step 6: 运行完整测试与静态检查**

Run: `python -m pytest -q`

Expected: 全部通过，若仓库原有失败须逐项报告。

Run: `python -m ruff check src/bpi_vif_manager/webapp/simulation.py tests/test_web_simulation.py`

Expected: exit 0。检查 `git diff --check` 与最终 `git diff`，确认只包含本任务的实现、测试及已批准文档，保留其他既有改动。

- [x] **Step 7: 独立审查并汇总证据**

由未参与实现的审查者检查最终 diff，重点审查传输边界、测试真实性和是否改变现有仿真语义。汇总 RED/GREEN、完整测试结果和原始 36 目标命令长度；明确本轮未进行 BPI 真机验证。本任务不提交代码，以便用户先审阅当前工作目录中的修改。

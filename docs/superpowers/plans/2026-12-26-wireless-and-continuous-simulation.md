# 无线修复与持续下载实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复无线创建/扫描误状态，并让有线、无线下载仿真持续随机下载直至用户停止，随后发布 v1.2.0。

**Architecture:** 无线管理器以已提交配置和运行时状态确认创建，并对瞬态空扫描做有界重试。下载由每个客户端的设备端后台循环执行，PC 负责启动、原子状态聚合、SSE 和停止；自动退出在活动仿真期间延迟。

**Tech Stack:** Python 3.10+、FastAPI、POSIX/BusyBox shell、React、TypeScript、pytest、Node assert 测试。

**Spec:** `docs/superpowers/specs/2026-12-26-wireless-and-continuous-simulation-design.md`

## Global Constraints

- 设备已断电：不得声称实机验证；不得连接真实设备。
- 有线/无线仿真状态和 PID/停止文件保持独立。
- 保留每类 200 并发准入；无 IP 目标 skipped，无线资格不变。
- 旧单 `url` API 请求保留单次语义；所有 UI 入口使用 `urls` 预置池进入持续语义。
- 停止失败保留所有权，重连后未确认旧运行停止则拒绝新启动；显式退出返回真实清理结果并允许失败重试。
- 扫描与无线变更全程串行化，旧轮询线程和旧连接 generation 必须隔离。
- URL 必须 Shell 引用，报告只保存主机名。
- 不新增运行依赖，不修改抓包和报告判定。
- 版本从 `1.1.2` 递增到 `1.2.0`，标签为 `v1.2.0`。
- 工作区现有未跟踪用户资料不得加入提交。

## Review Focus

- 重载超时但新 VIF 已在 UCI/运行时存在：创建应成功并进入关联检查，管理器状态不悬挂。
- 创建、删除或重连进行中立即扫描：不得返回成功空列表。
- URL 池为空、重复、单元素及含 Shell 元字符：应正确校验、选择、循环和引用。
- 停止与 curl 启动竞态、SSH 停止失败、旧 run 与新 run 重叠：不得留下错误“已停止”状态或继续旧循环。
- 浏览器关闭与显式退出、启动/停止过程中的退出、两类仿真同时活动：自动退出与清理必须区分。

---

### Task 1: 无线创建结果确认

**Files:**
- Modify: `src/bpi_vif_manager/wireless_manager.py`
- Test: `tests/test_wireless_manager.py`

**Interfaces:**
- `WirelessManager._commit_and_restart(on_wireless_commit: Callable[[], None] | None = None, on_restart_unconfirmed: Callable[[], bool] | None = None) -> bool`
- `WirelessManager._confirm_created_vifs(configs: list[VifConfig]) -> bool`

- [ ] 添加失败测试：重载异常/非零时，若 UCI 含新 VIF 则 `create_vif` 成功且 `_pending_config_change` 为 False；若配置无法确认则仍抛原错误。
- [ ] 运行新测试，确认因当前无条件抛 `wireless restart did not complete` 而失败。
- [ ] 实现配置与 netdev/接口状态确认，重启未确认但配置存在时记录准确警告并继续。
- [ ] 运行无线管理器测试和原有创建/删除测试，确认通过。

### Task 2: 扫描重试与并发保护

**Files:**
- Modify: `src/bpi_vif_manager/wireless_manager.py`
- Modify: `src/bpi_vif_manager/webapp/session.py`
- Test: `tests/test_wireless_manager.py`
- Test: `tests/test_web_session.py`

**Interfaces:**
- `WirelessManager.scan(radio_name: str) -> list[ApInfo]`
- `WirelessManager._wait_empty_scan` 的重试窗口使用模块常量，测试可注入短时钟/等待。

- [ ] 添加失败测试：空扫描后非空结果应返回 AP；持续合法空结果最终返回空；缺失/非法 results 最终报错。
- [ ] 添加失败测试：`vif_op_in_progress` 时 `_job_scan` 抛 `vif_op_in_progress`，且不调用 `run_scan`。
- [ ] 观察测试按预期失败，实现有界条件重试和忙时拒绝。
- [ ] 运行扫描、创建、删除相关测试，确认通过。

### Task 3: 设备端持续下载协议

**Files:**
- Modify: `src/bpi_vif_manager/simulation.py`
- Test: `tests/test_simulation.py`

**Interfaces:**
- `normalize_download_urls(urls: str | Sequence[str]) -> tuple[str, ...]`
- `build_start_command(...) -> str` 保留旧单次协议；新增 `build_continuous_start_command(targets, urls, rate_arg, status_path, pid_path, reset=True, *, run_id: str = "run") -> str`
- `build_stop_command(pid_path: str) -> str`，运行标记由 pid path 派生；停止等待 curl 启动锁并验证记录的进程已消失
- `parse_cycle_summaries(status_text: str) -> dict[int, DownloadCycleSummary]`

- [ ] 添加真实 POSIX shell 失败测试：fake curl 记录参数，连续出现多个文件且相邻文件不同；HTTP/失败 curl 后继续下一轮。
- [ ] 添加停止测试：运行标记撤销后循环和 fake curl 均退出；路径和 URL 的 Shell 元字符不注入。
- [ ] 观察测试因当前单次 curl/无停止标记而失败。
- [ ] 实现设备端循环、随机非重复选择、原子每客户端摘要和强停止命令。
- [ ] 运行协议测试，确认真实 shell 测试与解析/引用测试通过。

### Task 4: 持续仿真运行器

**Files:**
- Modify: `src/bpi_vif_manager/webapp/simulation.py`
- Test: `tests/test_web_simulation.py`

**Interfaces:**
- `SimulationSession.start(targets, url: str, rate_mbps: float, *, urls: Sequence[str] | None = None) -> dict`
- `SimulationCapacityError(limit: int, eligible: int, running: int)`
- 行增加 `completed_downloads: int`、`failed_downloads: int`、`current_file: str`、`last_exit_code: int | None`。
- `SimulationSession.active -> bool`，覆盖运行及启动/停止操作。

- [ ] 添加失败测试：收到成功或失败轮次后行仍 running、会话仍运行，计数更新；只有 stop 才终态。
- [ ] 添加失败测试：URL 池写入启动脚本，超过 200 eligible 明确抛容量错误；停止 SSH 失败时保持运行并报错。
- [ ] 添加失败测试：启动/停止期间 `active` 为 True，停止成功后为 False。
- [ ] 观察新测试失败，实现运行器持续语义、容量准入和可靠停止。
- [ ] 更新受旧“一次完成”契约影响的测试为新持续语义，运行完整仿真测试。

### Task 5: API、前端预置池与进度

**Files:**
- Modify: `src/bpi_vif_manager/webapp/device_api.py`
- Modify: `src/bpi_vif_manager/webapp/app.py`
- Modify: `src/bpi_vif_manager/webapp/session.py`
- Modify: `src/bpi_vif_manager/webapp/i18n.py`
- Modify: `webui/src/api.ts`
- Modify: `webui/src/fleet-api.ts`
- Modify: `webui/src/fleet-context.tsx`
- Modify: `webui/src/data/downloadPresets.ts`
- Modify: `webui/src/components/SimulationTab.tsx`
- Modify: `webui/src/components/SimulateSelectedModal.tsx`
- Modify: `webui/src/components/WiredTab.tsx`
- Modify: `webui/src/components/WirelessTab.tsx`
- Modify: `webui/src/i18n/translations.ts`
- Test: `tests/test_web_sim_routes.py`
- Test: `tests/test_fleet_api.py`
- Test: `webui/scripts/simulation-config.test.mjs`

**Interfaces:**
- 请求同时支持 `url: str = ""` 和 `urls: list[str] = []`；`urls` 非空时持续运行，只有旧 `url` 时保留单次语义，至少一个非空。
- `presetDownloadUrls(): string[]` 和 `buildPresetSimulationConfig(clientType, rateLimitMbps, indices)` 为前端唯一预置配置入口。
- `SimConfig` 保存 `urls: string[]`，并保留 `url` 兼容字段。

- [ ] 添加后端失败测试：`urls` 列表被原样传到对应有线/无线会话，缺 url/urls 被拒绝，容量错误带 `sim_capacity_exhausted`。
- [ ] 添加前端失败测试：配置包含全部预置 URL、无重复，旧单 URL 配置迁移为预置池。
- [ ] 观察失败后实现 API 和纯配置 helper，所有开始入口统一使用预置池。
- [ ] 移除单 URL 表单，显示随机持续下载说明；增加当前文件与成功/失败轮次展示。
- [ ] 运行 Python 路由、前端测试和 TypeScript 检查。

### Task 6: 页面关闭期间保持仿真

**Files:**
- Modify: `src/bpi_vif_manager/webapp/shutdown_guard.py`
- Modify: `src/bpi_vif_manager/webapp/app.py`
- Modify: `src/bpi_vif_manager/webapp/fleet.py`
- Modify: `src/bpi_vif_manager/webapp/session.py`
- Modify: `webui/src/i18n/translations.ts`
- Test: `tests/test_shutdown_guard.py`
- Test: `tests/test_web_api.py`
- Test: `tests/test_fleet.py`

**Interfaces:**
- `ShutdownGuard(on_shutdown, grace=10.0, can_auto_shutdown: Callable[[], bool] | None = None)`
- `FleetManager.has_active_or_pending_simulation() -> bool`
- `DeviceSession.has_active_or_pending_simulation() -> bool`

- [ ] 添加失败测试：谓词为 False 时不退出并继续延迟复查，恢复 True 后自动退出；显式 begin_stopping 不受影响。
- [ ] 添加失败测试：活动、启动/停止和断连清理中的仿真均使 fleet 谓词为 True。
- [ ] 观察失败后实现活动谓词、重复延迟检查和 retired 仿真追踪。
- [ ] 更新关闭页面提示，运行生命周期相关测试。

### Task 7: 文档、版本、全量验证与发布

**Files:**
- Modify: `README.md`
- Modify: `pyproject.toml`
- Modify: `webui/package.json`
- Modify: `tests/test_download_presets.py`
- Create: `docs/releases/v1.2.0.md`

- [ ] 更新功能说明，写明持续随机下载、停止、页面关闭、显式退出、200 容量和未实机验证边界。
- [ ] 将旧“默认第一项 URL”测试更新为预置随机池契约，递增版本并编写 Release 说明。
- [ ] 运行 `python -m pytest tests/ -q`、`pnpm test:web`、`pnpm build`、`ruff check src/ tests/`、`ruff format --check src/ tests/`。
- [ ] 同步前端到 `src/bpi_vif_manager/webapp/static`，运行发行包构建/测试；若环境限制则记录。
- [ ] 独立子代理 review 完整 diff，逐项处理发现并复测。
- [ ] 检查 `git diff`/`git status`，只提交任务文件，推送 main 和 `v1.2.0` 标签。
- [ ] 核验 GitHub Actions 与 Release 页面、标签、分发包，完成后给出结果和未实机验证说明。

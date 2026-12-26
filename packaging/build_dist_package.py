r"""Build the distribute-able zip: start.bat + runtime/ + src/ + firmware/.

Folder distribution is the ONLY packaging mode (the PyInstaller exe flow was
retired 2026-12-20): recipients unzip the folder and double-click
``start.bat``, which runs ``runtime\python\python.exe -m
bpi_vif_manager.webapp.launcher`` (``python*._pth`` points at ``..\..\src``).

Flow:

1. verify webapp/static matches webui/dist (stale frontend check)
2. verify the project folder is distributable: start.bat, runtime/ (build it
   with ``packaging/build_portable_runtime.py``), src/, firmware/
3. assemble ``bpi-vif-manager/`` (start.bat + runtime/ + src/ + firmware/ +
   generated 使用说明.txt), dropping ``__pycache__`` junk from src
4. smoke-test the staged tree with its own runtime python (imports the
   launcher exactly like start.bat does)
5. zip to ``dist/bpi-vif-manager-v<version>.zip``

Run: ``python packaging/build_dist_package.py [--version X] [--out PATH]``
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
LAUNCHER_NAME = "start.bat"
STAGE_COPY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
SMOKE = "import bpi_vif_manager.webapp.launcher"


def _force_utf8_stdio() -> None:
    """Print Chinese path names on any locale.

    US CI runners default stdout to cp1252, where printing 使用说明.txt raises
    UnicodeEncodeError and kills the build one line in (reproduced with
    PYTHONIOENCODING=cp1252). UTF-8 encodes everything, and `replace` keeps a
    broken stream from ever aborting a release again.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            pass


README_TEMPLATE = """VIFLEET（Web 版）使用说明
版本: {version}
========================================

一、运行（无需安装任何环境）
--------------------------------
1. 解压本压缩包到任意普通文件夹（如桌面），保持文件夹完整。
2. 双击 start.bat。
3. 浏览器会自动打开工具界面（若未自动打开，手动访问
   http://127.0.0.1:8765 ，端口被占用时自动顺延，以启动后日志为准）。
4. 打开左侧「设备」页 → 点「＋ 添加路由器」，填写地址（如 192.168.1.1）、
   用户名 root、密码后保存；再到顶部设备通道条上点「连接」。
   设备清单会自动记住，下次打开无需重填。
说明：包内 runtime/ 已内置 Python 运行时，无需安装 Python/Node、无需联网。

二、BPi 首次配置（新设备一次性执行）
--------------------------------
将 firmware/ 下的文件传到 BPi 并执行：
  scp firmware/*.apk firmware/setup.sh root@<BPi地址>:/tmp/
  ssh root@<BPi地址> "sh /tmp/setup.sh"
该脚本会配置 ubus 端点、放行 HTTP、并离线安装 tcpdump 与
curl（业务仿真下载所需），无需联网。

三、功能前提与注意事项
--------------------------------
- 业务仿真、抓包、温度/风扇、软件包安装、退出清理等 SSH 类功能，
  需要 BPi 开启 SSH（dropbear，22 端口）；纯 ubus 功能（连接、
  扫描、虚拟无线/有线客户端、系统信息）不受影响。
- 业务仿真需设备已装 curl（见第二节 setup.sh，或用「软件包安装」
  页面上传 firmware/ 中的 .apk 安装）。
- 点击开始仿真后，客户端会从预置文件池中随机下载，完成后继续下一轮，
  直到点击停止业务仿真。关闭浏览器页面不会停止正在运行的仿真。
- 「软件包安装」上传 .apk 时依赖须一并选中、顺序无所谓：离线安装
  不访问软件源，漏依赖会报「缺少依赖包: xxx」；最省事是把
  firmware/ 下的 .apk 全选上传。
- 下载数据在 BPi 上直接丢弃，不占用设备存储。

四、退出（重要）
--------------------------------
请使用左侧导航栏底部的「退出」按钮：会先停止业务仿真，再自动清理 BPi
上本工具创建的虚拟无线/有线客户端与 WAN 抑制标记，然后关闭程序。
关闭浏览器标签页时，若没有活动仿真（确认浏览器弹出的确认框），工具会
按原行为退出并清理；仿真运行期间服务会保持运行以继续下载，重新打开
页面可查看进度或点击停止。直接结束进程则不会清理，下次连接时工具会
自动发现并可一键清理。

五、常见问题
--------------------------------
- 双击start.bat 提示「缺少 runtime 目录」：解压不完整，请把整个
  压缩包完整解压后再运行（不要只拷出单个文件）。
- 没开浏览器/打不开：稍等几秒重试，或手动访问
  http://127.0.0.1:8765 ；仍不行请查看运行日志
  工具目录\\logs\\app.log（与 start.bat 同级）
- 提示「无法通过 SSH 连接设备」：在 BPi 上开启 SSH 服务
  （LuCI「系统→启动项」启用 dropbear，或串口执行
  /etc/init.d/dropbear enable && /etc/init.d/dropbear start）。
- 运行环境：Windows 10/11 64 位 + 自带浏览器，无需 Python/Node。
"""


def check_static_sync(static_dir: Path, dist_dir: Path) -> str | None:
    """None when the served frontend matches webui/dist; else a reason."""
    static_index = static_dir / "index.html"
    dist_index = dist_dir / "index.html"
    if not static_index.is_file():
        return f"missing {static_index}"
    if not dist_index.is_file():
        return f"missing {dist_index} (build the frontend first: cd webui && pnpm build)"
    if static_index.read_bytes() != dist_index.read_bytes():
        return "webapp/static differs from webui/dist (rebuild frontend, then re-copy)"
    static_files = {
        path.relative_to(static_dir): path for path in static_dir.rglob("*") if path.is_file()
    }
    dist_files = {
        path.relative_to(dist_dir): path for path in dist_dir.rglob("*") if path.is_file()
    }
    if set(static_files) != set(dist_files):
        missing = sorted(str(path) for path in set(dist_files) - set(static_files))
        obsolete = sorted(str(path) for path in set(static_files) - set(dist_files))
        return f"frontend asset set differs: missing={missing}, obsolete={obsolete}"
    for relative_path in sorted(static_files):
        if static_files[relative_path].read_bytes() != dist_files[relative_path].read_bytes():
            return f"frontend asset content differs: {relative_path}"
    return None


def check_prereqs(project_root: Path) -> str | None:
    """None when the project folder can ship as-is; else a reason."""
    if not (project_root / LAUNCHER_NAME).is_file():
        return f"missing {project_root / LAUNCHER_NAME}"
    if not (project_root / "runtime" / "python" / "python.exe").is_file():
        return (
            "runtime/ missing or incomplete - build it first: "
            "python packaging/build_portable_runtime.py"
        )
    if not (project_root / "src" / "bpi_vif_manager" / "__init__.py").is_file():
        return f"missing {project_root / 'src' / 'bpi_vif_manager'}"
    firmware = project_root / "firmware"
    if not firmware.is_dir():
        return f"missing {firmware}"
    if not (firmware / "setup.sh").is_file():
        return f"missing {firmware / 'setup.sh'}"
    if not any(firmware.glob("*.apk")):
        return f"no .apk packages in {firmware} (the offline install payload)"
    return None


def write_readme(dest: Path, version: str) -> None:
    dest.write_text(README_TEMPLATE.replace("{version}", version), encoding="utf-8")


def stage_firmware(firmware_dir: Path, dest: Path) -> int:
    """Copy the distributable firmware payload: top-level APKs and setup.sh.

    The working ``firmware/`` folder may also hold local artifacts (device
    flash backups, full firmware images) that must never ship. Returns the
    number of copied files.
    """
    dest.mkdir(parents=True)
    count = 0
    for path in sorted(firmware_dir.iterdir()):
        if path.is_file() and (path.suffix == ".apk" or path.name == "setup.sh"):
            shutil.copy2(path, dest / path.name)
            count += 1
    return count


def stage_package(
    project_root: Path,
    readme_src: Path | None,
    stage_root: Path,
    version: str | None = None,
) -> Path:
    """Assemble stage_root/bpi-vif-manager/{start.bat, runtime/, src/, ...}."""
    if stage_root.exists():
        shutil.rmtree(stage_root)
    root = stage_root / "bpi-vif-manager"
    root.mkdir(parents=True)
    shutil.copy2(project_root / LAUNCHER_NAME, root / LAUNCHER_NAME)
    for name in ("runtime", "src"):
        shutil.copytree(project_root / name, root / name, ignore=STAGE_COPY_IGNORE)
    stage_firmware(project_root / "firmware", root / "firmware")
    if readme_src is not None:
        shutil.copy2(readme_src, root / "使用说明.txt")
    else:
        write_readme(root / "使用说明.txt", version or date.today().isoformat())
    return root


def smoke_test(staged_root: Path) -> str | None:
    """Import the launcher with the staged runtime; None when it works.

    This is exactly what start.bat does, so a green smoke means the extracted
    folder runs on a machine with no Python installed.
    """
    python = staged_root / "runtime" / "python" / "python.exe"
    if not python.is_file():
        return f"missing {python}"
    try:
        proc = subprocess.run(
            [str(python), "-c", SMOKE],
            cwd=staged_root,
            capture_output=True,
            text=True,
            timeout=120,
            # The smoke must not litter the stage with __pycache__: it runs
            # after the (filtered) copy, right before zipping.
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"staged smoke run failed: {e}"
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "").strip() or f"exit code {proc.returncode}"
    return None


def make_zip(stage_root: Path, zip_path: Path) -> int:
    """Zip stage_root's contents (root folder = bpi-vif-manager/). Returns count."""
    if zip_path.exists():
        zip_path.unlink()
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(stage_root.rglob("*")):
            arcname = path.relative_to(stage_root).as_posix()
            if path.is_file():
                zf.write(path, arcname)
                count += 1
            else:
                zf.writestr(arcname + "/", "")
    return count


def resolve_version(cli_version: str | None) -> str:
    """Version label for the zip name and 使用说明: CLI wins, else today."""
    return cli_version if cli_version else date.today().isoformat()


def zip_name(version: str) -> str:
    return f"bpi-vif-manager-v{version}.zip"


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = argparse.ArgumentParser(description="Build the distribution zip")
    parser.add_argument(
        "--out",
        default=None,
        help="output zip path (default: <project>/dist/bpi-vif-manager-v<version>.zip)",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="version label for the zip name and 使用说明 (default: today's date)",
    )
    args = parser.parse_args(argv)

    version = resolve_version(args.version)
    zip_path = Path(args.out) if args.out else (PROJECT / "dist" / zip_name(version))

    # 1. frontend freshness
    reason = check_static_sync(
        PROJECT / "src" / "bpi_vif_manager" / "webapp" / "static",
        PROJECT / "webui" / "dist",
    )
    if reason:
        print(f"[FAIL] frontend not in sync: {reason}")
        return 1
    print("[1/5] frontend static in sync")

    # 2. distributable folder (runtime is a build artifact, not committed)
    reason = check_prereqs(PROJECT)
    if reason:
        print(f"[FAIL] {reason}")
        return 1
    print("[2/5] prerequisites present (start.bat / runtime / src / firmware)")

    # 3. assemble bpi-vif-manager/ inside dist/ (stays in the workspace)
    stage_root = PROJECT / "dist" / "_stage"
    try:
        root = stage_package(PROJECT, None, stage_root, version)
        print(f"[3/5] staged: {root}")

        # 4. the staged folder must boot with its own runtime
        reason = smoke_test(root)
        if reason:
            print(f"[FAIL] staged smoke test: {reason}")
            return 1
        print("[4/5] staged smoke test OK (runtime imports the launcher)")

        # 5. zip
        count = make_zip(stage_root, zip_path)
        size_mb = zip_path.stat().st_size / 1024 / 1024
        print(f"[5/5] zip written: {zip_path} ({size_mb:.1f} MB, {count} entries)")
        print("DONE")
        return 0
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

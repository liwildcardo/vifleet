"""Tests for the folder-distribution package builder (pure functions)."""

from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

# Load by file path: a plain `import packaging.build_dist_package` would hit
# the installed PyPA `packaging` library (regular package wins over the
# repo's namespace dir) and fail on the missing submodule.
_spec = importlib.util.spec_from_file_location(
    "build_dist_package",
    Path(__file__).resolve().parent.parent / "packaging" / "build_dist_package.py",
)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

README_TEMPLATE = mod.README_TEMPLATE
check_static_sync = mod.check_static_sync
check_prereqs = mod.check_prereqs
stage_package = mod.stage_package
smoke_test = mod.smoke_test
write_readme = mod.write_readme


def _fake_project(root: Path) -> Path:
    """Minimal distributable tree: start.bat + runtime + src + firmware."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "start.bat").write_text("@echo off\r\n", encoding="utf-8")
    pydir = root / "runtime" / "python"
    pydir.mkdir(parents=True)
    (pydir / "python.exe").write_bytes(b"MZ fake")
    (pydir / "python312._pth").write_text("Lib\\site-packages\n..\\..\\src\n", encoding="utf-8")
    pkg = root / "src" / "bpi_vif_manager"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    fw = root / "firmware"
    fw.mkdir()
    (fw / "setup.sh").write_text("# setup", encoding="utf-8")
    (fw / "vifleet-sta.sh").write_text("# optional STA profile", encoding="utf-8")
    (fw / "scratch.sh").write_text("# local only", encoding="utf-8")
    (fw / "curl-8.23.0-r1.apk").write_bytes(b"adb")
    return root


def test_static_sync_check(tmp_path):
    static_dir = tmp_path / "static"
    dist_dir = tmp_path / "dist"
    static_dir.mkdir()
    dist_dir.mkdir()
    # missing -> reason
    assert check_static_sync(static_dir, dist_dir) is not None
    # different content -> reason
    (static_dir / "index.html").write_text("<html>A</html>")
    (dist_dir / "index.html").write_text("<html>B</html>")
    assert check_static_sync(static_dir, dist_dir) is not None
    # identical -> None
    (dist_dir / "index.html").write_text("<html>A</html>")
    assert check_static_sync(static_dir, dist_dir) is None


def test_static_sync_detects_changed_asset_contents(tmp_path):
    static_dir = tmp_path / "static"
    dist_dir = tmp_path / "dist"
    (static_dir / "assets").mkdir(parents=True)
    (dist_dir / "assets").mkdir(parents=True)
    (static_dir / "index.html").write_text("<html>A</html>")
    (dist_dir / "index.html").write_text("<html>A</html>")
    (static_dir / "assets" / "app.js").write_text("old")
    (dist_dir / "assets" / "app.js").write_text("new")

    assert check_static_sync(static_dir, dist_dir) is not None


def test_resolve_version_prefers_cli():
    assert mod.resolve_version("0.2.0") == "0.2.0"


def test_resolve_version_defaults_to_today():
    assert mod.resolve_version(None) == date.today().isoformat()


def test_zip_name_embeds_version():
    assert mod.zip_name("0.2.0") == "bpi-vif-manager-v0.2.0.zip"


def test_readme_template_sections():
    needles = ("start.bat", "runtime", "setup.sh", "curl", "SSH", "退出", "缺少依赖包", "全选上传")
    for needle in needles:
        assert needle in README_TEMPLATE, f"使用说明缺少关键点: {needle}"
    # The retired exe flow must not leak back in.
    assert ".exe" not in README_TEMPLATE


def test_readme_template_describes_continuous_simulation_and_active_tab_close():
    assert "随机下载" in README_TEMPLATE
    assert "停止业务仿真" in README_TEMPLATE
    assert "活动仿真" in README_TEMPLATE
    assert "仿真运行期间" in README_TEMPLATE
    assert "关闭浏览器标签页（确认浏览器弹出的确认框）同样会退出工具并清理" not in README_TEMPLATE


def test_check_prereqs_ok_when_folder_is_complete(tmp_path):
    assert check_prereqs(_fake_project(tmp_path)) is None


def test_check_prereqs_names_missing_runtime(tmp_path):
    (tmp_path / "start.bat").write_text("@echo off\r\n", encoding="utf-8")
    reason = check_prereqs(tmp_path)
    assert reason is not None
    assert "runtime" in reason


def test_check_prereqs_requires_firmware_payload(tmp_path):
    project = _fake_project(tmp_path / "proj")
    for apk in (project / "firmware").glob("*.apk"):
        apk.unlink()
    reason = check_prereqs(project)
    assert reason is not None
    assert ".apk" in reason


def test_stage_package_layout_without_pycache(tmp_path):
    project = _fake_project(tmp_path / "proj")
    junk = project / "src" / "bpi_vif_manager" / "__pycache__"
    junk.mkdir()
    (junk / "mod.cpython-312.pyc").write_bytes(b"\x00")
    # Local artifacts living beside the payload must never ship.
    backup = project / "firmware" / "backup-local"
    backup.mkdir()
    (backup / "mtd0.bin").write_bytes(b"\x00")

    stage_root = tmp_path / "stage"
    root = stage_package(project, None, stage_root, version="2026-12-20")

    assert root.name == "bpi-vif-manager"
    assert (root / "start.bat").is_file()
    assert (root / "runtime" / "python" / "python.exe").is_file()
    assert (root / "src" / "bpi_vif_manager" / "__init__.py").is_file()
    assert not (root / "src" / "bpi_vif_manager" / "__pycache__").exists()
    assert (root / "firmware" / "setup.sh").is_file()
    assert not (root / "firmware" / "vifleet-sta.sh").exists()
    assert not (root / "firmware" / "scratch.sh").exists()
    assert (root / "firmware" / "curl-8.23.0-r1.apk").is_file()
    assert not (root / "firmware" / "backup-local").exists()
    readme = (root / "使用说明.txt").read_text(encoding="utf-8")
    assert "2026-12-20" in readme


def test_smoke_test_reports_missing_runtime_python(tmp_path):
    staged = tmp_path / "bpi-vif-manager"
    staged.mkdir()
    (staged / "start.bat").write_text("@echo off\r\n", encoding="utf-8")
    reason = smoke_test(staged)
    assert reason is not None
    assert "python" in reason


def test_write_readme_embeds_version(tmp_path):
    dest = tmp_path / "使用说明.txt"
    write_readme(dest, "2026-11-13")
    text = dest.read_text(encoding="utf-8")
    assert "2026-11-13" in text
    assert "192.168" in text

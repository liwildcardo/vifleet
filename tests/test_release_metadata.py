"""Release metadata and notes contracts for VIFLEET."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def load_release_preflight():
    spec = importlib.util.spec_from_file_location(
        "release_preflight",
        ROOT / "packaging" / "release_preflight.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_python_and_web_versions_match_current_release_notes() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    web_package = json.loads((ROOT / "webui/package.json").read_text(encoding="utf-8"))
    version = project["project"]["version"]
    assert web_package["version"] == version
    notes = (ROOT / f"docs/releases/v{version}.md").read_text(encoding="utf-8")
    assert notes.splitlines()[0] == f"# VIFLEET v{version}"


def test_release_notes_cover_user_sections_and_installation() -> None:
    notes = (ROOT / "docs/releases/v1.1.0.md").read_text(encoding="utf-8")
    for required in [
        "# VIFLEET v1.1.0",
        "## 新增",
        "## 修复",
        "## 升级与使用",
        "start.bat",
        "监控报告",
        "HTML",
        "Markdown",
        "日志导出",
        "data/",
        "正常退出",
    ]:
        assert required in notes


def test_release_notes_do_not_claim_automatic_dut_verdicts() -> None:
    notes = (ROOT / "docs/releases/v1.1.0.md").read_text(encoding="utf-8")
    for false_claim in [
        "报告自动给出 DUT/客户端通过",
        "自动判定 DUT 通过失败",
        "DUT 自动判定报告",
    ]:
        assert false_claim not in notes


def test_release_workflow_runs_web_tests_before_build() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "pnpm test:web" in workflow
    assert workflow.index("pnpm test:web") < workflow.index("pnpm build")


def test_release_workflow_web_commands_fail_independently() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "- name: Install frontend dependencies" in workflow
    assert "- name: Run web tests" in workflow
    assert "- name: Build frontend" in workflow
    assert "run: pnpm install --frozen-lockfile" in workflow
    assert "run: pnpm test:web" in workflow
    assert "run: pnpm build" in workflow


def test_release_workflow_normalizes_version_and_uses_release_notes() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "$tag = $env:TAG" in workflow
    assert '$zip = "dist\\bpi-vif-manager-$tag.zip"' in workflow
    assert '$notes = "docs\\releases\\$tag.md"' in workflow
    assert "if (Test-Path $notes)" in workflow
    assert "gh release create $tag $zip --title $tag --notes-file $notes" in workflow
    assert "免安装使用：下载 zip 完整解压后双击 start.bat" in workflow


def test_release_workflow_does_not_overwrite_existing_release_assets() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "gh release upload $tag $zip --clobber" not in workflow
    assert "gh release upload" not in workflow
    assert "exit $LASTEXITCODE" in workflow


def test_release_workflow_validates_version_and_tag_source() -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert 'python packaging/release_preflight.py versions --version "$env:VERSION"' in workflow
    assert "$tag = $env:TAG" in workflow
    assert 'git fetch --force origin "refs/tags/${tag}:refs/tags/${tag}"' in workflow
    assert (
        "python packaging/release_preflight.py tag --tag $tag --expected-sha $env:GITHUB_SHA"
        in workflow
    )
    assert "--verify-tag --target $env:GITHUB_SHA" in workflow
    assert "$v = $env:TAG.TrimStart('v')" in workflow


def test_release_version_validation_accepts_plain_and_prefixed_input() -> None:
    validate_release_versions = load_release_preflight().validate_release_versions
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = project["project"]["version"]
    assert validate_release_versions(version, ROOT) == f"v{version}"
    assert validate_release_versions(f"v{version}", ROOT) == f"v{version}"


def test_release_version_validation_rejects_wrong_input_and_web_version(tmp_path: Path) -> None:
    validate_release_versions = load_release_preflight().validate_release_versions
    (tmp_path / "webui").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.1.0"\n', encoding="utf-8")
    web_package = tmp_path / "webui/package.json"
    web_package.write_text('{"version": "1.1.0"}', encoding="utf-8")
    with pytest.raises(ValueError):
        validate_release_versions("1.2.3", tmp_path)
    web_package.write_text('{"version": "1.2.0"}', encoding="utf-8")
    with pytest.raises(ValueError):
        validate_release_versions("1.1.0", tmp_path)


def create_tagged_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "release-test@example.invalid"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Release Test"], cwd=repo, check=True)
    (repo / "file.txt").write_text("first", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "first"], cwd=repo, check=True)
    first = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "tag", "-a", "v1.1.0", "-m", "release"], cwd=repo, check=True)
    return repo, first


def test_tag_commit_verification_accepts_matching_tag(tmp_path: Path) -> None:
    verify_tag_commit = load_release_preflight().verify_tag_commit
    repo, commit = create_tagged_repo(tmp_path)
    assert verify_tag_commit("v1.1.0", commit, repo) == commit


def test_tag_commit_verification_rejects_wrong_commit(tmp_path: Path) -> None:
    verify_tag_commit = load_release_preflight().verify_tag_commit
    repo, first = create_tagged_repo(tmp_path)
    (repo / "file.txt").write_text("second", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "second"], cwd=repo, check=True)
    second = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert first != second
    with pytest.raises(ValueError):
        verify_tag_commit("v1.1.0", second, repo)


def test_tag_commit_verification_rejects_missing_tag(tmp_path: Path) -> None:
    verify_tag_commit = load_release_preflight().verify_tag_commit
    repo, commit = create_tagged_repo(tmp_path)
    with pytest.raises(ValueError):
        verify_tag_commit("v9.9.9", commit, repo)

"""Data-quality gate for the preset download catalog (frontend data).

The catalog is a pure simulation-usability list: every entry must be a
50-500 MB file that survived a FULL rate-limited (128K) download on the
real BPi path, with the audit record kept in probe-results-3.json. This
pins the mechanical parts: count floor, distinct files, size band, site
diversity, per-entry audit traceability, and no churny "latest" URLs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
PRESETS_TS = ROOT / "webui" / "src" / "data" / "downloadPresets.ts"
PROBE_JSON = ROOT / "probe-results-3.json"

ENTRY_RE = re.compile(r"^\s*(\{.*\}),?\s*$", re.M)


def load_presets() -> list[dict]:
    text = PRESETS_TS.read_text(encoding="utf-8")
    return [json.loads(m) for m in ENTRY_RE.findall(text)]


def test_entry_count_floor():
    assert len(load_presets()) >= 15


def test_all_entries_are_distinct_files():
    """No padding with the same file mirrored on N sites."""
    presets = load_presets()
    basenames = [unquote(urlparse(p["url"]).path).rsplit("/", 1)[-1].lower() for p in presets]
    dupes = {b for b in basenames if basenames.count(b) > 1}
    assert not dupes, f"duplicate files in catalog: {sorted(dupes)}"


def test_sizes_are_reasonable():
    for p in load_presets():
        assert 50_000_000 <= p["bytes"] <= 500_000_000, p


def test_site_diversity_floor():
    assert len({p["site"] for p in load_presets()}) >= 10


def test_every_entry_has_passing_slow_test():
    probes = {r["url"]: r for r in json.loads(PROBE_JSON.read_text(encoding="utf-8"))}
    for p in load_presets():
        rec = probes.get(p["url"])
        assert rec is not None, f"not audited: {p['url']}"
        slow = rec.get("slow_test", {})
        assert slow.get("result") == "PASS_FULL", p["url"]
        assert slow.get("rate_limit") == "128K", p["url"]
        assert rec["size"] == p["bytes"], p["url"]


def test_no_latest_urls():
    for p in load_presets():
        assert "latest" not in p["url"].lower(), p["url"]


def test_entry_regex_tolerates_missing_trailing_comma():
    line = '  {"site": "x", "name": "y", "url": "https://e/z", "bytes": 1}'
    assert ENTRY_RE.search(line), "gate would silently skip an entry without a trailing comma"


def test_static_bundle_matches_catalog():
    """The served bundle must contain the current catalog (rebuild after edits)."""
    static = ROOT / "src" / "bpi_vif_manager" / "webapp" / "static" / "assets"
    bundles = sorted(static.glob("index-*.js"))
    assert bundles, "no built frontend bundle found"
    bundle = bundles[-1].read_text(encoding="utf-8")
    for p in load_presets():
        assert p["url"] in bundle, f"stale bundle (rebuild webui): missing {p['url']}"


def test_simulation_uses_verified_random_preset_pool():
    """Every UI start must use the complete audited pool, never one manual URL."""
    tab = (ROOT / "webui" / "src" / "components" / "SimulationTab.tsx").read_text(
        encoding="utf-8"
    )
    helper = (ROOT / "webui" / "src" / "simulation-config.ts").read_text(encoding="utf-8")
    assert "buildPresetSimulationConfig" in tab
    assert "presetDownloadUrls" in helper
    assert "downloadPresets.length === 0" in tab
    presets = load_presets()
    assert len(presets) >= 15, "verified preset catalog is incomplete"
    assert len({preset["url"] for preset in presets}) == len(presets)

"""Inventory quarantined reports and detect obvious new cross-boundary JSON reports.

This is a static guard, not a general information-flow proof. Existing structural
readers are pinned as complete source files so changes require explicit review.
The scan reports paths only, never values from research reports.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, cast

_ROOT = Path(__file__).resolve().parents[2]
_CONFIRMED = "CONFIRMED_HOLDOUT_OVERLAP_EMPIRICAL"
_MANUAL = "NEEDS_MANUAL_REVIEW"
_TARGET = "docs/research/p638-k10-k20-layout-search-r1.json"
# Pin the triage inventory and the names of the other reviewed research files.
# Adding a file requires registering it or deliberately reviewing this pin.
_INVENTORY_SHA256 = "f4937fb1c131dc017894a64f639e855efadd56d5ad1df0308611f8d6a5aa6675"
_OTHER_NAMES_SHA256 = "881f2b8cff50c2c99749c2191a3a59fa4cb839fb1bd725c992b799dcb15a24e1"
# The first file names an output. The other two extract only layout and
# provenance fields; the latter also hashes the complete source for provenance.
_REVIEWED_SOURCES = {
    "src/lottolab/research/p638_k10_k20_layout_search_r1.py": (
        "66112c9732bc9650982cc8e193b71d7ab1136a808aac39e152b64e9e622651fc"
    ),
    "src/lottolab/research/p638_k10_k20_layout_search_r2.py": (
        "5da94f30180682f0f76316f55bfe0f7ea35de423a51e4eda5f698258555a91f7"
    ),
    "src/lottolab/research/p638_full_history_layout_backtest_r1.py": (
        "de5e2443fa2c2a4838c265f85bc0bd6ada0d65dda021ff6306de44c5ceb338c8"
    ),
}
_PERFORMANCE = re.compile(
    r"(?:^|_)(?:wins?|win_rate|success_rate|hit_rate|p_value|p_one_sided)(?:_|$)", re.I
)
_DRAW_KEY = re.compile(r"(?:draw|issue)", re.I)


def _manifest() -> dict[str, Any]:
    return json.loads((_ROOT / "config/research_holdout_quarantine.json").read_text())


def _pairs(value: Any) -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        return [(str(key), item) for key, item in mapping.items()] + [
            pair for item in mapping.values() for pair in _pairs(item)
        ]
    if isinstance(value, list):
        return [pair for item in cast(list[Any], value) for pair in _pairs(item)]
    return []


def _beyond(value: Any, bounds: dict[str, int], game: str | None = None) -> bool:
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        explicit = mapping.get("lottery_type", mapping.get("game"))
        if isinstance(explicit, str) and explicit in bounds:
            game = explicit
        for key, item in mapping.items():
            context = key if key in bounds else game
            if _DRAW_KEY.search(key):
                values = cast(list[Any], item) if isinstance(item, list) else [item]
                for draw in values:
                    raw = str(draw)
                    if re.fullmatch(r"\d{9}", raw) and int(raw) > bounds.get(
                        context or "", min(bounds.values())
                    ):
                        return True
            if _beyond(item, bounds, context):
                return True
    elif isinstance(value, list):
        return any(_beyond(item, bounds, game) for item in cast(list[Any], value))
    return False


def _unregistered_reports(root: Path, registered: set[str], bounds: dict[str, int]) -> list[str]:
    found: list[str] = []
    for report in sorted((root / "docs/research").rglob("*.json")):
        relative = report.relative_to(root).as_posix()
        if relative in registered:
            continue
        try:
            value = json.loads(report.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise AssertionError(f"Cannot inspect research JSON: {relative}") from exc
        if any(_PERFORMANCE.search(key) for key, _ in _pairs(value)) and _beyond(value, bounds):
            found.append(relative)
    return found


def test_manifest_is_exact_well_formed_and_present() -> None:
    manifest = _manifest()
    assert set(manifest) == {"entries", "structural_extraction"}
    entries = manifest["entries"]
    assert len(entries) == 136
    normalized = json.loads(json.dumps(entries))
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == _INVENTORY_SHA256
    names = [entry["path"] for entry in entries]
    assert names == sorted(set(names))
    assert sum(entry["category"] == _CONFIRMED for entry in entries) == 3
    assert sum(entry["category"] == _MANUAL for entry in entries) == 133
    for entry in entries:
        assert set(entry) == {"path", "category"}
        name = entry["path"]
        parsed = PurePosixPath(name)
        assert not parsed.is_absolute() and ".." not in parsed.parts and parsed.as_posix() == name
        assert name.startswith("docs/research/") and not any(c in name for c in "*?[]\\")
        assert (_ROOT / name).is_file(), name
    assert {e["path"] for e in entries if e["category"] == _CONFIRMED} >= {_TARGET}
    assert set(manifest["structural_extraction"]) == {_TARGET}
    assert manifest["structural_extraction"][_TARGET]["fields"] == [
        "results[].K",
        "results[].tickets",
        "results[].layout_sha256",
        "results[].p_layout.exact",
        "results[].search.draw_data_used_for_selection",
    ]


def _other_names_digest(root: Path, registered: set[str]) -> str:
    names = sorted(
        file.relative_to(root).as_posix()
        for file in (root / "docs/research").rglob("*")
        if file.is_file() and file.relative_to(root).as_posix() not in registered
    )
    return hashlib.sha256("\n".join(names).encode()).hexdigest()


def test_new_research_files_require_review() -> None:
    registered = {entry["path"] for entry in _manifest()["entries"]}
    assert _other_names_digest(_ROOT, registered) == _OTHER_NAMES_SHA256


def test_new_file_changes_reviewed_inventory(tmp_path: Path) -> None:
    folder = tmp_path / "docs/research"
    folder.mkdir(parents=True)
    before = _other_names_digest(tmp_path, set())
    (folder / "new.md").write_text("New research file", encoding="utf-8")
    assert _other_names_digest(tmp_path, set()) != before


def test_confirmed_references_are_reviewed_and_unchanged() -> None:
    entries = _manifest()["entries"]
    stems = {Path(e["path"]).name for e in entries if e["category"] == _CONFIRMED}
    found: set[str] = set()
    for file in (_ROOT / "src/lottolab").rglob("*.py"):
        source = file.read_text(encoding="utf-8")
        if any(stem in source for stem in stems):
            relative = file.relative_to(_ROOT).as_posix()
            found.add(relative)
            assert relative in _REVIEWED_SOURCES, relative
            assert hashlib.sha256(file.read_bytes()).hexdigest() == _REVIEWED_SOURCES[relative], (
                relative
            )
    assert found == set(_REVIEWED_SOURCES)


def test_research_json_has_no_unregistered_cross_boundary_reports() -> None:
    boundaries = json.loads((_ROOT / "config/holdout_boundaries.json").read_text())
    bounds = {game: int(config["selection_end"]) for game, config in boundaries.items()}
    registered = {entry["path"] for entry in _manifest()["entries"]}
    assert _unregistered_reports(_ROOT, registered, bounds) == []


def test_new_unregistered_report_is_detected(tmp_path: Path) -> None:
    report = tmp_path / "docs/research/unreviewed.json"
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"game": "EXAMPLE", "last_draw": "100000002", "win_rate": 0.5}))
    assert _unregistered_reports(tmp_path, set(), {"EXAMPLE": 100000001}) == [
        "docs/research/unreviewed.json"
    ]
    assert (
        _unregistered_reports(tmp_path, {"docs/research/unreviewed.json"}, {"EXAMPLE": 100000001})
        == []
    )

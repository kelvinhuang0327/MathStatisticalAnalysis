"""Only the promotion gate may open the holdout file.

Research code and tools get their experiment cap from ``draw_upper_bound``.
Naming the holdout file, its retention draw list, or ``load_boundaries``
anywhere else is a direct read that bypasses the read-mode gate.
"""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SCANNED = ("src/lottolab", "tools")
_PATTERN = re.compile(r"holdout_boundaries|holdout_draw_ids|\bload_boundaries\b")

# The gate itself, the repository read guard that calls it, and the
# Owner-run promotion tool that reads the retention draws by design. The
# freshness tool names the config as an import dependency but never reads its
# contents; actual reads still go through the repository read guard.
_ALLOWED = frozenset(
    {
        "src/lottolab/application/holdout/promotion.py",
        "src/lottolab/infrastructure/persistence/repositories.py",
        "tools/msa_promote.py",
        "tools/msa_main_freshness.py",
    }
)


def _offenders(root: Path) -> list[str]:
    found: list[str] = []
    for top in _SCANNED:
        for path in sorted((root / top).rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            if relative in _ALLOWED:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if _PATTERN.search(line):
                    found.append(f"{relative}:{number}: {line.strip()}")
    return found


def test_only_the_gate_reads_the_holdout_file() -> None:
    assert _offenders(_ROOT) == []


def test_scan_catches_a_direct_read(tmp_path: Path) -> None:
    tool = tmp_path / "tools" / "msa_example.py"
    tool.parent.mkdir(parents=True)
    tool.write_text('CONFIG = Path("config") / "holdout_boundaries.json"\n', encoding="utf-8")
    (tmp_path / "src" / "lottolab").mkdir(parents=True)
    assert _offenders(tmp_path) == [
        'tools/msa_example.py:1: CONFIG = Path("config") / "holdout_boundaries.json"'
    ]


def test_allowed_files_exist() -> None:
    for relative in _ALLOWED:
        assert (_ROOT / relative).is_file(), relative

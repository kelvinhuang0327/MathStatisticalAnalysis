"""Keep every cutover production worktree path in the protection manifest."""

import ast
from pathlib import Path


def test_cutover_production_worktrees_are_protected() -> None:
    repo = Path(__file__).resolve().parents[2]
    cutover_path = repo / "tools/b649_production_cutover.py"
    protected_path = repo / "tools/protected_paths.txt"
    cutover_tree = ast.parse(cutover_path.read_text(encoding="utf-8"))
    protected_paths = {
        line.strip().rstrip("/")
        for line in protected_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    production_marker = "/.worktrees/MathStatisticalAnalysis/B649_PRODUCTION_"
    production_paths = {
        node.value.rstrip("/")
        for node in ast.walk(cutover_tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and production_marker in node.value
    }

    assert production_paths
    assert production_paths <= protected_paths
    production_root = next(
        path.split("/B649_PRODUCTION_", maxsplit=1)[0] for path in sorted(production_paths)
    )
    scheduled_production_path = (
        f"{production_root}/B649_PRODUCTION_56c9715ca60bb9af3afe3b5faae83b0dc0471d8f"
    )
    assert scheduled_production_path in protected_paths

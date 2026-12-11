"""One command to regenerate or check the API contract snapshots (plan task C3)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from tools import msa_regen_snapshots as regen

DOCUMENT: dict[str, object] = {"openapi": "3.1.0", "info": {"title": "樂透"}}


def _run(root: Path, *args: str, node: str | None = None) -> int:
    return regen.main(list(args), root=root, document=lambda: DOCUMENT, find_node=lambda: node)


def _root(tmp_path: Path) -> Path:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "frontend" / "scripts").mkdir(parents=True)
    return tmp_path


def test_rewrites_a_stale_contract_in_the_committed_format(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    contract = root / "contracts" / "openapi.json"
    contract.write_text("{}\n", encoding="utf-8")

    assert _run(root) == 0
    assert contract.read_text(encoding="utf-8") == json.dumps(
        DOCUMENT, indent=2, ensure_ascii=False
    ) + "\n"
    output = capsys.readouterr()
    assert "was rewritten" in output.out
    assert "node not found" in output.err


def test_check_reports_stale_without_writing(tmp_path: Path) -> None:
    root = _root(tmp_path)
    contract = root / "contracts" / "openapi.json"
    contract.write_text("{}\n", encoding="utf-8")
    assert _run(root, "--check") == 1
    assert contract.read_text(encoding="utf-8") == "{}\n"

    contract.write_text(regen.render_contract(DOCUMENT), encoding="utf-8")
    assert _run(root, "--check") == 0


def test_declaration_generator_failure_fails_the_check(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "contracts" / "openapi.json").write_text(
        regen.render_contract(DOCUMENT), encoding="utf-8"
    )
    generator = root / "frontend" / "scripts" / "generate-openapi-types.mjs"
    # Stand in for Node.js with Python: a "generator" that is stale under --check.
    generator.write_text("import sys\nsys.exit(1 if '--check' in sys.argv else 0)\n")

    assert _run(root, "--check", node=sys.executable) == 1
    assert _run(root, node=sys.executable) == 0


def test_refuses_a_lottolab_imported_from_another_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def foreign() -> dict[str, object]:
        raise RuntimeError("lottolab is imported from elsewhere")

    assert regen.main([], root=_root(tmp_path), document=foreign, find_node=lambda: None) == 2
    assert "imported from elsewhere" in capsys.readouterr().err


def test_shard_check_failure_fails_the_command(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "contracts" / "openapi.json").write_text(
        regen.render_contract(DOCUMENT), encoding="utf-8"
    )
    (root / "tools").mkdir()
    shards = root / "tools" / "backend_test_shards.py"
    shards.write_text("import sys\nsys.exit(1)\n")
    assert _run(root, "--check", "--shards") == 1
    shards.write_text("import sys\nsys.exit(0)\n")
    assert _run(root, "--check", "--shards") == 0

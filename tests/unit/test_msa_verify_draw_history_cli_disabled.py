"""The historical verification CLI must not access unbounded sources."""

from __future__ import annotations

from pathlib import Path
from typing import NoReturn

import pytest
from tools import msa_verify_draw_history as verify


@pytest.mark.parametrize("use_cache", [False, True])
def test_cli_refuses_before_any_source_or_output_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    use_cache: bool,
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("disabled CLI must not access data sources")

    monkeypatch.setattr(verify, "run", forbidden)
    monkeypatch.setattr(verify, "database_rows", forbidden)
    monkeypatch.setattr(verify, "official_month", forbidden)
    output = tmp_path / "not-created"
    args = ["--db", str(tmp_path / "unused.db"), "--out-dir", str(output)]
    if use_cache:
        args.extend(["--official-cache", str(tmp_path / "unused.json")])

    assert verify.main(args) == 2
    assert "holdout-safe" in capsys.readouterr().err
    assert not output.exists()

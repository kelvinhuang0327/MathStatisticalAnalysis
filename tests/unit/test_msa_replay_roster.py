from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from tools import msa_replay_roster as roster_tool
from tools.msa_replay_freshness import build_report

from lottolab.application.holdout.promotion import DrawReadMode


def _write_json(path: Path, value: Any) -> Path:
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ids_sha256(draw_ids: list[str]) -> str:
    return hashlib.sha256("".join(f"{draw_id}\n" for draw_id in draw_ids).encode()).hexdigest()


def _draws() -> list[dict[str, str]]:
    return [
        {"draw_number": "99000099", "draw_date": "2010-12-31"},
        {"draw_number": "100000001", "draw_date": "2011-01-02"},
    ]


def _bundle(tmp_path: Path, *, draws: list[dict[str, str]] | None = None) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    selected_draws = _draws() if draws is None else draws
    draw_ids = [row["draw_number"] for row in selected_draws]
    draw_dates = [row["draw_date"] for row in selected_draws]
    source_hash = "a" * 64
    completeness_hash = "b" * 64
    manifest_path = _write_json(
        tmp_path / "manifest.json",
        {
            "schema_version": 1,
            "selection_index": {
                # This path intentionally does not exist; the converter must never open it.
                "database": {"path": "missing-selection.sqlite3", "sha256": source_hash},
                "start_date": min(draw_dates),
                "end_date": max(draw_dates),
                "expected_count": len(selected_draws),
                "expected_draw_ids_sha256": _ids_sha256(draw_ids),
                "index_complete": True,
                "completeness_evidence_sha256": completeness_hash,
            },
            "replay_sources": [],
            "replay_sources_complete": False,
            "replay_sources_completeness_evidence_sha256": "c" * 64,
            "planning": {},
        },
    )
    manifest_hash = _sha256(manifest_path)
    payload_path = _write_json(
        tmp_path / "payload.json",
        {
            "draws": selected_draws,
            "latest": 1,
            "index_complete": True,
            "execution_version": "synthetic-execution",
            "datasets": {"ordinary": None, "cohort": None},
            "completed": [],
            "in_flight": [],
            "failed": [],
            "evidence_complete": False,
        },
    )
    diagnostics_path = _write_json(
        tmp_path / "diagnostics.json",
        {
            "schema_version": 1,
            "manifest_sha256": manifest_hash,
            "selection_cutoff_enforced": True,
            "selection_index": {
                "source_sha256": source_hash,
                "manifest_expected_count": len(selected_draws),
                "observed_count": len(selected_draws),
                "observed_draw_ids_sha256": _ids_sha256(draw_ids),
                "duplicate_draw_id_count": 0,
                "duplicate_draw_date_count": 0,
                "missing_period_gap_count": 0,
                "upper_bound_violation_count": 0,
                "completeness_evidence_sha256": completeness_hash,
                "completeness_basis": roster_tool.COMPLETENESS_BASIS,
                "issues": [],
            },
        },
    )
    proof_path = _write_json(
        tmp_path / "integrity-proof.json",
        {
            "schema_version": 1,
            "attestation_source": "caller_attestation",
            "artifact_sha256": {
                "payload": _sha256(payload_path),
                "diagnostics": _sha256(diagnostics_path),
                "manifest": manifest_hash,
            },
        },
    )
    paths = {
        "payload": payload_path,
        "diagnostics": diagnostics_path,
        "manifest": manifest_path,
        "integrity-proof": proof_path,
    }
    hashes = {label: _sha256(path) for label, path in paths.items()}
    return {"paths": paths, "hashes": hashes, "output": tmp_path / "roster.json"}


def _argv(bundle: dict[str, Any], *, output: Path | None = None) -> list[str]:
    args: list[str] = []
    for label in ("payload", "diagnostics", "manifest", "integrity-proof"):
        args.extend((f"--{label}", str(bundle["paths"][label])))
        args.extend((f"--{label}-sha256", bundle["hashes"][label]))
    args.extend(("--output", str(bundle["output"] if output is None else output)))
    return args


def _invoke(
    bundle: dict[str, Any],
    *,
    monkeypatch: pytest.MonkeyPatch,
    cutoff: int = 100_000_001,
    output: Path | None = None,
) -> int:
    def synthetic_cutoff(_lottery: str, _mode: DrawReadMode) -> int:
        return cutoff

    monkeypatch.setattr(roster_tool, "draw_upper_bound", synthetic_cutoff)
    return roster_tool.main(_argv(bundle, output=output))


def test_valid_roster_is_accepted_by_freshness_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _bundle(tmp_path)

    assert _invoke(bundle, monkeypatch=monkeypatch) == 0
    roster = json.loads(bundle["output"].read_text(encoding="utf-8"))
    assert roster["lottery_type"] == "BIG_LOTTO"
    assert roster["draw_ids"] == ["99000099", "100000001"]
    assert roster["scope"] == {
        "type": "EXPERIMENT",
        "boundary_status": "LEGAL",
        "selection_end_draw_id": "100000001",
        "completeness_source": "caller_attestation",
        "completeness_evidence_sha256": "b" * 64,
        "official_originals_independently_verified": False,
    }

    strategy_input = _write_json(
        tmp_path / "synthetic-strategy.json",
        {
            "schema_version": 1,
            "stage": "stage",
            "records": [
                {
                    "lottery_type": "BIG_LOTTO",
                    "strategy_id": "synthetic_strategy",
                    "strategy_version": "v1",
                    "execution_version": "synthetic-execution",
                    "data_identity": "synthetic-data",
                    "run_id": "synthetic-run",
                    "window": "FULL",
                    "ticket_count": 1,
                    "draw_ids": ["99000099"],
                    "observed_at": "2026-12-01T00:00:00+00:00",
                }
            ],
        },
    )
    report = build_report(
        roster_path=bundle["output"],
        stage_evidence_paths=(("stage", strategy_input),),
    )
    assert report["roster"]["status"] == "LEGAL_EXPERIMENT_ROSTER"
    assert report["roster"]["selection_end_draw_id"] == "100000001"
    assert report["strategy_count"] == 1
    assert report["strategies"][0]["identity"]["strategy_id"] == "synthetic_strategy"


@pytest.mark.parametrize(
    ("draws", "cutoff", "expected_reason"),
    [
        (
            [
                {"draw_number": "99000099", "draw_date": "2010-12-31"},
                {"draw_number": "99000099", "draw_date": "2010-12-31"},
            ],
            99_000_099,
            "duplicate draw_number",
        ),
        (
            [
                {"draw_number": "99000099", "draw_date": "2010-12-28"},
                {"draw_number": "99000101", "draw_date": "2010-12-31"},
            ],
            99_000_101,
            "missing draw period",
        ),
    ],
)
def test_duplicate_or_missing_period_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    draws: list[dict[str, str]],
    cutoff: int,
    expected_reason: str,
) -> None:
    bundle = _bundle(tmp_path, draws=draws)

    with pytest.raises(SystemExit) as error:
        _invoke(bundle, monkeypatch=monkeypatch, cutoff=cutoff)

    assert error.value.code == 2
    assert expected_reason in capsys.readouterr().err
    assert not bundle["output"].exists()


def test_last_draw_must_match_selection_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = _bundle(tmp_path)

    with pytest.raises(SystemExit) as error:
        _invoke(bundle, monkeypatch=monkeypatch, cutoff=100_000_002)

    assert error.value.code == 2
    assert "does not match the configured selection cutoff" in capsys.readouterr().err
    assert not bundle["output"].exists()


@pytest.mark.parametrize("false_field", ["manifest", "payload"])
def test_false_index_complete_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    false_field: str,
) -> None:
    bundle = _bundle(tmp_path)
    source_path = bundle["paths"]["manifest" if false_field == "manifest" else "payload"]
    document = json.loads(source_path.read_text(encoding="utf-8"))
    if false_field == "manifest":
        document["selection_index"]["index_complete"] = False
    else:
        document["index_complete"] = False
    _write_json(source_path, document)
    bundle = _refresh_bundle_hashes(bundle)

    with pytest.raises(SystemExit) as error:
        _invoke(bundle, monkeypatch=monkeypatch)

    assert error.value.code == 2
    assert "index_complete is not true" in capsys.readouterr().err
    assert not bundle["output"].exists()


def _refresh_bundle_hashes(bundle: dict[str, Any]) -> dict[str, Any]:
    hashes = {label: _sha256(path) for label, path in bundle["paths"].items()}
    proof_path = bundle["paths"]["integrity-proof"]
    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    proof["artifact_sha256"] = {
        label: hashes[label] for label in ("payload", "diagnostics", "manifest")
    }
    _write_json(proof_path, proof)
    hashes["integrity-proof"] = _sha256(proof_path)
    return {**bundle, "hashes": hashes}


def test_hash_drift_is_rejected_without_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = _bundle(tmp_path)
    bundle["hashes"]["payload"] = "0" * 64

    with pytest.raises(SystemExit) as error:
        _invoke(bundle, monkeypatch=monkeypatch)

    assert error.value.code == 2
    assert "payload SHA-256 mismatch" in capsys.readouterr().err
    assert not bundle["output"].exists()


def test_existing_output_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = _bundle(tmp_path)
    bundle["output"].write_text("preserve", encoding="utf-8")

    with pytest.raises(SystemExit) as error:
        _invoke(bundle, monkeypatch=monkeypatch)

    assert error.value.code == 2
    assert "output already exists" in capsys.readouterr().err
    assert bundle["output"].read_text(encoding="utf-8") == "preserve"


def test_payload_alone_cannot_create_a_legal_roster(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload_path = _write_json(
        tmp_path / "payload-only.json",
        {"draws": _draws(), "index_complete": True},
    )
    output = tmp_path / "must-not-exist.json"

    with pytest.raises(SystemExit) as error:
        roster_tool.main(
            [
                "--payload",
                str(payload_path),
                "--payload-sha256",
                _sha256(payload_path),
                "--output",
                str(output),
            ]
        )

    assert error.value.code == 2
    assert "required" in capsys.readouterr().err
    assert not output.exists()

"""Every frontend API response validator has an explicit response-test disposition."""

from __future__ import annotations

import re
from pathlib import Path

_RESPONSE_VALIDATOR = re.compile(
    r"\bfunction\s+is[A-Z][A-Za-z0-9_]*\s*\(\s*value\s*:\s*unknown\b"
)

_RESPONSE_VALIDATOR_COVERAGE = {
    "b649CanonicalForecast.ts": (
        "TestClient canonical artifact and fetchB649CanonicalForecast loader."
    ),
    "b649MultiTicketRecords.ts": (
        "TestClient B649 summary and fetchB649MultiTicketSummary loader."
    ),
    "b649NativeForecast.ts": (
        "Fixed synthetic SQLite snapshot and fetchB649NativeForecast loader."
    ),
    "b649ResearchBacktests.ts": (
        "TestClient V2 summary and fetchB649ResearchBacktestSummary loader."
    ),
    "drawData.ts": "TestClient committed synthetic draw and listDraws loader.",
    "historicalImports.ts": (
        "TestClient synthetic run and listHistoricalImportRuns loader."
    ),
    "historicalPrefixAnalytics.ts": (
        "TestClient synthetic analysis result and rankings loader."
    ),
    "historicalResults.ts": (
        "TestClient synthetic strategy summary and listHistoricalRunStrategies loader."
    ),
    "historicalSuccessWindows.ts": (
        "TestClient run response and listHistoricalRuns loader using shared fixture."
    ),
    "layoutWinProbability.ts": (
        "LDT1 backend snapshot for three lotteries and queryLayoutDecisionTable loader."
    ),
    "liveZoneSplitBets.ts": (
        "Deterministic injected TestClient generator and generateLiveZoneSplitBets loader."
    ),
    "multiWindowSuccessWindows.ts": (
        "TestClient synthetic source and getT539MultiWindowSuccessWindows loader."
    ),
    "p638Historical.ts": "TestClient synthetic P638 run and listP638Runs loader.",
    "rankingMatrix.ts": (
        "Prior official ranking response fixture coverage is retained."
    ),
    "rankingPreview.ts": "Prior official ranking preview response tests are retained.",
    "replayBackfill.ts": (
        "TestClient synthetic inventory and listReplayBackfillStrategies loader."
    ),
    "replayPortfolioRankings.ts": (
        "Generated scoring artifact TestClient response and ranking loader."
    ),
    "replayScoringProjections.ts": (
        "Generated scoring artifact TestClient response and aggregate loader."
    ),
    "strategies.ts": "TestClient catalog response and listStrategies loader; overview too.",
    "strategyEvidence.ts": "TestClient synthetic evidence and queryStrategyEvidence loader.",
    "strategyMatrixStructural.ts": (
        "TestClient pinned structural response and queryStrategyMatrixStructural loader."
    ),
    "t539Historical.ts": "TestClient synthetic T539 run and listT539Runs loader.",
}


def _response_validator_modules(api_dir: Path) -> set[str]:
    return {
        path.name
        for path in api_dir.glob("*.ts")
        if not path.name.endswith(".test.ts")
        and _RESPONSE_VALIDATOR.search(path.read_text(encoding="utf-8")) is not None
    }


def test_every_response_validator_has_an_explicit_test_or_exemption() -> None:
    project_root = Path(__file__).resolve().parents[2]
    api_dir = project_root / "frontend/src/api"
    actual = _response_validator_modules(api_dir)
    expected = set(_RESPONSE_VALIDATOR_COVERAGE)

    assert actual == expected, (
        "frontend/src/api response-validator coverage changed; add a real backend-response "
        f"test or a specific reason. Missing dispositions: {sorted(actual - expected)}; "
        f"stale dispositions: {sorted(expected - actual)}"
    )
    assert all(reason.strip() for reason in _RESPONSE_VALIDATOR_COVERAGE.values())


def test_validator_scan_flags_a_new_uncovered_api_module(tmp_path: Path) -> None:
    api_dir = tmp_path / "frontend" / "src" / "api"
    api_dir.mkdir(parents=True)
    (api_dir / "uncoveredValidator.ts").write_text(
        "function isUncoveredResponse(value: unknown): value is { ok: boolean } { "
        "return typeof value === 'object' && value !== null }\n",
        encoding="utf-8",
    )

    assert _response_validator_modules(api_dir) - set(_RESPONSE_VALIDATOR_COVERAGE) == {
        "uncoveredValidator.ts"
    }

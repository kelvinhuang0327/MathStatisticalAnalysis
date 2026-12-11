"""Durable local launchd orchestration for the B649 Goal-C forward loop.

This helper owns scheduling mechanics only.  Strategy definitions, prediction
generation, official draw ingestion, outcome binding, scoring, and reporting
remain delegated to the existing LottoLab implementations.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import plistlib
import re
import sqlite3
import ssl
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from inspect import signature
from pathlib import Path
from typing import ClassVar, Protocol, cast
from urllib.error import URLError  # noqa: F401  # pyright: ignore[reportUnusedImport]
from urllib.request import Request
from uuid import uuid4

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lottolab.application.b649_canonical_forecast_materialization import (
    CanonicalForecastAuthorityPort,
    CanonicalForecastCutoff,
    CanonicalForecastMaterializationError,
    CanonicalForecastMaterializationRequest,
    CanonicalForecastMaterializationResult,
    CanonicalForecastTarget,
    CanonicalHistoryIdentity,
    ImplementationIdentity,
    ImplementationSource,
    PersistedForecastPrediction,
    RegisteredForecastStream,
    build_forecast_health,
    materialize_canonical_forecast,
)
from lottolab.application.draw_automation import DrawSyncRequest
from lottolab.application.forward_auto_cycle_core import ForwardAutoCycleCore
from lottolab.application.schedule_sync import (
    OfficialScheduleSyncError,
    OfficialScheduleUnavailableError,
    SynchronizeOfficialSchedule,
)
from lottolab.application.use_cases.draw_automation import ScheduledDrawSync
from lottolab.domain.b649_canonical_consensus import (
    CANONICAL_CONSENSUS_METHOD_ID,
    CANONICAL_CONSENSUS_METHOD_VERSION,
)
from lottolab.domain.draw_data_integrity import DrawDataIntegrityStatus
from lottolab.domain.draws import LotteryType
from lottolab.domain.ingestion import IngestionRunStatus
from lottolab.domain.pre_outcome_target import TargetAnnouncement
from lottolab.infrastructure.b649_canonical_forecast_writer import (
    discard_staged,
    ensure_output_parent,
    publish_staged,
    read_existing_bytes,
    stage_payload,
)
from lottolab.infrastructure.b649_operational_portfolio_materializer import (
    PORTFOLIO_METHOD_ID,
    PORTFOLIO_METHOD_VERSION,
    PersistedPortfolioCandidate,
    PortfolioAuthorityConflictError,
    PortfolioMaterializationError,
    default_portfolio_destination,
    materialize_portfolios,
)
from lottolab.infrastructure.imports.csv_draws import parse_draw_csv
from lottolab.infrastructure.persistence.draw_schema import (
    CURRENT_SCHEMA_VERSION,
    LocalDataPaths,
)
from lottolab.infrastructure.persistence.future_draw_identity_repository import (
    SQLiteOfficialScheduleSyncRepository,
)
from lottolab.infrastructure.persistence.project_database_paths import project_database_directory
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository
from lottolab.infrastructure.pre_outcome_target_operational import (
    OFFICIAL_SCHEDULE_SOURCE_ID,
    OFFICIAL_SCHEDULE_SOURCE_VERSION,
    OPERATIONAL_ANNOUNCEMENT_SCHEMA_VERSION,
    SCHEDULE_TIMEZONE,
    FileSystemOperationalTargetAnnouncementSource,
    TargetAnnouncementSourceStatus,
)
from lottolab.infrastructure.schedule_authority_mapper_candidate import (
    ScheduleAuthorityMappingError,
    map_official_schedule,
    validate_official_schedule_binding,
)
from lottolab.infrastructure.taiwan_lottery_draw_provider import (
    MAX_RESPONSE_BYTES as OFFICIAL_DRAW_MAX_RESPONSE_BYTES,
)
from lottolab.infrastructure.taiwan_lottery_draw_provider import (
    TaiwanLotteryDrawProvider,
)
from lottolab.infrastructure.taiwan_lottery_schedule_provider import (
    HTTPS_TIMEOUT_SECONDS,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    SCHEDULE_GAME_CODE,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    SCHEDULE_MAX_RESPONSE_BYTES,
    SCHEDULE_URL,
    OfficialHttpsClient,
    TaiwanLotteryScheduleProvider,
    parse_official_b649_schedule,
)
from lottolab.interfaces.api.local_app import (
    DRAW_PROVIDER_SOURCE_ENV,
    OFFICIAL_TAIWAN_LOTTERY_SOURCE,
    local_draw_provider,
)
from lottolab.interfaces.cli.draw_data_integrity import (
    inspect_draw_data_integrity_report,
)
from tools.b649_forward_auto_cycle_adapter import B649ForwardAutoCycleAdapter
from tools.b649_operational_prediction_loop import (
    LOTTERY_TYPE,
    STRATEGY_STREAMS,
    TAIPEI,
    PredictionTarget,
    StrategyStream,
    _assert_causal_cutoff,  # pyright: ignore[reportPrivateUsage]
    iter_prediction_files,
    load_canonical_history,
    rescore_draw,
    run_strategy_stream,
    save_strategy_prediction,
)
from tools.b649_pair_rule_forward_shadow import (
    SHADOW_HEALTH_NAMESPACE,
    PairRuleForwardShadow,
    shadow_health_not_run,
)

TASK_VERSION = "B649_GOALC_LOCAL_LAUNCHD_R1"
HEALTH_SCHEMA_VERSION = "b649-goalc-local-scheduler-health-v1"
SCHEDULER_LABEL = "com.lottolab.b649-goalc-r1"
START_INTERVAL_SECONDS = 300
STALE_AFTER_SECONDS = 900
EXPECTED_STREAM_COUNT = 11
CANONICAL_FORECAST_TASK_ID = "B649_GOALC_LOCAL_LAUNCHD_R1"
CANONICAL_FORECAST_UPSTREAM_TASK_ID = "B649_OPERATIONAL_PREDICTION_LOOP_R1"
CANONICAL_FORECAST_SOURCE_PATHS = (
    "src/lottolab/application/b649_canonical_forecast_materialization.py",
    "src/lottolab/domain/b649_canonical_consensus.py",
    "src/lottolab/infrastructure/b649_canonical_forecast_writer.py",
    "tools/b649_goalc_local_scheduler.py",
)
CANONICAL_FORECAST_AUTHORITY_PATH = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/.task-data/"
    "B649_OPERATIONAL_PREDICTION_LOOP_R1/forecasts/115000087/"
    "B649_11_STREAM_EQUAL_WEIGHT_NUMBER_CONSENSUS/1.0.0/final_forecast_payload.json"
)
CANONICAL_FORECAST_SHA256 = "6290813f8bc7669425fb106a576499bcf5d2d48162e5d05bebdcf6a575a2fe3c"
_DEFAULT_CANONICAL_FORECAST_AUTHORITY_PATH = CANONICAL_FORECAST_AUTHORITY_PATH

CANONICAL_REPOSITORY = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
# Runtime provenance follows the loaded module, independently of launch configuration.
SOURCE_WORKTREE = Path(__file__).resolve().parents[1]
PYTHON_EXECUTABLE = SOURCE_WORKTREE / ".venv/bin/python"
SCRIPT_PATH = SOURCE_WORKTREE / "tools/b649_goalc_local_scheduler.py"
GOALC_ROOT = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/.task-data/B649_OPERATIONAL_PREDICTION_LOOP_R1"
)
DATA_ROOT = project_database_directory()
DATABASE_PATH = DATA_ROOT / "lottolab.db"
ANNOUNCEMENT_PATH = DATA_ROOT / "pre-outcome-target-announcements-v1.json"
SCHEDULER_ROOT = GOALC_ROOT / "scheduler"
LOCK_PATH = SCHEDULER_ROOT / "b649-goalc.lock"
HEALTH_PATH = SCHEDULER_ROOT / "health.json"
STDOUT_PATH = SCHEDULER_ROOT / "launchd.stdout.log"
STDERR_PATH = SCHEDULER_ROOT / "launchd.stderr.log"
PLIST_PATH = Path.home() / "Library/LaunchAgents/com.lottolab.b649-goalc-r1.plist"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

Clock = Callable[[], datetime]
SourceHeadResolver = Callable[[Path], str]
HttpsTransport = Callable[[Request, ssl.SSLContext, float, int], bytes]


GoalCSchedulerError = OfficialScheduleSyncError


class LocalSchedulerSafetyError(GoalCSchedulerError):
    """A local file or runtime identity failed a safety check."""


class SchedulerInvariantError(GoalCSchedulerError):
    """Existing Goal-C state conflicts with the scheduler contract."""


class SchedulerAlreadyRunning(GoalCSchedulerError):
    """A different process currently holds the advisory scheduler lock."""


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    """All paths and launch policy needed for one scheduler instance."""

    label: str
    version: str
    canonical_repository: Path
    source_worktree: Path
    python_executable: Path
    script_path: Path
    operation_root: Path
    data_root: Path
    database: Path
    announcement: Path
    scheduler_root: Path
    lock_path: Path
    health_path: Path
    stdout_path: Path
    stderr_path: Path
    plist_path: Path
    schedule_url: str = SCHEDULE_URL
    start_interval_seconds: int = START_INTERVAL_SECONDS
    stale_after_seconds: int = STALE_AFTER_SECONDS
    expected_stream_count: int = EXPECTED_STREAM_COUNT

    def __post_init__(self) -> None:
        if not self.label or not self.version:
            raise ValueError("scheduler label and version must be non-empty")
        path_values = (
            self.canonical_repository,
            self.source_worktree,
            self.python_executable,
            self.script_path,
            self.operation_root,
            self.data_root,
            self.database,
            self.announcement,
            self.scheduler_root,
            self.lock_path,
            self.health_path,
            self.stdout_path,
            self.stderr_path,
            self.plist_path,
        )
        if any(not value.is_absolute() for value in path_values):
            raise ValueError("all scheduler paths must be absolute")
        if self.database != self.data_root / "lottolab.db":
            raise ValueError("database must be the canonical file below data_root")
        if self.announcement != self.data_root / self.announcement.name:
            raise ValueError("announcement must be directly below data_root")
        if self.scheduler_root != self.operation_root / "scheduler":
            raise ValueError("scheduler_root must be directly below operation_root")
        if self.lock_path.parent != self.scheduler_root:
            raise ValueError("lock_path must be directly below scheduler_root")
        if self.health_path.parent != self.scheduler_root:
            raise ValueError("health_path must be directly below scheduler_root")
        if self.start_interval_seconds != START_INTERVAL_SECONDS:
            raise ValueError("the launch interval is fixed at 300 seconds")
        if self.stale_after_seconds < self.start_interval_seconds * 2:
            raise ValueError("stale_after_seconds must span at least two cycles")
        if self.expected_stream_count != EXPECTED_STREAM_COUNT:
            raise ValueError("the expected B649 stream count is fixed at 11")
        if self.script_path != self.source_worktree / "tools/b649_goalc_local_scheduler.py":
            raise ValueError(
                "script_path must be tools/b649_goalc_local_scheduler.py inside source_worktree"
            )


def _resolved_runtime_worktree_binding(source_worktree: Path) -> tuple[Path, Path, Path]:
    """Derive the coherent (worktree, interpreter, script) triple for ``source_worktree``."""

    resolved = source_worktree.resolve()
    script_path = resolved / "tools/b649_goalc_local_scheduler.py"
    if not script_path.is_file():
        raise LocalSchedulerSafetyError(
            f"source worktree override {resolved} has no {script_path.name}; "
            "refusing to bind runtime identity to an incomplete checkout"
        )
    return resolved, resolved / ".venv/bin/python", script_path


def production_config(*, source_worktree_override: Path | None = None) -> SchedulerConfig:
    """Return the exact authorized local runtime definition.

    ``source_worktree_override`` binds the generated runtime identity to an
    explicitly resolved worktree instead of trusting wherever this module
    happened to be imported from, which is otherwise an accident of import
    machinery rather than a deliberate operator choice.
    """

    if source_worktree_override is None:
        source_worktree, python_executable, script_path = (
            SOURCE_WORKTREE,
            PYTHON_EXECUTABLE,
            SCRIPT_PATH,
        )
    else:
        source_worktree, python_executable, script_path = _resolved_runtime_worktree_binding(
            source_worktree_override
        )

    return SchedulerConfig(
        label=SCHEDULER_LABEL,
        version=TASK_VERSION,
        canonical_repository=CANONICAL_REPOSITORY,
        source_worktree=source_worktree,
        python_executable=python_executable,
        script_path=script_path,
        operation_root=GOALC_ROOT,
        data_root=DATA_ROOT,
        database=DATABASE_PATH,
        announcement=ANNOUNCEMENT_PATH,
        scheduler_root=SCHEDULER_ROOT,
        lock_path=LOCK_PATH,
        health_path=HEALTH_PATH,
        stdout_path=STDOUT_PATH,
        stderr_path=STDERR_PATH,
        plist_path=PLIST_PATH,
    )


@dataclass(frozen=True, slots=True)
class ScheduleRefreshResult:
    """Observable result of one schedule-authority check."""

    status: str
    source_url: str | None
    source_payload_sha256: str | None
    observed_at: datetime
    inventory_count: int
    b649_targets: tuple[str, ...]
    strict_tls_fallback_used: bool
    run_id: str | None = None
    inserted_count: int = 0
    skipped_count: int = 0
    conflict_count: int = 0
    exact_duplicate_count: int = 0
    completed_count: int = 0
    failed_count: int = 0

    def health_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "source_url": self.source_url,
            "source_payload_sha256": self.source_payload_sha256,
            "observed_at": _utc_text(self.observed_at),
            "inventory_count": self.inventory_count,
            "b649_targets": list(self.b649_targets),
            "strict_tls_fallback_used": self.strict_tls_fallback_used,
            "run_id": self.run_id,
            "inserted_count": self.inserted_count,
            "skipped_count": self.skipped_count,
            "conflict_count": self.conflict_count,
            "exact_duplicate_count": self.exact_duplicate_count,
            "completed_count": self.completed_count,
            "failed_count": self.failed_count,
        }


@dataclass(frozen=True, slots=True)
class ValidatedPredictionRecord:
    """One accepted prediction record read and validated by inventory inspection."""

    strategy_id: str
    path: Path
    payload: dict[str, object]
    raw_bytes: bytes
    prediction_created_at: datetime


@dataclass(frozen=True, slots=True)
class PredictionInventory:
    """Validated prediction state for exactly one target."""

    expected_stream_ids: tuple[str, ...]
    available_stream_ids: tuple[str, ...]
    observed_stream_ids: tuple[str, ...]
    score_required_run_ids: tuple[str, ...]
    available_records: tuple[ValidatedPredictionRecord, ...] = ()

    @property
    def missing_stream_ids(self) -> tuple[str, ...]:
        available = frozenset(self.available_stream_ids)
        return tuple(value for value in self.expected_stream_ids if value not in available)

    @property
    def actual_available_count(self) -> int:
        return len(self.available_stream_ids)

    @property
    def ready(self) -> bool:
        return self.available_stream_ids == self.expected_stream_ids

    def health_dict(self) -> dict[str, object]:
        return {
            "expected_stream_ids": list(self.expected_stream_ids),
            "available_stream_ids": list(self.available_stream_ids),
            "observed_stream_ids": list(self.observed_stream_ids),
            "missing_stream_ids": list(self.missing_stream_ids),
        }


@dataclass(frozen=True, slots=True)
class PostDrawResult:
    """Outcome/scoring/reporting state after the bounded official sync."""

    outcome_status: str
    scoring_status: str
    reporting_status: str
    cycle_action: str

    @property
    def outcome_available(self) -> bool:
        return self.outcome_status not in {"WAITING_FOR_OUTCOME", "OUTCOME_PENDING"}


class SchedulerBackend(Protocol):
    """Small boundary used by the orchestration state machine and its tests."""

    def refresh_schedule(self, observed_at: datetime) -> ScheduleRefreshResult: ...

    def resolve_target(self) -> PredictionTarget | None: ...

    def inspect_predictions(self, target: PredictionTarget) -> PredictionInventory: ...

    def materialize_forecast(
        self,
        target: PredictionTarget,
        *,
        source_head: str,
        inventory: PredictionInventory,
    ) -> dict[str, object]: ...

    def materialize_predraw_portfolios(
        self,
        target: PredictionTarget,
        inventory: PredictionInventory,
    ) -> dict[str, object]: ...

    def generate_predraw(
        self,
        target: PredictionTarget,
        missing_stream_ids: Sequence[str],
    ) -> dict[str, object]: ...

    def sync_official_outcome(self, target: PredictionTarget) -> dict[str, object]: ...

    def complete_postdraw(
        self,
        target: PredictionTarget,
        inventory: PredictionInventory,
    ) -> PostDrawResult: ...


class ForecastBackend(Protocol):
    """Read-only backend surface required by the ``forecast`` command."""

    def resolve_target(self) -> PredictionTarget | None: ...

    def inspect_predictions(self, target: PredictionTarget) -> PredictionInventory: ...

    def preview_forecast(
        self,
        target: PredictionTarget,
        inventory: PredictionInventory,
    ) -> CanonicalForecastMaterializationResult: ...


class NativeV6CommitService(Protocol):
    """The validated service surface used by the opt-in Native v6 caller."""

    repository: object

    def commit_native_input(
        self,
        native_result: Mapping[str, object],
        provenance: Mapping[str, object] | None,
    ) -> object: ...


class NativeV6CandidateRejected(ValueError):
    """Evidence, timing, or isolation rejection for the synthetic v6 candidate."""


@dataclass(frozen=True, slots=True)
class NativeV6CandidateInputs:
    """Named synthetic inputs and task-local output destination for Native v6."""

    canonical_repository: Path
    evidence_root: Path
    schedule_binding_path: Path
    ranking_evidence_path: Path
    rank_history_path: Path
    history_database_path: Path
    output_directory: Path
    task_id: str


class NativeV6CandidateCaller:
    """Run the pinned Producer, Adapter, and v6 Service for one future target.

    Supplying this callable to ``run_scheduler_cycle`` is the explicit opt-in.
    All evidence, generated files, and the Store database must remain below the
    supplied task-local ``evidence_root``.
    """

    VERIFIED_DEPENDENCY_PATHS: ClassVar[tuple[str, ...]] = (
        "tools/b649_k235_predict.py",
        "src/lottolab/infrastructure/pre_outcome_target_operational.py",
        "src/lottolab/infrastructure/b649_v6_native_input_adapter_candidate.py",
        "src/lottolab/infrastructure/b649_live_forecast.py",
    )

    def __init__(
        self,
        inputs: NativeV6CandidateInputs,
        service: NativeV6CommitService,
        expected_dependency_hashes: Mapping[str, str] | None = None,
    ) -> None:
        self._inputs = inputs
        self._service = service
        self._root = inputs.evidence_root.resolve(strict=True)
        self._expected_dependency_hashes = (
            None if expected_dependency_hashes is None else dict(expected_dependency_hashes)
        )
        if self._expected_dependency_hashes is not None:
            if set(self._expected_dependency_hashes) != set(self.VERIFIED_DEPENDENCY_PATHS):
                raise NativeV6CandidateRejected(
                    "expected dependency hashes must cover exactly the verified dependency paths"
                )
            if any(
                re.fullmatch(r"[0-9a-f]{64}", value) is None
                for value in self._expected_dependency_hashes.values()
            ):
                raise NativeV6CandidateRejected(
                    "expected dependency hashes must be lowercase SHA-256 values"
                )
        if not callable(getattr(service, "commit_native_input", None)):
            raise NativeV6CandidateRejected("validated Native v6 service is required")
        repository = getattr(service, "repository", None)
        paths = getattr(repository, "paths", None)
        database_path = getattr(paths, "database", None)
        if not isinstance(database_path, Path):
            raise NativeV6CandidateRejected("service repository database path is unavailable")
        self._database_path = self._require_task_local(database_path, "service database")
        self._validate_inputs_exist()

    def __call__(self, target: PredictionTarget, observed_at: datetime) -> dict[str, object]:
        observed_utc = _as_utc(observed_at)
        scheduled_at = _target_scheduled_at(target)
        if observed_utc >= scheduled_at:
            raise NativeV6CandidateRejected("target deadline has passed")
        if target.lottery_type != LOTTERY_TYPE:
            raise NativeV6CandidateRejected("only the B649 target is supported")

        source_binding = self._verify_dependency_source()
        schedule = self._read_object(self._inputs.schedule_binding_path, "schedule evidence")
        self._validate_schedule_binding(schedule, target, scheduled_at)
        ranking = self._read_object(self._inputs.ranking_evidence_path, "ranking evidence")
        cutoff_draw = self._validate_ranking_cutoff(ranking, target)
        current_version = self._current_version(target)
        if current_version > 0:
            return {
                "status": "ALREADY_COMMITTED",
                "version": current_version,
                "producer_invoked": False,
            }

        producer_path = self._inputs.canonical_repository / "tools/b649_k235_predict.py"
        self._inputs.output_directory.mkdir(parents=True, exist_ok=True)
        output_path = (
            self._inputs.output_directory / f"v6_native_prediction_{target.draw_number}.json"
        )
        argv = [
            sys.executable,
            "-B",
            str(producer_path),
            "--db-path",
            str(self._inputs.history_database_path),
            "--rank-history-path",
            str(self._inputs.rank_history_path),
            "--cutoff-draw",
            cutoff_draw,
            "--target-draw",
            target.draw_number,
            "--output-dir",
            str(self._inputs.output_directory),
            "--overwrite",
            "--emit-v6-provenance",
            "--schedule-binding-json",
            str(self._inputs.schedule_binding_path),
            "--ranking-evidence-json",
            str(self._inputs.ranking_evidence_path),
            "--task-id",
            self._inputs.task_id,
            "--pre-draw-proof-status",
            "LOCAL_ONLY",
        ]
        completed = subprocess.run(
            argv,
            cwd=self._inputs.canonical_repository,
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            raise NativeV6CandidateRejected(
                f"Native Producer exited with status {completed.returncode}"
            )
        output = self._read_object(output_path, "Producer output")
        native_result = output.get("native_result")
        provenance = output.get("provenance")
        if not isinstance(native_result, dict) or not isinstance(provenance, dict):
            raise NativeV6CandidateRejected("Producer output is missing native v6 provenance")
        native_result = cast(dict[str, object], native_result)
        provenance = cast(dict[str, object], provenance)
        provenance["scheduler_source_binding"] = source_binding
        output["provenance"] = provenance
        self._persist_provenance(output_path, output)
        target_binding_value = provenance.get("target")
        strategies_value = native_result.get("strategies")
        if not isinstance(target_binding_value, dict) or not isinstance(strategies_value, list):
            raise NativeV6CandidateRejected("Producer output has an invalid target or portfolio")
        target_binding = cast(dict[str, object], target_binding_value)
        strategy_values = cast(list[object], strategies_value)
        producer_scheduled_at = _parse_aware_datetime(
            str(target_binding.get("scheduled_at")), "Producer scheduled_at"
        )
        if (
            target_binding.get("target_draw_number") != target.draw_number
            or target_binding.get("target_draw_date") != target.draw_date
            or target_binding.get("data_cutoff") != cutoff_draw
            or producer_scheduled_at != scheduled_at
        ):
            raise NativeV6CandidateRejected(
                "Producer output does not match Scheduler target evidence"
            )
        if (
            native_result.get("target_rows_selected") is not False
            or native_result.get("strategy_count_generated") != 3
            or native_result.get("ticket_count_generated") != 15
            or len(strategy_values) != 3
            or sum(
                len(cast(Sequence[object], cast(dict[str, object], row).get("tickets", [])))
                for row in strategy_values
                if isinstance(row, dict)
            )
            != 15
        ):
            raise NativeV6CandidateRejected(
                "Producer output is not the required 3-strategy, 15-ticket K5 portfolio"
            )

        self._service.commit_native_input(native_result, provenance)
        committed_version = self._current_version(target)
        if committed_version < 1:
            raise NativeV6CandidateRejected(
                "Service returned without a readable v6 current pointer"
            )
        return {
            "status": "COMMITTED",
            "version": committed_version,
            "producer_invoked": True,
            "strategy_count": len(strategy_values),
            "ticket_count": 15,
            "output_path": str(output_path),
        }

    def _require_task_local(self, path: Path, label: str) -> Path:
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(self._root):
            raise NativeV6CandidateRejected(f"{label} must be inside the task fixture root")
        return resolved

    def _validate_inputs_exist(self) -> None:
        for path, label in (
            (self._inputs.schedule_binding_path, "schedule evidence"),
            (self._inputs.ranking_evidence_path, "ranking evidence"),
            (self._inputs.rank_history_path, "rank history"),
            (self._inputs.history_database_path, "history database"),
        ):
            resolved = self._require_task_local(path, label)
            if not resolved.is_file():
                raise NativeV6CandidateRejected(f"{label} is unavailable")
        self._require_task_local(self._inputs.output_directory, "Producer output directory")

    def _verify_dependency_source(self) -> dict[str, object]:
        try:
            root = self._inputs.canonical_repository.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise NativeV6CandidateRejected("Native v6 repository root is unavailable") from exc
        if not root.is_dir():
            raise NativeV6CandidateRejected("Native v6 repository root is not a directory")

        repository = self._git_output(root, ("rev-parse", "--show-toplevel")).decode().strip()
        if not repository:
            raise NativeV6CandidateRejected("Native v6 repository root is unavailable")
        try:
            resolved_repository = Path(repository).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise NativeV6CandidateRejected("Native v6 repository root is unavailable") from exc
        if resolved_repository != root:
            raise NativeV6CandidateRejected(
                "Native v6 repository path must be the Git worktree root"
            )

        head = self._git_output(root, ("rev-parse", "--verify", "HEAD")).decode().strip()
        tree = self._git_output(root, ("rev-parse", "--verify", "HEAD^{tree}")).decode().strip()
        dirty_before = bool(
            self._git_output(
                root,
                ("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"),
            ).strip()
        )
        if self._expected_dependency_hashes is None and dirty_before:
            raise NativeV6CandidateRejected("Native v6 Git worktree has uncommitted changes")

        measured_hashes: dict[str, str] = {}
        for relative in self.VERIFIED_DEPENDENCY_PATHS:
            path = root / relative
            try:
                resolved_path = path.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise NativeV6CandidateRejected(
                    f"Native v6 dependency is missing or unreadable: {relative}"
                ) from exc
            if not resolved_path.is_relative_to(root):
                raise NativeV6CandidateRejected(
                    f"Native v6 dependency is outside the expected repository root: {relative}"
                )
            if not resolved_path.is_file():
                raise NativeV6CandidateRejected(
                    f"Native v6 dependency is not a file: {relative}"
                )
            try:
                dependency_bytes = resolved_path.read_bytes()
            except OSError as exc:
                raise NativeV6CandidateRejected(
                    f"Native v6 dependency is missing or unreadable: {relative}"
                ) from exc

            actual_sha256 = hashlib.sha256(dependency_bytes).hexdigest()
            measured_hashes[relative] = actual_sha256
            if self._expected_dependency_hashes is not None:
                if actual_sha256 != self._expected_dependency_hashes[relative]:
                    raise NativeV6CandidateRejected(
                        f"Native v6 dependency SHA-256 mismatch: {relative}"
                    )
            else:
                committed_bytes = self._git_output(root, ("cat-file", "blob", f"{head}:{relative}"))
                if dependency_bytes != committed_bytes:
                    raise NativeV6CandidateRejected(
                        f"Native v6 dependency differs from Git HEAD: {relative}"
                    )

        head_after = self._git_output(root, ("rev-parse", "--verify", "HEAD")).decode().strip()
        tree_after = self._git_output(
            root,
            ("rev-parse", "--verify", "HEAD^{tree}"),
        ).decode().strip()
        dirty_after = bool(
            self._git_output(
                root,
                ("status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"),
            ).strip()
        )
        if head != head_after or tree != tree_after:
            raise NativeV6CandidateRejected("Native v6 Git HEAD changed during source verification")
        if self._expected_dependency_hashes is None and dirty_after:
            raise NativeV6CandidateRejected("Native v6 Git worktree has uncommitted changes")

        return {
            "schema": "NATIVE_V6_SCHEDULER_SOURCE_BINDING_V1",
            "repository_root": str(root),
            "git_head": head,
            "git_tree": tree,
            "working_tree_clean": not dirty_after,
            "validation_mode": (
                "EXPLICIT_SHA256_MAP"
                if self._expected_dependency_hashes is not None
                else "CLEAN_GIT_HEAD"
            ),
            "dependency_sha256": measured_hashes,
        }

    @staticmethod
    def _git_output(repository: Path, arguments: Sequence[str]) -> bytes:
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("GIT_")
        }
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        try:
            completed = subprocess.run(
                [
                    "git",
                    "--no-optional-locks",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.excludesFile=/dev/null",
                    *arguments,
                ],
                cwd=repository,
                check=False,
                capture_output=True,
                env=environment,
            )
        except OSError as exc:
            raise NativeV6CandidateRejected("unable to verify Native v6 Git source") from exc
        if completed.returncode != 0:
            raise NativeV6CandidateRejected("unable to verify Native v6 Git source")
        return completed.stdout

    @staticmethod
    def _persist_provenance(path: Path, output: dict[str, object]) -> None:
        temporary_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            serialized = json.dumps(output, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
            with temporary_path.open("x", encoding="utf-8") as stream:
                stream.write(serialized)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, path)
        except (OSError, TypeError, ValueError) as exc:
            raise NativeV6CandidateRejected(
                "unable to persist Native v6 source provenance"
            ) from exc
        finally:
            with suppress(OSError):
                temporary_path.unlink()

    @staticmethod
    def _read_object(path: Path, label: str) -> dict[str, object]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise NativeV6CandidateRejected(f"{label} is missing or invalid") from exc
        if not isinstance(value, dict):
            raise NativeV6CandidateRejected(f"{label} must be a JSON object")
        return cast(dict[str, object], value)

    @staticmethod
    def _validate_schedule_binding(
        schedule: Mapping[str, object],
        target: PredictionTarget,
        scheduled_at: datetime,
    ) -> None:
        if schedule.get("evidence_label") != "SYNTHETIC":
            raise NativeV6CandidateRejected("candidate schedule evidence must be marked SYNTHETIC")
        schedule_time = _parse_aware_datetime(
            _required_text(schedule, "scheduled_at", Path("schedule evidence")),
            "schedule scheduled_at",
        )
        if (
            schedule.get("target_draw_number") != target.draw_number
            or schedule.get("target_draw_date") != target.draw_date
            or schedule_time != scheduled_at
            or schedule.get("timezone") != "Asia/Taipei"
        ):
            raise NativeV6CandidateRejected("schedule binding conflicts with resolved target")

    @staticmethod
    def _admit_official_schedule(
        provider: TaiwanLotteryScheduleProvider,
        target: PredictionTarget,
        as_of: datetime,
    ) -> dict[str, object]:
        """Validate one exact target through the separate official Provider path.

        The existing JSON-backed ``_validate_schedule_binding`` stays
        SYNTHETIC-only. This method accepts a Provider instance, not a
        caller-supplied authority label or schedule mapping.
        """

        try:
            bindings = map_official_schedule(provider, as_of=as_of)
        except ScheduleAuthorityMappingError as exc:
            raise NativeV6CandidateRejected("official schedule admission failed") from exc

        matches = [
            binding
            for binding in bindings
            if binding.get("target_draw_number") == target.draw_number
        ]
        if len(matches) != 1:
            raise NativeV6CandidateRejected("official schedule does not contain one target")
        binding = matches[0]
        try:
            validate_official_schedule_binding(binding)
            schedule_time = _parse_aware_datetime(
                str(binding["scheduled_at"]), "official schedule scheduled_at"
            )
        except (KeyError, ScheduleAuthorityMappingError, SchedulerInvariantError) as exc:
            raise NativeV6CandidateRejected("official schedule binding is invalid") from exc
        if (
            binding.get("target_draw_date") != target.draw_date
            or schedule_time != _target_scheduled_at(target)
            or binding.get("timezone") != "Asia/Taipei"
        ):
            raise NativeV6CandidateRejected("official schedule conflicts with resolved target")
        return binding

    def _validate_ranking_cutoff(
        self,
        ranking: Mapping[str, object],
        target: PredictionTarget,
    ) -> str:
        if ranking.get("evidence_label") != "SYNTHETIC":
            raise NativeV6CandidateRejected("candidate ranking evidence must be marked SYNTHETIC")
        cutoff = ranking.get("history_cutoff_draw")
        observations = ranking.get("observations")
        if (
            not isinstance(cutoff, str)
            or not cutoff.isdigit()
            or not isinstance(observations, list)
        ):
            raise NativeV6CandidateRejected("ranking evidence has no explicit history cutoff")
        observation_rows = cast(list[object], observations)
        observed_cutoffs = {
            str(cast(dict[str, object], row).get("draw_number"))
            for row in observation_rows
            if isinstance(row, dict)
        }
        if cutoff not in observed_cutoffs or int(cutoff) >= int(target.draw_number):
            raise NativeV6CandidateRejected("ranking evidence cutoff does not bind to the target")
        database = self._require_task_local(self._inputs.history_database_path, "history database")
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
            connection.execute("PRAGMA query_only=ON")
            latest = connection.execute(
                "SELECT draw_number FROM draws WHERE lottery_type=? AND draw_date<? "
                "AND CAST(draw_number AS INTEGER)<? "
                "ORDER BY draw_date DESC, CAST(draw_number AS INTEGER) DESC LIMIT 1",
                (LOTTERY_TYPE, target.draw_date, int(target.draw_number)),
            ).fetchone()
        if latest is None or str(latest[0]) != cutoff:
            raise NativeV6CandidateRejected(
                "ranking cutoff does not match available causal history"
            )
        return cutoff

    def _current_version(self, target: PredictionTarget) -> int:
        with sqlite3.connect(f"file:{self._database_path}?mode=ro", uri=True) as connection:
            connection.execute("PRAGMA query_only=ON")
            row = connection.execute(
                "SELECT version FROM research_live_forecast_current_pointer "
                "WHERE lottery_type=? AND target_draw_number=? AND target_draw_date=? "
                "AND forecast_stream_id=? AND forecast_stream_version=? "
                "ORDER BY version DESC LIMIT 1",
                (
                    LOTTERY_TYPE,
                    target.draw_number,
                    target.draw_date,
                    "B649_NEXT_UNDRAWN_FORECAST",
                    "B649_FULL_OFFICIAL_ANY_PRIZE_R1",
                ),
            ).fetchone()
        return 0 if row is None else int(row[0])


class AdvisoryProcessLock:
    """Non-blocking, process-scoped advisory lock with safe file identity checks."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._descriptor: int | None = None

    def __enter__(self) -> AdvisoryProcessLock:
        _ensure_private_directory(self._path.parent)
        created = False
        try:
            descriptor = os.open(
                self._path,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC,
                0o600,
            )
            created = True
        except FileExistsError:
            try:
                descriptor = os.open(
                    self._path,
                    os.O_RDWR | _NOFOLLOW | _CLOEXEC | _NONBLOCK,
                )
            except OSError as exc:
                raise LocalSchedulerSafetyError("cannot open scheduler lock safely") from exc
        except OSError as exc:
            raise LocalSchedulerSafetyError("cannot create scheduler lock safely") from exc

        try:
            if created:
                os.fchmod(descriptor, 0o600)
            _validate_owned_regular_descriptor(descriptor, "scheduler lock", mode=0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                    raise SchedulerAlreadyRunning(
                        "another Goal-C scheduler cycle holds the process lock"
                    ) from exc
                raise LocalSchedulerSafetyError("cannot acquire scheduler lock") from exc
        except BaseException:
            os.close(descriptor)
            raise
        self._descriptor = descriptor
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        del exc_type, exc_value, traceback
        descriptor = self._descriptor
        self._descriptor = None
        if descriptor is not None:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


class ProductionSchedulerBackend:
    """Bind the scheduler state machine to existing Goal-C components."""

    def __init__(
        self,
        config: SchedulerConfig,
        *,
        clock: Clock,
        https_client: OfficialHttpsClient | None = None,
        environ: Mapping[str, str] | None = None,
        shadow: PairRuleForwardShadow | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._https = OfficialHttpsClient() if https_client is None else https_client
        self._environ = dict(os.environ if environ is None else environ)
        self._shadow = PairRuleForwardShadow() if shadow is None else shadow

    def refresh_schedule(self, observed_at: datetime) -> ScheduleRefreshResult:
        self._validate_environment()
        observed_utc = _as_utc(observed_at)
        provider = TaiwanLotteryScheduleProvider(
            https_client=self._https,
            source_url=self._config.schedule_url,
        )
        paths = LocalDataPaths(
            data_directory=self._config.data_root,
            database=self._config.database,
        )
        try:
            result = SynchronizeOfficialSchedule(
                provider,
                SQLiteOfficialScheduleSyncRepository(paths),
            ).execute(observed_at=observed_utc)
        except OfficialScheduleSyncError:
            raise
        except Exception as exc:
            raise OfficialScheduleUnavailableError(
                "official schedule synchronization is unavailable"
            ) from exc
        return ScheduleRefreshResult(
            status="REFRESHED",
            source_url=result.source_url,
            source_payload_sha256=result.source_payload_sha256,
            observed_at=result.observed_at,
            inventory_count=result.total_count,
            b649_targets=result.target_draw_numbers,
            strict_tls_fallback_used=self._https.strict_tls_fallback_used,
            run_id=result.run_id,
            inserted_count=result.inserted_count,
            skipped_count=result.skipped_count,
            conflict_count=result.conflict_count,
            exact_duplicate_count=result.exact_duplicate_count,
            completed_count=result.completed_count,
            failed_count=result.failed_count,
        )

    def resolve_target(self) -> PredictionTarget | None:
        return B649ForwardAutoCycleAdapter(
            self._config.operation_root,
            database=self._config.database,
            clock=self._taipei_now,
        ).resolve_next_target()

    def inspect_predictions(self, target: PredictionTarget) -> PredictionInventory:
        return inspect_prediction_inventory(self._config.operation_root, target)

    def materialize_forecast(
        self,
        target: PredictionTarget,
        *,
        source_head: str,
        inventory: PredictionInventory,
    ) -> dict[str, object]:
        """Ensure the scheduler-owned canonical forecast authority exists."""

        result = self._execute_forecast_materialization(
            target,
            source_head=source_head,
            inventory=inventory,
            dry_run=False,
        )
        return build_forecast_health(result)

    def preview_forecast(
        self,
        target: PredictionTarget,
        inventory: PredictionInventory,
    ) -> CanonicalForecastMaterializationResult:
        """Read and validate the forecast without creating any filesystem state."""

        return self._execute_forecast_materialization(
            target,
            source_head=_resolve_source_head(SOURCE_WORKTREE),
            inventory=inventory,
            dry_run=True,
        )

    def _execute_forecast_materialization(
        self,
        target: PredictionTarget,
        *,
        source_head: str,
        inventory: PredictionInventory,
        dry_run: bool,
    ) -> CanonicalForecastMaterializationResult:
        request = _build_forecast_materialization_request(
            self._config,
            target,
            inventory,
            source_head=source_head,
        )
        authority = CanonicalForecastAuthorityPort(
            read_existing_bytes=read_existing_bytes,
            ensure_output_parent=ensure_output_parent,
            stage_payload=stage_payload,
            publish_staged=publish_staged,
            discard_staged=discard_staged,
        )
        return materialize_canonical_forecast(
            request,
            destination=_forecast_authority_path(self._config.operation_root, target),
            authority=authority,
            clock=self._clock,
            dry_run=dry_run,
        )

    def materialize_predraw_portfolios(
        self,
        target: PredictionTarget,
        inventory: PredictionInventory,
    ) -> dict[str, object]:
        """Materialize (or idempotently reuse) the sealed-geometry K5/K10/K20 portfolio.

        Distinct authority and distinct lifecycle from ``materialize_forecast``:
        this is the only call site capable of a first portfolio creation, and
        it is reached only from the locked PRE_DRAW branch of
        ``run_scheduler_cycle``, never after the target's deadline.
        """

        if not inventory.ready or len(inventory.available_records) != EXPECTED_STREAM_COUNT:
            raise SchedulerInvariantError(
                "portfolio materialization requires exactly eleven ready inventory records"
            )
        candidates = tuple(
            PersistedPortfolioCandidate(
                strategy_id=record.strategy_id,
                source_relative_path=_canonical_prediction_source_relative_path(
                    self._config.operation_root, record.path
                ),
                raw_bytes=record.raw_bytes,
                payload=record.payload,
            )
            for record in inventory.available_records
        )
        result = materialize_portfolios(
            candidates=candidates,
            expected_strategy_ids=inventory.expected_stream_ids,
            target_draw_number=target.draw_number,
            target_draw_date=target.draw_date,
            scheduled_at=target.scheduled_at,
            destination=default_portfolio_destination(
                self._config.operation_root, target.draw_number
            ),
            pre_outcome_seal_check=lambda: _as_utc(self._clock()) < _target_scheduled_at(target),
        )
        return result.health_dict()

    def run_shadow_predraw(
        self,
        target: PredictionTarget,
        observed_at: datetime,
        *,
        primary_status: str,
        canonical_source_head: str,
    ) -> dict[str, object]:
        """Run the isolated shadow only after primary 11-stream readiness."""

        history = load_canonical_history(
            self._config.database,
            target_draw_number=target.draw_number,
            target_draw_date=target.draw_date,
        )
        return self._shadow.run_pre_draw(
            target,
            history,
            observed_at=observed_at,
            readiness_deadline=_target_scheduled_at(target),
            primary_status=primary_status,
            canonical_source_head=canonical_source_head,
        )

    def run_shadow_postdraw(
        self,
        target: PredictionTarget,
        observed_at: datetime,
        *,
        primary_status: str,
        canonical_source_head: str,
    ) -> dict[str, object]:
        """Reconcile the shadow from existing official outcome authority only."""

        adapter = B649ForwardAutoCycleAdapter(
            self._config.operation_root,
            database=self._config.database,
            target=target,
            streams=(),
            clock=self._taipei_now,
        )
        official = adapter.resolve_official_outcome(target)
        return self._shadow.run_post_draw(
            target,
            official,
            observed_at=observed_at,
            primary_status=primary_status,
            canonical_source_head=canonical_source_head,
        )

    def generate_predraw(
        self,
        target: PredictionTarget,
        missing_stream_ids: Sequence[str],
    ) -> dict[str, object]:
        deadline = _target_scheduled_at(target)
        expected = {stream.strategy_id: stream for stream in STRATEGY_STREAMS if stream.enabled}
        requested = tuple(missing_stream_ids)
        if len(requested) != len(set(requested)) or any(
            value not in expected for value in requested
        ):
            raise SchedulerInvariantError("requested PRE_DRAW stream set is invalid")
        history = load_canonical_history(
            self._config.database,
            target_draw_number=target.draw_number,
            target_draw_date=target.draw_date,
        )
        created: list[str] = []
        failures: list[dict[str, str]] = []
        for strategy_id in requested:
            observed_at = _as_utc(self._clock())
            if observed_at >= deadline:
                break
            stream = expected[strategy_id]
            run_id = _new_scheduler_prediction_run_id(target, stream, observed_at)
            record = run_strategy_stream(
                stream,
                history,
                target,
                created_at=observed_at.astimezone(TAIPEI),
                prediction_run_id=run_id,
            )
            if _as_utc(self._clock()) >= deadline:
                break
            try:
                saved = save_strategy_prediction(self._config.operation_root, record)
            except Exception as exc:
                failures.append(
                    {
                        "strategy_id": strategy_id,
                        "error_class": type(exc).__name__,
                        "error_message": str(exc),
                    }
                )
            else:
                created.append(str(saved))
        return {
            "requested_stream_ids": list(requested),
            "created_prediction_paths": created,
            "failures": failures,
        }

    def sync_official_outcome(self, target: PredictionTarget) -> dict[str, object]:
        report = inspect_draw_data_integrity_report(self._config.database)
        if (
            report.status is not DrawDataIntegrityStatus.HEALTHY
            or report.schema_version != CURRENT_SCHEMA_VERSION
        ):
            raise SchedulerInvariantError(
                "canonical draw database is not healthy at the current schema"
            )

        selected = local_draw_provider(self._environ)
        if not isinstance(selected, TaiwanLotteryDrawProvider):
            raise SchedulerInvariantError("official Taiwan Lottery provider is not selected")
        provider = TaiwanLotteryDrawProvider(
            transport=lambda url: self._https.get(
                url,
                max_response_bytes=OFFICIAL_DRAW_MAX_RESPONSE_BYTES,
            )
        )
        paths = LocalDataPaths(
            data_directory=self._config.data_root,
            database=self._config.database,
        )
        result = ScheduledDrawSync(
            lambda: provider,
            lambda: SQLiteDrawDataRepository(paths),
            parse_draw_csv,
        ).execute(
            DrawSyncRequest(
                lottery_type=LotteryType.BIG_LOTTO,
                date_from=date.fromisoformat(target.draw_date),
                date_to=date.fromisoformat(target.draw_date),
            )
        )
        ingestion = result.ingestion
        if (
            ingestion.status is not IngestionRunStatus.SUCCESS
            or not ingestion.counts_are_consistent
            or ingestion.conflict_count
            or ingestion.failed_count
        ):
            raise SchedulerInvariantError("official draw sync did not complete cleanly")
        return {
            "status": "SUCCESS",
            "provider_id": result.provider_id,
            "requested_start": result.requested_start.isoformat(),
            "requested_end": result.requested_end.isoformat(),
            "resolved_start": (
                None if result.resolved_start is None else result.resolved_start.isoformat()
            ),
            "resolved_end": (
                None if result.resolved_end is None else result.resolved_end.isoformat()
            ),
            "fetched_count": result.fetched_count,
            "run_id": ingestion.run_id,
            "inserted_count": ingestion.inserted_count,
            "skipped_count": ingestion.skipped_count,
            "strict_tls_fallback_used": self._https.strict_tls_fallback_used,
        }

    def complete_postdraw(
        self,
        target: PredictionTarget,
        inventory: PredictionInventory,
    ) -> PostDrawResult:
        adapter = B649ForwardAutoCycleAdapter(
            self._config.operation_root,
            database=self._config.database,
            target=target,
            streams=(),
            clock=self._taipei_now,
        )
        official = adapter.resolve_official_outcome(target)
        if official is None:
            return PostDrawResult(
                outcome_status="WAITING_FOR_OUTCOME",
                scoring_status="WAITING_FOR_OUTCOME",
                reporting_status="CURRENT",
                cycle_action="WAITING_FOR_OUTCOME",
            )

        current = adapter.read_current_outcome(target)
        missing_scores = _missing_score_run_ids(
            self._config.operation_root,
            target.draw_number,
            inventory.score_required_run_ids,
        )
        reporting_current = _reporting_paths_current(self._config.operation_root)

        if current is not None and adapter.outcomes_equal(current, official):
            if missing_scores:
                rescore_draw(
                    self._config.operation_root,
                    target.draw_number,
                    scored_at=self._taipei_now(),
                )
            if missing_scores or not reporting_current:
                adapter.refresh_reporting()
            remaining = _missing_score_run_ids(
                self._config.operation_root,
                target.draw_number,
                inventory.score_required_run_ids,
            )
            if remaining:
                raise SchedulerInvariantError("existing PRE_DRAW predictions remain unscored")
            return PostDrawResult(
                outcome_status="IDENTICAL_OUTCOME",
                scoring_status="COMPLETE",
                reporting_status="CURRENT",
                cycle_action="NO_OP" if not missing_scores and reporting_current else "REPAIRED",
            )

        cycle = ForwardAutoCycleCore(adapter).run()
        if cycle.outcome_status == "OWNER_OUTCOME_PRESERVED":
            raise SchedulerInvariantError("owner outcome conflicts with the official outcome")
        remaining = _missing_score_run_ids(
            self._config.operation_root,
            target.draw_number,
            inventory.score_required_run_ids,
        )
        if remaining:
            raise SchedulerInvariantError("not every existing PRE_DRAW prediction was scored")
        if not _reporting_paths_current(self._config.operation_root):
            raise SchedulerInvariantError("Goal-C reporting rebuild is incomplete")
        return PostDrawResult(
            outcome_status=cycle.outcome_status,
            scoring_status="COMPLETE",
            reporting_status="REBUILT",
            cycle_action=cycle.next_action,
        )

    def _taipei_now(self) -> datetime:
        return _as_utc(self._clock()).astimezone(TAIPEI)

    def _validate_environment(self) -> None:
        if self._environ.get(DRAW_PROVIDER_SOURCE_ENV) != OFFICIAL_TAIWAN_LOTTERY_SOURCE:
            raise SchedulerInvariantError(
                f"{DRAW_PROVIDER_SOURCE_ENV} must select {OFFICIAL_TAIWAN_LOTTERY_SOURCE}"
            )
        if self._environ.get("LOTTOLAB_DATA_DIR") != str(self._config.data_root):
            raise SchedulerInvariantError("LOTTOLAB_DATA_DIR must name the canonical data root")


def refresh_official_schedule(
    announcement_path: Path,
    *,
    client: OfficialHttpsClient,
    observed_at: datetime,
    source_url: str = SCHEDULE_URL,
) -> ScheduleRefreshResult:
    """Refresh future B649 authority while retaining the latest missed deadline."""

    observed_utc = _as_utc(observed_at)
    _validate_owned_directory(announcement_path.parent, mode=0o700)
    before_identity = _safe_file_identity(announcement_path, missing_ok=True)
    existing = FileSystemOperationalTargetAnnouncementSource(announcement_path).read()
    existing_announcements = (
        ()
        if existing.status is TargetAnnouncementSourceStatus.NOT_CONFIGURED
        else existing.announcements
    )
    non_b649 = tuple(
        item
        for item in existing_announcements
        if item.target.lottery_type is not LotteryType.BIG_LOTTO
    )
    expired_b649 = tuple(
        item
        for item in existing_announcements
        if _is_official_b649_announcement(item, source_url=source_url)
        and item.scheduled_at <= observed_utc
    )
    latest_expired = () if not expired_b649 else (max(expired_b649, key=_announcement_sort_key),)
    preserved = (*non_b649, *latest_expired)
    body = client.get(source_url, max_response_bytes=SCHEDULE_MAX_RESPONSE_BYTES)
    fresh = parse_official_b649_schedule(
        body,
        observed_at=observed_utc,
        source_url=source_url,
    )
    combined = tuple(sorted((*preserved, *fresh), key=_announcement_sort_key))
    encoded = _encode_operational_announcements(combined)
    _atomic_replace_bytes(
        announcement_path,
        encoded,
        expected_identity=before_identity,
        validate=lambda path: FileSystemOperationalTargetAnnouncementSource(path).read(),
    )
    readback = FileSystemOperationalTargetAnnouncementSource(announcement_path).read()
    if (
        readback.status is not TargetAnnouncementSourceStatus.AVAILABLE
        or readback.announcements != combined
    ):
        raise LocalSchedulerSafetyError("announcement readback differs after atomic replace")
    return ScheduleRefreshResult(
        status="REFRESHED",
        source_url=source_url,
        source_payload_sha256=hashlib.sha256(body).hexdigest(),
        observed_at=observed_utc,
        inventory_count=len(combined),
        b649_targets=tuple(
            item.target.draw_number
            for item in combined
            if item.target.lottery_type is LotteryType.BIG_LOTTO
        ),
        strict_tls_fallback_used=client.strict_tls_fallback_used,
    )


def inspect_prediction_inventory(
    root: Path,
    target: PredictionTarget,
) -> PredictionInventory:
    """Read and validate create-once PRE_DRAW stream coverage for one target."""

    expected = tuple(stream.strategy_id for stream in STRATEGY_STREAMS if stream.enabled)
    if len(expected) != EXPECTED_STREAM_COUNT or len(set(expected)) != EXPECTED_STREAM_COUNT:
        raise SchedulerInvariantError("enabled B649 strategy universe is not exactly 11")
    expected_set = frozenset(expected)
    scheduled_at = _target_scheduled_at(target)
    available: dict[str, str] = {}
    available_records: dict[str, ValidatedPredictionRecord] = {}
    observed: set[str] = set()
    score_required: list[str] = []
    for path in iter_prediction_files(root, target.draw_number):
        _canonical_prediction_source_relative_path(root, path)
        prediction, raw_bytes = _read_json_object_with_bytes(path)
        if prediction.get("lottery_type") != LOTTERY_TYPE:
            raise SchedulerInvariantError(f"prediction lottery_type conflicts: {path}")
        if prediction.get("draw_number") != target.draw_number:
            raise SchedulerInvariantError(f"prediction draw_number conflicts: {path}")
        strategy_id = _required_text(prediction, "strategy_id", path)
        if strategy_id not in expected_set:
            raise SchedulerInvariantError(f"prediction strategy is outside the 11 streams: {path}")
        observed.add(strategy_id)
        temporal_class = _required_text(prediction, "prediction_temporal_class", path)
        availability = prediction.get("availability", "AVAILABLE")
        created_at = _parse_aware_datetime(
            _required_text(prediction, "prediction_created_at", path),
            "prediction_created_at",
        )
        prediction_scheduled = _parse_aware_datetime(
            _required_text(prediction, "scheduled_at", path),
            "scheduled_at",
        )
        if prediction.get("draw_date") != target.draw_date:
            raise SchedulerInvariantError(f"prediction draw_date conflicts: {path}")
        if prediction_scheduled != scheduled_at:
            raise SchedulerInvariantError(f"prediction scheduled_at conflicts: {path}")
        if temporal_class == "PRE_DRAW":
            if availability == "AVAILABLE":
                if created_at >= scheduled_at:
                    raise SchedulerInvariantError(
                        f"PRE_DRAW timestamp is not before deadline: {path}"
                    )
                if strategy_id in available:
                    raise SchedulerInvariantError(
                        f"multiple AVAILABLE PRE_DRAW records exist for {strategy_id}"
                    )
                run_id = _required_text(prediction, "prediction_run_id", path)
                tickets = prediction.get("tickets")
                if not isinstance(tickets, list) or not tickets:
                    raise SchedulerInvariantError(f"AVAILABLE prediction has no tickets: {path}")
                available[strategy_id] = run_id
                available_records[strategy_id] = ValidatedPredictionRecord(
                    strategy_id=strategy_id,
                    path=path,
                    payload=prediction,
                    raw_bytes=raw_bytes,
                    prediction_created_at=created_at,
                )
                score_required.append(run_id)
            elif availability not in {"UNAVAILABLE", "TECHNICAL_FAILURE"}:
                raise SchedulerInvariantError(f"prediction availability is invalid: {path}")
        elif temporal_class != "POST_DRAW":
            raise SchedulerInvariantError(f"prediction temporal class is invalid: {path}")
    available_ids = tuple(value for value in expected if value in available)
    observed_ids = tuple(value for value in expected if value in observed)
    return PredictionInventory(
        expected_stream_ids=expected,
        available_stream_ids=available_ids,
        observed_stream_ids=observed_ids,
        score_required_run_ids=tuple(score_required),
        available_records=tuple(available_records[value] for value in available_ids),
    )


def _canonical_prediction_source_relative_path(root: Path, path: Path) -> str:
    """Return a safe operation-root-relative identity for one inventory file."""

    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise SchedulerInvariantError(f"prediction source escapes operation_root: {path}") from exc
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise SchedulerInvariantError(f"prediction source path is not safe: {path}")

    current = root
    try:
        root_metadata = current.lstat()
    except OSError as exc:
        raise SchedulerInvariantError(f"cannot inspect operation_root: {root}") from exc
    if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
        raise SchedulerInvariantError("operation_root is not a directory")

    metadata: os.stat_result | None = None
    for part in relative.parts:
        current /= part
        try:
            metadata = current.lstat()
        except OSError as exc:
            raise SchedulerInvariantError(f"cannot inspect prediction source: {current}") from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise SchedulerInvariantError(f"prediction source symlink is forbidden: {current}")
    if metadata is None or not stat.S_ISREG(metadata.st_mode):
        raise SchedulerInvariantError(f"prediction source is not a regular file: {path}")
    return relative.as_posix()


def _primary_health_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Remove the research namespace before persisting primary health."""

    primary = dict(payload)
    primary.pop(SHADOW_HEALTH_NAMESPACE, None)
    return primary


def _run_shadow_hook(
    backend: SchedulerBackend,
    method_name: str,
    target: PredictionTarget,
    observed_at: datetime,
    *,
    primary_status: str,
    canonical_source_head: str,
) -> dict[str, object]:
    hook = getattr(backend, method_name, None)
    if hook is None:
        return shadow_health_not_run(
            "NOT_CONFIGURED",
            target=target,
            primary_status_observed=primary_status,
            canonical_source_head=canonical_source_head,
        )
    try:
        parameters = signature(hook).parameters
        kwargs: dict[str, object] = {}
        if "primary_status" in parameters:
            kwargs["primary_status"] = primary_status
        if "canonical_source_head" in parameters:
            kwargs["canonical_source_head"] = canonical_source_head
        result = hook(target, observed_at, **kwargs)
        if not isinstance(result, dict):
            raise SchedulerInvariantError(
                "research-shadow hook returned a non-object health record"
            )
        return cast(dict[str, object], result)
    except Exception as exc:
        return shadow_health_not_run(
            "ERROR",
            last_error=f"{type(exc).__name__}: {exc}",
            target=target,
            primary_status_observed=primary_status,
            canonical_source_head=canonical_source_head,
        )


def _build_forecast_materialization_request(
    config: SchedulerConfig,
    target: PredictionTarget,
    inventory: PredictionInventory,
    *,
    source_head: str,
) -> CanonicalForecastMaterializationRequest:
    """Bind the final validated inventory into the application request.

    ``inspect_prediction_inventory`` captures both parsed payloads and their
    exact source bytes.  The materializer must consume that snapshot rather
    than rediscovering or reopening prediction files after readiness has been
    established.
    """

    if not inventory.ready or len(inventory.available_records) != EXPECTED_STREAM_COUNT:
        raise SchedulerInvariantError(
            "canonical materialization requires exactly eleven ready inventory records"
        )
    history = load_canonical_history(
        config.database,
        target_draw_number=target.draw_number,
        target_draw_date=target.draw_date,
    )
    streams = tuple(
        RegisteredForecastStream(
            strategy_id=stream.strategy_id,
            strategy_version=stream.strategy_version,
            native_ticket_count=stream.native_ticket_count,
        )
        for stream in STRATEGY_STREAMS
        if stream.enabled
    )
    predictions = tuple(
        PersistedForecastPrediction(
            source_relative_path=_canonical_prediction_source_relative_path(
                config.operation_root, record.path
            ),
            source_sha256=hashlib.sha256(record.raw_bytes).hexdigest(),
            raw_bytes=record.raw_bytes,
            payload=record.payload,
        )
        for record in inventory.available_records
    )
    destination = _forecast_authority_path(config.operation_root, target)
    return CanonicalForecastMaterializationRequest(
        task_id=CANONICAL_FORECAST_TASK_ID,
        upstream_task_id=CANONICAL_FORECAST_UPSTREAM_TASK_ID,
        target=CanonicalForecastTarget(
            lottery_type=target.lottery_type,
            draw_number=target.draw_number,
            draw_date=target.draw_date,
            scheduled_at=target.scheduled_at,
        ),
        max_data_cutoff=CanonicalForecastCutoff(
            draw_number=history.cutoff_draw,
            draw_date=history.cutoff_date,
        ),
        history=CanonicalHistoryIdentity(
            cutoff_draw_number=history.cutoff_draw,
            cutoff_date=history.cutoff_date,
            draw_count=history.draw_count,
            history_sha256=history.history_sha256,
            history_caveat=history.history_caveat,
        ),
        registered_streams=streams,
        predictions=predictions,
        implementation_identity=_resolve_forecast_implementation_identity(source_head),
        expected_authority_sha256=(
            CANONICAL_FORECAST_SHA256 if destination == CANONICAL_FORECAST_AUTHORITY_PATH else None
        ),
    )


def _resolve_forecast_implementation_identity(source_head: str) -> ImplementationIdentity:
    if re.fullmatch(r"[0-9a-f]{40}", source_head, flags=re.ASCII) is None:
        raise SchedulerInvariantError("canonical forecast source HEAD is invalid")
    try:
        completed = subprocess.run(
            [
                "/usr/bin/git",
                "-C",
                str(SOURCE_WORKTREE),
                "rev-parse",
                f"{source_head}^{{tree}}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        tree = completed.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise SchedulerInvariantError(
            "canonical forecast implementation tree cannot be resolved"
        ) from exc
    if re.fullmatch(r"[0-9a-f]{40}", tree, flags=re.ASCII) is None:
        raise SchedulerInvariantError("canonical forecast implementation tree is invalid")
    sources: list[ImplementationSource] = []
    try:
        for relative_path in CANONICAL_FORECAST_SOURCE_PATHS:
            raw = (SOURCE_WORKTREE / relative_path).read_bytes()
            sources.append(ImplementationSource(relative_path, hashlib.sha256(raw).hexdigest()))
    except OSError as exc:
        raise SchedulerInvariantError(
            "canonical forecast implementation source cannot be read"
        ) from exc
    return ImplementationIdentity(source_head, tree, tuple(sources))


def _forecast_health_template(
    config: SchedulerConfig,
    target: PredictionTarget,
    *,
    status: str,
    publication: str | None = None,
    artifact_sha256: str | None = None,
    input_manifest_sha256: str | None = None,
    error_class: str | None = None,
    reason: str | None = None,
) -> dict[str, object]:
    return {
        "status": status,
        "publication": publication,
        "target_draw": target.draw_number,
        "method_id": CANONICAL_CONSENSUS_METHOD_ID,
        "method_version": CANONICAL_CONSENSUS_METHOD_VERSION,
        "artifact_path": str(_forecast_authority_path(config.operation_root, target)),
        "artifact_sha256": artifact_sha256,
        "input_manifest_sha256": input_manifest_sha256,
        "error_class": error_class,
        "reason": reason,
    }


def _forecast_waiting_health(
    config: SchedulerConfig,
    target: PredictionTarget,
) -> dict[str, object]:
    return _forecast_health_template(
        config,
        target,
        status="WAITING_FOR_PREDICTIONS",
        error_class="MISSING_STREAM_INPUT",
        reason="BLOCK_MISSING_STREAM_INPUT",
    )


def _forecast_skipped_postdraw_health(
    config: SchedulerConfig,
    target: PredictionTarget,
) -> dict[str, object]:
    return _forecast_health_template(
        config,
        target,
        status="SKIPPED_POST_DRAW",
        error_class=None,
        reason="NO_MATERIALIZATION_AFTER_SCHEDULED_AT",
    )


def _forecast_missed_deadline_health(
    config: SchedulerConfig,
    target: PredictionTarget,
) -> dict[str, object]:
    return _forecast_health_template(
        config,
        target,
        status="MISSED_PRE_OUTCOME_WINDOW",
        error_class="PRE_OUTCOME_WINDOW_MISSED",
        reason="BLOCKED_PRE_OUTCOME_WINDOW_CLOSED",
    )


def _forecast_failure_health(
    config: SchedulerConfig,
    target: PredictionTarget,
    exc: CanonicalForecastMaterializationError,
) -> dict[str, object]:
    status = {
        "FORECAST_AUTHORITY_CONFLICT": "CONFLICT",
        "PRE_OUTCOME_WINDOW_MISSED": "MISSED_PRE_OUTCOME_WINDOW",
    }.get(exc.code, "ERROR")
    return _forecast_health_template(
        config,
        target,
        status=status,
        error_class=exc.code,
        reason=exc.reason,
    )


def _portfolio_health_template(
    config: SchedulerConfig,
    target: PredictionTarget,
    *,
    status: str,
    error_class: str | None = None,
    reason: str | None = None,
) -> dict[str, object]:
    return {
        "status": status,
        "target_draw": target.draw_number,
        "method_id": PORTFOLIO_METHOD_ID,
        "method_version": PORTFOLIO_METHOD_VERSION,
        "portfolio_authority_locator": str(
            default_portfolio_destination(config.operation_root, target.draw_number)
        ),
        "error_class": error_class,
        "reason": reason,
    }


def _portfolio_waiting_health(
    config: SchedulerConfig, target: PredictionTarget
) -> dict[str, object]:
    return _portfolio_health_template(
        config,
        target,
        status="WAITING_FOR_PREDICTIONS",
        error_class="MISSING_STREAM_INPUT",
        reason="BLOCK_MISSING_STREAM_INPUT",
    )


def _portfolio_skipped_postdraw_health(
    config: SchedulerConfig, target: PredictionTarget
) -> dict[str, object]:
    return _portfolio_health_template(
        config,
        target,
        status="SKIPPED_POST_DRAW",
        reason="NO_MATERIALIZATION_AFTER_SCHEDULED_AT",
    )


def _portfolio_missed_deadline_health(
    config: SchedulerConfig, target: PredictionTarget
) -> dict[str, object]:
    return _portfolio_health_template(
        config,
        target,
        status="MISSED_PRE_OUTCOME_WINDOW",
        error_class="PRE_OUTCOME_WINDOW_MISSED",
        reason="BLOCKED_PRE_OUTCOME_WINDOW_CLOSED",
    )


def _portfolio_failure_health(
    config: SchedulerConfig,
    target: PredictionTarget,
    exc: PortfolioMaterializationError,
) -> dict[str, object]:
    status = "CONFLICT" if isinstance(exc, PortfolioAuthorityConflictError) else "ERROR"
    return _portfolio_health_template(
        config,
        target,
        status=status,
        error_class=type(exc).__name__,
        reason=str(exc),
    )


def run_scheduler_cycle(
    config: SchedulerConfig,
    backend: SchedulerBackend,
    *,
    clock: Clock = lambda: datetime.now(UTC),
    source_head_resolver: SourceHeadResolver = lambda path: _resolve_source_head(path),
    native_v6_caller: Callable[[PredictionTarget, datetime], dict[str, object]] | None = None,
) -> dict[str, object]:
    """Run one locked schedule→primary PRE/POST→isolated shadow→health cycle."""

    try:
        lock = AdvisoryProcessLock(config.lock_path)
        lock.__enter__()
    except SchedulerAlreadyRunning:
        return {
            "schema_version": HEALTH_SCHEMA_VERSION,
            "label": config.label,
            "version": config.version,
            "current_status": "ALREADY_RUNNING",
            "lock_contention": True,
        }

    lock_released = False
    try:
        started_at = _as_utc(clock())
        previous = _read_optional_json_object(config.health_path)
        source_head = source_head_resolver(SOURCE_WORKTREE)
        running = _base_health(config, started_at, source_head, previous)
        _atomic_health_write(config.health_path, running)
        shadow_summary = shadow_health_not_run(
            "SKIPPED_PRIMARY_NOT_READY", canonical_source_head=source_head
        )
        shadow_hook_name: str | None = None
        shadow_primary_status = "NOT_RUN"
        cycle_warnings: list[str] = []
        native_v6_result: dict[str, object] | None = None
        try:
            try:
                announcement = backend.refresh_schedule(started_at)
            except (
                LocalSchedulerSafetyError,
                SchedulerInvariantError,
                SchedulerAlreadyRunning,
            ):
                raise
            except OfficialScheduleSyncError as exc:
                warning = f"OFFICIAL_SCHEDULE_SYNC_WARNING: {type(exc).__name__}: {exc}"
                cycle_warnings.append(warning)
                announcement = ScheduleRefreshResult(
                    status="SYNC_WARNING_DB_FALLBACK",
                    source_url=config.schedule_url,
                    source_payload_sha256=None,
                    observed_at=started_at,
                    inventory_count=0,
                    b649_targets=(),
                    strict_tls_fallback_used=False,
                )
            target = backend.resolve_target()
            if target is None:
                raise OfficialScheduleUnavailableError(
                    "STOP_OFFICIAL_SCHEDULE_UNAVAILABLE: no target can be resolved"
                    + (f"; {cycle_warnings[-1]}" if cycle_warnings else "")
                )
            inventory = backend.inspect_predictions(target)
            decision_at = _as_utc(clock())
            scheduled_at = _target_scheduled_at(target)
            generation: dict[str, object] = {
                "status": "NOT_DUE",
                "requested_stream_ids": [],
                "created_prediction_paths": [],
                "failures": [],
            }
            official_sync: dict[str, object] = {"status": "NOT_DUE"}
            portfolio_materialization: dict[str, object] = {"status": "NOT_DUE"}
            if decision_at < scheduled_at:
                if native_v6_caller is not None:
                    try:
                        native_v6_result = native_v6_caller(target, decision_at)
                    except Exception as exc:
                        native_v6_result = {
                            "status": "REJECTED",
                            "error_class": type(exc).__name__,
                            "reason": str(exc),
                        }
                if inventory.missing_stream_ids:
                    generation = backend.generate_predraw(
                        target,
                        inventory.missing_stream_ids,
                    )
                    generation = {"status": "ATTEMPTED", **generation}
                    inventory = backend.inspect_predictions(target)
                else:
                    generation = {**generation, "status": "NO_OP"}
                predraw_deadline_passed: bool | None = None
                if not inventory.ready:
                    forecast_materialization = _forecast_waiting_health(config, target)
                elif predraw_deadline_passed := _as_utc(clock()) >= scheduled_at:
                    forecast_materialization = _forecast_missed_deadline_health(config, target)
                else:
                    try:
                        forecast_materialization = backend.materialize_forecast(
                            target,
                            source_head=source_head,
                            inventory=inventory,
                        )
                    except CanonicalForecastMaterializationError as exc:
                        forecast_materialization = _forecast_failure_health(
                            config,
                            target,
                            exc,
                        )
                    except Exception as exc:
                        forecast_materialization = _forecast_health_template(
                            config,
                            target,
                            status="ERROR",
                            error_class=type(exc).__name__,
                            reason="BLOCK_FORECAST_MATERIALIZATION",
                        )
                    else:
                        if forecast_materialization.get("status") != "COMPLETE":
                            forecast_materialization = _forecast_health_template(
                                config,
                                target,
                                status="ERROR",
                                error_class="FORECAST_HEALTH_INVALID",
                                reason="BLOCK_FORECAST_HEALTH_INVALID",
                            )
                # Portfolio readiness is a distinct lifecycle from Authority B: it is
                # computed independently and never reads or influences
                # forecast_complete/terminal_status/the shadow hook below. It reuses
                # the same clock reading forecast's deadline check just made rather
                # than reading the clock again.
                if not inventory.ready:
                    portfolio_materialization = _portfolio_waiting_health(config, target)
                elif predraw_deadline_passed:
                    portfolio_materialization = _portfolio_missed_deadline_health(config, target)
                else:
                    try:
                        portfolio_materialization = backend.materialize_predraw_portfolios(
                            target,
                            inventory,
                        )
                    except PortfolioMaterializationError as exc:
                        portfolio_materialization = _portfolio_failure_health(
                            config,
                            target,
                            exc,
                        )
                    except Exception as exc:
                        portfolio_materialization = _portfolio_health_template(
                            config,
                            target,
                            status="ERROR",
                            error_class=type(exc).__name__,
                            reason="BLOCK_PORTFOLIO_MATERIALIZATION",
                        )
                forecast_complete = forecast_materialization.get("status") == "COMPLETE"
                postdraw = PostDrawResult(
                    outcome_status="NOT_DUE",
                    scoring_status="NOT_DUE",
                    reporting_status="CURRENT",
                    cycle_action=(
                        "PREDRAW_CREATED"
                        if inventory.ready
                        and forecast_complete
                        and generation["status"] == "ATTEMPTED"
                        else "NO_OP"
                        if inventory.ready and forecast_complete
                        else "WAITING_FOR_FORECAST"
                        if inventory.ready
                        else "WAITING_FOR_PREDRAW"
                    ),
                )
                terminal_status = (
                    "PREDRAW_READY"
                    if inventory.ready and forecast_complete
                    else "WAITING_FOR_FORECAST"
                    if inventory.ready
                    else "WAITING_FOR_PREDRAW"
                )
                if inventory.ready and forecast_complete:
                    shadow_hook_name = "run_shadow_predraw"
                    shadow_primary_status = "PREDRAW_READY"
                else:
                    shadow_summary = shadow_health_not_run(
                        "SKIPPED_PRIMARY_NOT_READY",
                        target=target,
                        primary_status_observed=terminal_status,
                        canonical_source_head=source_head,
                    )
            else:
                if native_v6_caller is not None:
                    native_v6_result = {
                        "status": "SKIPPED_DUE_FIRST",
                        "producer_invoked": False,
                    }
                forecast_materialization = _forecast_skipped_postdraw_health(config, target)
                portfolio_materialization = _portfolio_skipped_postdraw_health(config, target)
                official_sync = backend.sync_official_outcome(target)
                postdraw = backend.complete_postdraw(target, inventory)
                terminal_status = (
                    "PRE_DRAW_INCOMPLETE"
                    if not inventory.ready
                    else "COMPLETE"
                    if postdraw.outcome_available
                    else "WAITING_FOR_OUTCOME"
                )
                if inventory.ready:
                    shadow_hook_name = "run_shadow_postdraw"
                    shadow_primary_status = (
                        "COMPLETE" if postdraw.outcome_available else "WAITING_FOR_OUTCOME"
                    )
                else:
                    shadow_summary = shadow_health_not_run(
                        "SKIPPED_PRIMARY_NOT_READY",
                        target=target,
                        primary_status_observed="PRE_DRAW_INCOMPLETE",
                        canonical_source_head=source_head,
                    )

            next_target = backend.resolve_target()
            finished_at = _as_utc(clock())
            incomplete = _updated_incomplete_targets(
                previous,
                target=target,
                inventory=inventory,
                scheduled_at=scheduled_at,
                observed_at=decision_at,
            )
            terminal = {
                **running,
                "current_status": terminal_status,
                "finished_at": _utc_text(finished_at),
                "last_success_at": _utc_text(finished_at),
                "current_target": _target_dict(target),
                "next_target": None if next_target is None else _target_dict(next_target),
                "target_draw_date": target.draw_date,
                "readiness_deadline": _utc_text(scheduled_at),
                "expected_stream_count": config.expected_stream_count,
                "actual_available_stream_count": inventory.actual_available_count,
                "ready_before_draw": inventory.ready,
                "prediction_inventory": inventory.health_dict(),
                "prediction_generation": generation,
                "forecast_materialization": forecast_materialization,
                "portfolio_materialization": portfolio_materialization,
                "announcement": announcement.health_dict(),
                "official_sync": official_sync,
                "outcome_status": postdraw.outcome_status,
                "scoring_status": postdraw.scoring_status,
                "reporting_status": postdraw.reporting_status,
                "cycle_action": postdraw.cycle_action,
                "lock_contention": False,
                "error_class": None,
                "error_message": None,
                "consecutive_failures": 0,
                "pre_draw_incomplete_targets": incomplete,
                "warnings": list(cycle_warnings),
            }
            if native_v6_result is not None:
                terminal["native_v6"] = native_v6_result
            _atomic_health_write(config.health_path, _primary_health_payload(terminal))
            lock.__exit__(None, None, None)
            lock_released = True
            if shadow_hook_name is not None:
                shadow_summary = _run_shadow_hook(
                    backend,
                    shadow_hook_name,
                    target,
                    _as_utc(clock()),
                    primary_status=shadow_primary_status,
                    canonical_source_head=source_head,
                )
            terminal[SHADOW_HEALTH_NAMESPACE] = shadow_summary
            return terminal
        except Exception as exc:
            finished_at = _as_utc(clock())
            failures = _previous_failure_count(previous) + 1
            failed = {
                **running,
                "current_status": "ERROR",
                "finished_at": _utc_text(finished_at),
                "last_success_at": _previous_last_success(previous),
                "lock_contention": False,
                "error_class": type(exc).__name__,
                "error_message": str(exc),
                "consecutive_failures": failures,
                "warnings": list(cycle_warnings),
                SHADOW_HEALTH_NAMESPACE: shadow_health_not_run(
                    "SKIPPED_PRIMARY_ERROR",
                    last_error=f"primary cycle: {type(exc).__name__}: {exc}",
                    canonical_source_head=source_head,
                ),
            }
            _atomic_health_write(config.health_path, _primary_health_payload(failed))
            return failed
    finally:
        if not lock_released:
            lock.__exit__(None, None, None)


def evaluate_health_status(
    health: Mapping[str, object],
    *,
    now: datetime,
) -> dict[str, object]:
    """Return a deterministic live status, including stale scheduler detection."""

    payload = dict(health)
    recorded = payload.get("current_status")
    payload["recorded_status"] = recorded
    if recorded == "ERROR":
        payload["status"] = "ERROR"
        return payload
    finished = payload.get("finished_at")
    if recorded == "RUNNING" and finished is None:
        finished = payload.get("started_at")
    stale_after = payload.get("stale_after_seconds", STALE_AFTER_SECONDS)
    if type(finished) is not str or type(stale_after) is not int:
        payload["status"] = "ERROR"
        payload["status_error"] = "health record lacks stale-detection fields"
        return payload
    try:
        age = (_as_utc(now) - _parse_utc_text(finished)).total_seconds()
    except (TypeError, ValueError):
        payload["status"] = "ERROR"
        payload["status_error"] = "health record timestamp is invalid"
        return payload
    payload["age_seconds"] = max(0.0, round(age, 3))
    payload["status"] = "STALE" if age > stale_after else recorded
    return payload


def build_launchd_plist(config: SchedulerConfig) -> bytes:
    """Build the exact user LaunchAgent property list."""

    if config.script_path != config.source_worktree / "tools/b649_goalc_local_scheduler.py":
        raise ValueError(
            "scheduler script must reside at tools/b649_goalc_local_scheduler.py "
            "inside source_worktree"
        )
    payload: dict[str, object] = {
        "Label": config.label,
        "ProgramArguments": [
            str(config.python_executable),
            str(config.script_path),
            "run",
        ],
        "RunAtLoad": True,
        "StartInterval": config.start_interval_seconds,
        "KeepAlive": False,
        "WorkingDirectory": str(config.source_worktree),
        "StandardOutPath": str(config.stdout_path),
        "StandardErrorPath": str(config.stderr_path),
        "EnvironmentVariables": {
            DRAW_PROVIDER_SOURCE_ENV: OFFICIAL_TAIWAN_LOTTERY_SOURCE,
            "LOTTOLAB_DATA_DIR": str(config.data_root),
            "PYTHONPATH": str(config.source_worktree / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def write_launchd_plist(config: SchedulerConfig) -> Path:
    """Atomically write and read back only the configured plist path."""

    _ensure_private_directory(config.scheduler_root)
    encoded = build_launchd_plist(config)
    identity = _safe_file_identity(config.plist_path, missing_ok=True)
    _atomic_replace_bytes(
        config.plist_path,
        encoded,
        expected_identity=identity,
        validate=_validate_plist_file,
    )
    if config.plist_path.read_bytes() != encoded:
        raise LocalSchedulerSafetyError("launchd plist readback differs")
    return config.plist_path


def _base_health(
    config: SchedulerConfig,
    started_at: datetime,
    source_head: str,
    previous: Mapping[str, object] | None,
) -> dict[str, object]:
    return {
        "schema_version": HEALTH_SCHEMA_VERSION,
        "label": config.label,
        "version": config.version,
        "canonical_repository": str(config.canonical_repository),
        "source_worktree": str(SOURCE_WORKTREE),
        "observed_source_head": source_head,
        "started_at": _utc_text(started_at),
        "finished_at": None,
        "last_success_at": _previous_last_success(previous),
        "current_status": "RUNNING",
        "current_target": None,
        "next_target": None,
        "target_draw_date": None,
        "readiness_deadline": None,
        "expected_stream_count": config.expected_stream_count,
        "actual_available_stream_count": 0,
        "ready_before_draw": False,
        "prediction_inventory": None,
        "prediction_generation": None,
        "forecast_materialization": {
            "status": "NOT_DUE",
            "publication": None,
            "target_draw": None,
            "method_id": CANONICAL_CONSENSUS_METHOD_ID,
            "method_version": CANONICAL_CONSENSUS_METHOD_VERSION,
            "artifact_path": None,
            "artifact_sha256": None,
            "input_manifest_sha256": None,
            "error_class": None,
            "reason": None,
        },
        "portfolio_materialization": {
            "status": "NOT_DUE",
            "target_draw": None,
            "method_id": PORTFOLIO_METHOD_ID,
            "method_version": PORTFOLIO_METHOD_VERSION,
            "portfolio_authority_locator": None,
            "error_class": None,
            "reason": None,
        },
        "announcement": None,
        "official_sync": {"status": "NOT_RUN"},
        "warnings": [],
        "outcome_status": "NOT_RUN",
        "scoring_status": "NOT_RUN",
        "reporting_status": "NOT_RUN",
        "cycle_action": "RUNNING",
        "next_draw_rollover_status": "NOT_DUE",
        "lock_contention": False,
        "error_class": None,
        "error_message": None,
        "consecutive_failures": _previous_failure_count(previous),
        "pre_draw_incomplete_targets": _previous_incomplete_targets(previous),
        "start_interval_seconds": config.start_interval_seconds,
        "stale_after_seconds": config.stale_after_seconds,
    }


def _updated_incomplete_targets(
    previous: Mapping[str, object] | None,
    *,
    target: PredictionTarget,
    inventory: PredictionInventory,
    scheduled_at: datetime,
    observed_at: datetime,
) -> list[dict[str, object]]:
    records = {
        cast(str, item["draw_number"]): dict(item)
        for item in _previous_incomplete_targets(previous)
        if type(item.get("draw_number")) is str
    }
    if observed_at >= scheduled_at and not inventory.ready:
        records[target.draw_number] = {
            "lottery_type": target.lottery_type,
            "draw_number": target.draw_number,
            "draw_date": target.draw_date,
            "scheduled_at": _utc_text(scheduled_at),
            "expected_stream_count": len(inventory.expected_stream_ids),
            "actual_available_stream_count": inventory.actual_available_count,
            "missing_stream_ids": list(inventory.missing_stream_ids),
        }
    return [records[key] for key in sorted(records, key=int)]


def _previous_incomplete_targets(
    previous: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    if previous is None:
        return []
    raw = previous.get("pre_draw_incomplete_targets")
    if not isinstance(raw, list):
        return []
    result: list[dict[str, object]] = []
    for item in cast(list[object], raw):
        if isinstance(item, dict):
            result.append(cast(dict[str, object], item))
    return result


def _previous_last_success(previous: Mapping[str, object] | None) -> object:
    return None if previous is None else previous.get("last_success_at")


def _previous_failure_count(previous: Mapping[str, object] | None) -> int:
    if previous is None:
        return 0
    value = previous.get("consecutive_failures", 0)
    return value if type(value) is int and value >= 0 else 0


def _target_scheduled_at(target: PredictionTarget) -> datetime:
    value = _parse_aware_datetime(target.scheduled_at, "target scheduled_at")
    if value.astimezone(TAIPEI).date().isoformat() != target.draw_date:
        raise SchedulerInvariantError("target scheduled_at local date conflicts")
    return value


def _target_dict(target: PredictionTarget) -> dict[str, object]:
    return {
        "lottery_type": target.lottery_type,
        "draw_number": target.draw_number,
        "draw_date": target.draw_date,
        "scheduled_at": _utc_text(_target_scheduled_at(target)),
    }


def _missing_score_run_ids(
    root: Path,
    draw_number: str,
    required_run_ids: Sequence[str],
) -> tuple[str, ...]:
    return tuple(
        run_id
        for run_id in required_run_ids
        if not (root / "scores" / draw_number / f"{run_id}.json").is_file()
    )


def _reporting_paths_current(root: Path) -> bool:
    return all(
        (root / name).is_file()
        for name in (
            "performance.jsonl",
            "research-summary.json",
            "head_to_head.jsonl",
            "history_freshness.jsonl",
        )
    )


def _new_scheduler_prediction_run_id(
    target: PredictionTarget,
    stream: StrategyStream,
    observed_at: datetime,
) -> str:
    local = observed_at.astimezone(TAIPEI)
    stamp = local.strftime("%Y%m%dT%H%M%S%f%z").replace("+", "p").replace("-", "m")
    return f"{target.draw_number}-{stream.strategy_id}-{stamp}-{uuid4().hex[:8]}"


def _encode_operational_announcements(
    announcements: Sequence[TargetAnnouncement],
) -> bytes:
    rows: list[dict[str, object]] = []
    for announcement in announcements:
        rows.append(
            {
                "schedule_timezone": announcement.schedule_timezone,
                "scheduled_at": _utc_text(announcement.scheduled_at),
                "source": {
                    "observed_at": _utc_text(announcement.source.observed_at),
                    "source_id": announcement.source.source_id,
                    "source_locator": announcement.source.source_locator,
                    "source_payload_sha256": announcement.source.source_sha256,
                    "source_version": announcement.source.source_version,
                },
                "target": announcement.target.canonical_dict(),
            }
        )
    payload = {
        "schema_version": OPERATIONAL_ANNOUNCEMENT_SCHEMA_VERSION,
        "announcements": rows,
    }
    return (_canonical_json(payload) + "\n").encode("utf-8")


def _announcement_sort_key(
    announcement: TargetAnnouncement,
) -> tuple[datetime, str, str, int, str]:
    return (
        announcement.scheduled_at,
        announcement.target.lottery_type.value,
        announcement.target.draw_date.isoformat(),
        int(announcement.target.draw_number),
        announcement.target.draw_number,
    )


def _is_official_b649_announcement(
    announcement: TargetAnnouncement,
    *,
    source_url: str,
) -> bool:
    return (
        announcement.target.lottery_type is LotteryType.BIG_LOTTO
        and announcement.schedule_timezone == SCHEDULE_TIMEZONE
        and announcement.source.source_id == OFFICIAL_SCHEDULE_SOURCE_ID
        and announcement.source.source_version == OFFICIAL_SCHEDULE_SOURCE_VERSION
        and announcement.source.source_locator == source_url
    )


@dataclass(frozen=True, slots=True)
class _FileIdentity:
    device: int
    inode: int
    mode: int
    uid: int
    links: int
    size: int
    modified_ns: int


def _safe_file_identity(path: Path, *, missing_ok: bool) -> _FileIdentity | None:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise LocalSchedulerSafetyError(f"required file does not exist: {path}") from None
    if not stat.S_ISREG(metadata.st_mode):
        raise LocalSchedulerSafetyError(f"path must be a regular file: {path}")
    if metadata.st_uid != os.getuid():
        raise LocalSchedulerSafetyError(f"path must be owned by the current user: {path}")
    if stat.S_IMODE(metadata.st_mode) != 0o600:
        raise LocalSchedulerSafetyError(f"path mode must be exactly 0600: {path}")
    if metadata.st_nlink != 1:
        raise LocalSchedulerSafetyError(f"path must have exactly one hard link: {path}")
    return _FileIdentity(
        device=metadata.st_dev,
        inode=metadata.st_ino,
        mode=metadata.st_mode,
        uid=metadata.st_uid,
        links=metadata.st_nlink,
        size=metadata.st_size,
        modified_ns=metadata.st_mtime_ns,
    )


def _atomic_replace_bytes(
    path: Path,
    encoded: bytes,
    *,
    expected_identity: _FileIdentity | None,
    validate: Callable[[Path], object] | None = None,
) -> None:
    if not path.parent.is_dir():
        raise LocalSchedulerSafetyError(f"destination directory does not exist: {path.parent}")
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC,
            0o600,
        )
        os.fchmod(descriptor, 0o600)
        _validate_owned_regular_descriptor(descriptor, "temporary file", mode=0o600)
        view = memoryview(encoded)
        while view:
            written = os.write(descriptor, view)
            view = view[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        if validate is not None:
            validate(temporary)
        if _safe_file_identity(path, missing_ok=True) != expected_identity:
            raise LocalSchedulerSafetyError(f"destination changed during atomic write: {path}")
        os.replace(temporary, path)
        directory_descriptor = os.open(path.parent, os.O_RDONLY | _CLOEXEC)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
        _safe_file_identity(path, missing_ok=False)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        with suppress(FileNotFoundError):
            temporary.unlink()


def _atomic_health_write(path: Path, value: Mapping[str, object]) -> None:
    _ensure_private_directory(path.parent)
    encoded = (_canonical_json(value) + "\n").encode("utf-8")
    identity = _safe_file_identity(path, missing_ok=True)
    _atomic_replace_bytes(path, encoded, expected_identity=identity, validate=_validate_json_file)


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = os.lstat(path)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise LocalSchedulerSafetyError(f"scheduler directory must be owner-only: {path}")


def _validate_owned_directory(path: Path, *, mode: int) -> None:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError as exc:
        raise LocalSchedulerSafetyError(f"required directory does not exist: {path}") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != mode
    ):
        raise LocalSchedulerSafetyError(
            f"directory must be current-user owned with mode {mode:04o}: {path}"
        )


def _validate_owned_regular_descriptor(descriptor: int, label: str, *, mode: int) -> None:
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != mode
        or metadata.st_nlink != 1
    ):
        raise LocalSchedulerSafetyError(f"{label} has an unsafe filesystem identity")


def _validate_json_file(path: Path) -> None:
    _read_json_object(path)


def _validate_plist_file(path: Path) -> None:
    with path.open("rb") as handle:
        parsed = plistlib.load(handle)
    if not isinstance(parsed, dict):
        raise LocalSchedulerSafetyError("launchd plist must decode to one dictionary")


def _read_optional_json_object(path: Path) -> dict[str, object] | None:
    identity = _safe_file_identity(path, missing_ok=True)
    if identity is None:
        return None
    return _read_json_object(path)


def _read_json_object_with_bytes(path: Path) -> tuple[dict[str, object], bytes]:
    try:
        raw_bytes = path.read_bytes()
        parsed: object = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalSchedulerSafetyError(f"JSON file is invalid: {path}") from exc
    if not isinstance(parsed, dict):
        raise LocalSchedulerSafetyError(f"JSON file must contain one object: {path}")
    mapping = cast(dict[object, object], parsed)
    if any(type(key) is not str for key in mapping):
        raise LocalSchedulerSafetyError(f"JSON file must contain one object: {path}")
    return cast(dict[str, object], mapping), raw_bytes


def _read_json_object(path: Path) -> dict[str, object]:
    parsed, _ = _read_json_object_with_bytes(path)
    return parsed


def _required_text(value: Mapping[str, object], key: str, path: Path) -> str:
    result = value.get(key)
    if type(result) is not str or not result:
        raise SchedulerInvariantError(f"{key} must be non-empty text: {path}")
    return result


def _parse_aware_datetime(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise SchedulerInvariantError(f"{label} must be an ISO datetime") from exc
    if parsed.tzinfo is None:
        raise SchedulerInvariantError(f"{label} must be timezone-aware")
    return parsed.astimezone(UTC)


def _parse_utc_text(value: str) -> datetime:
    if not value.endswith("Z"):
        raise ValueError("timestamp must use UTC Z text")
    parsed = datetime.fromisoformat(f"{value[:-1]}+00:00")
    if parsed.tzinfo is not UTC:
        raise ValueError("timestamp must use UTC")
    return parsed


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("scheduler clock must be timezone-aware")
    return value.astimezone(UTC)


def _utc_text(value: datetime) -> str:
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _resolve_source_head(worktree: Path) -> str:
    completed = subprocess.run(
        ["/usr/bin/git", "-C", str(worktree), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    value = completed.stdout.strip()
    if re.fullmatch(r"[0-9a-f]{40}", value, flags=re.ASCII) is None:
        raise SchedulerInvariantError("observed source HEAD is invalid")
    return value


def _forecast_stream_record(
    target: PredictionTarget,
    record: ValidatedPredictionRecord,
) -> dict[str, object]:
    """Build one STREAMS entry from an inventory-validated prediction record.

    ``inspect_prediction_inventory`` already proves temporal class, the
    before-deadline timestamp, and ticket presence; this adds the one PRE_OUTCOME
    check it does not make -- that the stored history cutoff is strictly before
    the target draw -- by reusing the exact same authority prediction generation
    itself is bound by (``_assert_causal_cutoff``), never a new comparison.
    """

    strategy_id = record.strategy_id
    path = record.path
    prediction = record.payload

    strategy_version = _required_text(prediction, "strategy_version", path)
    prediction_run_id = _required_text(prediction, "prediction_run_id", path)
    prediction_created_at = _required_text(prediction, "prediction_created_at", path)
    history_cutoff_value = prediction.get("history_cutoff")
    if not isinstance(history_cutoff_value, dict):
        raise SchedulerInvariantError(f"{strategy_id}: history_cutoff must be an object: {path}")
    history_cutoff = cast(dict[str, object], history_cutoff_value)
    cutoff_draw = history_cutoff.get("draw_number")
    cutoff_date = history_cutoff.get("draw_date")
    if type(cutoff_draw) is not str or not cutoff_draw:
        raise SchedulerInvariantError(
            f"{strategy_id}: history_cutoff.draw_number must be non-empty text: {path}"
        )
    if type(cutoff_date) is not str or not cutoff_date:
        raise SchedulerInvariantError(
            f"{strategy_id}: history_cutoff.draw_date must be non-empty text: {path}"
        )
    try:
        _assert_causal_cutoff(
            target_draw_number=target.draw_number,
            target_draw_date=target.draw_date,
            history_cutoff_draw=cutoff_draw,
            history_cutoff_date=cutoff_date,
            history_rows=(),
        )
    except ValueError as exc:
        raise SchedulerInvariantError(f"{strategy_id}: {exc}: {path}") from exc
    tickets = prediction.get("tickets")
    if not isinstance(tickets, list) or not tickets:
        raise SchedulerInvariantError(f"{strategy_id}: AVAILABLE prediction has no tickets: {path}")
    return {
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "prediction_run_id": prediction_run_id,
        "prediction_created_at": prediction_created_at,
        "history_cutoff_draw": cutoff_draw,
        "tickets": tickets,
    }


def _forecast_authority_path(operation_root: Path, target: PredictionTarget) -> Path:
    """Resolve the dynamic authority path, retaining the pinned 087 test seam."""

    if CANONICAL_FORECAST_AUTHORITY_PATH != _DEFAULT_CANONICAL_FORECAST_AUTHORITY_PATH:
        return CANONICAL_FORECAST_AUTHORITY_PATH
    if (
        operation_root == GOALC_ROOT
        and target.draw_number == "115000087"
        and target.draw_date == "2026-09-11"
    ):
        return CANONICAL_FORECAST_AUTHORITY_PATH
    return (
        operation_root
        / "forecasts"
        / target.draw_number
        / CANONICAL_CONSENSUS_METHOD_ID
        / CANONICAL_CONSENSUS_METHOD_VERSION
        / "final_forecast_payload.json"
    )


def _forecast_command(
    config: SchedulerConfig, backend: ForecastBackend
) -> tuple[dict[str, object], int]:
    """Deliver the currently available PRE_OUTCOME forecast without any write.

    Reuses exactly the existing target resolution and prediction-inventory
    authority ``run`` itself uses (``backend.resolve_target`` /
    ``backend.inspect_predictions``); never refreshes the official schedule,
    generates predictions, syncs an outcome, completes post-draw, or runs a
    scheduler cycle.  Existing-authority validation is delegated to the
    application service in the read-only backend preview.
    """

    target = backend.resolve_target()
    if target is None:
        return {"FORECAST_STATUS": "NO_TARGET_RESOLVED"}, 1

    target_fields: dict[str, object] = {
        "TARGET_DRAW": target.draw_number,
        "TARGET_DRAW_DATE": target.draw_date,
        "TARGET_SCHEDULED_AT": target.scheduled_at,
    }
    try:
        inventory = backend.inspect_predictions(target)
    except SchedulerInvariantError as exc:
        return {
            "FORECAST_STATUS": "INVALID_TEMPORAL_AUTHORITY",
            **target_fields,
            "VIOLATIONS": [str(exc)],
        }, 1

    records = {record.strategy_id: record for record in inventory.available_records}
    streams: list[dict[str, object]] = []
    violations: list[str] = []
    for strategy_id in inventory.available_stream_ids:
        record = records.get(strategy_id)
        if record is None:
            violations.append(
                f"{strategy_id}: AVAILABLE PRE_DRAW record vanished between inventory and read"
            )
            continue
        try:
            streams.append(_forecast_stream_record(target, record))
        except SchedulerInvariantError as exc:
            violations.append(str(exc))

    if violations:
        return {
            "FORECAST_STATUS": "INVALID_TEMPORAL_AUTHORITY",
            **target_fields,
            "VIOLATIONS": violations,
        }, 1

    missing = list(inventory.missing_stream_ids)
    if missing:
        return {
            "FORECAST_STATUS": "INTERNAL_PREDRAW_READINESS_STATE",
            **target_fields,
            "EXPECTED_STREAM_COUNT": EXPECTED_STREAM_COUNT,
            "AVAILABLE_STREAM_COUNT": len(inventory.available_stream_ids),
            "MISSING_STREAM_IDS": missing,
        }, 0

    analysis_max_data_cutoff = str(
        max(int(cast(str, entry["history_cutoff_draw"])) for entry in streams)
    )
    authority_path = _forecast_authority_path(config.operation_root, target)
    try:
        preview = backend.preview_forecast(target, inventory)
        if preview.publication != "ALREADY_PRESENT":
            raise SchedulerInvariantError(
                "AUTHORITY_B_RESULT_UNAVAILABLE: canonical forecast is not materialized"
            )
        authority_path = preview.destination
        canonical_forecast = preview.payload
        artifact_sha256 = preview.artifact_sha256
    except Exception as exc:
        return {
            "FORECAST_STATUS": "CANONICAL_AUTHORITY_UNAVAILABLE",
            "AUTHORITY_STATUS": "NON_SUCCESS",
            **target_fields,
            "ANALYSIS_MAX_DATA_CUTOFF": analysis_max_data_cutoff,
            "TARGET_RESULT_DEPENDENCY": "NONE",
            "TARGET_RESULT_USED": "NO",
            "EXPECTED_STREAM_COUNT": config.expected_stream_count,
            "AVAILABLE_STREAM_COUNT": len(streams),
            "MISSING_STREAM_IDS": [],
            "CANONICAL_AUTHORITY_PATH": str(authority_path),
            "CANONICAL_AUTHORITY_ERROR": f"{type(exc).__name__}: {exc}",
        }, 1

    final_recommended_output = cast(list[object], canonical_forecast["final_recommended_output"])
    final_recommended_row = cast(dict[str, object], final_recommended_output[0])
    return {
        "FORECAST_STATUS": "READY",
        "AUTHORITY_STATUS": "CANONICAL",
        **target_fields,
        "ANALYSIS_MAX_DATA_CUTOFF": analysis_max_data_cutoff,
        "TARGET_RESULT_DEPENDENCY": "NONE",
        "TARGET_RESULT_USED": "NO",
        "PRE_OUTCOME_TEMPORAL_INTEGRITY": "PASS",
        "EXPECTED_STREAM_COUNT": config.expected_stream_count,
        "AVAILABLE_STREAM_COUNT": len(streams),
        "MISSING_STREAM_IDS": [],
        "CANONICAL_AUTHORITY_PATH": str(authority_path),
        "CANONICAL_AUTHORITY_SHA256": artifact_sha256,
        "RANKING_AUTHORITY": canonical_forecast["aggregation_method_id"],
        "RANKING_AUTHORITY_VERSION": canonical_forecast["aggregation_method_version"],
        "WEIGHT_POLICY": canonical_forecast["weight_policy"],
        "STREAM_INPUT_MANIFEST_SHA256": canonical_forecast["stream_input_manifest_sha256"],
        "FINAL_DECISION_RANKING": canonical_forecast["final_decision_ranking"],
        "FINAL_RECOMMENDED_OUTPUT": final_recommended_output,
        "FINAL_RECOMMENDED_TICKET": final_recommended_row["predicted_numbers"],
        "CANONICAL_FORECAST_AUTHORITY": canonical_forecast,
        "STREAMS": streams,
    }, 0


def _status_command(config: SchedulerConfig, *, clock: Clock) -> tuple[dict[str, object], int]:
    health = _read_optional_json_object(config.health_path)
    if health is None:
        return {"status": "NOT_CONFIGURED", "health_path": str(config.health_path)}, 1
    evaluated = evaluate_health_status(health, now=clock())
    return evaluated, 1 if evaluated["status"] in {"ERROR", "STALE"} else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Run one locked scheduler cycle.")
    commands.add_parser("status", help="Report live health, including stale detection.")
    write_plist_parser = commands.add_parser(
        "write-plist", help="Atomically emit the exact user LaunchAgent plist."
    )
    write_plist_parser.add_argument(
        "--source-worktree",
        type=Path,
        default=None,
        help=(
            "Explicit runtime worktree root to bind the generated plist to, "
            "overriding the checkout this module happened to load from."
        ),
    )
    commands.add_parser(
        "forecast",
        help="Read-only: deliver the currently available PRE_OUTCOME forecast.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    config = production_config(source_worktree_override=getattr(args, "source_worktree", None))
    if args.command == "write-plist":
        path = write_launchd_plist(config)
        print(_canonical_json({"status": "WRITTEN", "plist_path": str(path)}))
        return 0
    if args.command == "status":
        result, exit_code = _status_command(config, clock=lambda: datetime.now(UTC))
        print(_canonical_json(result))
        return exit_code
    if args.command == "forecast":
        backend = ProductionSchedulerBackend(config, clock=lambda: datetime.now(UTC))
        result, exit_code = _forecast_command(config, backend)
        print(_canonical_json(result))
        return exit_code

    def clock() -> datetime:
        return datetime.now(UTC)

    try:
        backend = ProductionSchedulerBackend(config, clock=clock)
        result = run_scheduler_cycle(config, backend, clock=clock)
    except Exception as exc:
        result = {
            "schema_version": HEALTH_SCHEMA_VERSION,
            "label": config.label,
            "version": config.version,
            "current_status": "ERROR",
            "error_class": type(exc).__name__,
            "error_message": str(exc),
        }
    print(_canonical_json(result))
    return 1 if result.get("current_status") == "ERROR" else 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "AdvisoryProcessLock",
    "OfficialHttpsClient",
    "OfficialScheduleUnavailableError",
    "PostDrawResult",
    "PredictionInventory",
    "ProductionSchedulerBackend",
    "ScheduleRefreshResult",
    "SchedulerAlreadyRunning",
    "SchedulerConfig",
    "build_launchd_plist",
    "evaluate_health_status",
    "inspect_prediction_inventory",
    "parse_official_b649_schedule",
    "production_config",
    "refresh_official_schedule",
    "run_scheduler_cycle",
    "write_launchd_plist",
]

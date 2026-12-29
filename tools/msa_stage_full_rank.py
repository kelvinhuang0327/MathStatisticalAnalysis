# pyright: reportPrivateUsage=false
"""Inspect staged full-window ranking without opening the official database."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from tools import msa_stage_rank_preview as preview
from tools import msa_takeover_rank_gate as gate

Key = tuple[str, str, str]


def _draw_sort_key(draw: str) -> tuple[int, int, str]:
    if draw.isascii() and draw.isdigit():
        return (0, int(draw), "")
    return (1, 0, draw)


@dataclass(frozen=True)
class StageRank:
    key: Key
    ranked: bool | None
    total_periods: int
    reasons: tuple[str, ...]
    draw_ids: tuple[str, ...]


def format_rank_report(results: tuple[StageRank, ...]) -> list[str]:
    ranked = sum(item.ranked is True for item in results)
    unknown = sum(item.ranked is None for item in results)
    lines = [f"會有全期名次 {ranked}/{len(results)}; 無法判定 {unknown}"]
    maxima: dict[str, int] = {}
    for item in results:
        maxima[item.key[0]] = max(maxima.get(item.key[0], 0), item.total_periods)
    for item in results:
        if item.ranked is not True:
            label = "|".join(item.key)
            reason = ", ".join(item.reasons) or "原因不明"
            draws = ", ".join(item.draw_ids) or "無"
            lines.append(f"  {label}: {reason}; 缺期 {draws}; 總期數 {item.total_periods}")
        maximum = maxima[item.key[0]]
        if item.total_periods > 0 and (
            item.total_periods <= 750 or item.total_periods * 4 < maximum * 3
        ):
            label = "|".join(item.key)
            lines.append(f"  {label}: 共 {item.total_periods} 期; 請與同彩種完整期數比較")
    return lines


def rank_approval(results: tuple[StageRank, ...]) -> dict[str, int]:
    return {
        "ranked": sum(item.ranked is True for item in results),
        "total": len(results),
        "unknown": sum(item.ranked is None for item in results),
    }


def apply_activated_holds(
    results: tuple[StageRank, ...], holds: Sequence[tuple[str, str, str, str]]
) -> tuple[StageRank, ...]:
    """Reflect a previously activated cohort whose new execution remains held."""
    held_keys = {hold[:3] for hold in holds}
    return tuple(
        StageRank(item.key, False, item.total_periods,
                  (*item.reasons, "現有血緣將保留此執行版本"), item.draw_ids)
        if item.key in held_keys else item
        for item in results
    )


def require_named_zero_rank_exceptions(
    results: tuple[StageRank, ...], allowed: tuple[str, ...]
) -> tuple[str, ...]:
    """Refuse a confirmed zero-ranked file unless each strategy is named."""
    if not results or any(item.ranked is not False for item in results):
        return ()
    accepted: list[str] = []
    for item in results:
        label = "|".join(item.key)
        unique_name = sum(other.key[1] == item.key[1] for other in results) == 1
        if label not in allowed and not (unique_name and item.key[1] in allowed):
            raise ValueError(f"全期名次為 0; 需逐一指定策略: {label}")
        accepted.append(label)
    return tuple(sorted(accepted))


def _clean_revision() -> str | None:
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    try:
        status = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain"],
            cwd=root, env=env, capture_output=True, text=True, check=True, timeout=10,
        )
        if status.stdout:
            return None
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, env=env, capture_output=True,
            text=True, check=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return revision if len(revision) == 40 else None


def _file_identity(source: Path) -> tuple[int, int, int, int, int]:
    stat = source.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _cache_file(source: Path, directory: Path, revision: str) -> Path:
    data = json.loads(json.dumps([str(source), _file_identity(source), revision]))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return directory / f"{digest}.json"


def _load_cache(path: Path) -> tuple[StageRank, ...] | None:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        document = cast(dict[str, object], raw)
        rows = document.get("rows")
        if document.get("version") != 1 or not isinstance(rows, list):
            return None
        payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if document.get("sha256") != hashlib.sha256(payload.encode()).hexdigest():
            return None
        output: list[StageRank] = []
        for raw_item in cast(list[object], rows):
            if not isinstance(raw_item, dict):
                return None
            item = cast(dict[str, object], raw_item)
            key = item["key"]
            ranked = item["ranked"]
            total = item["total_periods"]
            reasons = item["reasons"]
            draws = item["draw_ids"]
            if (
                not isinstance(key, list) or len(cast(list[object], key)) != 3
                or any(not isinstance(value, str) for value in cast(list[object], key))
                or (ranked is not None and type(ranked) is not bool)
                or type(total) is not int or total < 0
                or not isinstance(reasons, list)
                or any(not isinstance(v, str) for v in cast(list[object], reasons))
                or not isinstance(draws, list)
                or any(not isinstance(v, str) for v in cast(list[object], draws))
            ):
                return None
            typed_key = cast(list[str], key)
            output.append(StageRank((typed_key[0], typed_key[1], typed_key[2]),
                                    ranked, total,
                                    tuple(cast(list[str], reasons)), tuple(cast(list[str], draws))))
        return tuple(output)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cache(path: Path, results: tuple[StageRank, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = [
        {"key": item.key, "ranked": item.ranked, "total_periods": item.total_periods,
         "reasons": item.reasons, "draw_ids": item.draw_ids}
        for item in results
    ]
    normalized = json.loads(json.dumps(data))
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    document = {"version": 1, "rows": normalized,
                "sha256": hashlib.sha256(payload.encode()).hexdigest()}
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as f:
        json.dump(document, f, ensure_ascii=False)
        temporary = Path(f.name)
    os.replace(temporary, path)


def _shared_losses(source: Path, ordered: list[Key]) -> dict[Key, list[gate.RankLoss]]:
    losses: dict[Key, list[gate.RankLoss]] = {}
    for start in range(0, len(ordered), 200):
        for loss in gate._stage_losses(
            source, set(ordered[start : start + 200]), include_no_evaluation=True
        ):
            key = (loss.lottery_type, loss.strategy_id, loss.strategy_version)
            losses.setdefault(key, []).append(loss)
    return losses


def _visibly_incomplete_keys(connection: sqlite3.Connection, keys: set[Key]) -> set[Key]:
    """Choose the cheapest indexed scan without changing the status predicate."""
    statuses = [
        row[0] for row in connection.execute(
            "SELECT DISTINCT execution_status FROM replay_backfill_cells"
        )
        if row[0] is not None and row[0] not in ("COMPLETE", "NOT_ELIGIBLE")
    ]
    if not statuses:
        return set()
    count = sum(
        int(connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_cells WHERE execution_status=?", (status,)
        ).fetchone()[0])
        for status in statuses
    )
    if count <= len(keys) * 10:
        result: set[Key] = set()
        for status in statuses:
            result.update(
                (str(lottery), str(strategy), str(version))
                for lottery, strategy, version in connection.execute(
                    "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
                    "FROM replay_backfill_cells WHERE execution_status=?", (status,)
                )
            )
        return result & keys
    return {
        key for key in keys if connection.execute(
            "SELECT 1 FROM replay_backfill_cells WHERE lottery_type=? "
            "AND strategy_id=? AND strategy_version=? "
            "AND execution_status NOT IN ('COMPLETE','NOT_ELIGIBLE') LIMIT 1",
            key,
        ).fetchone() is not None
    }


def inspect_stage(
    source: Path, *, cache_directory: Path | None = None, _session_revision: str | None = None
) -> tuple[StageRank, ...]:
    """Use the official stage preview as authority; retain shared loss diagnostics."""
    source = source.resolve(strict=True)
    identity = _file_identity(source)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("stage has SQLite sidecars")
    revision = (
        (_session_revision or _clean_revision()) if cache_directory is not None else None
    )
    cache = _cache_file(source, cache_directory, revision) if cache_directory and revision else None
    if cache is not None:
        cached = _load_cache(cache)
        if (
            cached is not None and _file_identity(source) == identity
            and not any(Path(str(source) + suffix).exists()
                        for suffix in ("-wal", "-shm", "-journal"))
            and (_session_revision is not None or _clean_revision() == revision)
        ):
            return cached
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as connection:
        inventories = [
            (str(run), str(lottery), str(strategy), str(version))
            for run, lottery, strategy, version in connection.execute(
                "SELECT run_id,lottery_type,strategy_id,strategy_version "
                "FROM replay_backfill_strategy_inventory"
            )
        ]
        keys = {(lottery, strategy, version) for _, lottery, strategy, version in inventories}
        targets_by_run: dict[tuple[str, str], set[str]] = defaultdict(set)
        for lottery in {key[0] for key in keys}:
            bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            if bound is None:
                raise ValueError(f"unknown selection boundary: {lottery}")
            outside = connection.execute(
                "SELECT 1 FROM replay_backfill_cells WHERE lottery_type=? "
                "AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(target_draw_id AS INTEGER)>? LIMIT 1",
                (lottery, bound),
            ).fetchone()
            if outside is not None:
                raise ValueError(f"stage exceeds selection boundary: {lottery}")
            for run_id, draw_id in connection.execute(
                "SELECT run_id,target_draw_id FROM replay_backfill_targets "
                "WHERE lottery_type=? AND target_draw_id<>'' "
                "AND target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(target_draw_id AS INTEGER)<=?",
                (lottery, bound),
            ):
                targets_by_run[(str(run_id), lottery)].add(str(draw_id))
        visibly_incomplete = _visibly_incomplete_keys(connection, keys)
        targets_by_key: dict[Key, set[str]] = defaultdict(set)
        for run, lottery, strategy, version in inventories:
            targets_by_key[(lottery, strategy, version)].update(targets_by_run[(run, lottery)])

    ordered = sorted(keys)
    parallel_losses: dict[Key, list[gate.RankLoss]] | None = None
    if keys and keys <= visibly_incomplete:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending_losses = pool.submit(_shared_losses, source, ordered)
            result = preview.preview_database(source, full_only=True)
            parallel_losses = pending_losses.result()
    else:
        result = preview.preview_database(source, full_only=True)
    standings: dict[Key, tuple[bool | None, list[str], list[str]]] = {}
    for lottery in result["lotteries"]:
        for strategy in lottery["strategies"]:
            key = (lottery["lottery_type"], strategy["strategy_id"], strategy["strategy_version"])
            full = strategy["windows"]["FULL"]
            gaps = [
                gap for gap in full["gaps"]
                if not (gap["type"] == "NOT_ELIGIBLE" and gap["position"] == "opening")
            ]
            standings[key] = (
                full["has_rank"],
                [str(gap["type"]) for gap in gaps],
                [str(draw) for gap in gaps for draw in gap["draw_ids"]],
            )
    losses = parallel_losses if parallel_losses is not None else _shared_losses(
        source, [key for key in ordered if standings.get(key, (None, [], []))[0] is not True]
    )
    output: list[StageRank] = []
    for key in ordered:
        ranked, reasons, draws = standings.get(key, (None, ["官方預覽無法判定"], []))
        if ranked is True:
            reasons, draws = [], []
        else:
            for loss in losses.get(key, []):
                reasons.append(loss.reason)
                draws.extend(loss.draw_ids)
            if not reasons:
                reasons.append("官方排行未列名")
        output.append(
            StageRank(key, ranked, len(targets_by_key[key]), tuple(sorted(set(reasons))),
                      tuple(sorted(set(draws), key=_draw_sort_key)))
        )
    if identity != _file_identity(source):
        raise ValueError("stage changed during ranking inspection")
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("stage acquired SQLite sidecars during ranking inspection")
    results = tuple(output)
    if cache is not None and (_session_revision is not None or _clean_revision() == revision):
        _save_cache(cache, results)
    return results


class RankCacheSession(AbstractContextManager["RankCacheSession"]):
    """Reuse one checked revision across a read-only batch, then recheck it."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.revision: str | None = None

    def __enter__(self) -> RankCacheSession:
        self.revision = _clean_revision()
        return self

    def inspect(self, source: Path) -> tuple[StageRank, ...]:
        if self.revision is None:
            return inspect_stage(source)
        return inspect_stage(
            source, cache_directory=self.directory, _session_revision=self.revision
        )

    def __exit__(self, *args: object) -> None:
        if self.revision is not None and _clean_revision() != self.revision:
            raise ValueError("ranking code changed during cached batch")

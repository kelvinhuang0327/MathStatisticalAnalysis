# ruff: noqa: RUF001
"""Walk forward over fixed replay tickets and permute whole draws within a lottery."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
from numpy.typing import NDArray

from lottolab.application.replay_official_ranking import (
    configure_exact_expectation_cache,
    iid_period_probability,
)

if __package__:
    from tools.msa_prediction_placebo import BIG_LOTTO_NEW_RULE_START, LOTTERIES, load_data
else:
    from msa_prediction_placebo import BIG_LOTTO_NEW_RULE_START, LOTTERIES, load_data

type Float = NDArray[np.float64]
type Int = NDArray[np.int64]
type Bool = NDArray[np.bool_]
type Arrays = dict[str, NDArray[Any]]
type Key = tuple[int, str, int]
WINDOWS = (50, 100, 300, 750, 0)
METRICS = ("success", "prediction", "structure")
SETTINGS = tuple((w, m, k) for w in WINDOWS for m in METRICS for k in (1, 5))
FIELDS = (
    "draw_ids",
    "draw_main_masks",
    "draw_specials",
    "strategy_ids",
    "cell_draw",
    "cell_strategy",
    "cell_ticket_counts",
    "cell_successes",
    "expected_current",
    "expected_old",
    "ticket_masks",
    "ticket_specials",
    "ticket_offsets",
    "cell_missing_counts",
    "cutoff_violations",
    "hit_mismatches",
)


def read_cells(database: Path, lottery: str, draws: Path | None, cache: Path | None) -> Arrays:
    if database.suffix == ".npz":
        with np.load(database, allow_pickle=False) as data:
            if str(data["lottery"]) != lottery:
                raise ValueError("lottery mismatch")
            check_draws(data["draw_ids"], lottery)
            cells = {name: data[name] for name in FIELDS}
    else:
        configure_exact_expectation_cache(cache)
        loaded = load_data(database, lottery, draws)
        cells = {name: np.asarray(getattr(loaded, name)) for name in FIELDS}
    check_draws(cells["draw_ids"], lottery)
    if int(cells["cutoff_violations"]):
        raise ValueError("missing or late strategy cutoffs")
    if not np.array_equal(np.diff(cells["ticket_offsets"]), cells["cell_ticket_counts"]):
        raise ValueError("inconsistent tickets")
    if np.any(cells["cell_ticket_counts"] <= 0):
        raise ValueError("empty portfolio")
    return cells


def check_draws(ids: Int, lottery: str) -> None:
    if not len(ids) or ids[0] <= 0 or np.any(np.diff(ids) <= 0) or ids[-1] > LOTTERIES[lottery][1]:
        raise ValueError("invalid draw order or selection cutoff")


@dataclass
class Tickets:
    lottery: str
    cells: Arrays
    target: Int
    current: Bool

    @classmethod
    def prepare(cls, lottery: str, cells: Arrays) -> Tickets:
        target = np.repeat(cells["cell_draw"], cells["cell_ticket_counts"]).astype(np.int64)
        return cls(lottery, cells, target, cells["draw_ids"][target] >= BIG_LOTTO_NEW_RULE_START)

    def score(self, order: Int) -> Bool:
        c = self.cells
        source = order[self.target]
        masks = c["ticket_masks"]
        hits = np.bitwise_count(masks & c["draw_main_masks"][source])
        if self.lottery == "DAILY_539":
            won = hits >= 2
        elif self.lottery == "BIG_LOTTO":
            bonus = np.left_shift(np.uint64(1), c["draw_specials"][source].astype(np.uint64))
            won = (hits >= 3) | (self.current & (hits >= 2) & ((masks & bonus) != 0))
        else:
            second = c["ticket_specials"] == c["draw_specials"][source]
            won = (hits >= 3) | ((hits >= 1) & second)
        return np.logical_or.reduceat(won, c["ticket_offsets"][:-1])


def prior(prefix: Float, rows: Int, window: int) -> Float:
    # prefix[t] excludes row t. Zero denotes all available prior observations.
    return prefix[rows] - prefix[rows - window] if window else prefix[rows]


def cumulative(values: Float) -> Float:
    result = np.zeros((len(values) + 1, values.shape[1]))
    np.cumsum(values, axis=0, out=result[1:])
    return result


def top_five(scores: Float, eligible: Bool) -> Int:
    # Columns follow sorted strategy IDs. Round away cumulative FP noise at ties.
    if scores.shape[1] < 16:
        ordered = np.argsort(np.where(eligible, -scores.round(12), np.inf), axis=1, stable=True)
        return ordered[:, :5].copy()
    fallback = (eligible.sum(axis=1) < 5) | ~np.isfinite(scores).all(axis=1)
    remaining = np.where(eligible, scores.round(12), -np.inf)
    rows = np.arange(len(scores))
    ordered = np.empty((len(scores), 5), dtype=np.int64)
    for i in range(5):
        ordered[:, i] = np.argmax(remaining, axis=1)
        remaining[rows, ordered[:, i]] = -np.inf
    if np.any(fallback):
        ordered[fallback] = np.argsort(
            np.where(eligible[fallback], -scores[fallback].round(12), np.inf),
            axis=1,
            stable=True,
        )[:, :5]
    return ordered


def group_mean(values: Float, eligible: Bool) -> Float:
    return np.sum(values, axis=1, where=eligible) / eligible.sum(axis=1)


@dataclass
class History:
    window: int
    rows: Int
    eligible: Bool
    denominator: Float
    past_expected: Float
    layout_order: Int
    baseline_expected: Float


@dataclass
class Group:
    strategies: Int
    cell_index: Int
    expected: Float
    histories: list[History]

    @classmethod
    def prepare(cls, strategies: Int, cell_index: Int, expected: Float) -> Group:
        present = cell_index >= 0
        counts = cumulative(present.astype(float))
        sums = cumulative(expected)
        histories: list[History] = []
        for w in WINDOWS:
            targets = np.arange(w, len(expected), dtype=np.int64)
            n = prior(counts, targets, w)
            allowed = present[targets] & (n >= (w or 1))
            valid = allowed.sum(axis=1) >= 5
            rows, eligible = targets[valid], allowed[valid]
            if not len(rows):
                continue
            denom = np.maximum(n[valid], 1)
            past = prior(sums, rows, w) / denom
            # Same cost, same target dates => identical random-ticket expectation.
            # For all-history with gaps, subtract it explicitly before ranking.
            histories.append(
                History(
                    w,
                    rows,
                    eligible,
                    denom,
                    past,
                    top_five(past, eligible),
                    group_mean(expected[rows], eligible),
                )
            )
        return cls(strategies, cell_index, expected, histories)


def make_groups(c: Arrays, lottery: str) -> list[Group]:
    groups: list[Group] = []
    nd = len(c["draw_ids"])
    for cost in np.unique(c["cell_ticket_counts"]):
        indices = np.flatnonzero(c["cell_ticket_counts"] == cost)
        ids, cols = np.unique(c["cell_strategy"][indices], return_inverse=True)
        if len(ids) < 5:
            continue
        rows = c["cell_draw"][indices]
        grid = np.full((nd, len(ids)), -1, np.int64)
        grid[rows, cols] = indices
        if np.count_nonzero(grid >= 0) != len(indices):
            raise ValueError("duplicate strategy in draw")
        old = (lottery == "BIG_LOTTO") & (c["draw_ids"][rows] < BIG_LOTTO_NEW_RULE_START)
        expected = np.zeros(grid.shape)
        expected[rows, cols] = np.where(
            old, c["expected_old"][indices], c["expected_current"][indices]
        )
        group = Group.prepare(ids.astype(np.int64), grid, expected)
        if lottery == "BIG_LOTTO" and np.any(old):
            # Only the expanding window can include different mixes of prize rules.
            delta = float(iid_period_probability(lottery, int(cost), rule_o=True) or 0) - float(
                iid_period_probability(lottery, int(cost)) or 0
            )
            adjusted = expected.copy()
            adjusted[rows[old], cols[old]] -= delta
            for h in group.histories:
                if h.window == 0:
                    scores = cumulative(adjusted)[h.rows] / h.denominator
                    h.layout_order = top_five(scores, h.eligible)
        groups.append(group)
    return groups


@dataclass
class Comparison:
    rows: Int
    picked: Int
    selected: Float
    baseline: Float
    structure: Float


def walk(groups: list[Group], wins: Bool, *, details: bool = True) -> dict[Key, list[Comparison]]:
    comparisons: dict[Key, list[Comparison]] = {key: [] for key in SETTINGS}
    for group in groups:
        cells = group.cell_index
        actual = np.where(cells >= 0, wins[cells], False).astype(float)
        prefix = cumulative(actual)
        for h in group.histories:
            rows = h.rows
            past = prior(prefix, rows, h.window) / h.denominator
            today = actual[rows]
            baseline = group_mean(today, h.eligible)
            for metric, order in (
                ("success", top_five(past, h.eligible)),
                ("prediction", top_five(past - h.past_expected, h.eligible)),
                ("structure", h.layout_order),
            ):
                selected = np.take_along_axis(today, order, axis=1)
                exp = group.expected[rows[:, None], order] if details else np.empty((0, 5))
                for k in (1, 5):
                    chosen = selected[:, 0] if k == 1 else selected.mean(axis=1)
                    structure = (
                        exp[:, :k].mean(axis=1) - h.baseline_expected if details else np.empty(0)
                    )
                    picked = group.strategies[order[:, :k]] if details else order[:, :k]
                    comparisons[h.window, metric, k].append(
                        Comparison(rows, picked, chosen, baseline, structure)
                    )
    return comparisons


def paired(parts: list[Comparison], field: str) -> Float:
    """Average within each draw, so a draw with multiple costs still has weight one."""
    if len(parts) == 1:
        return getattr(parts[0], field)
    rows = np.concatenate([p.rows for p in parts])
    counts = np.bincount(rows)
    sums = np.bincount(rows, weights=np.concatenate([getattr(p, field) for p in parts]))
    return sums[counts > 0] / counts[counts > 0]


def statistic(delta: Float) -> tuple[float, float]:
    if len(delta) < 2:
        return 0.0, 0.0
    se = float(delta.std(ddof=1) / np.sqrt(len(delta)))
    return (float(delta.mean()) / se if se > 1e-14 else 0.0), se


def z_scores(groups: list[Group], wins: Bool) -> dict[Key, float]:
    # Permutations need only the prediction statistic. Aggregate its draw-level
    # contributions once instead of retaining and joining three separate panels.
    pieces: dict[Key, list[tuple[Int, Float]]] = {key: [] for key in SETTINGS}
    for group in groups:
        cells = group.cell_index
        actual = np.where(cells >= 0, wins[cells], False).astype(float)
        prefix = cumulative(actual)
        for history in group.histories:
            rows = history.rows
            past = prior(prefix, rows, history.window) / history.denominator
            today = actual[rows]
            base = group_mean(today, history.eligible)
            for metric, order in (
                ("success", top_five(past, history.eligible)),
                ("prediction", top_five(past - history.past_expected, history.eligible)),
                ("structure", history.layout_order),
            ):
                selected = np.take_along_axis(today, order, axis=1)
                expected = group.expected[rows[:, None], order]
                for k in (1, 5):
                    chosen = selected[:, 0] if k == 1 else selected.mean(axis=1)
                    layout = expected[:, :k].mean(axis=1) - history.baseline_expected
                    pieces[history.window, metric, k].append((rows, chosen - base - layout))
    result: dict[Key, float] = {}
    for key, parts in pieces.items():
        if not parts:
            continue
        if len(parts) == 1:
            prediction = parts[0][1]
        else:
            rows = np.concatenate([part[0] for part in parts])
            counts = np.bincount(rows)
            sums = np.bincount(rows, weights=np.concatenate([part[1] for part in parts]))
            prediction = sums[counts > 0] / counts[counts > 0]
        result[key] = statistic(prediction)[0]
    return result


def adjusted_p(null_max: Float, observed: float) -> float:
    return (1 + int(np.sum(null_max >= observed))) / (1 + len(null_max))


def holm(pvalues: list[float | None]) -> list[float | None]:
    """Adjust across all 30 settings, including unavailable settings conservatively."""
    values = [value if value is not None else 1.0 for value in pvalues]
    order = sorted(range(len(pvalues)), key=values.__getitem__)
    result: list[float | None] = [None] * len(pvalues)
    previous = 0.0
    for rank, i in enumerate(order):
        if pvalues[i] is not None:
            previous = max(previous, min(1.0, (len(order) - rank) * values[i]))
            result[i] = previous
    return result


def summarize(key: Key, parts: list[Comparison], null_max: Float, draws: Int) -> dict[str, Any]:
    window, metric, k = key
    row: dict[str, Any] = dict(
        window=window or "all",
        metric=metric,
        top=k,
        periods=0,
        skipped=len(draws),
        strategies=0,
        p=None,
        mde_pp=None,
    )
    if not parts:
        return row
    selected = paired(parts, "selected")
    base = paired(parts, "baseline")
    delta = selected - base
    layout = paired(parts, "structure")
    prediction = delta - layout
    z, se = statistic(delta)
    prediction_z, prediction_se = statistic(prediction)
    effect = float(delta.mean()) * 100
    dates = np.unique(np.concatenate([p.rows for p in parts]))
    row.update(
        periods=len(dates),
        skipped=len(draws) - len(dates),
        first=int(draws[dates[0]]),
        last=int(draws[dates[-1]]),
        strategies=int(np.unique(np.concatenate([p.picked.ravel() for p in parts])).size),
        selected_successes=int(sum(round(float(p.selected.sum()) * k) for p in parts)),
        selections=k * sum(len(p.rows) for p in parts),
        selected_pct=100 * float(selected.mean()),
        baseline_pct=100 * float(base.mean()),
        delta_pp=effect,
        structure_pp=100 * float(layout.mean()),
        prediction_pp=100 * float(prediction.mean()),
        z=z if se > 1e-14 else None,
        ci95_pp=[effect - 196 * se, effect + 196 * se] if se > 1e-14 else None,
        prediction_z=prediction_z if prediction_se > 1e-14 else None,
        prediction_ci95_pp=[100 * float(prediction.mean()) - 196 * prediction_se,
                            100 * float(prediction.mean()) + 196 * prediction_se]
        if prediction_se > 1e-14 else None,
        delta_p_raw=NormalDist().cdf(-z) if se > 1e-14 else None,
        delta_p=None,
        delta_mde_pp=100 * se * (NormalDist().inv_cdf(1 - 0.05 / 30) + 0.8416212336)
        if se > 1e-14 else None,
        prediction_p=adjusted_p(null_max, prediction_z) if prediction_se > 1e-14 else None,
        prediction_mde_pp=100 * prediction_se * (float(np.quantile(null_max, 0.95)) + 0.8416212336)
        if prediction_se > 1e-14 else None,
    )
    return row


def verdict(rows: list[dict[str, Any]], metric: str) -> str:
    informative = [r for r in rows if r["metric"] == metric and r.get("delta_pp") is not None]
    confirmed = sum(r.get("delta_p") is not None and r["delta_pp"] > 0
                    and r["delta_p"] < 0.05 for r in informative)
    predicted = sum(r.get("prediction_p") is not None and r["prediction_pp"] > 0
                    and r["prediction_p"] < 0.05 for r in informative)
    return (f"{len(informative)} 種設定中 {confirmed} 種下一期成功率差通過檢定；"
            f"{predicted} 種預測部分通過檢定，其餘未能確認。")


def permute(
    tickets: Tickets,
    groups: list[Group],
    simulations: int,
    seed: int,
    checkpoint: Path | None,
) -> Float:
    """One permutation per replicate, shared across costs, rules and strategies."""
    c = tickets.cells
    digest = hashlib.sha256(Path(__file__).read_bytes())
    digest.update(f"{tickets.lottery}/{seed}/{simulations}".encode())
    for name in FIELDS:
        value = np.ascontiguousarray(c[name])
        digest.update(f"{name}/{value.shape}/{value.dtype}".encode())
        digest.update(value.tobytes())
    identity = digest.hexdigest()
    maxima: list[float] = []
    if checkpoint and checkpoint.exists():
        saved = json.loads(checkpoint.read_text())
        if saved["identity"] != identity:
            raise ValueError("checkpoint inputs changed, choose a fresh checkpoint")
        maxima = saved["maxima"]
    last = time.monotonic()
    def one_maximum(index: int) -> float:
        rng = np.random.default_rng([seed, index])
        order = rng.permutation(len(c["draw_ids"]))
        scores = z_scores(groups, tickets.score(order))
        return max(scores.values(), default=0.0)

    # map yields in index order, so checkpoints and seeded results are stable.
    with ThreadPoolExecutor(max_workers=4) as executor:
        for maximum in executor.map(one_maximum, range(len(maxima), simulations)):
            maxima.append(maximum)
            if time.monotonic() - last >= 45 or len(maxima) == simulations:
                if checkpoint:
                    temp = checkpoint.with_suffix(".partial")
                    temp.write_text(json.dumps(dict(identity=identity, maxima=maxima)))
                    temp.replace(checkpoint)
                print(f"{tickets.lottery} {len(maxima)}/{simulations}", flush=True)
                last = time.monotonic()
    return np.asarray(maxima)


def analyze(
    c: Arrays, lottery: str, simulations: int, seed: int, checkpoint: Path | None = None
) -> dict[str, Any]:
    if simulations < 1000:
        raise ValueError("at least 1000 permutations required")
    draws = c["draw_ids"]
    check_draws(draws, lottery)
    tickets = Tickets.prepare(lottery, c)
    wins = tickets.score(np.arange(len(draws)))
    mismatches = int(np.count_nonzero(wins != c["cell_successes"]))
    if mismatches:
        raise ValueError(f"cell success mismatches: {mismatches}")
    groups = make_groups(c, lottery)
    observed = walk(groups, wins)
    null = permute(tickets, groups, simulations, seed, checkpoint)
    rows = [summarize(key, observed[key], null, draws) for key in SETTINGS]
    for row, p in zip(rows, holm([r.get("delta_p_raw") for r in rows]), strict=True):
        row["delta_p"] = p
        row["p"] = p
        row["mde_pp"] = row.get("delta_mde_pp")
    return dict(
        lottery=lottery,
        seed=seed,
        simulations=simulations,
        strategies=len(c["strategy_ids"]),
        draws=len(draws),
        maximum=int(draws[-1]),
        cutoff=LOTTERIES[lottery][1],
        cells=len(wins),
        missing=int(c["cell_missing_counts"].sum()),
        hit_detail_mismatches=int(c["hit_mismatches"]),
        cell_mismatches=mismatches,
        null_max_z=null.tolist(),
        rows=rows,
        verdicts={m: verdict(rows, m) for m in ("structure", "prediction")},
    )


def render(result: dict[str, Any]) -> str:
    lines = [
        f"# {result['lottery']} 逐期選策略",
        f"{result['strategies']} 策略，{result['draws']} 期，最大期號 {result['maximum']}，"
        f"截止 {result['cutoff']}。核對 {result['cells']} 格，缺漏 {result['missing']}，"
        f"成功差異 {result['cell_mismatches']} 格，明細差異 {result['hit_detail_mismatches']}。",
        f"照結構增益挑，{result['verdicts']['structure']}。"
        f"照預測增益挑，{result['verdicts']['prediction']}。",
        "",
        "任一注中獎即成功。固定視窗須連續齊全，all 用至少一期的同注數歷史。"
        "至少五個合資格策略，同分依策略 ID。前五取平均，基準含入選者。"
        "成功數按策略期次計，百分率先按注數組內平均，再按期等權。",
        f"差、結構、預測、區間及最小差均為百分點。{result['simulations']} 次整期置換，"
        f"種子 {result['seed']}。逐期配對標準誤，雙尾常態 95% 區間未校正。"
        "總差 p 以 30 設定 Holm 校正；預測 p 以置換的最大預測 z 校正，均為單尾。"
        "總差最小差使用 Holm 首階門檻，預測最小差使用置換 95% 分位，均估算 80% 檢出力。"
        "票面期望是精確值，沒有抽樣 p 或區間。無變異或樣本不足以 — 表示。",
        "",
        "|依據|視窗|前幾名|期數|略過|策略|成功/入選|成功%|基準%|差|結構|預測|"
        "總差 z|總差 95% 區間|總差 p|總差最小差|預測 z|預測 95% 區間|預測 p|預測最小差|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in result["rows"]:

        def fmt(key: str, row: dict[str, Any] = r) -> str:
            return "—" if row.get(key) is None else f"{row[key]:.4f}"

        ci = r.get("ci95_pp")
        interval = f"{ci[0]:.3f} ～ {ci[1]:.3f}" if ci else "—"
        pci = r.get("prediction_ci95_pp")
        prediction_interval = f"{pci[0]:.3f} ～ {pci[1]:.3f}" if pci else "—"
        fields = [
            r["metric"],
            r["window"],
            r["top"],
            r["periods"],
            r["skipped"],
            r["strategies"],
            f"{r.get('selected_successes', 0)}/{r.get('selections', 0)}",
            *(
                fmt(k)
                for k in (
                    "selected_pct",
                    "baseline_pct",
                    "delta_pp",
                    "structure_pp",
                    "prediction_pp",
                    "z",
                )
            ),
            interval,
            fmt("delta_p"),
            fmt("delta_mde_pp"),
            fmt("prediction_z"),
            prediction_interval,
            fmt("prediction_p"),
            fmt("prediction_mde_pp"),
        ]
        lines.append("|" + "|".join(map(str, fields)) + "|")
    lines.extend(["", "## 各設定判讀", ""])
    for r in result["rows"]:
        if not r["periods"]:
            continue
        passed = r["delta_p"] is not None and r["delta_p"] < 0.05 and r["delta_pp"] > 0
        pred_passed = (r["prediction_p"] is not None and r["prediction_p"] < 0.05
                       and r["prediction_pp"] > 0)
        first = "通過檢定" if passed else "未通過檢定"
        second = "預測部分通過檢定" if pred_passed else "預測部分未通過檢定"
        caveat = ("；票面期望較高，實際成績的期數還不足以單獨確認"
                  if r["structure_pp"] > 0 and not passed else "")
        lines.append(f"- {r['metric']}／{r['window']}／前 {r['top']}：下一期成功率差 "
                     f"{r['delta_pp']:+.3f} 個百分點，{first}。其中票面期望差 "
                     f"{r['structure_pp']:+.3f}、預測部分 {r['prediction_pp']:+.3f} "
                     f"個百分點，{second}{caveat}。")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="replay clone or cells NPZ")
    parser.add_argument("--lottery", choices=LOTTERIES, required=True)
    parser.add_argument("--draw-database", type=Path)
    parser.add_argument("--exact-cache", type=Path)
    parser.add_argument("--simulations", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20261223)
    parser.add_argument("--json-output", type=Path, required=True)
    parser.add_argument("--summary-output", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path)
    args = parser.parse_args(argv)
    inputs = {p.resolve() for p in (args.database, args.draw_database, args.exact_cache) if p}
    outputs = [args.json_output, args.summary_output]
    if args.checkpoint:
        outputs.extend([args.checkpoint, args.checkpoint.with_suffix(".partial")])
    paths = {p.resolve() for p in outputs}
    if (
        paths & inputs
        or len(paths) < len(outputs)
        or any(p.suffix not in {".json", ".md", ".partial"} for p in paths)
    ):
        parser.error("choose distinct .json and .md outputs separate from inputs")
    cells = read_cells(args.database, args.lottery, args.draw_database, args.exact_cache)
    result = analyze(cells, args.lottery, args.simulations, args.seed, args.checkpoint)
    args.json_output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    args.summary_output.write_text(render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

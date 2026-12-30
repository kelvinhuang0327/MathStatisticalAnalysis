"""Tripwire for new SQLite experiment readers, not a proof for arbitrary dynamic SQL.

Inspect individual SELECTs, including queries used to choose a run. Follow simple
Python string composition and direct parameter bindings without importing tools.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

# One allowance per existing statement (path, function, source). Removing a
# query or adding a cap is always OK. Another query in the same function is not.
_PENDING = (
    "src/lottolab/research/p638_k10_k20_layout_search_r1.py:load_power_draws:draws",
    # The selection_end guard moved these reads into private helpers; the
    # optional cap is composed at run time, which this scan cannot follow.
    "tools/msa_extend_p638_replay.py:_read_draws:draws",
    "tools/msa_extend_p638_replay.py:_read_draws:draws",
    "tools/msa_extend_p638_replay.py:_extend_draws:draws",
    "tools/msa_extend_t539_historical.py:_source_extension:source_draws",
    "tools/msa_extend_t539_historical.py:_source_extension:source_draws",
    "tools/msa_extend_t539_historical.py:_source_extension:draws",
    "tools/msa_extend_t539_historical.py:_extend:source_draws",
    "tools/msa_layout_paired_sweep.py:strategy_runs:run-count",
    "tools/msa_layout_paired_sweep.py:load_periods:replay_backfill_targets",
    "tools/msa_t539_layout_paired_sweep.py:strategy_runs:run-count",
    "tools/msa_t539_layout_paired_sweep.py:load_periods:replay_backfill_targets",
    "tools/msa_per_number_log_score.py:strategy_runs:run-count",
    "tools/msa_per_number_log_score.py:load_periods:replay_backfill_targets",
    "tools/msa_spa_stepm.py:strategy_runs:run-count",
    "tools/msa_spa_stepm.py:strategy_series:replay_backfill_targets",
    "tools/msa_paired_layout_backtest.py:load_periods:replay_backfill_targets",
)

_OTHER_CONTRACTS = (
    # Output view over the replay's own normalized inputs.
    "src/lottolab/research/powerlotto_wave1.py:_create_schema:draws",
    # The trust audit reads persisted replay-target metadata to verify manifest
    # coverage; it never reads draw outcomes or uses these IDs to select tickets.
    "tools/msa_ranking_trust_audit.py:_read_runs:replay_backfill_targets",
    # The placebo CLI composes each SELECT from string fragments; the runtime
    # query binds the pinned per-lottery selection_end in its final predicate.
    "tools/msa_prediction_placebo.py:load_data:draws",
    "tools/msa_prediction_placebo.py:load_data:replay_backfill_targets",
    # Authorized promotion, official ingestion, reconciliation and migration.
    "tools/msa_promote.py:fetch_holdout_draws:draws",
    "tools/msa_check_draws.py:_read_database:draws",
    "tools/msa_verify_draw_history.py:database_rows:draws",
    "tools/msa_fetch_official_draws.py:load_database_snapshot:draws",
    "tools/msa_fetch_official_draws.py:load_database_snapshot:draws",
    "tools/migrate_powerlotto_draws_from_replay_db.py:migrate_powerlotto_draws:draws",
    "tools/migrate_powerlotto_draws_from_replay_db.py:_resolve_source_run:draws",
    "tools/msa_sync_draws.py:_load_official:draws",
    "tools/msa_sync_draws.py:_validate_official_source:draws",
    "tools/msa_sync_draws.py:report:draws",
    "tools/msa_sync_draws.py:report:draws",
    "tools/msa_sync_draws.py:report:source_draws",
    "tools/msa_sync_draws.py:report:replay_backfill_targets",
    "tools/msa_sync_draws.py:_verify_readback:draws",
    "tools/msa_sync_draws.py:report_project_to_scheduler:draws",
    "tools/msa_sync_draws.py:execute_sync:draws",
    "tools/msa_sync_draws.py:_target_draw_snapshot:draws",
    "tools/msa_sync_draws.py:_plan_source_relabel:draws",
    # These reads plan an official append-only sync; results are validated
    # against the official page/API and never exposed as experiment history.
    "tools/msa_sync_draws.py:_official_draws_from_database:draws",
    "tools/msa_sync_draws.py:_report_official_sync:draws",
    "tools/msa_sync_draws.py:_stored_official_draws:draws",
    # Owner sync/status reports the actual latest stored period; these values
    # do not feed strategy, replay, or ranking decisions.
    "tools/msa_sync_draws.py:database_latest_by_game:draws",
    # Operational scheduling and prospective predictions have their own cutoffs.
    "tools/b649_goalc_local_scheduler.py:_validate_ranking_cutoff:draws",
    # WKN1 reports settlement status from lottery, issue ID and date only. Its
    # standard read excludes reserved windows and runs both holdout guards; it
    # does not feed draw rows into ticket generation.
    "tools/msa_forecast_due.py:load_draw_inventory:draws",
    "tools/b649_k235_predict.py:_load_causal_draws:draws",
    "tools/b649_operational_prediction_loop.py:_read_ingested_draws:draws",
    "tools/b649_prospective_campaign_seal.py:is_outcome_present:draws",
    "tools/b649_prospective_campaign_seal.py:query_causal_history_rows:draws",
    "tools/b649_prospective_campaign_seal.py:query_causal_history_rows:draws",
    # This fixed-commit forward tracker reads outcomes for descriptive scoring;
    # ticket generation still receives only the prefix before each target.
    "tools/msa_frozen_candidates_forward.py:_read_draws:draws",
    # FWT1 forward final test: the latest-identity read selects only draw ID and
    # date to infer the start draw; the forward read is bounded below by the
    # registered start (refused unless after selection_end and outside both
    # reserved windows) and re-checks every returned ID.
    "tools/msa_forward_final_test.py:read_latest_identity:draws",
    "tools/msa_forward_final_test.py:read_forward_draws:draws",
)

_TABLE = re.compile(
    r"\b(?:from|join)\s+(?:\w+\s*\.\s*)?(draws|source_draws|replay_backfill_targets)\b"
    r"(?:\s+(?:as\s+)?(?!(?:where|join|on|inner|left|right|cross|group|order|limit)\b)(\w+))?"
)
_RUN_SOURCE = re.compile(
    r"\breplay_backfill_(?:run_)?cells\b|\b(?:target_)?draw_(?:id|number)\b"
)
_CAP = re.compile(
    r"(?:^|\band\b)\s*\(*\s*cast\s*\(\s*(?:(\w+)\s*\.\s*)?"
    r"((?:target_)?draw_(?:number|id))\s+as\s+integer\s*\)"
    r"\s*(?:<=?|between\s+\d+\s+and\b)\s*(?:cast\s*\(\s*)?(\?|:\w+)"
    r"(?:\s+as\s+integer\s*\))?"
    r"(?=\s*(?:\)|and\b|$))"
)


def _uncapped_sources(sql: str, bindings: set[int | str]) -> list[str]:
    # A comment, projected comparison or ORDER BY cannot constrain the rows.
    sql = re.sub(r"'(?:''|[^'])*'|--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S)
    sql = re.sub(r'["`\[\]]', "", sql.lower())
    sources: list[str] = []
    for statement in re.finditer(r"\bselect\b.*?(?=\bselect\b|;|$)", sql, re.S):
        query = statement.group()
        tables = [(m[1], m[2] or m[1]) for m in _TABLE.finditer(query)]
        if not tables and (
            re.search(r"\bcount\s*\(", query)
            and re.search(r"\brun_id\b", query)
            and _RUN_SOURCE.search(query)
        ):
            tables = [("run-count", "")]
        if not tables:
            continue
        where = re.search(r"\bwhere\b", query)
        if where is None:
            sources.extend(table for table, _ in tables)
            continue
        predicate = re.split(r"\b(?:group|order|limit|having|union)\b", query[where.end():])[0]
        capped: set[tuple[str, str]] = set()
        if not re.search(r"\bor\b", predicate):
            for match in _CAP.finditer(predicate):
                alias, column, key = match.groups("")
                offset = statement.start() + where.end() + match.start(3)
                index = sql.count("?", 0, offset) if key == "?" else key[1:]
                if index in bindings:
                    capped.add((alias, column))
        for table, name in tables:
            # A paired replay can restrict the cell joined on the very same target ID.
            aliases = {"", name}
            if table == "replay_backfill_targets" and not re.search(r"\bor\b", query):
                aliases.update(
                    re.findall(
                        rf"\b{name}\.target_draw_id\s*=\s*(\w+)\.target_draw_id\b",
                        query[:where.start()],
                    )
                )
            columns = {
                "draws": ("draw_number",),
                "source_draws": ("draw_id",),
                "replay_backfill_targets": ("target_draw_id",),
                "run-count": ("target_draw_id", "target_draw_number", "draw_number", "draw_id"),
            }[table]
            if not any(
                column in columns and (not name or alias in aliases)
                for alias, column in capped
            ):
                sources.append(table)
    return sources


class _ReaderScan(ast.NodeVisitor):
    def __init__(self, filename: str) -> None:
        self.filename = filename
        self.scope = "<module>"
        self.values: dict[str, ast.expr] = {}
        self.parameter_helpers: dict[str, ast.Tuple] = {}
        self.consumed: set[ast.expr] = set()
        self.fragments: dict[ast.expr, tuple[str, str]] = {}
        self.reads: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer, self.scope = self.scope, node.name
        values, self.values = self.values, self.values.copy()
        self.generic_visit(node)
        # Recognize a local, zero-argument helper returning a fixed parameter tuple.
        if outer == "<module>" and not (node.args.args or node.args.posonlyargs):
            returns = [item.value for item in ast.walk(node) if isinstance(item, ast.Return)]
            if len(returns) == 1 and isinstance(returns[0], ast.Tuple):
                self.parameter_helpers[node.name] = ast.Tuple(
                    elts=[self._experiment_value(item) for item in returns[0].elts],
                    ctx=ast.Load(),
                )
        self.scope, self.values = outer, values

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.values[target.id] = node.value
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Name) and isinstance(node.op, ast.Add):
            name = node.target.id
            if name in self.values:
                combined = ast.BinOp(self.values[name], node.op, node.value)
                self.values[name] = combined
                self.visit(combined)
                return
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and node.value is not None:
            self.values[node.target.id] = node.value
        self.generic_visit(node)

    def _experiment_value(self, node: ast.expr) -> ast.expr:
        if isinstance(node, ast.Name):
            node = self.values.get(node.id, node)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in self.parameter_helpers
            and not node.args
            and not node.keywords
        ):
            return self.parameter_helpers[node.func.id]
        # The existing mode-aware dataset uses () / "" only when the bound is None.
        if (
            isinstance(node, ast.IfExp)
            and isinstance(node.test, ast.Compare)
            and len(node.test.ops) == 1
            and isinstance(node.test.ops[0], ast.Is)
            and isinstance(node.test.comparators[0], ast.Constant)
            and node.test.comparators[0].value is None
            and self._bound(node.test.left)
        ):
            return node.orelse
        return node

    def _sql(self, node: ast.expr, depth: int = 0) -> str:
        if depth > 12:
            return " "
        if depth:
            self.consumed.add(node)
        if isinstance(node, ast.Name) and node.id in self.values:
            return self._sql(self._experiment_value(node), depth + 1)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._sql(node.left, depth + 1) + self._sql(node.right, depth + 1)
        if isinstance(node, ast.JoinedStr):
            return "".join(self._sql(item, depth + 1) for item in node.values)
        if isinstance(node, ast.FormattedValue):
            return self._sql(node.value, depth + 1)
        return " "

    def _bound(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            node = self.values.get(node.id, node)
        if not isinstance(node, ast.Call):
            return False
        if ast.unparse(node.func).split(".")[-1] != "draw_upper_bound":
            return False
        mode = next((kw.value for kw in node.keywords if kw.arg == "mode"), None)
        if len(node.args) > 1:
            mode = node.args[1]
        if mode is None or ast.unparse(mode).endswith("DrawReadMode.EXPERIMENT"):
            return True
        if (
            isinstance(mode, ast.Call)
            and ast.unparse(mode.func).split(".")[-1] == "DrawReadMode"
            and len(mode.args) == 1
            and isinstance(mode.args[0], ast.Constant)
            and mode.args[0].value == "experiment"
            and not mode.keywords
        ):
            return True
        return (
            self.filename == "src/lottolab/research/b649_eh02_dataset.py"
            and self.scope in {"load_t539_history", "load_p638_zone1_history"}
            and ast.unparse(mode) == "resolved_mode"
        )

    def _bindings(self, params: ast.expr) -> set[int | str]:
        params = self._experiment_value(params)
        if isinstance(params, ast.Tuple | ast.List):
            args: list[ast.expr] = []
            for item in params.elts:
                if isinstance(item, ast.Starred):
                    group = self._experiment_value(item.value)
                    if not isinstance(group, ast.Tuple | ast.List):
                        break  # Cannot infer positions after a dynamic expansion.
                    args.extend(group.elts)
                else:
                    args.append(item)
            return {i for i, value in enumerate(args) if self._bound(value)}
        if isinstance(params, ast.Dict):
            return {
                key.value.lower()
                for key, value in zip(params.keys, params.values, strict=True)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
                and self._bound(value)
            }
        return set()

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "executescript"}
            and node.args
        ):
            sql = self._sql(node.args[0], 1)
            bindings: set[int | str] = set()
            if len(node.args) > 1:
                bindings = self._bindings(node.args[1])
            self.reads.extend(
                f"{self.filename}:{self.scope}:{source}"
                for source in _uncapped_sources(sql, bindings)
            )
        self.generic_visit(node)

    def visit_Constant(self, node: ast.expr) -> None:
        # Also check standalone module constants and SQL passed to custom wrappers.
        sql = self._sql(node)
        if "select" in sql.lower():
            self.fragments[node] = self.scope, sql
        self.generic_visit(node)

    visit_BinOp = visit_Constant
    visit_JoinedStr = visit_Constant

    def scan(self, source: str) -> list[str]:
        self.visit(ast.parse(source))
        for node, (scope, sql) in self.fragments.items():
            if node not in self.consumed:
                self.reads.extend(
                    f"{self.filename}:{scope}:{table}"
                    for table in _uncapped_sources(sql, set())
                )
        return self.reads


def _unexpected(reads: list[str]) -> list[str]:
    return sorted((Counter(reads) - Counter[str](_PENDING + _OTHER_CONTRACTS)).elements())


def test_no_new_uncapped_experiment_queries() -> None:
    reads: list[str] = []
    for directory in ("src/lottolab/research", "tools"):
        for path in (_ROOT / directory).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if re.search("select|execute", source, re.I):
                reads.extend(_ReaderScan(path.relative_to(_ROOT).as_posix()).scan(source))
    unexpected = _unexpected(reads)
    assert not unexpected, "Uncapped experiment SQL:\n" + "\n".join(unexpected)


def test_database_latest_reader_is_only_used_for_owner_sync_and_status() -> None:
    source = (_ROOT / "tools/msa_sync_draws.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    scopes: list[str] = []
    call_scopes: list[str] = []

    class Calls(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            scopes.append(node.name)
            self.generic_visit(node)
            scopes.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name) and node.func.id == "database_latest_by_game":
                call_scopes.append(scopes[-1] if scopes else "<module>")
            self.generic_visit(node)

    Calls().visit(tree)

    assert Counter(call_scopes) == Counter(
        {"owner_sync": 2, "_owner_status": 1}
    )


@pytest.mark.parametrize(
    ("source", "table"),
    [
        ('db.execute("SELECT * FROM draws")', "draws"),
        (
            "from lottolab.application.holdout.promotion import draw_upper_bound\n"
            'db.execute("SELECT d.* FROM main.draws AS d WHERE d.lottery_type=?", (game,))',
            "draws",
        ),
        (
            'SQL = "SELECT x.* " + "FROM source_" + "draws x"',
            "source_draws",
        ),
        (
            'sql = "SELECT * "\nsql += "FROM draws"\ndb.execute(sql)',
            "draws",
        ),
        (
            'last = int(db.execute("SELECT max(draw_order) FROM source_draws").fetchone()[0]) + 1',
            "source_draws",
        ),
        (
            'TABLE = "replay_backfill_targets"\n'
            'db.execute(f"SELECT z.* FROM cells c JOIN {TABLE} AS z ON c.id = z.id")',
            "replay_backfill_targets",
        ),
        (
            'db.execute("SELECT run_id, COUNT(DISTINCT target_draw_id) FROM log GROUP BY run_id")',
            "run-count",
        ),
    ],
)
def test_detects_new_sql_readers(source: str, table: str) -> None:
    assert _unexpected(_ReaderScan("tools/new.py").scan(source)) == [
        f"tools/new.py:<module>:{table}"
    ]


@pytest.mark.parametrize(
    ("condition", "bindings"),
    [
        ("d.lottery_type = ?", "(end,)"),
        ("d.draw_number <= ?", "(end,)"),
        ("CAST(other.draw_number AS INTEGER) <= ?", "(end,)"),
        ("CAST(d.draw_number AS INTEGER) <= ? + 100", "(end,)"),
        ("CAST(d.draw_number AS INTEGER) <= ?", "(arbitrary_limit,)"),
        ("d.lottery_type = ? AND CAST(d.draw_number AS INTEGER) <= ?", "(end, value)"),
        ("CAST(d.draw_number AS INTEGER) <= ? OR 1=1", "(end,)"),
        ("1=1 -- CAST(d.draw_number AS INTEGER) <= ?", "(end,)"),
        ("CAST(d.draw_number AS INTEGER) <= ?", "(draw_upper_bound(game, DrawReadMode.STANDARD),)"),
    ],
)
def test_requires_an_actual_experiment_binding(condition: str, bindings: str) -> None:
    source = f"""
def read(db):
    end = draw_upper_bound(game, DrawReadMode.EXPERIMENT)
    db.execute("SELECT d.* FROM draws d WHERE {condition}", {bindings})
"""
    assert _ReaderScan("new.py").scan(source) == ["new.py:read:draws"]


def test_recognizes_constructed_experiment_mode_binding() -> None:
    source = """
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
def read(db):
    end = draw_upper_bound(game, DrawReadMode("experiment"))
    db.execute("SELECT d.* FROM draws d WHERE CAST(d.draw_number AS INTEGER) <= ?", (end,))
"""
    assert _ReaderScan("new.py").scan(source) == []


def test_run_count_and_results_need_separate_bounds() -> None:
    source = """
RUNS = ("SELECT rc.run_id, count(*) FROM replay_backfill_cells AS c "
        "JOIN replay_backfill_run_cells rc ON rc.cell_identity = c.cell_identity ")
CELLS = "SELECT t.* FROM replay_backfill_targets t "
CAP = "WHERE CAST(t.target_draw_id AS INTEGER) <= :end"
def choose(db):
    upper = draw_upper_bound(game, DrawReadMode.EXPERIMENT)
    db.execute(RUNS + "GROUP BY rc.run_id")
    db.execute(CELLS + CAP, {"end": upper})
"""
    assert _ReaderScan("new.py").scan(source) == ["new.py:choose:run-count"]
    fixed = source.replace(
        'RUNS + "GROUP BY rc.run_id"',
        'RUNS + "WHERE CAST(c.target_draw_id AS INTEGER) <= ? GROUP BY rc.run_id", (upper,)',
    )
    assert _ReaderScan("new.py").scan(fixed) == []


def test_pending_sites_can_shrink_but_cannot_hide_another_read() -> None:
    name = "tools/msa_extend_t539_historical.py"
    read = '    db.execute("SELECT draw_id FROM source_draws")\n'
    existing = "def _source_extension(db):\n" + read + read
    assert _unexpected(_ReaderScan(name).scan(existing)) == []
    fixed = """
def _source_extension(db):
    cutoff = draw_upper_bound(game, DrawReadMode.EXPERIMENT)
    sql = "SELECT draw_id FROM source_draws s WHERE CAST(s.draw_id AS INTEGER) <= ?"
    db.execute(sql, (cutoff,))
"""
    assert _ReaderScan(name).scan(fixed) == []
    assert _unexpected(_ReaderScan(name).scan(existing + read)) == [
        f"{name}:_source_extension:source_draws"
    ]
    assert _unexpected(_ReaderScan(name).scan(existing + "def new(db):\n" + read)) == [
        f"{name}:new:source_draws"
    ]


def test_joined_cell_cap_requires_matching_id_and_bound_parameter() -> None:
    source = """
FILTER = "c.lottery_type = ? AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND ?"
COUNTS = f"SELECT run_id, count(*) FROM replay_backfill_cells c WHERE {FILTER} GROUP BY run_id"
DATA = ("SELECT t.* FROM replay_backfill_cells c JOIN replay_backfill_targets AS t "
        "ON t.target_draw_id = c.target_draw_id WHERE t.run_id = ? AND " + FILTER)
def params():
    end = draw_upper_bound(game, DrawReadMode.EXPERIMENT)
    return game, end
def read(db):
    db.execute(COUNTS, params())
    db.execute(DATA, (run_id, *params()))
"""
    assert _ReaderScan("new.py").scan(source) == []
    unrelated = source.replace("t.target_draw_id = c.target_draw_id", "t.run_id = c.run_id")
    assert _ReaderScan("new.py").scan(unrelated) == ["new.py:read:replay_backfill_targets"]
    wrong = source.replace("return game, end", "return game, 999999999")
    assert _ReaderScan("new.py").scan(wrong) == [
        "new.py:read:run-count",
        "new.py:read:replay_backfill_targets",
    ]

"""Replay history queries constrained to each lottery's selection end."""

from __future__ import annotations

from typing import cast

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_store import (
    JsonObject,
    SQLiteBackfillStore,
)


class ReplayHistoryPageStore(SQLiteBackfillStore):
    """Limit scoped targets before applying recent-period selection."""

    def selection_scope(self, lottery_type: str, run_id: str | None) -> tuple[int, int]:
        """Return the configured end and number of run targets hidden after it."""
        bound = selection_upper_bound(lottery_type)
        if run_id is None:
            return bound, 0
        manifest = self.run_manifest(run_id)
        raw_targets = manifest.get("targets")
        if type(raw_targets) is not list:
            raw_ids = manifest.get("target_draw_ids")
            if type(raw_ids) is not list:
                return bound, 0
            return bound, sum(
                parsed > bound
                for draw_id in cast(list[object], raw_ids)
                if (parsed := _draw_number(draw_id)) is not None
            )
        hidden = 0
        for raw_target in cast(list[object], raw_targets):
            if not isinstance(raw_target, dict):
                continue
            target = cast(dict[str, object], raw_target)
            draw_id = target.get("draw_number")
            parsed = _draw_number(draw_id)
            if parsed is not None and parsed > bound:
                hidden += 1
        return bound, hidden

    def _scope_target_ids(
        self,
        run_id: str,
        lottery_type: str,
        manifest: JsonObject,
        *,
        from_date: str | None,
        to_date: str | None,
        period: int | None,
    ) -> list[str]:
        bound = selection_upper_bound(lottery_type)
        scoped = super()._scope_target_ids(
            run_id,
            lottery_type,
            manifest,
            from_date=from_date,
            to_date=to_date,
            period=None,
        )
        visible = [draw_id for draw_id in scoped if int(draw_id) <= bound]
        return visible if period is None else visible[:period]

    def query(
        self,
        *,
        run_id: str | None = None,
        lottery_type: str | None = None,
        strategy_id: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        target_draw_id: str | None = None,
        execution_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JsonObject:
        """Filter the legacy unscoped result query before exposing its page."""
        raw_total = super().query(
            run_id=run_id,
            lottery_type=lottery_type,
            strategy_id=strategy_id,
            start_date=start_date,
            end_date=end_date,
            target_draw_id=target_draw_id,
            execution_status=execution_status,
            limit=1,
            offset=0,
        )["total_count"]
        visible_count = 0
        selected: list[JsonObject] = []
        hidden_count = 0
        for start in range(0, int(raw_total), 200):
            page = super().query(
                run_id=run_id,
                lottery_type=lottery_type,
                strategy_id=strategy_id,
                start_date=start_date,
                end_date=end_date,
                target_draw_id=target_draw_id,
                execution_status=execution_status,
                limit=200,
                offset=start,
            )
            for payload in page["items"]:
                item = payload
                item_lottery = str(item.get("lottery_type", lottery_type or ""))
                draw_id = item.get("target_draw_id", item.get("target_draw_number"))
                parsed = _draw_number(draw_id)
                if (
                    parsed is not None
                    and item_lottery
                    and parsed > selection_upper_bound(item_lottery)
                ):
                    hidden_count += 1
                    continue
                if offset <= visible_count < offset + limit:
                    selected.append(item)
                visible_count += 1
        bound = selection_upper_bound(lottery_type) if lottery_type else None
        return {
            "items": selected,
            "total_count": visible_count,
            "limit": limit,
            "offset": offset,
            "selection_end_draw_id": bound,
            "hidden_after_selection_count": hidden_count,
        }

    def k3_comparison_payloads(
        self, run_id: str, new_strategy_id: str, old_strategy_id: str
    ) -> tuple[list[JsonObject], list[JsonObject]]:
        """Remove post-selection targets from the legacy fixed K3 comparison."""
        candidates, originals = super().k3_comparison_payloads(
            run_id, new_strategy_id, old_strategy_id
        )
        bound = selection_upper_bound("BIG_LOTTO")

        def visible(rows: list[JsonObject]) -> list[JsonObject]:
            return [
                row
                for row in rows
                if int(row.get("target_draw_id", row.get("target_draw_number", 0))) <= bound
            ]

        return visible(candidates), visible(originals)


def _draw_number(value: object) -> int | None:
    if isinstance(value, (int, str)):
        try:
            return int(value)
        except ValueError:
            return None
    return None

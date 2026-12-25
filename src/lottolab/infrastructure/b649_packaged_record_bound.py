"""Selection-end check for the packaged B649 aggregate record projections.

Every packaged projection holds only whole-window totals. When a projection's
last draw is after the BIG_LOTTO selection end, the later draws cannot be
subtracted, so the whole projection is withheld.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from lottolab.infrastructure.persistence.selection_bound import read_selection_end

# Last target draw of each packaged projection, keyed by its pinned checksum.
# The v1 file names no draw; v2 embeds the same records and dates them.
PROJECTION_LAST_DRAW: Final[dict[str, int]] = {
    # biglotto_multi_ticket_historical_records_v1.json
    "82f69939716e82d5896769b58886a300d890247c263f29f4df0c0eac534be2c4": 115000073,
    # biglotto_multi_ticket_historical_records_v2.json
    "80e4df351671da877b7318bfbd9c8ba27a671bdebda41219b0c961bdc92d92a1": 115000073,
    # biglotto_exact_native_k5_115000084_records_v1.json
    "b1c21e6c545ae49ae0ad212186788bc52a2f26253703646bbe11d6160cc2f33d": 115000084,
    # biglotto_exact_native_k10_115000084_records_v1.json
    "04951a83df595360a81bee2f670ffa8a590ab71844a594160b71618e94128928": 115000084,
}


@dataclass(frozen=True, slots=True)
class PackagedRecordBound:
    selection_end_draw_id: str
    withheld: bool


def packaged_record_bound(projection_sha256: str) -> PackagedRecordBound:
    """Raise when the boundary or the projection's last draw is unknown."""
    selection_end = read_selection_end("BIG_LOTTO")
    last_draw = PROJECTION_LAST_DRAW[projection_sha256]
    return PackagedRecordBound(str(selection_end), last_draw > selection_end)


__all__ = ["PROJECTION_LAST_DRAW", "PackagedRecordBound", "packaged_record_bound"]

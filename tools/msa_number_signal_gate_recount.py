"""Independent scalar recount of an NGT number-signal score archive."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

GAME_RULES = {
    "BIG_LOTTO": (115000011, 49, 6),
    "DAILY_539": (115000102, 39, 5),
    "POWER_LOTTO": (114000065, 38, 6),
}


def recount(path: Path, lottery: str | None = None) -> dict[str, Any]:
    """Compute the exact conditional variance and z using scalar loops only."""
    with np.load(path, allow_pickle=False) as archive:
        stored = str(archive["lottery"].item()) if "lottery" in archive.files else ""
        game = lottery or stored
        if game not in GAME_RULES or (stored and stored != game):
            raise ValueError("invalid lottery or archive mismatch")
        draw_ids = np.asarray(archive["draw_ids"], dtype=np.int64)
        cutoffs = np.asarray(archive["last_draw_ids"], dtype=np.int64)
        masks = np.asarray(archive["draw_main_masks"], dtype=np.uint64)
        scores = np.asarray(archive["scores"], dtype=np.float64)
    selection_end, pool, draw_size = GAME_RULES[game]
    if scores.shape != (len(draw_ids), pool) or masks.shape != draw_ids.shape:
        raise ValueError("archive shape mismatch")
    if len(draw_ids) == 0 or np.any(np.diff(draw_ids) <= 0):
        raise ValueError("draw IDs must be nonempty and increasing")
    if np.any(cutoffs <= 0) or np.any(cutoffs >= draw_ids) or np.any(draw_ids > selection_end):
        raise ValueError("future or out-of-scope draw data")
    observed = 0.0
    square_sum = 0.0
    for row_index in range(len(draw_ids)):
        row = [float(value) for value in scores[row_index]]
        if not all(math.isfinite(value) for value in row):
            raise ValueError("nonfinite score")
        mean = math.fsum(row) / pool
        row_square_sum = 0.0
        row_hits = 0
        mask = int(masks[row_index])
        if mask & 1:
            raise ValueError("bit zero is not a lottery number")
        if mask >> (pool + 1):
            raise ValueError("out-of-pool number bit")
        for number in range(1, pool + 1):
            centered = row[number - 1] - mean
            row_square_sum += centered * centered
            if mask & (1 << number):
                observed += centered
                row_hits += 1
        if row_hits != draw_size:
            raise ValueError("draw has wrong number count")
        square_sum += row_square_sum
    variance = draw_size * (pool - draw_size) / (pool * (pool - 1)) * square_sum
    if variance <= 0:
        raise ValueError("nonpositive variance")
    return {
        "lottery": game,
        "period_count": len(draw_ids),
        "max_draw_id": int(np.max(draw_ids)),
        "z": observed / math.sqrt(variance),
        "variance": variance,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scores", required=True, type=Path)
    parser.add_argument("--lottery", choices=tuple(GAME_RULES))
    args = parser.parse_args()
    print(json.dumps(recount(args.scores, args.lottery), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

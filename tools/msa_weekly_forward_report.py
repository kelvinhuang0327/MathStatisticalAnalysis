#!/usr/bin/env python3
"""Deprecated alias of ``tools/msa_forward_weekly_report.py``.

It takes the same options (including ``--power-results``, ``--db``, ``--research-db``,
``--draw-db`` and ``--forecast-stream-id``) and prints the same report; it only adds a
one-line deprecation notice on stderr.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from tools import msa_forward_weekly_report

DEPRECATION_NOTICE = (
    "msa_weekly_forward_report.py is deprecated; use tools/msa_forward_weekly_report.py "
    "(same options and output)."
)


def main(argv: Sequence[str] | None = None) -> int:
    print(DEPRECATION_NOTICE, file=sys.stderr)
    return msa_forward_weekly_report.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())

"""The search worker streams progress without opening the checkpoint file."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from lottolab.research.biglotto_k21_k54_anneal_r3 import capture_search


def test_checkpoint_keeps_latest_complete_snapshot(tmp_path: Path) -> None:
    checkpoint = tmp_path / "checkpoint.json"
    command = [
        sys.executable,
        "-IB",
        "-c",
        "import sys\n"
        "assert sys.argv[1:] == ['--progress']\n"
        "print('best 1.25 1 2 3 4 5 6')\n"
        "print('best 2.5 2 3 4 5 6 7')\n"
        "print('K=1 tickets=2 3 4 5 6 7')",
    ]
    assert capture_search(command, 1, checkpoint) == "K=1 tickets=2 3 4 5 6 7"
    assert json.loads(checkpoint.read_text()) == {
        "cpu_seconds": 2.5,
        "tickets": [[2, 3, 4, 5, 6, 7]],
    }


def test_incomplete_progress_preserves_recoverable_tickets(tmp_path: Path) -> None:
    checkpoint = tmp_path / "checkpoint.json"
    command = [
        sys.executable,
        "-IB",
        "-c",
        "print('best 1.25 1 2 3 4 5 6')\nprint('best 2.5 2 3 4')",
    ]
    with pytest.raises(ValueError, match="invalid ticket data"):
        capture_search(command, 1, checkpoint)
    assert json.loads(checkpoint.read_text()) == {
        "cpu_seconds": 1.25,
        "tickets": [[1, 2, 3, 4, 5, 6]],
    }

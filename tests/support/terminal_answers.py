"""Type terminal answers the way an Owner does: after the prompt is shown."""

from __future__ import annotations

import builtins
import os

import pytest

_REAL_INPUT = builtins.input


def type_answer_when_prompted(monkeypatch: pytest.MonkeyPatch, master: int, answer: bytes) -> None:
    """Send one answer to the pseudo terminal when the first prompt is reached."""
    pending = [answer]

    def prompted(prompt: str = "") -> str:
        if pending:
            os.write(master, pending.pop())
        return _REAL_INPUT(prompt)

    monkeypatch.setattr("builtins.input", prompted)

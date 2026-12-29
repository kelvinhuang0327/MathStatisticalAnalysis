"""Type terminal answers the way an Owner does: after the prompt is shown."""

from __future__ import annotations

import builtins
import os

import pytest


def type_answer_when_prompted(monkeypatch: pytest.MonkeyPatch, master: int, answer: bytes) -> None:
    """Send one answer at the first prompt; an input a test already replaced stays in use."""
    pending = [answer]
    read_answer = builtins.input

    def prompted(prompt: str = "") -> str:
        if pending:
            os.write(master, pending.pop())
        return read_answer(prompt)

    monkeypatch.setattr("builtins.input", prompted)

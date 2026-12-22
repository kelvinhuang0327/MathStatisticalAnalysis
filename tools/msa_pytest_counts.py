"""Emit bounded, machine-readable outcome counts from one pytest process."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

import pytest


class MsaPytestCounts:
    """Count test items from pytest hooks without recording their identifiers."""

    def __init__(self) -> None:
        self.group_index = _integer_environment("MSA_PYTEST_GROUP_INDEX")
        self.group_count = _integer_environment("MSA_PYTEST_GROUP_COUNT")
        self.certificate = _boolean_environment("MSA_PYTEST_GROUP_CERTIFICATE")
        group_key = os.environ.get("MSA_PYTEST_GROUP_KEY")
        self.group_key = group_key if group_key else None
        self.collected: int | None = None
        self.selected: int | None = None
        self.deselected = 0
        self.deselected_node_ids: list[str] = []
        self.collected_node_ids_sha256: str | None = None
        self.collection_finished = False
        self.started: set[str] = set()
        self.completed: set[str] = set()
        self.passed: set[str] = set()
        self.failed: set[str] = set()
        self.skipped: set[str] = set()
        self.xfailed: set[str] = set()
        self.xpassed: set[str] = set()
        self.error_items: set[str] = set()
        self.collection_error_items: set[str] = set()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collection_finished = True
        self.selected = len(session.items)
        self.collected = self.selected + self.deselected
        collected_node_ids = [item.nodeid for item in session.items] + self.deselected_node_ids
        self.collected_node_ids_sha256 = hashlib.sha256(
            "\0".join(sorted(collected_node_ids)).encode("utf-8")
        ).hexdigest()

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.deselected += len(items)
        self.deselected_node_ids.extend(item.nodeid for item in items)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.collection_error_items.add(report.nodeid)

    def pytest_runtest_logstart(self, nodeid: str, location: tuple[str, int | None, str]) -> None:
        del location
        self.started.add(nodeid)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        was_xfail = bool(getattr(report, "wasxfail", ""))
        if report.when == "call":
            if report.passed:
                (self.xpassed if was_xfail else self.passed).add(report.nodeid)
                self.completed.add(report.nodeid)
            elif report.failed:
                self.failed.add(report.nodeid)
                self.completed.add(report.nodeid)
            elif report.skipped:
                (self.xfailed if was_xfail else self.skipped).add(report.nodeid)
                self.completed.add(report.nodeid)
        elif report.when in ("setup", "teardown"):
            if report.failed:
                self.error_items.add(report.nodeid)
                self.completed.add(report.nodeid)
            elif report.skipped:
                (self.xfailed if was_xfail else self.skipped).add(report.nodeid)
                self.completed.add(report.nodeid)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        exit_code = int(exitstatus)
        collection_errors = len(self.collection_error_items)
        errors = len(self.error_items) + collection_errors
        reasons: list[str] = []
        if not self.collection_finished:
            reasons.append("collection_did_not_finish")
        if exit_code == 5:
            reasons.append("pytest_selected_no_tests")
        elif exit_code in (2, 3, 4):
            reasons.append("pytest_collection_or_internal_error")
        if self.selected is not None and len(self.completed) < self.selected:
            reasons.append("selected_tests_did_not_all_finish")
        complete = not reasons
        record: dict[str, Any] = {
            "schema_version": 1,
            "source": "pytest_hooks",
            "count_unit": (
                "unique pytest item per outcome; collection errors count once per collector"
            ),
            "group_index": self.group_index,
            "group_count": self.group_count,
            "group_key": self.group_key,
            "certificate_group": self.certificate,
            "exit_code": exit_code,
            "collected": self.collected,
            "collected_node_count": self.collected,
            "collected_node_ids_sha256": self.collected_node_ids_sha256,
            "selected": self.selected,
            "started": len(self.started),
            "completed": len(self.completed),
            "passed": len(self.passed),
            "failed": len(self.failed),
            "skipped": len(self.skipped),
            "errors": errors,
            "collection_errors": collection_errors,
            "xfailed": len(self.xfailed),
            "xpassed": len(self.xpassed),
            "complete": complete,
            "incomplete_reasons": reasons,
        }
        print(
            "\nMSA_PYTEST_COUNTS_JSON=" + json.dumps(record, sort_keys=True, separators=(",", ":")),
            flush=True,
        )


def _integer_environment(name: str) -> int | None:
    value = os.environ.get(name)
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _boolean_environment(name: str) -> bool | None:
    value = os.environ.get(name)
    if value == "1":
        return True
    if value == "0":
        return False
    return None


def pytest_configure(config: pytest.Config) -> None:
    """Install the per-process reporter without changing other plugins."""
    config.pluginmanager.register(MsaPytestCounts(), "msa-pytest-counts")

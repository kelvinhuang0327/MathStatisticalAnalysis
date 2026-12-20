"""Only tiny, caller-owned files. APFS private sizes are injected in bytes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tools.msa_rebuild_space_probe import (
    Reading,
    Role,
    Sample,
    planning_gib,
    sample_phase,
    summarize,
)


def _primaries(root: Path) -> tuple[Path, Path]:
    delta, clone = root / "delta", root / "clone"
    delta.write_bytes(b"d" * 10)
    clone.write_bytes(b"c" * 20)
    return delta, clone


def test_adjacent_deltas_and_simultaneous_peak(tmp_path: Path) -> None:
    delta, clone = _primaries(tmp_path)
    journal = tmp_path / "clone-journal"
    journal.touch()
    scope: list[tuple[Role, Path]] = [("delta", delta), ("clone", clone)]

    def take(phase: str, t: int, private: int, j: int) -> Sample:
        sizes = {clone: private, delta: 128, journal: j}
        return sample_phase(phase, t, scope, private_size=sizes.__getitem__)

    start = take("baseline", 1, 100, 40)
    unchanged = take("tickets", 2, 100, 40)
    delta.write_bytes(b"d" * 20)
    high = take("audit", 3, 180, 5)
    end = take("commit", 4, 90, 2)
    report = summarize([start, unchanged, high, end], final_delta=True)
    base, flat, grew, shrank = report.phases
    assert base.change is None
    assert base.observed.clone_growth_bytes == 0
    assert flat.change and flat.change.total_bytes == 0
    assert grew.change and grew.change.delta_bytes == 10
    assert grew.change.clone_growth_bytes == 80
    assert grew.change.extra_private_bytes == -35
    assert grew.change.total_bytes == 55
    assert shrank.change and shrank.change.clone_private_bytes == -90
    assert shrank.change.clone_growth_bytes == -80
    assert shrank.observed.clone_growth_bytes == 0
    assert report.final_delta_bytes == 20
    assert report.n_gib == 16 and report.n_plus_4_gib == 20
    # The largest J belongs to a different sample than the largest D+G.
    assert report.observed_peak_lower_bound_bytes == 105
    assert report.journal_peak_lower_bound_bytes == 40
    assert report.extra_peak_bytes is None
    assert report.journal_peak_bytes is None
    encoded = json.loads(report.to_json())
    assert encoded["startup"] == "UNKNOWN"
    assert encoded["journal_peak_bytes"] is None
    assert encoded["extra_peak_bytes"] is None
    assert summarize([start, high]).n_gib is None


def test_exact_sqlite_siblings_only_and_disappearance(tmp_path: Path) -> None:
    delta, clone = _primaries(tmp_path)
    (tmp_path / "delta.journal").touch()
    (tmp_path / "clone-wal").touch()
    (tmp_path / "clone-shm").touch()
    journal = tmp_path / "delta-journal"
    seen: set[Path] = set()

    def private(p: Path) -> int:
        seen.add(p)
        return 7

    def take(t: int) -> Sample:
        return sample_phase("edge", t, [("clone", clone), ("delta", delta)], private_size=private)

    start = take(1)
    assert seen == {clone, delta, tmp_path / "clone-wal", tmp_path / "clone-shm"}
    journal.touch()
    visible = take(2)
    journal.rename(tmp_path / "old")
    end = take(3)
    missed = summarize([start, end])
    assert missed.journal_peak_lower_bound_bytes is None
    assert missed.journal_peak_bytes is None
    report = summarize([start, visible, end])
    assert report.journal_peak_lower_bound_bytes == 7
    assert report.phases[1].observed.extra_private_bytes == 21
    assert report.phases[2].journal_private_bytes is None
    assert report.phases[2].observed.extra_private_bytes == 14
    assert report.phases[2].change and report.phases[2].change.extra_private_bytes == -7
    assert all(item.status == "CONTINUOUS" for item in report.phases[2].primary_continuity)
    assert report.journal_peak_bytes is None


@pytest.mark.parametrize("kind", ["journal", "wal", "shm", "temp"])
def test_sidecar_replacement_invalidates_only_adjacent_j_change(tmp_path: Path, kind: str) -> None:
    delta, clone = _primaries(tmp_path)
    target = Path(f"{clone}-{kind}") if kind != "temp" else tmp_path / "caller-temp"
    target.write_bytes(b"first")
    scope: list[tuple[Role, Path]] = [("delta", delta), ("clone", clone)]
    if kind == "temp":
        scope.append(("temp", target))

    private_by_phase = {
        "baseline": 10,
        "stable-first": 12,
        "replacement": 50,
        "stable-replacement": 55,
        "restored": 13,
        "stable-restored": 17,
    }

    def take(phase: str, timestamp: int) -> Sample:
        return sample_phase(
            phase,
            timestamp,
            scope,
            private_size=lambda path: private_by_phase[phase] if path == target else 100,
        )

    baseline = take("baseline", 1)
    stable_first = take("stable-first", 2)
    old = tmp_path / "original-sidecar"
    target.rename(old)
    target.write_bytes(b"replacement")
    replacement = take("replacement", 3)
    stable_replacement = take("stable-replacement", 4)
    target.unlink()
    old.rename(target)
    restored = take("restored", 5)
    stable_restored = take("stable-restored", 6)

    report = summarize(
        [baseline, stable_first, replacement, stable_replacement, restored, stable_restored],
        final_delta=True,
    )
    phases = report.phases
    target_name = str(target)
    assert phases[1].change and phases[1].change.extra_private_bytes == 2
    for phase in (phases[2], phases[4]):
        assert phase.sidecar_replaced == (target_name,)
        assert phase.replaced == (target_name,)
        assert phase.change
        assert phase.change.extra_private_bytes is None
        assert phase.change.total_bytes is None
        assert phase.observed.extra_private_bytes in (13, 50)
        assert phase.observed.total_bytes is not None
    assert phases[3].sidecar_replaced == ()
    assert phases[3].change and phases[3].change.extra_private_bytes == 5
    assert phases[3].change.total_bytes == 5
    assert phases[5].sidecar_replaced == ()
    assert phases[5].change and phases[5].change.extra_private_bytes == 4
    assert phases[5].change.total_bytes == 4
    assert all(item.status == "CONTINUOUS" for item in phases[-1].primary_continuity)
    assert report.n_gib == 16 and report.n_plus_4_gib == 20


def test_no_window_or_sidecar_is_not_a_zero_peak(tmp_path: Path) -> None:
    delta, clone = _primaries(tmp_path)
    sample = sample_phase("one", 1, [("delta", delta), ("clone", clone)], private_size=lambda _: 2)
    for samples in ([], [sample]):
        report = summarize(samples, final_delta=True)
        assert report.extra_peak_lower_bound_bytes is None
        assert report.journal_peak_lower_bound_bytes is None
        assert report.n_gib is None and report.n_plus_4_gib is None
    assert summarize([sample]).phases[0].observed.total_bytes is None
    assert summarize([sample]).observed_peak_lower_bound_bytes == 10


def test_deduplicate_path_and_inode_and_show_overlap(tmp_path: Path) -> None:
    delta, clone = _primaries(tmp_path)
    alias, extra = tmp_path / "hardlink", tmp_path / "temp"
    alias.hardlink_to(delta)
    extra.touch()
    (tmp_path / "delta-journal").hardlink_to(extra)
    scope: list[tuple[Role, Path]] = [
        ("delta", delta),
        ("delta", delta),
        ("clone", clone),
        ("temp", delta),
        ("temp", alias),
        ("temp", extra),
    ]
    calls: list[Path] = []

    def private(p: Path) -> int:
        calls.append(p)
        return 5

    phase = summarize([sample_phase("flat", 1, scope, private_size=private)]).phases[0]
    assert len(calls) == 6  # two passes over three distinct files
    assert len(phase.overlaps) == 2
    assert phase.observed.total_bytes == 15
    assert next(f for f in phase.sample.files if f.path == str(delta)).roles == ("delta", "temp")
    conflicting = sample_phase("bad", 2, [("delta", delta), ("clone", alias)], private_size=private)
    assert summarize([conflicting]).phases[0].observed.delta_bytes is None


@pytest.mark.parametrize("deny", [False, True])
def test_no_private_size_proxy(tmp_path: Path, deny: bool) -> None:
    delta, clone = _primaries(tmp_path)

    def unavailable(_: Path) -> int:
        if deny:
            raise PermissionError
        raise OSError("no APFS")

    scope: list[tuple[Role, Path]] = [("clone", clone), ("delta", delta)]
    start = sample_phase("start", 1, scope, private_size=unavailable)
    file = next(f for f in start.files if f.path == str(clone))
    assert file.logical_bytes == 20 and file.allocated_bytes is not None
    assert file.private_bytes is None and file.issue is not None
    end = sample_phase("end", 2, scope, private_size=lambda _: 8)
    report = summarize([start, end], final_delta=True)
    assert report.phases[1].observed.clone_growth_bytes is None
    assert report.n_gib is None
    assert all(item.status == "CONTINUOUS" for item in report.phases[-1].primary_continuity)


@pytest.mark.parametrize(
    ("role", "gap", "expected_status"),
    [
        ("delta", "replace", "BROKEN_IDENTITY_REPLACED"),
        ("delta", "unreadable", "BROKEN_IDENTITY_UNAVAILABLE"),
        ("delta", "absent", "BROKEN_IDENTITY_MISSING"),
        ("clone", "replace", "BROKEN_IDENTITY_REPLACED"),
        ("clone", "unreadable", "BROKEN_IDENTITY_UNAVAILABLE"),
        ("clone", "absent", "BROKEN_IDENTITY_MISSING"),
    ],
)
def test_primary_identity_gap_stays_broken_after_original_returns(
    tmp_path: Path,
    role: str,
    gap: str,
    expected_status: str,
) -> None:
    delta, clone = _primaries(tmp_path)
    target = delta if role == "delta" else clone
    moved = tmp_path / f"{role}-original"
    scope: list[tuple[Role, Path]] = [("delta", delta), ("clone", clone)]
    values = {"base": 100, "gap": 180, "return": 100}

    def take(phase: str, timestamp: int) -> Sample:
        return sample_phase(
            phase,
            timestamp,
            scope,
            private_size=lambda path: values[phase] if path == clone else 0,
        )

    baseline = take("base", 1)
    if gap == "replace":
        target.rename(moved)
        target.write_bytes(b"replacement-content")
        middle = take("gap", 2)
        target.unlink()
        moved.rename(target)
    elif gap == "absent":
        target.rename(moved)
        middle = take("gap", 2)
        moved.rename(target)
    else:
        readable_snapshot = take("gap", 2)
        middle = Sample(
            "gap",
            2,
            tuple(
                Reading(item.path, item.roles, issue="PermissionError")
                if item.path == str(target)
                else item
                for item in readable_snapshot.files
            ),
        )
    returned = take("return", 3)

    report = summarize([baseline, middle, returned], final_delta=True)
    final = report.phases[-1]
    continuity = {item.role: item for item in final.primary_continuity}
    assert continuity[role].status == expected_status
    assert continuity[role].broken_at_phase == "gap"
    assert report.n_gib is None and report.n_plus_4_gib is None
    assert final.observed.delta_bytes == delta.stat().st_size
    assert final.observed.clone_private_bytes == 100
    if role == "clone":
        assert final.observed.clone_growth_bytes is None
    else:
        assert final.observed.clone_growth_bytes == 0
    assert final.observed.total_bytes is None
    assert final.observed_lower_bound_bytes is not None
    assert report.observed_peak_lower_bound_bytes is not None
    assert final.change is not None
    if role == "delta":
        assert final.change.delta_bytes is None
    else:
        assert final.change.clone_private_bytes is None
        assert final.change.clone_growth_bytes is None
    assert json.loads(report.to_json())["phases"][-1]["primary_continuity"]


def test_initial_absent_delta_may_be_created_without_breaking_continuity(tmp_path: Path) -> None:
    delta, clone = tmp_path / "delta", tmp_path / "clone"
    clone.write_bytes(b"c" * 20)
    scope: list[tuple[Role, Path]] = [("delta", delta), ("clone", clone)]

    def take(phase: str, timestamp: int) -> Sample:
        return sample_phase(phase, timestamp, scope, private_size=lambda _: 100)

    baseline = take("baseline", 1)
    delta.write_bytes(b"d" * 10)
    generated = take("generated", 2)
    report = summarize([baseline, generated], final_delta=True)
    by_role = {item.role: item.status for item in report.phases[-1].primary_continuity}
    assert by_role == {"delta": "CONTINUOUS_AFTER_INITIAL_ABSENCE", "clone": "CONTINUOUS"}
    assert report.final_delta_bytes == 10
    assert report.n_gib == 16 and report.n_plus_4_gib == 20


def test_stable_confirmed_window_keeps_original_planning_floor(tmp_path: Path) -> None:
    delta, clone = _primaries(tmp_path)
    scope: list[tuple[Role, Path]] = [("delta", delta), ("clone", clone)]
    samples = [
        sample_phase(f"stable-{time}", time, scope, private_size=lambda _: 100)
        for time in (1, 2, 3)
    ]
    report = summarize(samples, final_delta=True)
    assert report.n_gib == 16 and report.n_plus_4_gib == 20
    assert report.startup == "UNKNOWN"


def test_missing_symlink_and_directory_are_never_measured(tmp_path: Path) -> None:
    _, clone = _primaries(tmp_path)
    link = tmp_path / "linked"
    link.symlink_to(clone)
    sample = sample_phase(
        "bad",
        1,
        [("temp", tmp_path / "absent"), ("temp", link), ("temp", tmp_path)],
        private_size=lambda _: pytest.fail("unexpected measurement"),
    )
    assert {r.issue for r in sample.files} == {"ABSENT", "SYMLINK", "NOT_REGULAR"}
    assert all(r.logical_bytes is None for r in sample.files)
    assert summarize([sample]).phases[0].observed.extra_private_bytes is None


@pytest.mark.parametrize("change", ["modify", "replace", "vanish"])
@pytest.mark.parametrize("role", ["delta", "clone"])
def test_whole_phase_rechecked_after_private_measurements(
    tmp_path: Path, change: str, role: str
) -> None:
    delta, clone = _primaries(tmp_path)
    target = delta if role == "delta" else clone
    trigger = clone if role == "delta" else delta

    def private(p: Path) -> int:
        if p == trigger and target.exists() and not (tmp_path / "prior").exists():
            if change == "modify":
                target.write_bytes(b"x")
            else:
                target.rename(tmp_path / "prior")
                if change == "replace":
                    target.touch()
        return 3

    sample = sample_phase("race", 1, [("clone", clone), ("delta", delta)], private_size=private)
    reading = next(f for f in sample.files if f.path == str(target))
    assert reading.issue == "CHANGED_DURING_SAMPLE"
    assert reading.private_bytes is None and reading.logical_bytes is None
    report = summarize([sample])
    if role == "clone":
        assert report.phases[0].observed.clone_growth_bytes is None
    else:
        assert report.phases[0].observed.clone_growth_bytes == 0
    assert report.n_gib is None and report.n_plus_4_gib is None


@pytest.mark.parametrize("role", ["delta", "clone"])
def test_replaced_primary_is_not_growth(tmp_path: Path, role: str) -> None:
    delta, clone = _primaries(tmp_path)
    scope: list[tuple[Role, Path]] = [("clone", clone), ("delta", delta)]
    start = sample_phase("base", 1, scope, private_size=lambda _: 9)
    replaced = delta if role == "delta" else clone
    replaced.rename(tmp_path / "old")
    replaced.touch()
    end = sample_phase("commit", 2, scope, private_size=lambda _: 9)
    report = summarize([start, end], final_delta=True)
    assert report.phases[-1].replaced == (str(replaced),)
    assert report.phases[-1].observed.total_bytes is None
    assert report.n_gib is None


def test_bad_order_and_shifted_scope(tmp_path: Path) -> None:
    delta, clone = _primaries(tmp_path)
    a = sample_phase("a", 2, [("temp", delta)], private_size=lambda _: 3)
    b = sample_phase("b", 3, [("temp", clone)], private_size=lambda _: 3)
    for pair in ([b, a], [a, a]):
        with pytest.raises(ValueError, match="timestamps"):
            summarize(pair)
    with pytest.raises(ValueError, match="scope"):
        summarize([a, b])


def test_exact_r8p_integer_boundary() -> None:
    assert planning_gib(13_215_283_987, 0) == 16
    assert planning_gib(13_215_283_987, 1) == 17
    assert planning_gib(None, 0) is None
    assert planning_gib(0, None) is None
    with pytest.raises(ValueError, match="negative"):
        planning_gib(-1, 0)


def test_private_change_without_stat_change_is_not_zero_growth(tmp_path: Path) -> None:
    _, clone = _primaries(tmp_path)
    sizes = iter([10, 11])
    sample = sample_phase("unstable", 1, [("clone", clone)], private_size=lambda _: next(sizes))
    file = next(f for f in sample.files if f.path == str(clone))
    assert file.issue == "PRIVATE_CHANGED_DURING_SAMPLE"
    assert file.private_bytes is None
    assert summarize([sample]).phases[0].observed.clone_growth_bytes is None


def test_absent_temp_and_partial_j_do_not_hide_observed_bytes(tmp_path: Path) -> None:
    delta, clone = _primaries(tmp_path)
    (tmp_path / "clone-journal").touch()
    sample = sample_phase(
        "partial",
        1,
        [("delta", delta), ("clone", clone), ("temp", tmp_path / "missing")],
        private_size=lambda _: 9,
    )
    report = summarize([sample])
    assert report.phases[0].observed.extra_private_bytes is None
    assert report.phases[0].observed.total_bytes is None
    assert report.observed_peak_lower_bound_bytes == 19
    assert report.journal_peak_lower_bound_bytes == 9
    assert report.journal_peak_bytes is None

"""Quarantine legacy fixtures; report paths and metadata, never fixture values.

Dates are conservatively screened from January 1 of the ROC year containing
the first holdout draw: the boundary configuration does not specify its date.
This may flag pre-holdout or synthetic data. All games use the earliest
boundary to avoid trusting filenames. Opaque formats are rejected unless
separately pinned for review.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
ID = re.compile(r"(?<!\d)([12]\d{8})(?!\d)")
DATE = re.compile(r"(?<!\d)(20\d{2})[-/](\d{2})[-/](\d{2})(?!\d)")

# The historical regression fixtures below are not research inputs. Their
# bytes are pinned so they cannot silently acquire new holdout data.
LEGACY_HOLDOUT_FIXTURE_ALLOWLIST: dict[str, tuple[str, str]] = {
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/forecasts/11500008'
        '7/B649_11_STREAM_EQUAL_WEIGHT_NUMBER_CONSENSUS/1.0.0/final_forecast_pa'
        'yload.json'
    ): (
        '6290813f8bc7669425fb106a576499bcf5d2d48162e5d05bebdcf6a575a2fe3c',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/b649_new_horizon_minimax_disagreement_r1/115000087-b649_new_horizo'
        'n_minimax_disagreement_r1-20260908T220756458387p0800-06e621e7.json'
    ): (
        'cde458f3ae315d9f0443d284de0499a77c4f9d8168d161b224ba22e5b07a4705',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/biglotto_deviation_2bet/115000087-biglotto_deviation_2bet-20260908'
        'T220756549249p0800-ee8a5778.json'
    ): (
        '6a639a3ac99b96f43ef64cde3bb775c2d924fe0a08f50c6eee163781264589d7',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/biglotto_social_wisdom_anti_popularity/115000087-biglotto_social_w'
        'isdom_anti_popularity-20260908T220756520593p0800-2dd5f277.json'
    ): (
        'aba25f0040a14f914ebc707e464d49bc0dc9cfc051aa99e492b014926ece1546',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__graph_predictor__cd70713a5709/115000087-legacy_bi'
        'glotto__graph_predictor__cd70713a5709-20260908T220756579053p0800-b2a25'
        '749.json'
    ): (
        '31e47a7021ac010aa67cffdc8053a00e6008c9c523cb2dfc936d5b8114d9a225',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__hpsb_optimizer__cf5cd7d971e8/115000087-legacy_big'
        'lotto__hpsb_optimizer__cf5cd7d971e8-20260908T220756655001p0800-c29b6fe'
        '8.json'
    ): (
        '606b259d086e9b1ab335b69643f923ff0d2bb76a623743ccbe293c67965e6f5c',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__pure_cold_predict__9e89f2b41add/115000087-legacy_'
        'biglotto__pure_cold_predict__9e89f2b41add-20260908T220756630806p0800-f'
        'f2d46c3.json'
    ): (
        '461841615a5d8a106e72c738de7722f1ba3e489c2e561a4df7a8ad620bd752f9',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__test_asm__d39a233a4c75/115000087-legacy_biglotto_'
        '_test_asm__d39a233a4c75-20260908T220756904980p0800-67e675a6.json'
    ): (
        '661435a2f2be98d7276910666a836f6cb7221eb5cc31493605988fa33ce6144a',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__test_ces__78d17c530ab8/115000087-legacy_biglotto_'
        '_test_ces__78d17c530ab8-20260908T220756949668p0800-046fc46c.json'
    ): (
        '22077069d28894be602cd34bf83e1691897fbc1dec37af67f3a6e768d7649dd0',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__test_ecp__c9d5ac6decdd/115000087-legacy_biglotto_'
        '_test_ecp__c9d5ac6decdd-20260908T220757075956p0800-7db57da2.json'
    ): (
        '70f89e7a9b5a95bbebbdaef3d8002c697afec77a139e2045c6e2cf0b1a4346f6',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__test_mwsc__ba37643d6a3b/115000087-legacy_biglotto'
        '__test_mwsc__ba37643d6a3b-20260908T220757124722p0800-4ea6d9e2.json'
    ): (
        '0a5218c37a797f977b48adc6a6487b0fd5c22d76faaf16cea5455ef465260bc5',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/authority_b/predictions/115000'
        '087/legacy_biglotto__test_tme__f3bb5106dfe3/115000087-legacy_biglotto_'
        '_test_tme__f3bb5106dfe3-20260908T220757155867p0800-92a4b552.json'
    ): (
        'a80b8869af4c2e73359291a958adfa06f3de20c1fbd43a85895c765f3430f0ba',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/pr283_descriptive/successor_ca'
        'ndidate_payload.json'
    ): (
        'd21444820905d49aefb84bfb405709cfd95b95a9484ef525244f9e1c1d40ea3e',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_consensus_promotion/scheduler_115000088_bundle.jso'
        'n'
    ): (
        '4fc2ecbbbb9715d4474435aa139a307206f90d8e7846241564600511c0437c35',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_pair_rule_forward_shadow_readiness/current_origin_'
        'candidates.csv'
    ): (
        '68d012a8ed31a4a9708411b291d0706e4eb3f9bdc22d7d49c317b24bf9f479d7',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_pair_rule_forward_shadow_readiness/forward_shadow_'
        'candidate_freeze.json'
    ): (
        '88cb22d721a0cf0742e121dfe254ed88221cd61921cef59957eda35fbd5e05d8',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_pair_rule_forward_shadow_readiness/integration_con'
        'tract.json'
    ): (
        '19816d5ce70445b27b04e0a0ee19edb0f732a382a149eeb4beab2663a075e09e',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/b649_pair_rule_forward_shadow_readiness/run_manifest.js'
        'on'
    ): (
        '1da4f38d6981b9fbd9d30b9d3d56413e87eea7e61519a17b159f6654acbca577',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/biglotto_retained_family_producers/parity_v1.json'
    ): (
        '8bd32c4adb21845bd13bccf9fb2c1adbf3831283af8602e8e76d122ec3332258',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/evidence/synthetic/dataset_snapshot.json'
    ): (
        '60ff5d00cea06e5ad247c5123a57b3c560414c22921bdbc4dc716378a59636ca',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/evidence/synthetic/evaluation_evidence.json'
    ): (
        '1436c757fc9d71c40bf06ce319bc496c5589af7ff0440c8c9655bd064787fd58',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/evidence/synthetic/historical_replay_evidence.json'
    ): (
        '97ba961e5cbcd7ed03088fab47ddbf8ff2ae52c1c8f0bdda1abab6e718d0e7ed',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/historical/builder.py'
    ): (
        '311411b504e38c7b1e03343b9f11fcd4b6db1a5321eeb71bb0fb4fdb5e9ede7a',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/historical/local_workspace_builder.py'
    ): (
        'e99e2c34a4ff57117e4bf170b679ce5508c680b004013ef95aaafaaf6ed0f399',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/historical/prefix_analytics_builder.py'
    ): (
        '2fec22cff6147b32aa5563a6aaab2a838b60bf6419a4ee7bbad56e191553abd9',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/k30_multiseed_stage_sources.json'
    ): (
        '70a1238d0693c1ca3e6210bd622f1d656881a8b2481f46f3f96a60b9b90dc8b0',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/legacy_reference_corpus.py'
    ): (
        '0a84dbb69b5fdf89d25d70a2498d745aab4619cf737fda37d3b6ae44d698dfd6',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/normalization/synthetic/minimal.expected_snapshot.json'
    ): (
        'c3152fecdfd4ce9dcd8eaf768e812190a452b004393df6e0b8615aa2f2e44926',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/normalization/synthetic/six_draw.expected_snapshot.json'
    ): (
        '66953ef29429d617fef363f651b339ced49b3967951d913fc4b4abb01515f547',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/official_draws/2026-12-14/result_all.html'
    ): (
        '1b23969e7ade4bc7cd1fecba767003cc122111870ae17099da6c9e372f6da452',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/official_draws/tlcapiweb_2026-12-14/Daily539Result.json'
    ): (
        'ebfacc53ccd3515117f58c315f83124efa821b3d14aaf02bea6f1297a17e8080',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/official_draws/tlcapiweb_2026-12-14/Lotto649Result.json'
    ): (
        'fd111d2d12242ff42e1cbdece98faa703cd7b5d9e0bbd074fc3aff9329a9bf23',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/official_draws/tlcapiweb_2026-12-14/SuperLotto638Result'
        '.json'
    ): (
        '525b2fbb75b32b0e74224175c3c77a7b55614d0b41b806531a30289ca0bbdedf',
        'Historical regression fixture; do not read for research.',
    ),
    'tests/fixtures/powerlotto_pwa3_source_review.json': (
        'b81c23ea44c3e8538061fe4341d04542cbffb9cbfeb4d450d1d3f588fa80655f',
        'Reviewed PWA3 research sample; selection cutoff is 114000065.',
    ),
    (
        'tests/fixtures/ranking_two_columns/daily_539_baseline.json'
    ): (
        'e28d2e32e827374a2819418c857f7be1b033d7a73c0c81e1e8b96a419a6fb18b',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/ranking_two_columns/oracle.json'
    ): (
        '1450f3f41103e99bfb14fbcedd8fdbfd61501c3224d5f70dbdbd528f646da84f',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/ranking_two_columns/pr689_hand_check.json'
    ): (
        'eaa5fcb8347a8b2bbf91660facbbb7ea05169c81b07f6569cc26c53f13756f89',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/replay/biglotto_exact_native_115000011_parity_slice.jso'
        'nl'
    ): (
        'dbeb0b11cafe6605300200df623d4906ef4712ae7bddec759a5c328dec66447f',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/replay/biglotto_exact_native_115000083_parity_slice.jso'
        'nl'
    ): (
        '4f664582db2dd0f7f801860321d124a2c92e5bf635e5e26fb2c463f733851f7a',
        'Historical regression fixture; do not read for research.',
    ),
    (
        'tests/fixtures/replay/biglotto_selection_draws_115000011.jsonl'
    ): (
        'debe6c9d7f1d973e526b95224ff1a110c086da6ce328d869572a2308a3206a2b',
        'Historical regression fixture; do not read for research.',
    ),
}

# Executable Python, unstructured Markdown, and binary archives require review.
OPAQUE_FIXTURES: dict[str, str] = {
    (
        'tests/fixtures/biglotto_layout.py'
    ): 'f6fafeffedb762db948669fa2f50b61455bdb9c928fba1b883f5f0612487181d',
    (
        'tests/fixtures/historical/builder.py'
    ): '311411b504e38c7b1e03343b9f11fcd4b6db1a5321eeb71bb0fb4fdb5e9ede7a',
    (
        'tests/fixtures/historical/local_workspace_builder.py'
    ): 'e99e2c34a4ff57117e4bf170b679ce5508c680b004013ef95aaafaaf6ed0f399',
    (
        'tests/fixtures/historical/prefix_analytics_builder.py'
    ): '2fec22cff6147b32aa5563a6aaab2a838b60bf6419a4ee7bbad56e191553abd9',
    (
        'tests/fixtures/historical/success_window_builder.py'
    ): 'f503334edaf98ccd7d381a42ccfa89d32383abe5a6ac61bb8cf762d08c225998',
    (
        'tests/fixtures/legacy_reference_corpus.py'
    ): '0a84dbb69b5fdf89d25d70a2498d745aab4619cf737fda37d3b6ae44d698dfd6',
    (
        'tests/fixtures/owner_workspace.py'
    ): 'c078c7c408061c9225dfb07b35a11d3328a266e5be40831448e73951707ebbaa',
    "tests/fixtures/renewal_te_k235/renewal_te_k235_golden.npz": (
        "e2cfd985fceae1baf7c1c7f2708736547ec091dc8e6759a6f60eb9f2a98c650b"
    ),
    (
        'tests/fixtures/b649_pair_rule_forward_shadow_readiness/implementation_'
        'allowlist.md'
    ): 'af0a05d051f795e9cf00c6f1a6017880bc8c9f78f87806a528e2e5e86f543c68',
}


def _tokens(value: Any, ids: set[str], dates: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in cast(dict[Any, Any], value).items():
            _tokens(key, ids, dates)
            _tokens(item, ids, dates)
    elif isinstance(value, (list, tuple)):
        for item in cast(list[Any] | tuple[Any, ...], value):
            _tokens(item, ids, dates)
    elif isinstance(value, (str, int)) and not isinstance(value, bool):
        raw = str(value)
        ids.update(ID.findall(raw))
        dates.update("-".join(parts) for parts in DATE.findall(raw))


class _HTML(HTMLParser):
    def __init__(self, ids: set[str], dates: set[str]) -> None:
        super().__init__()
        self.ids = ids
        self.dates = dates

    def handle_data(self, data: str) -> None:
        _tokens(data, self.ids, self.dates)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _tokens(attrs, self.ids, self.dates)


def _inspect(file: Path, relative: str) -> tuple[set[str], set[str]]:
    ids: set[str] = set()
    dates: set[str] = set()
    _tokens(relative, ids, dates)
    suffix = file.suffix.lower()
    try:
        if suffix == ".json":
            _tokens(json.loads(file.read_text(encoding="utf-8")), ids, dates)
        elif suffix == ".jsonl":
            for line in file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    _tokens(json.loads(line), ids, dates)
        elif suffix == ".csv":
            with file.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.reader(stream):
                    _tokens(row, ids, dates)
        elif suffix == ".html":
            parser = _HTML(ids, dates)
            parser.feed(file.read_text(encoding="utf-8"))
            parser.close()
        elif suffix == ".py":
            if relative not in OPAQUE_FIXTURES:
                raise ValueError("executable fixture requires review")
            tree = ast.parse(file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant):
                    _tokens(node.value, ids, dates)
        elif suffix == ".npz":
            if relative not in OPAQUE_FIXTURES:
                raise ValueError("binary archive requires review")
            with np.load(file, allow_pickle=False) as archive:
                for key in archive.files:
                    _tokens(key, ids, dates)
                    if not re.search(r"draw|issue|period|date", key, re.I):
                        continue
                    array = archive[key]
                    if array.dtype.kind in "iuUS":
                        for item in array.flat:
                            _tokens(item.item(), ids, dates)
        elif relative not in OPAQUE_FIXTURES:
            raise ValueError("unsupported format")
    except Exception:
        # Parser errors may contain fixture contents; deliberately suppress them.
        raise AssertionError(f"Cannot safely inspect fixture: {relative}") from None
    return ids, dates


def _scan(root: Path, boundaries: dict[str, Any]) -> dict[str, tuple[list[str], list[str]]]:
    found: dict[str, tuple[list[str], list[str]]] = {}
    fixture_root = root / "tests/fixtures"
    for file in sorted(fixture_root.rglob("*")):
        if file.is_symlink():
            raise AssertionError("Fixture symlinks require review")
        if not file.is_file():
            continue
        relative = file.relative_to(root).as_posix()
        ids, dates = _inspect(file, relative)
        # A filename is not authoritative evidence of the lottery type.
        configs = list(boundaries.values())
        threshold = min(int(config["selection_end"]) for config in configs)
        first_year = min(int(config["holdout_draw_ids"][0][:3]) + 1911 for config in configs)
        matching_ids = sorted(value for value in ids if int(value) > threshold)
        matching_dates = sorted(value for value in dates if int(value[:4]) >= first_year)
        if matching_ids or matching_dates:
            found[relative] = (matching_ids, matching_dates)
    return found


def _check(root: Path, boundaries: dict[str, Any]) -> None:
    found = _scan(root, boundaries)
    missing = sorted(set(found) - set(LEGACY_HOLDOUT_FIXTURE_ALLOWLIST))
    stale = sorted(set(LEGACY_HOLDOUT_FIXTURE_ALLOWLIST) - set(found))
    assert not missing, f"Unregistered fixture paths: {missing}"
    assert not stale, f"Stale fixture paths: {stale}"
    for name, (digest, reason) in LEGACY_HOLDOUT_FIXTURE_ALLOWLIST.items():
        assert reason and "research" in reason.lower(), name
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest, name
    for name, digest in OPAQUE_FIXTURES.items():
        assert (root / name).is_file(), name
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest, name


def test_fixture_holdout_quarantine() -> None:
    boundaries = json.loads((ROOT / "config/holdout_boundaries.json").read_text())
    _check(ROOT, boundaries)


def test_unregistered_fixture_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "LEGACY_HOLDOUT_FIXTURE_ALLOWLIST", {})
    folder = tmp_path / "tests/fixtures"
    folder.mkdir(parents=True)
    (folder / "new.json").write_text('{"draw_id":"115000012"}', encoding="utf-8")
    boundaries = {"BIG_LOTTO": {"selection_end": "115000011", "holdout_draw_ids": ["115000012"]}}
    with pytest.raises(AssertionError, match="Unregistered fixture paths"):
        _check(tmp_path, boundaries)


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("daily_539.json", '{"period":"115000012"}'),
        ("new.csv", "draw_id\n115000012\n"),
        ("new.jsonl", '{"nested":{"draw_id":"115000012"}}\n'),
        ("new.html", '<span data-period="115000012"></span>'),
        ("new.json", '{"draw_date":"2026-01-01"}'),
    ],
)
def test_supported_formats_are_inspected(tmp_path: Path, name: str, content: str) -> None:
    folder = tmp_path / "tests/fixtures"
    folder.mkdir(parents=True)
    (folder / name).write_text(content, encoding="utf-8")
    bounds = {"BIG_LOTTO": {"selection_end": "115000011", "holdout_draw_ids": ["115000012"]}}
    assert list(_scan(tmp_path, bounds)) == [f"tests/fixtures/{name}"]


def test_changed_and_missing_allowlisted_fixtures_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "tests/fixtures"
    folder.mkdir(parents=True)
    fixture = folder / "old.json"
    fixture.write_text('{"draw_id":"115000012"}', encoding="utf-8")
    name = "tests/fixtures/old.json"
    monkeypatch.setattr(
        sys.modules[__name__],
        "LEGACY_HOLDOUT_FIXTURE_ALLOWLIST",
        {name: ("0" * 64, "No research use")},
    )
    bounds = {"BIG_LOTTO": {"selection_end": "115000011", "holdout_draw_ids": ["115000012"]}}
    with pytest.raises(AssertionError):
        _check(tmp_path, bounds)
    empty_root = tmp_path / "empty"
    (empty_root / "tests/fixtures").mkdir(parents=True)
    with pytest.raises(AssertionError, match="Stale fixture paths"):
        _check(empty_root, bounds)


@pytest.mark.parametrize("name", ["new.bin", "new.py", "new.npz"])
def test_unknown_format_fails_closed(tmp_path: Path, name: str) -> None:
    folder = tmp_path / "tests/fixtures"
    folder.mkdir(parents=True)
    (folder / name).write_bytes(b"opaque")
    bounds = {"BIG_LOTTO": {"selection_end": "115000011", "holdout_draw_ids": ["115000012"]}}
    with pytest.raises(AssertionError, match="Cannot safely inspect fixture"):
        _scan(tmp_path, bounds)

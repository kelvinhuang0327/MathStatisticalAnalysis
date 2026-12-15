#!/usr/bin/env python3
"""Convert pinned B152P selection evidence into an FR1 experiment roster.

The converter reads only explicitly named local JSON documents. It validates
their caller-supplied SHA-256 values and the saved selection index diagnostics;
it never opens a database path named inside the manifest. The completeness
source remains caller attestation and is not represented as an independent
check of official originals.

The integrity proof contract is a JSON object with ``schema_version: 1``,
``attestation_source: "caller_attestation"``, and an ``artifact_sha256`` object
binding the payload, diagnostics, and original manifest. The proof itself must
also have a separately supplied expected SHA-256.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import date
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.domain.draws import LotteryType

SCHEMA_VERSION = 1
COMPLETENESS_BASIS = "caller_attestation_plus_exact_count_and_id_digest"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

JsonObject = dict[str, Any]


class EvidenceError(ValueError):
    """An explicitly supplied evidence document is missing or inconsistent."""


def _object(value: object, label: str) -> JsonObject:
    if type(value) is not dict or any(
        not isinstance(key, str) for key in cast(dict[Any, Any], value)
    ):
        raise EvidenceError(f"{label} must be a JSON object")
    return cast(JsonObject, value)


def _unique_object(pairs: list[tuple[str, Any]]) -> JsonObject:
    result: JsonObject = {}
    for key, value in pairs:
        if key in result:
            raise EvidenceError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _sha_text(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise EvidenceError(f"{label} must be a lowercase SHA-256")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_pinned_json(
    raw_path: Path, expected_sha256: str, label: str
) -> tuple[JsonObject, Path, str]:
    expected = _sha_text(expected_sha256, f"{label} expected SHA-256")
    try:
        path = raw_path.resolve(strict=True)
    except OSError as exc:
        raise EvidenceError(f"{label} input is missing or unavailable: {raw_path}") from exc
    if not path.is_file():
        raise EvidenceError(f"{label} input is not a regular local file: {raw_path}")
    if path.suffix.lower() != ".json":
        raise EvidenceError(f"{label} input must be a JSON file: {raw_path}")
    before = _sha256_file(path)
    if before != expected:
        raise EvidenceError(f"{label} SHA-256 mismatch")
    try:
        parsed = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EvidenceError(f"{label} input is not readable UTF-8 JSON") from exc
    after = _sha256_file(path)
    if after != before:
        raise EvidenceError(f"{label} input changed while being read")
    value = json.loads(json.dumps(parsed, ensure_ascii=False))
    return _object(value, label), path, before


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value < 1:
        raise EvidenceError(f"{label} must be a positive integer")
    return value


def _zero_int(value: object, label: str) -> int:
    if type(value) is not int or value != 0:
        raise EvidenceError(f"{label} must be zero")
    return value


def _date(value: object, label: str) -> date:
    if not isinstance(value, str):
        raise EvidenceError(f"{label} must be a canonical ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise EvidenceError(f"{label} must be a canonical ISO date") from exc
    if parsed.isoformat() != value:
        raise EvidenceError(f"{label} must be a canonical ISO date")
    return parsed


def _period(value: object) -> tuple[str, int]:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdigit()
        or len(value) not in (8, 9)
    ):
        raise EvidenceError("draws contains an invalid draw_number")
    number = int(value)
    if number == 0 or number % 1_000_000 == 0:
        raise EvidenceError("draws contains an invalid draw_number")
    return value, number


def _id_digest(draw_ids: list[str]) -> str:
    content = "".join(f"{draw_id}\n" for draw_id in draw_ids).encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def _proof_hashes(proof: JsonObject) -> dict[str, str]:
    if set(proof) != {"schema_version", "attestation_source", "artifact_sha256"}:
        raise EvidenceError("integrity proof fields do not match schema")
    if type(proof["schema_version"]) is not int or proof["schema_version"] != SCHEMA_VERSION:
        raise EvidenceError("integrity proof schema_version is unsupported")
    if proof["attestation_source"] != "caller_attestation":
        raise EvidenceError("integrity proof source must remain caller_attestation")
    raw_hashes = _object(proof["artifact_sha256"], "integrity proof artifact_sha256")
    if set(raw_hashes) != {"payload", "diagnostics", "manifest"}:
        raise EvidenceError("integrity proof is missing a payload, diagnostics, or manifest hash")
    return {
        label: _sha_text(raw_hashes[label], f"integrity proof {label} SHA-256")
        for label in ("payload", "diagnostics", "manifest")
    }


def _selection_index(manifest: JsonObject) -> tuple[str, date, date, int, str, str]:
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
        raise EvidenceError("original manifest schema_version is unsupported")
    selection = _object(manifest.get("selection_index"), "manifest.selection_index")
    required = {
        "database",
        "start_date",
        "end_date",
        "expected_count",
        "expected_draw_ids_sha256",
        "index_complete",
        "completeness_evidence_sha256",
    }
    if set(selection) != required:
        raise EvidenceError("manifest selection_index fields do not match schema")

    database = _object(selection["database"], "manifest.selection_index.database")
    if set(database) != {"path", "sha256"}:
        raise EvidenceError("manifest selection_index.database fields do not match schema")
    # Deliberately validate only the recorded hash; never resolve or open its path.
    database_sha = _sha_text(database["sha256"], "manifest selection database SHA-256")
    start = _date(selection["start_date"], "manifest selection start_date")
    end = _date(selection["end_date"], "manifest selection end_date")
    if start > end:
        raise EvidenceError("manifest selection date range is reversed")
    expected_count = _positive_int(selection["expected_count"], "manifest expected_count")
    expected_ids_sha = _sha_text(
        selection["expected_draw_ids_sha256"], "manifest expected_draw_ids_sha256"
    )
    completeness_sha = _sha_text(
        selection["completeness_evidence_sha256"],
        "manifest completeness_evidence_sha256",
    )
    if type(selection["index_complete"]) is not bool or selection["index_complete"] is not True:
        raise EvidenceError("manifest selection index_complete is not true")
    return database_sha, start, end, expected_count, expected_ids_sha, completeness_sha


def _validate_draws(
    payload: JsonObject,
    *,
    start: date,
    end: date,
    expected_count: int,
    expected_ids_sha: str,
    selection_end: int,
) -> tuple[list[str], int]:
    if payload.get("index_complete") is not True:
        raise EvidenceError("payload index_complete is not true")
    raw_draws = payload.get("draws")
    if type(raw_draws) is not list or not raw_draws:
        raise EvidenceError("payload draws must be a nonempty array")
    draw_rows = cast(
        list[Any],
        json.loads(json.dumps(raw_draws, ensure_ascii=False)),
    )
    if len(draw_rows) != expected_count:
        raise EvidenceError("payload draw count does not match manifest expected_count")

    draw_ids: list[str] = []
    draw_dates: list[date] = []
    period_numbers: list[int] = []
    for index, raw_draw in enumerate(draw_rows):
        row = _object(raw_draw, f"payload.draws[{index}]")
        if set(row) != {"draw_number", "draw_date"}:
            raise EvidenceError(
                f"payload.draws[{index}] must contain only draw_number and draw_date"
            )
        draw_id, period_number = _period(row["draw_number"])
        draw_day = _date(row["draw_date"], f"payload.draws[{index}].draw_date")
        if not start <= draw_day <= end:
            raise EvidenceError(f"payload.draws[{index}] date is outside the manifest range")
        if period_number // 1_000_000 != draw_day.year - 1911:
            raise EvidenceError(f"payload.draws[{index}] draw_number and draw_date disagree")
        draw_ids.append(draw_id)
        period_numbers.append(period_number)
        draw_dates.append(draw_day)

    if len(draw_ids) != len(set(draw_ids)):
        raise EvidenceError("payload draws contains duplicate draw_number values")
    if len(draw_dates) != len(set(draw_dates)):
        raise EvidenceError("payload draws contains duplicate draw_date values")
    if any(left >= right for left, right in pairwise(period_numbers)):
        raise EvidenceError("payload draws are not strictly ordered by draw_number")
    if any(left >= right for left, right in pairwise(draw_dates)):
        raise EvidenceError("payload draws are not strictly ordered by draw_date")

    missing_period_gap_count = sum(
        1
        for previous, current in pairwise(period_numbers)
        if previous // 1_000_000 == current // 1_000_000 and current != previous + 1
    )
    if missing_period_gap_count:
        raise EvidenceError("payload draws contains a missing draw period")
    if any(number > selection_end for number in period_numbers):
        raise EvidenceError("payload draws exceeds the experiment selection upper bound")
    if period_numbers[-1] != selection_end:
        raise EvidenceError("last payload draw does not match the configured selection cutoff")
    if _id_digest(draw_ids) != expected_ids_sha:
        raise EvidenceError(
            "payload draw ID SHA-256 does not match manifest expected_draw_ids_sha256"
        )
    return draw_ids, missing_period_gap_count


def _validate_bundle(
    payload: JsonObject,
    diagnostics: JsonObject,
    manifest: JsonObject,
    integrity_proof: JsonObject,
    *,
    input_hashes: dict[str, str],
) -> tuple[list[str], int, str, str]:
    proof_hashes = _proof_hashes(integrity_proof)
    for label in ("payload", "diagnostics", "manifest"):
        if proof_hashes[label] != input_hashes[label]:
            raise EvidenceError(
                f"integrity proof {label} SHA-256 does not match the supplied input"
            )

    database_sha, start, end, expected_count, expected_ids_sha, completeness_sha = (
        _selection_index(manifest)
    )
    if (
        type(diagnostics.get("schema_version")) is not int
        or diagnostics["schema_version"] != SCHEMA_VERSION
    ):
        raise EvidenceError("diagnostics schema_version is unsupported")
    if diagnostics.get("manifest_sha256") != input_hashes["manifest"]:
        raise EvidenceError("diagnostics manifest_sha256 does not match the supplied manifest")
    if diagnostics.get("selection_cutoff_enforced") is not True:
        raise EvidenceError("diagnostics do not attest selection_cutoff_enforced")

    selection_diagnostics = _object(
        diagnostics.get("selection_index"), "diagnostics.selection_index"
    )
    if selection_diagnostics.get("source_sha256") != database_sha:
        raise EvidenceError("diagnostics source_sha256 does not match manifest database SHA-256")
    if (
        type(selection_diagnostics.get("manifest_expected_count")) is not int
        or selection_diagnostics["manifest_expected_count"] != expected_count
    ):
        raise EvidenceError("diagnostics manifest_expected_count does not match manifest")
    if (
        type(selection_diagnostics.get("observed_count")) is not int
        or selection_diagnostics["observed_count"] != expected_count
    ):
        raise EvidenceError("diagnostics observed_count does not match manifest expected_count")
    if selection_diagnostics.get("observed_draw_ids_sha256") != expected_ids_sha:
        raise EvidenceError("diagnostics observed_draw_ids_sha256 does not match manifest")
    if selection_diagnostics.get("completeness_evidence_sha256") != completeness_sha:
        raise EvidenceError("diagnostics completeness_evidence_sha256 does not match manifest")
    if selection_diagnostics.get("completeness_basis") != COMPLETENESS_BASIS:
        raise EvidenceError("diagnostics completeness basis is not caller attestation")
    issues = selection_diagnostics.get("issues")
    if type(issues) is not list or issues:
        raise EvidenceError("diagnostics selection_index issues are missing or nonempty")

    experiment_mode = DrawReadMode("experiment")
    selection_end = draw_upper_bound(LotteryType.BIG_LOTTO, experiment_mode)
    if selection_end is None:
        raise EvidenceError("BIG_LOTTO experiment selection cutoff is not configured")
    draw_ids, missing_period_gap_count = _validate_draws(
        payload,
        start=start,
        end=end,
        expected_count=expected_count,
        expected_ids_sha=expected_ids_sha,
        selection_end=selection_end,
    )
    if _zero_int(
        selection_diagnostics.get("duplicate_draw_id_count"),
        "diagnostics duplicate_draw_id_count",
    ) != 0:
        raise EvidenceError("diagnostics duplicate_draw_id_count is nonzero")
    if _zero_int(
        selection_diagnostics.get("duplicate_draw_date_count"),
        "diagnostics duplicate_draw_date_count",
    ) != 0:
        raise EvidenceError("diagnostics duplicate_draw_date_count is nonzero")
    if _zero_int(
        selection_diagnostics.get("missing_period_gap_count"),
        "diagnostics missing_period_gap_count",
    ) != missing_period_gap_count:
        raise EvidenceError("diagnostics missing_period_gap_count does not match observed draws")
    if _zero_int(
        selection_diagnostics.get("upper_bound_violation_count"),
        "diagnostics upper_bound_violation_count",
    ) != 0:
        raise EvidenceError("diagnostics upper_bound_violation_count is nonzero")

    try:
        guarded_ids = guard_draw_read(
            LotteryType.BIG_LOTTO.value,
            draw_ids,
            entry_point="tools/msa_replay_roster.py",
            mode=DrawReadMode("experiment"),
        )
    except ValueError as exc:
        raise EvidenceError(f"draw IDs failed the experiment read guard: {exc}") from exc
    if guarded_ids != draw_ids:
        raise EvidenceError("experiment read guard changed the selection draw identities")
    return draw_ids, expected_count, database_sha, completeness_sha


def _roster_document(
    draw_ids: list[str],
    *,
    selection_end_draw_id: str,
    input_hashes: dict[str, str],
    integrity_proof_sha256: str,
    database_sha256: str,
    completeness_sha256: str,
    expected_count: int,
) -> JsonObject:
    canonical_draw_ids = cast(
        list[str],
        json.loads(json.dumps(draw_ids, ensure_ascii=False)),
    )
    return {
        "schema_version": 1,
        "lottery_type": LotteryType.BIG_LOTTO.value,
        "draw_ids": canonical_draw_ids,
        "scope": {
            "type": "EXPERIMENT",
            "boundary_status": "LEGAL",
            "selection_end_draw_id": selection_end_draw_id,
            "completeness_source": "caller_attestation",
            "completeness_evidence_sha256": completeness_sha256,
            "official_originals_independently_verified": False,
        },
        "evidence": {
            "payload_sha256": input_hashes["payload"],
            "diagnostics_sha256": input_hashes["diagnostics"],
            "manifest_sha256": input_hashes["manifest"],
            "integrity_proof_sha256": integrity_proof_sha256,
            "selection_database_sha256": database_sha256,
            "expected_count": expected_count,
            "draw_ids_sha256": _id_digest(canonical_draw_ids),
            "completeness_source": "caller_attestation",
        },
    }


def _write_new_json(path: Path, value: JsonObject) -> None:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(encoded)
    except FileExistsError as exc:
        raise EvidenceError(f"output already exists; refusing to overwrite: {path}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for label in ("payload", "diagnostics", "manifest", "integrity-proof"):
        parser.add_argument(f"--{label}", required=True, type=Path)
        parser.add_argument(f"--{label}-sha256", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)

    try:
        labels = ("payload", "diagnostics", "manifest", "integrity-proof")
        loaded: dict[str, JsonObject] = {}
        paths: dict[str, Path] = {}
        input_hashes: dict[str, str] = {}
        for label in labels:
            document, path, actual_hash = _read_pinned_json(
                getattr(args, label.replace("-", "_")),
                getattr(args, f"{label.replace('-', '_')}_sha256"),
                label,
            )
            loaded[label] = document
            paths[label] = path
            input_hashes[label] = actual_hash
        if len(set(paths.values())) != len(paths):
            raise EvidenceError(
                "payload, diagnostics, manifest, and integrity proof must be distinct files"
            )

        draw_ids, expected_count, database_sha, completeness_sha = _validate_bundle(
            loaded["payload"],
            loaded["diagnostics"],
            loaded["manifest"],
            loaded["integrity-proof"],
            input_hashes=input_hashes,
        )
        selection_end_draw_id = draw_ids[-1]
        output_path = args.output.resolve(strict=False)
        if os.path.lexists(output_path):
            raise EvidenceError(f"output already exists; refusing to overwrite: {output_path}")
        if not output_path.parent.is_dir():
            raise EvidenceError(f"output parent directory does not exist: {output_path.parent}")
        if output_path in paths.values():
            raise EvidenceError("output path must differ from all input paths")

        document = _roster_document(
            draw_ids,
            selection_end_draw_id=selection_end_draw_id,
            input_hashes=input_hashes,
            integrity_proof_sha256=input_hashes["integrity-proof"],
            database_sha256=database_sha,
            completeness_sha256=completeness_sha,
            expected_count=expected_count,
        )
        # Keep JSON comparison/serialization inputs in their canonical JSON domain.
        document = cast(JsonObject, json.loads(json.dumps(document, ensure_ascii=False)))
        _write_new_json(output_path, document)
        print(
            f"wrote legal experiment roster: {output_path} "
            f"({expected_count} draw IDs; completeness=caller_attestation)"
        )
        return 0
    except (EvidenceError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())

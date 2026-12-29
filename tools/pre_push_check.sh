#!/usr/bin/env bash
set -u

script_dir=$(cd "$(dirname "$0")" && pwd)
repo_root=$(git -C "$script_dir/.." rev-parse --show-toplevel 2>/dev/null) || {
    printf 'ERROR: cannot locate the Git repository for %s\n' "$script_dir" >&2
    exit 2
}

if ! git -C "$repo_root" rev-parse --verify --quiet 'origin/main^{commit}' >/dev/null; then
    printf 'ERROR: origin/main is unavailable; fetch origin main before running pre-push checks.\n' >&2
    exit 2
fi

set +e
git -C "$repo_root" diff --quiet --no-renames 'origin/main...HEAD' --
total_diff_status=$?
set -e
if (( total_diff_status > 1 )); then
    printf 'ERROR: could not compare the branch with origin/main.\n' >&2
    exit 2
fi

forbidden_tracked_files=()
if git -C "$repo_root" ls-files -z >/dev/null; then
    :
else
    ls_files_status=$?
    printf 'ERROR: could not list tracked files (exit code %d).\n' \
        "$ls_files_status" >&2
    exit 2
fi
while IFS= read -r -d '' tracked_path; do
    base_name=${tracked_path##*/}
    case "$tracked_path" in
        .task-data|.task-data/*)
            forbidden_tracked_files+=("$tracked_path")
            continue
            ;;
    esac
    case "$base_name" in
        progress.md|*-progress.md)
            forbidden_tracked_files+=("$tracked_path")
            ;;
    esac
done < <(git -C "$repo_root" ls-files -z)
if (( ${#forbidden_tracked_files[@]} > 0 )); then
    printf 'ERROR: tracked .task-data/ or progress.md files are forbidden in this repository.\n' >&2
    printf 'Remove them from the Git index without deleting local files:\n' >&2
    for tracked_path in "${forbidden_tracked_files[@]}"; do
        if [[ "$tracked_path" == -* ]]; then
            printf '  git rm --cached -- %q\n' "$tracked_path" >&2
        else
            printf '  git rm --cached %q\n' "$tracked_path" >&2
        fi
    done
    printf 'Pre-push checks failed; push was blocked.\n' >&2
    exit 1
fi

uncommitted_python_changes=false
for diff_scope in staged working-tree; do
    if [[ "$diff_scope" == staged ]]; then
        if git -C "$repo_root" diff --cached --quiet --no-renames HEAD -- '*.py'; then
            :
        else
            uncommitted_diff_status=$?
            if (( uncommitted_diff_status == 1 )); then
                uncommitted_python_changes=true
            else
                printf 'ERROR: could not inspect staged Python changes.\n' >&2
                exit 2
            fi
        fi
    else
        if git -C "$repo_root" diff --quiet --no-renames -- '*.py'; then
            :
        else
            uncommitted_diff_status=$?
            if (( uncommitted_diff_status == 1 )); then
                uncommitted_python_changes=true
            else
                printf 'ERROR: could not inspect unstaged Python changes.\n' >&2
                exit 2
            fi
        fi
    fi
done
if untracked_python_paths=$(git -C "$repo_root" ls-files --others --exclude-standard -- '*.py'); then
    if [[ -n "$untracked_python_paths" ]]; then
        uncommitted_python_changes=true
    fi
else
    untracked_python_status=$?
    printf 'ERROR: could not inspect untracked Python files (exit code %d).\n' \
        "$untracked_python_status" >&2
    exit 2
fi
if [[ "$uncommitted_python_changes" == true ]]; then
    printf 'Reminder: uncommitted .py changes are not part of the push; running full-project Pyright against the worktree.\n' >&2
fi

if (( total_diff_status == 0 )) && [[ "$uncommitted_python_changes" != true ]]; then
    printf 'No committed file changes relative to origin/main.\n'
    printf 'If this is a pure-data task, do not open a PR or push an empty commit.\n'
    printf 'Deliver the task-local _scratch database and verification results to the Owner.\n'
    printf 'The Owner may merge it with: tools/msa_merge.py --source <scratch DB>\n'
    printf 'This local hint does not block empty PRs created by other clients.\n'
    exit 0
fi

git_common_dir=$(git -C "$repo_root" rev-parse --path-format=absolute --git-common-dir) || {
    printf 'ERROR: cannot locate the Git common directory for %s\n' "$repo_root" >&2
    exit 2
}
project_root=${git_common_dir%/*}
project_venv_bin="$project_root/.venv/bin"
msa_venv_bin=${MSA_VENV_BIN:-}

resolve_tool() {
    local tool=$1
    local path_tool

    if [[ -n "$msa_venv_bin" && -x "$msa_venv_bin/$tool" ]]; then
        printf '%s\n' "$msa_venv_bin/$tool"
        return 0
    fi
    if [[ -x "$project_venv_bin/$tool" ]]; then
        printf '%s\n' "$project_venv_bin/$tool"
        return 0
    fi

    path_tool=$(command -v "$tool" 2>/dev/null) || path_tool=
    if [[ -n "$path_tool" && -x "$path_tool" ]]; then
        printf '%s\n' "$path_tool"
        return 0
    fi
    return 1
}

ruff=$(resolve_tool ruff) || ruff=
pyright=$(resolve_tool pyright) || pyright=
python=$(resolve_tool python) || python=

missing_tools=()
[[ -n "$ruff" ]] || missing_tools+=(ruff)
[[ -n "$pyright" ]] || missing_tools+=(pyright)
[[ -n "$python" ]] || missing_tools+=(python)

if (( ${#missing_tools[@]} > 0 )); then
    describe_missing_in_dir() {
        local label=$1
        local directory=$2
        local missing=()
        local tool

        for tool in ruff pyright python; do
            [[ -x "$directory/$tool" ]] || missing+=("$tool")
        done
        printf '  %s (%s): missing executable(s): %s\n' \
            "$label" "$directory" "${missing[*]:-none}"
    }

    path_missing=()
    for tool in ruff pyright python; do
        path_tool=$(command -v "$tool" 2>/dev/null) || path_tool=
        [[ -n "$path_tool" && -x "$path_tool" ]] || path_missing+=("$tool")
    done

    printf 'ERROR: could not find required pre-push tool(s): %s. Tried these locations:\n' \
        "${missing_tools[*]}" >&2
    if [[ -n "$msa_venv_bin" ]]; then
        describe_missing_in_dir 'MSA_VENV_BIN' "$msa_venv_bin" >&2
    else
        printf '  MSA_VENV_BIN (not set): missing executable(s): ruff pyright python\n' >&2
    fi
    describe_missing_in_dir 'Git common directory parent .venv/bin' "$project_venv_bin" >&2
    printf '  PATH (command -v): missing executable(s): %s\n' "${path_missing[*]:-none}" >&2
    exit 2
fi

set +e
git -C "$repo_root" diff --quiet --no-renames --diff-filter=ACM 'origin/main...HEAD' --
diff_status=$?
set -e
if (( diff_status > 1 )); then
    printf 'ERROR: could not compare changed files with origin/main.\n' >&2
    exit 2
fi

changed_files=()
changed_test_files=()
pyright_force_full=false
has_python_changes=false
import_tools_changed=false
changed_paths_file=$(mktemp "${TMPDIR:-/tmp}/msa-pre-push-paths.XXXXXX") || {
    printf 'ERROR: could not create a temporary file for the changed-file list.\n' >&2
    exit 2
}
if git -C "$repo_root" diff --no-renames --name-status -z \
    'origin/main...HEAD' -- >"$changed_paths_file"; then
    :
else
    changed_path_status=$?
    printf 'ERROR: could not list changed files relative to origin/main (exit code %d).\n' \
        "$changed_path_status" >&2
    rm -f -- "$changed_paths_file"
    exit 2
fi
while IFS= read -r -d '' change_status && IFS= read -r -d '' path; do
    case "$path" in
        tools/msa_import_queue.py|tools/msa_merge*.py|tools/msa_backup_retention.py|tools/msa_space_lease.py|tools/msa_scratch_clone_guard.py|tools/msa_main_freshness.py)
            import_tools_changed=true
            ;;
    esac
    if [[ "$change_status" == D ]]; then
        case "$path" in
            *.py|*.pyi) pyright_force_full=true ;;
            pyproject.toml|*/pyproject.toml|pyrightconfig.json|*/pyrightconfig.json)
                pyright_force_full=true
                ;;
        esac
        continue
    fi
    case "$path" in
        *.py)
            has_python_changes=true
            changed_files+=("$path")
            if [[ "$path" == tests/*.py && -f "$repo_root/$path" ]]; then
                changed_test_files+=("$path")
            fi
            ;;
        *.pyi)
            pyright_force_full=true
            ;;
        pyproject.toml|*/pyproject.toml|pyrightconfig.json|*/pyrightconfig.json)
            pyright_force_full=true
            ;;
    esac
done < "$changed_paths_file"
if [[ "$uncommitted_python_changes" == true ]]; then
    pyright_force_full=true
fi
if ! rm -f -- "$changed_paths_file"; then
    printf 'ERROR: could not remove the temporary changed-file list %s.\n' \
        "$changed_paths_file" >&2
    exit 2
fi

if (( ${#changed_test_files[@]} > 0 )); then
    printf 'Checking local-path rules in committed test file(s):\n'
    for path in "${changed_test_files[@]}"; do
        printf '  %s\n' "$path"
    done

    if "$python" - "$repo_root" "${changed_test_files[@]}" <<'PY'
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path


repository = Path(sys.argv[1])
changed_paths = sys.argv[2:]
scanner_path = "tests/architecture/test_tests_have_no_local_paths.py"


def read_committed_blob(path: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), "show", f"HEAD:{path}"],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        print(f"ERROR: could not read committed file {path}: {detail}", file=sys.stderr)
        raise SystemExit(2)
    return result.stdout.decode("utf-8", errors="replace")


try:
    scanner_source = read_committed_blob(scanner_path)
    scanner_globals: dict[str, object] = {
        "__file__": str(repository / scanner_path),
        "__name__": "pre_push_local_path_architecture_scanner",
    }
    exec(compile(scanner_source, str(repository / scanner_path), "exec"), scanner_globals)
    scan_files = scanner_globals["files_with_local_paths"]
    frozen_files = scanner_globals["FROZEN_LOCAL_PATH_FILES"]
except SystemExit:
    raise
except Exception as error:  # report scanner import or execution failures, never a false pass
    print(
        f"ERROR: could not load committed local-path scanner {scanner_path}: "
        f"{type(error).__name__}: {error}",
        file=sys.stderr,
    )
    raise SystemExit(2)


try:
    with tempfile.TemporaryDirectory(prefix="msa-pre-push-local-paths-") as temp_directory:
        scan_root = Path(temp_directory)
        committed_files = []
        for path in changed_paths:
            committed_file = scan_root / path
            committed_file.parent.mkdir(parents=True, exist_ok=True)
            committed_file.write_text(read_committed_blob(path), encoding="utf-8")
            committed_files.append(committed_file)
        found = scan_files(scan_root, committed_files)
        violations = sorted(found - frozen_files)
except Exception as error:
    print(
        f"ERROR: local-path scanner failed: {type(error).__name__}: {error}",
        file=sys.stderr,
    )
    raise SystemExit(2)

if violations:
    print(
        "ERROR: these changed test files reference the laptop home directory; "
        "build paths under tmp_path or pytest.skip when the path is absent: "
        f"{violations}",
        file=sys.stderr,
    )
    raise SystemExit(1)

print(f"Local-path architecture check passed for {len(committed_files)} committed test file(s).")
PY
    then
        :
    else
        local_path_status=$?
        if (( local_path_status == 1 )); then
            exit 1
        fi
        printf 'ERROR: committed local-path architecture check failed with exit code %d.\n' \
            "$local_path_status" >&2
        exit 2
    fi
fi

if (( ${#changed_files[@]} == 0 )) && [[ "$pyright_force_full" != true ]]; then
    printf 'No changed .py files relative to origin/main; skipping Ruff and Pyright.\n'
    exit 0
fi

cd "$repo_root" || exit 2
ruff_status=0
pyright_status=0
if (( ${#changed_files[@]} > 0 )); then
    printf 'Checking %d changed Python file(s) relative to origin/main:\n' "${#changed_files[@]}"
    for path in "${changed_files[@]}"; do
        printf '  %s\n' "$path"
    done
    "$ruff" check --no-cache "${changed_files[@]}" || ruff_status=$?
else
    printf 'No changed .py files relative to origin/main; skipping Ruff.\n'
fi

pyright_files=()
pyright_mode='affected files'
if [[ "$pyright_force_full" != true && "$has_python_changes" == true ]]; then
    analysis_file=$(mktemp "${TMPDIR:-/tmp}/msa-pre-push-analysis.XXXXXX") || {
        printf 'ERROR: could not create a temporary file for the import analysis.\n' >&2
        exit 2
    }
    analysis_paths_file=$(mktemp "${TMPDIR:-/tmp}/msa-pre-push-python-paths.XXXXXX") || {
        printf 'ERROR: could not create a temporary file for Python paths.\n' >&2
        rm -f -- "$analysis_file"
        exit 2
    }
    for path in "${changed_files[@]}"; do
        printf '%s\0' "$path" >> "$analysis_paths_file"
    done
    if "$python" "$repo_root/tools/msa_import_dependents.py" \
        --repo-root "$repo_root" --changed-paths-file "$analysis_paths_file" \
        --cache-dir "$project_root/.task-data/_scratch/import-dependents-cache" >"$analysis_file"; then
        while IFS= read -r path; do pyright_files+=("$path"); done < "$analysis_file"
        if (( ${#pyright_files[@]} > 400 )); then
            if "$python" "$repo_root/tools/msa_import_dependents.py" \
                --repo-root "$repo_root" --changed-paths-file "$analysis_paths_file" \
                --cache-dir "$project_root/.task-data/_scratch/import-dependents-cache" \
                --direct-only >"$analysis_file"; then
                pyright_files=()
                while IFS= read -r path; do pyright_files+=("$path"); done < "$analysis_file"
                printf 'Affected range exceeds 400 files; checking changed files and direct importers only.\n'
                printf '其餘由 CI 的全專案檢查負責。\n'
            else
                pyright_force_full=true
            fi
        fi
    else
        analysis_status=$?
        printf 'WARNING: import-dependency analysis failed (exit code %d); falling back to full-project Pyright.\n' \
            "$analysis_status" >&2
        pyright_force_full=true
    fi
    if ! rm -f -- "$analysis_file"; then
        printf 'ERROR: could not remove the temporary analysis file %s.\n' "$analysis_file" >&2
        exit 2
    fi
    if ! rm -f -- "$analysis_paths_file"; then
        printf 'ERROR: could not remove the temporary Python path list %s.\n' "$analysis_paths_file" >&2
        exit 2
    fi
fi

if [[ "$pyright_force_full" == true ]]; then
    pyright_mode='full project'
    pyright_args=(--pythonpath "$python")
    pyright_file_count=$(git -C "$repo_root" ls-files -z -- '*.py' '*.pyi' | "$python" -c 'import sys; print(len([p for p in sys.stdin.buffer.read().split(b"\0") if p]))')
else
    pyright_mode='affected files'
    pyright_args=(--pythonpath "$python" "${pyright_files[@]}")
    pyright_file_count=${#pyright_files[@]}
fi
printf 'Pyright mode: %s.\n' "$pyright_mode"
printf 'Pyright files: %s.\n' "$pyright_file_count"
pyright_lock_dir="$git_common_dir/msa-pyright-slots"
if "$python" - "$pyright_lock_dir" "$pyright" "${pyright_args[@]}" <<'PY'
from __future__ import annotations

import fcntl
import os
import resource
import subprocess
import sys
import time
from pathlib import Path

lock_directory = Path(sys.argv[1])
command = sys.argv[2:]
lock_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
slots = [open(lock_directory / f"slot-{index}.lock", "a+b") for index in (1, 2)]
waiting = False
while True:
    for slot in slots:
        try:
            fcntl.flock(slot.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            started_wall = time.perf_counter()
            started_cpu = resource.getrusage(resource.RUSAGE_CHILDREN)
            result = subprocess.run(command, check=False)
            ended_cpu = resource.getrusage(resource.RUSAGE_CHILDREN)
            cpu_seconds = (ended_cpu.ru_utime + ended_cpu.ru_stime) - (
                started_cpu.ru_utime + started_cpu.ru_stime
            )
            elapsed = time.perf_counter() - started_wall
            print(f"Pyright completed in {elapsed:.2f} seconds (CPU {cpu_seconds:.2f} seconds).")
            raise SystemExit(result.returncode)
        except BlockingIOError:
            continue
    if not waiting:
        print("Waiting for an available Pyright slot (maximum 2 concurrent checks).", flush=True)
        waiting = True
    time.sleep(1)
PY
then
    pyright_status=0
else
    pyright_status=$?
fi

if (( ruff_status == 0 && pyright_status == 0 )); then
    printf 'Pre-push checks passed: Ruff and Pyright reported 0 errors.\n'
    if [[ "$import_tools_changed" == true ]]; then
        rehearsal_tool="$repo_root/tools/msa_import_rehearsal.py"
        if [[ ! -f "$rehearsal_tool" ]]; then
            printf 'ERROR: import tool(s) changed, but %s is missing.\n' "$rehearsal_tool" >&2
            printf 'Pre-push checks failed; push was blocked.\n' >&2
            exit 1
        fi
        printf 'Import tool(s) changed relative to origin/main; running happy-path rehearsal...\n'
        if ! "$python" -B "$rehearsal_tool" --commit HEAD --scenario happy-path; then
            printf 'Import queue rehearsal failed; push was blocked.\n' >&2
            exit 1
        fi
    fi
    exit 0
fi

if (( ruff_status != 0 )); then
    printf 'Ruff failed with exit code %d.\n' "$ruff_status" >&2
fi
if (( pyright_status != 0 )); then
    printf 'Pyright failed with exit code %d.\n' "$pyright_status" >&2
fi
printf 'Pre-push checks failed; push was blocked.\n' >&2
exit 1

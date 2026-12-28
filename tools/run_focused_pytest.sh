#!/usr/bin/env bash

set -u

readonly DEFAULT_PYTHON=/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python
PYTHON=${MSA_PYTHON_EXECUTABLE:-$DEFAULT_PYTHON}

usage() {
    printf 'Usage: %s [pytest-options] <pytest-target> [<pytest-target> ...]\n' "$0" >&2
    printf 'Allowed pytest options: -x, -q, -qq, -v, -vv, -k <condition>, -m <condition>\n' >&2
}

if [ "$#" -eq 0 ]; then
    usage
    exit 64
fi

case "$PYTHON" in
    /*) ;;
    *)
        printf 'error: MSA_PYTHON_EXECUTABLE must be an absolute interpreter path: %s\n' \
            "$PYTHON" >&2
        exit 64
        ;;
esac

if [ ! -x "$PYTHON" ]; then
    printf 'error: required Python 3.13 interpreter is unavailable: %s\n' "$PYTHON" >&2
    exit 70
fi

has_target=0
expect_condition=0
pending_condition_option=
for argument in "$@"; do
    if [ "$expect_condition" -eq 1 ]; then
        expect_condition=0
        pending_condition_option=
        continue
    fi

    case "$argument" in
        -x|-q|-qq|-v|-vv)
            ;;
        -k|-m)
            expect_condition=1
            pending_condition_option=$argument
            ;;
        -*)
            printf 'error: pytest options are not accepted: %s; allowed options: -x, -q, -qq, -v, -vv, -k <condition>, -m <condition>\n' \
                "$argument" >&2
            usage
            exit 64
            ;;
        *)
            has_target=1
            ;;
    esac
done

if [ "$expect_condition" -eq 1 ]; then
    printf 'error: pytest option %s requires a condition value\n' \
        "$pending_condition_option" >&2
    usage
    exit 64
fi

if [ "$has_target" -eq 0 ]; then
    usage
    exit 64
fi

if [ -n "${PYTEST_ADDOPTS:-}" ]; then
    printf 'error: PYTEST_ADDOPTS is not accepted; pass focused targets without pytest flags\n' >&2
    exit 64
fi

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) || exit 70
repo_root=$(CDPATH= cd -- "$script_dir/.." && pwd -P) || exit 70

if [ "${MSA_PYTEST_EXPECTED_ROOT+x}" = x ]; then
    if [ -z "$MSA_PYTEST_EXPECTED_ROOT" ]; then
        printf 'error: MSA_PYTEST_EXPECTED_ROOT must name an existing absolute repository path\n' >&2
        exit 73
    fi
    case "$MSA_PYTEST_EXPECTED_ROOT" in
        /*) ;;
        *)
            printf 'error: MSA_PYTEST_EXPECTED_ROOT must be an absolute path: %s\n' \
                "$MSA_PYTEST_EXPECTED_ROOT" >&2
            exit 73
            ;;
    esac
    if ! expected_root_real=$(CDPATH= cd -- "$MSA_PYTEST_EXPECTED_ROOT" 2>/dev/null && pwd -P); then
        printf 'error: MSA_PYTEST_EXPECTED_ROOT is not an accessible directory: %s\n' \
            "$MSA_PYTEST_EXPECTED_ROOT" >&2
        exit 73
    fi
    if [ "$expected_root_real" != "$repo_root" ]; then
        printf 'error: focused pytest repository root mismatch; expected %s, actual %s\n' \
            "$expected_root_real" "$repo_root" >&2
        exit 73
    fi
fi

printf 'MSA_PYTEST_REPO_ROOT=%s\n' "$repo_root"
unset MSA_PYTEST_EXPECTED_ROOT

tmp_parent=${TMPDIR:-/tmp}
if ! tmp_parent_real=$(CDPATH= cd -- "$tmp_parent" 2>/dev/null && pwd -P); then
    printf 'error: TMPDIR must name an existing directory: %s\n' "$tmp_parent" >&2
    exit 73
fi

case "$tmp_parent_real" in
    "$repo_root"|"$repo_root"/*)
        printf 'error: TMPDIR must resolve outside the repository: %s\n' "$tmp_parent_real" >&2
        exit 73
        ;;
esac

case "$tmp_parent_real" in
    */.task-data|*/.task-data/*)
        printf 'error: TMPDIR must not resolve into a .task-data path: %s\n' "$tmp_parent_real" >&2
        exit 73
        ;;
esac

check_worktree_tmp_boundary() {
    local worktree_path=$1
    local worktree_prunable=$2
    local worktree_real

    case "$worktree_path" in
        /*) ;;
        *)
            printf 'error: Git returned a non-absolute worktree path: %s\n' "$worktree_path" >&2
            return 73
            ;;
    esac

    if [ ! -d "$worktree_path" ]; then
        if [ "$worktree_prunable" -eq 1 ]; then
            return 0
        fi
        printf 'error: registered worktree path is unavailable: %s\n' "$worktree_path" >&2
        return 73
    fi

    if ! worktree_real=$(CDPATH= cd -- "$worktree_path" 2>/dev/null && pwd -P); then
        printf 'error: could not resolve registered worktree path: %s\n' "$worktree_path" >&2
        return 73
    fi

    case "$tmp_parent_real" in
        "$worktree_real"|"$worktree_real"/*)
            printf 'error: TMPDIR must resolve outside every registered worktree: %s\n' "$worktree_real" >&2
            return 73
            ;;
    esac
}

set -o pipefail
if ! git -C "$repo_root" worktree list --porcelain -z 2>/dev/null |
    {
        worktree_path=
        worktree_prunable=0
        worktree_count=0

        while IFS= read -r -d '' field; do
            case "$field" in
                'worktree '*)
                    if [ -n "$worktree_path" ]; then
                        printf 'error: malformed Git worktree listing\n' >&2
                        exit 73
                    fi
                    worktree_path=${field#worktree }
                    worktree_prunable=0
                    ;;
                'prunable '*)
                    if [ -z "$worktree_path" ]; then
                        printf 'error: malformed Git worktree listing\n' >&2
                        exit 73
                    fi
                    worktree_prunable=1
                    ;;
                '')
                    if [ -n "$worktree_path" ]; then
                        check_worktree_tmp_boundary "$worktree_path" "$worktree_prunable" || exit $?
                        worktree_path=
                        worktree_prunable=0
                        worktree_count=$((worktree_count + 1))
                    fi
                    ;;
            esac
        done

        if [ -n "${field:-}" ]; then
            printf 'error: Git returned an incomplete NUL-delimited worktree record\n' >&2
            exit 73
        fi

        if [ -n "$worktree_path" ]; then
            check_worktree_tmp_boundary "$worktree_path" "$worktree_prunable" || exit $?
            worktree_count=$((worktree_count + 1))
        fi

        if [ "$worktree_count" -eq 0 ]; then
            printf 'error: Git returned no registered worktree paths\n' >&2
            exit 73
        fi
    }
then
    printf 'error: could not safely verify registered worktree paths\n' >&2
    exit 73
fi

system_temp_roots=()
append_system_temp_root() {
    local candidate=$1
    local candidate_real

    if ! candidate_real=$(CDPATH= cd -- "$candidate" 2>/dev/null && pwd -P); then
        printf 'error: could not resolve operating-system temp root: %s\n' "$candidate" >&2
        return 73
    fi
    system_temp_roots[${#system_temp_roots[@]}]=$candidate_real
}

if ! operating_system=$(uname -s 2>/dev/null); then
    printf 'error: could not identify operating system for temp-root validation\n' >&2
    exit 73
fi

case "$operating_system" in
    Darwin)
        if ! darwin_temp_root=$(getconf DARWIN_USER_TEMP_DIR 2>/dev/null) ||
            [ -z "$darwin_temp_root" ] || [ ! -d "$darwin_temp_root" ]; then
            printf 'error: could not identify Darwin system temp root\n' >&2
            exit 73
        fi
        append_system_temp_root "$darwin_temp_root" || exit $?
        if [ ! -d /tmp ]; then
            printf 'error: Darwin system temp root /tmp is unavailable\n' >&2
            exit 73
        fi
        append_system_temp_root /tmp || exit $?
        ;;
    Linux)
        if [ ! -d /tmp ]; then
            printf 'error: Linux system temp root /tmp is unavailable\n' >&2
            exit 73
        fi
        append_system_temp_root /tmp || exit $?
        if [ -d /var/tmp ]; then
            append_system_temp_root /var/tmp || exit $?
        fi
        ;;
    *)
        printf 'error: unsupported operating system for temp-root validation: %s\n' \
            "$operating_system" >&2
        exit 73
        ;;
esac

tmp_parent_is_system_temp=0
for system_temp_root in "${system_temp_roots[@]}"; do
    case "$tmp_parent_real" in
        "$system_temp_root"|"$system_temp_root"/*)
            tmp_parent_is_system_temp=1
            break
            ;;
    esac
done

if [ "$tmp_parent_is_system_temp" -ne 1 ]; then
    printf 'error: TMPDIR must resolve beneath an operating-system temp root: %s\n' \
        "$tmp_parent_real" >&2
    exit 73
fi

if ! "$PYTHON" -B -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 13) else 70)'; then
    printf 'error: required Python 3.13 interpreter is unavailable: %s\n' "$PYTHON" >&2
    exit 70
fi

cleanup_rc=0
"$PYTHON" -B - "$tmp_parent_real" "$script_dir" <<'PY' || cleanup_rc=$?
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[2])
try:
    from msa_pytest_temp_cleanup import cleanup_temp_folders

    cleanup_temp_folders(Path(sys.argv[1]), budget_seconds=4.5)
except Exception as exc:
    print(
        f"WARNING: focused-pytest temp cleanup failed; continuing with tests: {exc}",
        file=sys.stderr,
    )
PY
if [ "$cleanup_rc" -ne 0 ]; then
    printf 'warning: pytest temp cleanup failed; continuing with the test run\n' >&2
fi

pytest_basetemp=$(mktemp -d "$tmp_parent_real/msa-pytest.XXXXXX") || exit 70

printf 'MSA_PYTEST_BASETEMP=%s\n' "$pytest_basetemp"
export MSA_PYTEST_CREATED_BASETEMP="$pytest_basetemp"

cd -- "$repo_root" || exit 70
export PYTHONPATH="$repo_root/src"
export PYTHONDONTWRITEBYTECODE=1

exec "$PYTHON" -B tools/run_focused_pytest_dispatch.py "$pytest_basetemp" "$tmp_parent_real" "$@"

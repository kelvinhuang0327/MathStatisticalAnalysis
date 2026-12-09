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

ruff=/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/ruff
pyright=/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/pyright
python=/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.venv/bin/python

set +e
git -C "$repo_root" diff --quiet --no-renames --diff-filter=ACM 'origin/main...HEAD' -- '*.py'
diff_status=$?
set -e
if (( diff_status > 1 )); then
    printf 'ERROR: could not compare changed Python files with origin/main.\n' >&2
    exit 2
fi
if (( diff_status == 0 )); then
    printf 'No changed .py files relative to origin/main; skipping Ruff and Pyright.\n'
    exit 0
fi

changed_files=()
while IFS= read -r -d '' path; do
    case "$path" in
        *.py) changed_files+=("$path") ;;
    esac
done < <(git -C "$repo_root" diff --no-renames --name-only --diff-filter=ACM -z 'origin/main...HEAD' -- '*.py')

if (( ${#changed_files[@]} == 0 )); then
    printf 'ERROR: Git reported changed Python files but no paths could be read.\n' >&2
    exit 2
fi

cd "$repo_root" || exit 2
printf 'Checking %d changed Python file(s) relative to origin/main:\n' "${#changed_files[@]}"
for path in "${changed_files[@]}"; do
    printf '  %s\n' "$path"
done

ruff_status=0
pyright_status=0
"$ruff" check --no-cache "${changed_files[@]}" || ruff_status=$?
"$pyright" --pythonpath "$python" "${changed_files[@]}" || pyright_status=$?

if (( ruff_status == 0 && pyright_status == 0 )); then
    printf 'Pre-push checks passed: Ruff and Pyright reported 0 errors.\n'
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

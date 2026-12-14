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
if (( total_diff_status == 0 )); then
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
full_project_pyright=false
while IFS= read -r -d '' path; do
    case "$path" in
        *.py)
            changed_files+=("$path")
            case "$path" in
                src/*|tests/*) full_project_pyright=true ;;
            esac
            ;;
        pyproject.toml|*/pyproject.toml|pyrightconfig.json|*/pyrightconfig.json)
            full_project_pyright=true
            ;;
    esac
done < <(git -C "$repo_root" diff --no-renames --name-only --diff-filter=ACM -z 'origin/main...HEAD')

if (( ${#changed_files[@]} == 0 )) && [[ "$full_project_pyright" != true ]]; then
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

if [[ "$full_project_pyright" == true ]]; then
    printf 'Pyright mode: full project.\n'
    pyright_args=(--pythonpath "$python")
else
    printf 'Pyright mode: changed files only.\n'
    pyright_args=(--pythonpath "$python" "${changed_files[@]}")
fi
pyright_start=$SECONDS
"$pyright" "${pyright_args[@]}" || pyright_status=$?
pyright_elapsed=$((SECONDS - pyright_start))
printf 'Pyright completed in %d seconds.\n' "$pyright_elapsed"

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

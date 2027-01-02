#!/usr/bin/env bash
# Run only tests marked ``online``. They use the caller's environment (including
# variables such as PIP_FIND_LINKS) and the real network, so they are opt-in and
# must name the real services they connect to. Use only with human approval;
# dependency installation is a separate step.
#
# KOMPANY_TEST_ONLINE=1 is the explicit online switch; conftest reads it only
# for this entry point, and the offline launcher never passes it.
set -euo pipefail

die() { printf 'run-online-tests: %s\n' "$*" >&2; exit 97; }

script_path=${BASH_SOURCE[0]}
case "$script_path" in
  /*) ;;
  *) script_path="$(pwd)/$script_path" ;;
esac
script_dir=${script_path%/*}
kompany_dir=$(cd -- "$script_dir/.." && pwd)

if [ -x "$kompany_dir/.venv/bin/python" ]; then
  python="$kompany_dir/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  python=$(command -v python3)
elif command -v python >/dev/null 2>&1; then
  python=$(command -v python)
else
  die "no Python interpreter found"
fi

user_marker=""
filtered_args=()
expect_marker=0
for arg in "$@"; do
  if [ "$expect_marker" = 1 ]; then
    user_marker=$arg
    expect_marker=0
    continue
  fi
  case "$arg" in
    -m) expect_marker=1 ;;
    -m*) user_marker=${arg#-m} ;;
    *) filtered_args+=("$arg") ;;
  esac
done
[ "$expect_marker" = 0 ] || die "-m needs a marker expression"
if [ -n "$user_marker" ]; then
  marker="($user_marker) and online"
else
  marker="online"
fi

cd "$kompany_dir"
export KOMPANY_TEST_ONLINE=1
rc=0
"$python" -m pytest -p no:xdist -p no:cacheprovider -m "$marker" "${filtered_args[@]}" || rc=$?
if [ "$rc" = 5 ]; then
  printf 'run-online-tests: no online tests matched the selection\n' >&2
fi
exit "$rc"

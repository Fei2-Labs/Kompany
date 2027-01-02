#!/usr/bin/env bash
# Run only tests marked ``online``. They use the current environment and the
# network, so they are opt-in and must name the real services they connect to.
# Use only with human approval; dependency installation is a separate step.
set -euo pipefail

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
  printf 'run-online-tests: no Python interpreter found\n' >&2
  exit 97
fi

cd "$kompany_dir"
export KOMPANY_TEST_ONLINE=1
exec "$python" -m pytest -p no:xdist -p no:cacheprovider -m online "$@"

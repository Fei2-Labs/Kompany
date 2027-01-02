#!/usr/bin/env bash
# Run the test suite with no network, a temporary HOME, a clean allowlisted
# environment, fake agent CLIs and a read-only source tree.
#
#   scripts/run-tests.sh [pytest arguments...]
#
# The network is an independent namespace with only loopback, so host services
# and the outside world are unreachable from the test process and its children.
# The script fails closed when isolation cannot be set up or checked.
set -euo pipefail
umask 022

die() { printf 'run-tests: %s\n' "$*" >&2; exit 97; }

script_path=${BASH_SOURCE[0]}
case "$script_path" in
  /*) ;;
  *) script_path="$(pwd)/$script_path" ;;
esac
script_dir=${script_path%/*}
kompany_dir=$(cd -- "$script_dir/.." && pwd)
repo_dir=$(cd -- "$kompany_dir/.." && pwd)

# An outer sandbox can provide the network namespace and hidden host; detect it
# with the generic marker its launcher sets. Otherwise bubblewrap is required.
reuse_outer=0
if [ "${OFFLINE_TEST:-}" = "1" ]; then
  reuse_outer=1
else
  command -v bwrap >/dev/null 2>&1 || die "bubblewrap (bwrap) is required for isolated tests; install bubblewrap and run again"
fi

if [ -x "$kompany_dir/.venv/bin/python" ]; then
  python="$kompany_dir/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  python=$(command -v python3)
elif command -v python >/dev/null 2>&1; then
  python=$(command -v python)
else
  die "no Python interpreter found; install the project dependencies first"
fi

real_home=$(getent passwd "$(id -u)" | cut -d: -f6 || true)
[ -n "$real_home" ] || real_home="${HOME:-/home}"
user_name=$(id -un)

scratch=$(mktemp -d "${TMPDIR:-/tmp}/kompany-test.XXXXXX")
listener_pid=""
port_file=""
home_marker=""
tmp_marker=""
created_home_marker=0
created_tmp_marker=0

cleanup() {
  if [ -n "$listener_pid" ]; then kill "$listener_pid" 2>/dev/null || true; fi
  if [ -n "$port_file" ]; then rm -f "$port_file"; fi
  if [ "$created_home_marker" = 1 ] && [ -n "$home_marker" ]; then rm -f "$home_marker"; fi
  if [ "$created_tmp_marker" = 1 ] && [ -n "$tmp_marker" ]; then rm -f "$tmp_marker"; fi
  if [ -n "$scratch" ]; then rm -rf "$scratch"; fi
}
trap cleanup EXIT

mkdir -p "$scratch/home" "$scratch/fake-bin"

for name in claude codex opencode gh; do
  cat > "$scratch/fake-bin/$name" <<EOF
#!/bin/sh
# Fake agent CLI for offline tests: never reads a real login or reaches out.
printf '%s\n' "fake $name: offline tests do not run the real $name CLI" >&2
exit 1
EOF
  chmod +x "$scratch/fake-bin/$name"
done

if [ "$reuse_outer" = 0 ]; then
  in_tmpdir=/tmp
  in_home=/tmp/home
  in_fake_bin=/tmp/fake-bin
  in_self_check=/tmp/self-check.sh
  sandbox_layer=wrapped

  # A temporary port on the real host, to prove an independent network namespace.
  port_file=$(mktemp /tmp/kompany-test-port.XXXXXX)
  "$python" -c '
import socket, time
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", 0))
s.listen(4)
print(s.getsockname()[1], flush=True)
while True:
    time.sleep(3600)
' > "$port_file" 2>/dev/null &
  listener_pid=$!
  i=0
  while [ ! -s "$port_file" ] && [ "$i" -lt 200 ]; do sleep 0.05; i=$((i + 1)); done
  if [ -s "$port_file" ]; then read -r host_port < "$port_file" || true; fi
  [ -n "${host_port:-}" ] || die "could not open a temporary port on the host"

  # Markers in the real home and /tmp, to prove both host paths are hidden.
  home_marker=$(mktemp "${real_home%/}/.kompany-test-home-marker.XXXXXX" 2>/dev/null || true)
  [ -n "$home_marker" ] || die "could not create a marker in the real home: $real_home"
  created_home_marker=1
  tmp_marker=$(mktemp /tmp/.kompany-test-tmp-marker.XXXXXX 2>/dev/null || true)
  [ -n "$tmp_marker" ] || die "could not create a marker in the host /tmp"
  created_tmp_marker=1
else
  in_tmpdir=$scratch
  in_home=$scratch/home
  in_fake_bin=$scratch/fake-bin
  in_self_check=$scratch/self-check.sh
  sandbox_layer=reused
  host_port="${KOMPANY_TEST_HOST_PORT:-}"
  [ -n "$host_port" ] || die "outer sandbox must supply KOMPANY_TEST_HOST_PORT"
  home_marker="${KOMPANY_TEST_HOST_HOME_MARKER:-}"
  [ -n "$home_marker" ] || die "outer sandbox must supply KOMPANY_TEST_HOST_HOME_MARKER"
  tmp_marker="${KOMPANY_TEST_HOST_TMP_MARKER:-}"
fi

cat > "$scratch/self-check.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
repo_dir=${1:?}
kompany_dir=${2:?}
real_home=${3:?}
die() { printf 'isolation self-check: %s\n' "$*" >&2; exit 97; }

shopt -s nullglob
interfaces=()
mapfile -t dev_lines < /proc/net/dev
for line in "${dev_lines[@]:2}"; do
  name=${line%%:*}
  name=${name// /}
  [ -n "$name" ] && interfaces+=("$name")
done
if [ "${#interfaces[@]}" -ne 1 ] || [ "${interfaces[0]}" != "lo" ]; then
  die "network namespace must have only loopback, saw: ${interfaces[*]:-none}"
fi
mapfile -t routes < /proc/net/route
if [ "${#routes[@]}" -gt 1 ]; then
  die "external route present in the network namespace"
fi
run_entries=(/run/*)
if [ "${#run_entries[@]}" -ne 0 ] || [ -S /run/docker.sock ]; then
  die "/run is not hidden: ${run_entries[*]:-docker.sock}"
fi
if [ ! -d "$repo_dir" ] || [ ! -d "$kompany_dir" ]; then
  die "source tree is not visible: $repo_dir"
fi
if [ -w "$repo_dir" ] || [ -w "$kompany_dir" ]; then
  die "source tree is writable: $repo_dir"
fi
case "${HOME:?}" in
  "${TMPDIR:?}"/*) ;;
  *) die "HOME is not a temporary directory under TMPDIR: ${HOME:-unset}" ;;
esac
[ -d "$HOME" ] || die "HOME directory is missing"
[ -d "$TMPDIR" ] || die "TMPDIR directory is missing"

home_marker=${KOMPANY_TEST_HOST_HOME_MARKER:?}
[ -d "$real_home" ] || die "real home path is missing: $real_home"
[ ! -e "$home_marker" ] || die "real HOME marker is visible: $home_marker"
for hidden in .kompany .claude .codex .config/gh; do
  [ ! -e "$real_home/$hidden" ] || die "real home path is visible: $hidden"
done

tmp_marker=${KOMPANY_TEST_HOST_TMP_MARKER:-}
if [ -n "$tmp_marker" ]; then
  [ ! -e "$tmp_marker" ] || die "host /tmp marker is visible: $tmp_marker"
else
  shopt -s dotglob
  tmp_entries=(/tmp/*)
  if [ "${#tmp_entries[@]}" -ne 1 ] || [ "${tmp_entries[0]}" != "$TMPDIR" ]; then
    die "/tmp is not hidden: ${tmp_entries[*]:-empty}"
  fi
fi

for name in claude codex opencode gh; do
  [ -x "$KOMPANY_TEST_FAKE_BIN/$name" ] || die "missing fake command: $name"
  [ "$(command -v "$name" || true)" = "$KOMPANY_TEST_FAKE_BIN/$name" ] || die "fake command is not first on PATH: $name"
done
EOF
chmod +x "$scratch/self-check.sh"

python_bin=${python%/*}
[ -n "$python_bin" ] || python_bin=/usr/bin
clean_path="$in_fake_bin:$python_bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

env_pairs=(
  "PATH=$clean_path"
  "HOME=$in_home"
  "TMPDIR=$in_tmpdir"
  "TMP=$in_tmpdir"
  "TEMP=$in_tmpdir"
  "LANG=C.UTF-8"
  "LC_ALL=C.UTF-8"
  "TZ=UTC"
  "TERM=dumb"
  "NO_COLOR=1"
  "USER=$user_name"
  "PYTHONDONTWRITEBYTECODE=1"
  "PYTHONNOUSERSITE=1"
  "PYTHONUNBUFFERED=1"
  "KOMPANY_TEST_ISOLATED=1"
  "KOMPANY_TEST_SANDBOX=$sandbox_layer"
  "KOMPANY_TEST_FAKE_BIN=$in_fake_bin"
)
if [ -n "${host_port:-}" ]; then
  env_pairs+=("KOMPANY_TEST_HOST_PORT=$host_port")
fi
if [ -n "${home_marker:-}" ]; then
  env_pairs+=("KOMPANY_TEST_HOST_HOME_MARKER=$home_marker")
fi
if [ -n "${tmp_marker:-}" ]; then
  env_pairs+=("KOMPANY_TEST_HOST_TMP_MARKER=$tmp_marker")
fi

# Keep the offline selection explicit even when the caller passes -m.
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
  marker="($user_marker) and (not online)"
else
  marker="not online"
fi

rc=0
if [ "$reuse_outer" = 1 ]; then
  cd "$kompany_dir"
  env -i "${env_pairs[@]}" /bin/bash "$in_self_check" "$repo_dir" "$kompany_dir" "$real_home" \
    || { rc=$?; exit "$rc"; }
  env -i "${env_pairs[@]}" "$python" -m pytest \
    -p no:xdist -p no:cacheprovider -m "$marker" "${filtered_args[@]}" || rc=$?
  exit "$rc"
fi

# The git metadata of a linked worktree lives in the main clone; keep it
# readable while the rest of the real home stays hidden.
git_common=""
if command -v git >/dev/null 2>&1; then
  git_common=$(git -C "$repo_dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
fi
case "$git_common" in
  "$repo_dir"|"$repo_dir"/*) git_common="" ;;
esac

args=(
  --ro-bind / /
  --dev /dev
  --proc /proc
  --tmpfs /run
  --tmpfs /home
)
if [ "$real_home" != "/" ] && [ "$real_home" != "/home" ]; then
  args+=(--tmpfs "$real_home")
fi
args+=(
  --bind "$scratch" /tmp
  --ro-bind "$repo_dir" "$repo_dir"
)
if [ -n "$git_common" ]; then
  args+=(--ro-bind "$git_common" "$git_common")
fi
for tool in .local/share/uv .local/bin .nvm .local/share/pnpm .local/share/fnm .bun .volta .cargo/bin .rustup; do
  if [ -d "$real_home/$tool" ]; then
    args+=(--ro-bind "$real_home/$tool" "$real_home/$tool")
  fi
done
args+=(--unshare-net --unshare-pid --unshare-ipc --die-with-parent --clearenv)
for pair in "${env_pairs[@]}"; do
  args+=(--setenv "${pair%%=*}" "${pair#*=}")
done
args+=(
  --chdir "$kompany_dir"
  /bin/bash -c 'set -e; /bin/bash "$1" "$2" "$3" "$4"; shift 4; exec "$@"' \
  sh "$in_self_check" "$repo_dir" "$kompany_dir" "$real_home" "$python" \
  -m pytest -p no:xdist -p no:cacheprovider -m "$marker" "${filtered_args[@]}"
)

bwrap "${args[@]}" || rc=$?
exit "$rc"

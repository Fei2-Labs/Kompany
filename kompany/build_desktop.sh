#!/usr/bin/env bash
# End-to-end Kompany desktop build.
#
# Pipeline:
#   1. Run build_sidecar.sh → produces dist/kompany-server-<triple>/
#   2. Copy that into tauri/src-tauri/binaries/ so Tauri picks it up as
#      an external binary at bundle time.
#   3. Run `cargo tauri build` from the tauri/ directory; the resulting
#      installers land in tauri/src-tauri/target/release/bundle/.
#
# Prereqs:
#   * Rust toolchain + tauri-cli: `cargo install tauri-cli --version "^2.0"`
#   * Python venv with `pip install ../agent-core` then
#     `pip install '.[api,desktop]'` (PyInstaller, etc.) — kompany depends on
#     fei2-agent-core, which build_sidecar.sh bundles from that venv
#   * On macOS: Xcode command-line tools
#   * On Linux: see docs/context/distribution.md for the apt-get list
#   * On Windows: WebView2 runtime ships with Win11; install on Win10
#
# This script does NOT do code-signing or notarization — that's a v2
# release-engineering task. Outputs are unsigned and require the user
# to bypass Gatekeeper / SmartScreen on first launch.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# ---------------------------------------------------------------------
# Stage 0 — operations board SPA.
#
# The React/Vite board (kompany-core/board-ui) builds into
# src/kompany/board_ui/dist/, which the sidecar's `--collect-all kompany`
# step then bundles. It MUST run before Stage 1 so the assets are on disk.
# ---------------------------------------------------------------------
BOARD_UI_DIR="${REPO_ROOT}/board-ui"
if [[ -d "${BOARD_UI_DIR}" ]]; then
  if command -v npm >/dev/null 2>&1; then
    echo "==> [0/3] Building operations board (board-ui)..."
    npm --prefix "${BOARD_UI_DIR}" ci
    npm --prefix "${BOARD_UI_DIR}" run build
  else
    echo "error: npm not found but board-ui/ exists — install Node 24+ to build the board." >&2
    exit 2
  fi
else
  echo "==> [0/3] No board-ui/ dir; skipping board build."
fi

# ---------------------------------------------------------------------
# Stage 1 — sidecar bundle.
# ---------------------------------------------------------------------
echo "==> [1/3] Building Python sidecar..."
"${SCRIPT_DIR}/build_sidecar.sh"

# ---------------------------------------------------------------------
# Stage 2 — copy sidecar into Tauri's external-binary slot.
# ---------------------------------------------------------------------
if command -v rustc >/dev/null 2>&1; then
  TRIPLE="$(rustc -vV | awk '/^host: /{print $2}')"
else
  TRIPLE="${KOMPANY_TARGET_TRIPLE:-}"
fi
if [[ -z "${TRIPLE}" ]]; then
  echo "error: cannot determine target triple (install rustc or set KOMPANY_TARGET_TRIPLE)" >&2
  exit 2
fi

SIDECAR_DIR="${SCRIPT_DIR}/dist/kompany-server-${TRIPLE}"
TARGET_BIN_DIR="${REPO_ROOT}/tauri/src-tauri/binaries"

if [[ ! -d "${SIDECAR_DIR}" ]]; then
  echo "error: expected sidecar bundle at ${SIDECAR_DIR}" >&2
  exit 2
fi

echo "==> [2/3] Staging sidecar at ${TARGET_BIN_DIR}/..."
mkdir -p "${TARGET_BIN_DIR}"
# Wipe stale copies so an old build can't poison the bundle.
rm -rf "${TARGET_BIN_DIR}/kompany-server-${TRIPLE}"
cp -R "${SIDECAR_DIR}" "${TARGET_BIN_DIR}/kompany-server-${TRIPLE}"

# Tauri's externalBin discovery looks for `<name>-<triple>` next to
# `<name>`. PyInstaller --onedir gives us a directory; we symlink the
# inner executable up under the triple-suffixed name so Tauri's bundle
# step can find it.
SIDECAR_EXE="${TARGET_BIN_DIR}/kompany-server-${TRIPLE}/kompany-server-${TRIPLE}"
if [[ "${TRIPLE}" == *"windows"* ]]; then
  SIDECAR_EXE="${SIDECAR_EXE}.exe"
fi
if [[ -f "${SIDECAR_EXE}" ]]; then
  ln -sf "${SIDECAR_EXE}" "${TARGET_BIN_DIR}/kompany-server-${TRIPLE}.bin"
fi

# ---------------------------------------------------------------------
# Stage 3 — cargo tauri build.
# ---------------------------------------------------------------------
echo "==> [3/3] Running cargo tauri build..."
cd "${REPO_ROOT}/tauri/src-tauri"

# Cargo bakes ABSOLUTE paths into target/ (e.g. tauri's generated plugin
# permission files). If the repo was moved/renamed since the last build —
# such as the 2026-06 restructure that nested the repo under kompany-core —
# the stale cache points at the old path and `cargo tauri build` fails with
# "failed to read ... permissions/.../*.toml: No such file or directory".
# Guard: clean target/ only when the build path changed (not every build).
PATH_SENTINEL="target/.kompany-build-path"
CURRENT_PATH="$(pwd -P)"
if [ -f "${PATH_SENTINEL}" ] && [ "$(cat "${PATH_SENTINEL}" 2>/dev/null)" != "${CURRENT_PATH}" ]; then
  echo "    build path changed since last build — cargo clean (stale absolute-path cache)"
  cargo clean
fi

# On macOS, Tauri's DMG script arranges the installer window through Finder.
# When Finder does not answer (seen with a locked screen), that step waits two
# minutes and fails the build with "error running bundle_dmg.sh". Build again
# with CI=true: Tauri then passes --skip-jenkins, which leaves the window
# arrangement out and still creates the DMG.
if ! cargo tauri build; then
  if [[ "$(uname -s)" != "Darwin" || -n "${CI:-}" ]]; then
    exit 1
  fi
  echo "==> Build failed. Trying once more without arranging the DMG window..." >&2
  CI=true cargo tauri build
fi

mkdir -p target && printf '%s' "${CURRENT_PATH}" > "${PATH_SENTINEL}"

echo
echo "==> Done. Installers under:"
echo "    ${REPO_ROOT}/tauri/src-tauri/target/release/bundle/"

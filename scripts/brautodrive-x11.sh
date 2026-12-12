#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp}"
DISPLAY_FILE="${RUNTIME_DIR}/sober-x11.display"

X11_DISP="${BRAUTODRIVE_X11_DISPLAY:-}"
if [[ -z "${X11_DISP}" && -f "${DISPLAY_FILE}" ]]; then
    X11_DISP="$(<"${DISPLAY_FILE}")"
fi

if [[ -z "${X11_DISP}" ]]; then
    echo "Error: No nested Sober X11 display found (${DISPLAY_FILE} missing)." >&2
    echo "Start Sober first via: ${REPO_DIR}/scripts/sober-x11.sh" >&2
    echo "Or set BRAUTODRIVE_X11_DISPLAY=:N explicitly." >&2
    exit 1
fi

if ! DISPLAY="${X11_DISP}" xdotool getdisplaygeometry >/dev/null 2>&1; then
    echo "Error: Cannot connect to X11 display '${X11_DISP}' with xdotool." >&2
    echo "Make sure Sober (gamescope) is still running." >&2
    exit 1
fi

PYTHON_BIN="${REPO_DIR}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
    PYTHON_BIN="$(command -v python3)"
fi

cd "${REPO_DIR}"
export BRAUTODRIVE_INPUT="xdotool"
export BRAUTODRIVE_X11_DISPLAY="${X11_DISP}"

echo "[brautodrive-x11] Using BRAUTODRIVE_INPUT=${BRAUTODRIVE_INPUT} BRAUTODRIVE_X11_DISPLAY=${BRAUTODRIVE_X11_DISPLAY}" >&2
exec "${PYTHON_BIN}" "${REPO_DIR}/main.py" "$@"

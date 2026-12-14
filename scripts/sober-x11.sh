#!/usr/bin/env bash
set -euo pipefail

SELF="$(readlink -f "${BASH_SOURCE[0]}")"

if [[ -n "${XDG_RUNTIME_DIR:-}" && -d "${XDG_RUNTIME_DIR}" && ! -L "${XDG_RUNTIME_DIR}" && -O "${XDG_RUNTIME_DIR}" ]]; then
    RUNTIME_DIR="${XDG_RUNTIME_DIR}/brautodrive"
else
    RUNTIME_DIR="/tmp/brautodrive-$(id -u)"
fi
mkdir -m 0700 -p "${RUNTIME_DIR}"
if [[ ! -d "${RUNTIME_DIR}" || -L "${RUNTIME_DIR}" || ! -O "${RUNTIME_DIR}" ]]; then
    echo "Error: Unsafe runtime directory: ${RUNTIME_DIR}" >&2
    exit 1
fi
chmod 0700 "${RUNTIME_DIR}"
DISPLAY_FILE="${RUNTIME_DIR}/sober-x11.display"

if [[ "${1:-}" == "--inner" ]]; then
    shift
    if [[ ! "${DISPLAY:-}" =~ ^:[0-9]+(\.[0-9]+)?$ ]]; then
        echo "Error: Unexpected nested DISPLAY value: '${DISPLAY:-}'" >&2
        exit 1
    fi
    (umask 077 && printf '%s\n' "${DISPLAY}" > "${DISPLAY_FILE}")
    echo "[sober-x11] Nested X11 DISPLAY=${DISPLAY} (saved to ${DISPLAY_FILE})" >&2
    exec /usr/bin/flatpak run \
        --nosocket=wayland \
        --socket=x11 \
        --env=SDL_VIDEODRIVER=x11 \
        --branch=stable \
        --arch=x86_64 \
        --command=sober \
        org.vinegarhq.Sober "$@"
fi

WRAPPER="${SOBER_WRAPPER:-xwayland}"
WIDTH="${SOBER_WIDTH:-1920}"
HEIGHT="${SOBER_HEIGHT:-1016}"
OUT_WIDTH="${SOBER_OUT_WIDTH:-$WIDTH}"
OUT_HEIGHT="${SOBER_OUT_HEIGHT:-$HEIGHT}"
UNFOCUSED_FPS="${SOBER_UNFOCUSED_FPS:-60}"

XW_PID=""
APP_PID=""
FIT_PID=""
FIFO_DIR=""
CLEANED_UP=0
WROTE_DISPLAY_FILE=0

cleanup() {
    local rc=$?
    if [[ "${CLEANED_UP}" -eq 1 ]]; then
        return
    fi
    CLEANED_UP=1
    trap - EXIT INT TERM
    for pid in "${FIT_PID:-}" "${APP_PID:-}" "${XW_PID:-}"; do
        if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
            kill "${pid}" 2>/dev/null || true
        fi
    done
    if [[ "${WROTE_DISPLAY_FILE}" -eq 1 ]]; then
        rm -f "${DISPLAY_FILE}"
    fi
    if [[ -n "${FIFO_DIR:-}" && -d "${FIFO_DIR}" ]]; then
        rm -rf "${FIFO_DIR}"
    fi
    exit "${rc}"
}
trap cleanup EXIT INT TERM

if [[ "${WRAPPER}" == "gamescope" ]]; then
    if ! command -v gamescope >/dev/null 2>&1; then
        echo "Error: gamescope is not installed or not on PATH." >&2
        exit 1
    fi
    EXTRA_ARGS=()
    if [[ -n "${GAMESCOPE_ARGS:-}" ]]; then
        IFS=$' \t\n' read -r -a EXTRA_ARGS <<< "${GAMESCOPE_ARGS}"
    fi
    WROTE_DISPLAY_FILE=1
    gamescope \
        -w "${WIDTH}" \
        -h "${HEIGHT}" \
        -W "${OUT_WIDTH}" \
        -H "${OUT_HEIGHT}" \
        -o "${UNFOCUSED_FPS}" \
        "${EXTRA_ARGS[@]}" \
        -- "${SELF}" --inner "$@"
    exit $?
fi

if ! command -v Xwayland >/dev/null 2>&1; then
    echo "Error: Xwayland is not installed or not on PATH." >&2
    exit 1
fi

FIFO_DIR="$(mktemp -d "${RUNTIME_DIR}/sober-xwayland.XXXXXX")"
FIFO_PATH="${FIFO_DIR}/display.fifo"
mkfifo -m 0600 "${FIFO_PATH}"
exec {DISP_FD}<>"${FIFO_PATH}"

EXTRA_XW_ARGS=()
if [[ "${SOBER_DECORATE:-1}" == "1" ]]; then
    EXTRA_XW_ARGS+=(-decorate)
fi
if [[ -n "${XWAYLAND_ARGS:-}" ]]; then
    IFS=$' \t\n' read -r -a USER_XW_ARGS <<< "${XWAYLAND_ARGS}"
    EXTRA_XW_ARGS+=("${USER_XW_ARGS[@]}")
fi

Xwayland \
    -geometry "${WIDTH}x${HEIGHT}" \
    -noreset \
    -nolisten tcp \
    -displayfd "${DISP_FD}" \
    "${EXTRA_XW_ARGS[@]}" &
XW_PID=$!

if ! IFS= read -r -t 10 DISP_NUM <&"${DISP_FD}"; then
    echo "Error: Timed out waiting for rootful Xwayland to become ready." >&2
    exec {DISP_FD}>&-
    exit 1
fi
exec {DISP_FD}>&-
rm -rf "${FIFO_DIR}"
FIFO_DIR=""

NESTED_DISPLAY=":${DISP_NUM}"
if [[ ! "${NESTED_DISPLAY}" =~ ^:[0-9]+(\.[0-9]+)?$ ]]; then
    echo "Error: Unexpected Xwayland display '${NESTED_DISPLAY}'." >&2
    exit 1
fi
(umask 077 && printf '%s\n' "${NESTED_DISPLAY}" > "${DISPLAY_FILE}")
WROTE_DISPLAY_FILE=1
echo "[sober-x11] Rootful Xwayland DISPLAY=${NESTED_DISPLAY} (${WIDTH}x${HEIGHT})" >&2

(
    export DISPLAY="${NESTED_DISPLAY}"
    unset WAYLAND_DISPLAY
    export XDG_SESSION_TYPE=x11
    exec /usr/bin/flatpak run \
        --nosocket=wayland \
        --socket=x11 \
        --env=SDL_VIDEODRIVER=x11 \
        --branch=stable \
        --arch=x86_64 \
        --command=sober \
        org.vinegarhq.Sober "$@"
) &
APP_PID=$!

if command -v xdotool >/dev/null 2>&1; then
    (
        export DISPLAY="${NESTED_DISPLAY}"
        declare -A seen_wids=()
        while kill -0 "${APP_PID}" 2>/dev/null && kill -0 "${XW_PID}" 2>/dev/null; do
            wids="$(xdotool search --onlyvisible --class sober 2>/dev/null || true)"
            if [[ -z "${wids}" ]]; then
                wids="$(xdotool search --onlyvisible --name '^Sober$' 2>/dev/null || true)"
            fi
            focused_wid="$(xdotool getwindowfocus 2>/dev/null || true)"
            first_wid=""
            while IFS= read -r wid; do
                [[ -z "${wid}" ]] && continue
                [[ -z "${first_wid}" ]] && first_wid="${wid}"
                if [[ -z "${seen_wids["${wid}"]+x}" ]]; then
                    xdotool windowmove "${wid}" 0 0 windowsize "${wid}" "${WIDTH}" "${HEIGHT}" windowfocus "${wid}" 2>/dev/null || true
                    seen_wids["${wid}"]=1
                    focused_wid="${wid}"
                fi
            done <<< "${wids}"
            if [[ -n "${first_wid}" && ( -z "${focused_wid}" || -z "${seen_wids["${focused_wid}"]+x}" ) ]]; then
                xdotool windowfocus "${first_wid}" 2>/dev/null || true
            fi
            sleep 1
        done
    ) &
    FIT_PID=$!
fi

# Exit when either Sober or the Xwayland window closes
wait -n "${APP_PID}" "${XW_PID}" 2>/dev/null || true

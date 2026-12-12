#!/usr/bin/env bash
set -euo pipefail

SELF="$(readlink -f "${BASH_SOURCE[0]}")"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp}"
DISPLAY_FILE="${RUNTIME_DIR}/sober-x11.display"

if [[ "${1:-}" == "--inner" ]]; then
    shift
    printf '%s\n' "${DISPLAY}" > "${DISPLAY_FILE}"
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
FIFO_PATH=""

cleanup() {
    local rc=$?
    for pid in "${FIT_PID:-}" "${APP_PID:-}" "${XW_PID:-}"; do
        if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
            kill "${pid}" 2>/dev/null || true
        fi
    done
    rm -f "${DISPLAY_FILE}"
    if [[ -n "${FIFO_PATH:-}" ]]; then
        rm -f "${FIFO_PATH}"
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
        # shellcheck disable=SC2206
        EXTRA_ARGS=(${GAMESCOPE_ARGS})
    fi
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

FIFO_PATH="$(mktemp -u "${RUNTIME_DIR}/sober-xwayland.XXXXXX.fifo")"
mkfifo "${FIFO_PATH}"
exec {DISP_FD}<>"${FIFO_PATH}"

EXTRA_XW_ARGS=()
if [[ "${SOBER_DECORATE:-1}" == "1" ]]; then
    EXTRA_XW_ARGS+=(-decorate)
fi
if [[ -n "${XWAYLAND_ARGS:-}" ]]; then
    # shellcheck disable=SC2206
    EXTRA_XW_ARGS+=(${XWAYLAND_ARGS})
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
rm -f "${FIFO_PATH}"
FIFO_PATH=""

NESTED_DISPLAY=":${DISP_NUM}"
printf '%s\n' "${NESTED_DISPLAY}" > "${DISPLAY_FILE}"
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
        seen_wid=""
        while kill -0 "${APP_PID}" 2>/dev/null && kill -0 "${XW_PID}" 2>/dev/null; do
            wids="$(xdotool search --onlyvisible --class sober 2>/dev/null || true)"
            if [[ -z "${wids}" ]]; then
                wids="$(xdotool search --onlyvisible --name '^Sober$' 2>/dev/null || true)"
            fi
            for wid in ${wids}; do
                if [[ "${wid}" != "${seen_wid}" ]]; then
                    xdotool windowmove "${wid}" 0 0 windowsize "${wid}" "${WIDTH}" "${HEIGHT}" windowfocus "${wid}" 2>/dev/null || true
                    seen_wid="${wid}"
                fi
            done
            sleep 1
        done
    ) &
    FIT_PID=$!
fi

# Exit when either Sober or the Xwayland window closes
wait -n "${APP_PID}" "${XW_PID}" 2>/dev/null || true

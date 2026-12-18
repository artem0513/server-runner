#!/usr/bin/env bash
set -euo pipefail

display=:98
export DISPLAY="$display"
export XAUTHORITY="$XDG_RUNTIME_DIR/Xauthority"
export XDG_CURRENT_DESKTOP=Openbox
export XDG_SESSION_TYPE=x11

if [[ -e /tmp/.X98-lock || -S /tmp/.X11-unix/X98 ]]; then
    printf 'Display %s is already in use\n' "$display" >&2
    exit 1
fi
touch "$XAUTHORITY"
xauth -f "$XAUTHORITY" add "$display" MIT-MAGIC-COOKIE-1 "$(mcookie)"

pids=()
cleanup() {
    if (( ${#pids[@]} )); then kill "${pids[@]}" 2>/dev/null || true; fi
}
trap cleanup EXIT

Xvfb "$display" -screen 0 1280x800x24 -nolisten tcp -auth "$XAUTHORITY" > "$HOME/logs/display.log" 2>&1 &
pids+=("$!")
for attempt in {1..75}; do
    if [[ -S /tmp/.X11-unix/X98 ]]; then break; fi
    kill -0 "${pids[0]}"
    sleep 0.1
done
[[ -S /tmp/.X11-unix/X98 ]]

openbox > "$HOME/logs/openbox.log" 2>&1 &
pids+=("$!")

# The screen is reached only through the Unix socket, and x11vnc has no password here.
# "-rfbport 0" closes the IPv4 port alone. LibVNCServer keeps its own IPv6 port, 5900 by default,
# until "-rfbportv6 -1"; "-noipv6" turns off x11vnc's own IPv6 listening.
x11vnc -display "$display" -auth "$XAUTHORITY" -unixsock "$XDG_RUNTIME_DIR/rfb.sock" \
    -rfbport 0 -rfbportv6 -1 -noipv6 -forever -shared -noxdamage > "$HOME/logs/vnc.log" 2>&1 &
pids+=("$!")
PYTHONPATH=/opt/scout-browser/vendor python3 -c 'from websockify.websocketproxy import websockify_init; websockify_init()' --web=/usr/share/novnc --unix-listen="$XDG_RUNTIME_DIR/view.sock" \
    --unix-listen-mode=0600 --unix-target="$XDG_RUNTIME_DIR/rfb.sock" > "$HOME/logs/view.log" 2>&1 &
pids+=("$!")


# A LinkedIn tab that scrolls the feed for a few hours ran out of a 512 MB JavaScript heap and crashed;
# 1024 MB leaves room on this server while MemoryMax still caps the whole browser.
# No --remote-allow-origins: the jobs' client (runner/browser/cdp.py) sends no Origin header, and
# without the flag Chrome refuses DevTools connections that a web page opens.
google-chrome-stable --disable-gpu --remote-debugging-port=9222 --user-data-dir="$HOME/.config/chrome-scout" --disable-dev-shm-usage --renderer-process-limit=2 --js-flags=--max-old-space-size=1024 --no-first-run --no-default-browser-check --disable-background-networking --window-size=1280,800 --mute-audio --disable-extensions --disable-sync --disable-component-update --disable-session-crashed-bubble --hide-crash-restore-bubble --disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication > "$HOME/logs/chrome.log" 2>&1 &
pids+=("$!")

wait -n "${pids[@]}"

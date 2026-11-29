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

Xvfb "$display" -screen 0 1440x900x24 -nolisten tcp -auth "$XAUTHORITY" > "$HOME/logs/display.log" 2>&1 &
pids+=("$!")
for attempt in {1..75}; do
    if [[ -S /tmp/.X11-unix/X98 ]]; then break; fi
    kill -0 "${pids[0]}"
    sleep 0.1
done
[[ -S /tmp/.X11-unix/X98 ]]

openbox > "$HOME/logs/openbox.log" 2>&1 &
pids+=("$!")

x11vnc -display "$display" -auth "$XAUTHORITY" -unixsock "$XDG_RUNTIME_DIR/rfb.sock" \
    -rfbport 0 -forever -shared -noxdamage > "$HOME/logs/vnc.log" 2>&1 &
pids+=("$!")
PYTHONPATH=/opt/scout-browser/vendor python3 -c 'from websockify.websocketproxy import websockify_init; websockify_init()' --web=/usr/share/novnc --unix-listen="$XDG_RUNTIME_DIR/view.sock" \
    --unix-listen-mode=0600 --unix-target="$XDG_RUNTIME_DIR/rfb.sock" > "$HOME/logs/view.log" 2>&1 &
pids+=("$!")

python3 -B /opt/server-runner/server_runner.py scout --db "$HOME/data/demo.sqlite3" demo-seed
python3 -B /opt/server-runner/server_runner.py scout --db "$HOME/data/demo.sqlite3" demo-serve --port 18765 \
    > "$HOME/logs/fixture.log" 2>&1 &
pids+=("$!")

google-chrome-stable --disable-gpu --remote-debugging-port=9222 --remote-allow-origins=* --user-data-dir="$HOME/.config/chrome-scout" --disable-dev-shm-usage --renderer-process-limit=2 --js-flags=--max-old-space-size=512 --no-first-run --no-default-browser-check --disable-background-networking > "$HOME/logs/chrome.log" 2>&1 &
pids+=("$!")
# Optional desktop apps: started only where installed, so a server without them keeps the session.
# A missing one must not end up in pids, because `wait -n` would then stop the whole desktop.
for app in chatgpt; do
    if command -v "$app" > /dev/null; then
        "$app" --disable-gpu > "$HOME/logs/$app.log" 2>&1 &
        pids+=("$!")
    fi
done

wait -n "${pids[@]}"

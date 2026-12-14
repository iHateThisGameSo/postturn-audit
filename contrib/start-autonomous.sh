#!/bin/sh
# Start the read-only watcher and the isolated UI in the current desktop session.
# The audited app never sees either process. Close the UI to stop the watcher.
set -eu

state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/postturn-audit"
mkdir -p "$state_dir"
chmod 700 "$state_dir"

postturn-audit watch-atspi --app ChatGPT --notify >>"$state_dir/watch.log" 2>&1 &
watcher=$!
trap 'kill "$watcher" 2>/dev/null || true' EXIT INT TERM

echo "watcher pid $watcher; log $state_dir/watch.log" >&2
echo "resultados no banco e na janela isolada; nada é enviado ao ChatGPT." >&2
postturn-audit ui

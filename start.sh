#!/bin/bash
# Double-click (or run) this on the configured brain machine: starts Alfred in his app window.
# Everything else -- machines, jobs, approvals -- happens in the browser.
# Pass a config name to use configs/<name>.toml; defaults to desktop.
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$PATH"   # where install.sh puts nats-server
exec python3 run_server.py --config "configs/${1:-desktop}.toml" --window

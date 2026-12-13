#!/bin/bash
# Double-click (or run) this on the configured brain machine: starts Alfred in his app window.
# Everything else -- machines, jobs, approvals -- happens in the browser.
# Pass a config name to use configs/<name>.toml; defaults to desktop.
# A second argument picks the page's port; defaults to 8720 (8710 is MicronOS's).
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$PATH"   # where install.sh puts nats-server
exec python3 run_server.py --config "configs/${1:-desktop}.toml" --port "${2:-8720}" --window

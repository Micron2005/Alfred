#!/bin/bash
# Run this on a laptop or any other machine: it finds the desktop on the
# network by itself and appears in Alfred's page as a new machine. Give it a
# job there. Usage: ./join.sh [nats://HOST:4222] [PASSWORD] [hands]
# To have it start on boot instead, run ./install.sh worker once.
cd "$(dirname "$0")"
bus_args=()
if [[ -n "${1:-}" ]]; then
    bus_args=(--bus "$1")
fi
token_args=()
if [[ -n "${2:-}" ]]; then
    token_args=(--token "$2")
elif [[ ! -f "$HOME/.alfred/bus_token" ]]; then
    read -rs -p "Machine network password: " ALFRED_BUS_TOKEN
    printf '\n'
    token_args=(--token "$ALFRED_BUS_TOKEN")
fi
hands_args=()
if [[ "${3:-}" == "hands" ]]; then
    hands_args=(--hands)
fi
exec python3 run_node.py "${bus_args[@]}" "${token_args[@]}" "${hands_args[@]}"

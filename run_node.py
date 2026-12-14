#!/usr/bin/env python3
"""UNIVERSAL NODE. Drop this on any machine. No config, no capability list.

    python run_node.py                       # finds the desktop's beacon on the LAN
    python run_node.py --bus nats://192.168.1.50:4222   # or say where it is

That is the entire setup. The machine probes itself, announces what it is,
and waits. Alfred will mention it to you on your next turn; you tell him what
it is; he names it and gives it a workload it can actually handle.

A machine already enrolled skips all of that and goes straight back to work —
the assignment is stored on Alfred's side and keyed to a stable node id, so
reboots, IP changes and month-long absences do not require re-enrolling.

If you would rather be explicit, --capabilities bypasses enrollment entirely:

    python run_node.py --name garage-pi --capabilities hw.mqtt,hw.sensor

Add --hands on a machine the owner wants Alfred to be able to drive:

    python run_node.py --hands
"""

import argparse
import asyncio
import logging

from alfred.bus import AUTO, build_bus, resolve_url
from alfred.bus.auth import save_token
from alfred.approvals import save_public_key
from alfred.config import load
from alfred.probe import probe
from alfred.worker.runtime import WorkerRuntime


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bus", default=None,
                    help="nats://HOST:4222, or 'auto' to listen for the core's LAN "
                         "beacon (the default when no config names one)")
    ap.add_argument("--token", default=None,
                    help="machine-network password from Alfred's page")
    ap.add_argument("--brain-key", default=None,
                    help="Alfred's approval key from the brain page")
    ap.add_argument("--config", default=None, help="optional; the flags override it")
    ap.add_argument("--name", default=None, help="skip enrollment, use this id")
    ap.add_argument("--capabilities", default="", help="skip enrollment, comma separated")
    ap.add_argument("--hands", action="store_true",
                    help="allow this machine to offer Alfred's screen and hands")
    ap.add_argument("--artifacts", default=None,
                    help="where finished files go; a shared mount such as /mnt/alfred "
                         "if you have one, otherwise ~/.alfred/artifacts on this machine")
    ap.add_argument("--model-host", default=None,
                    help="e.g. http://alfreddesktop.local:11434 if this box runs no model")
    ap.add_argument("--probe-only", action="store_true", help="print the profile and exit")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)-16s %(levelname)-7s %(message)s"
    )

    cfg = load(args.config)
    if args.hands:
        cfg["worker"]["hands_opt_in"] = True
    if args.bus:
        cfg["bus"]["kind"] = "nats"
        cfg["bus"]["url"] = args.bus
    elif cfg["bus"]["kind"] != "nats":
        cfg["bus"]["kind"] = "nats"
        cfg["bus"]["url"] = AUTO
    if args.token is not None:
        save_token(cfg, args.token)
    if args.brain_key is not None:
        try:
            save_public_key(cfg, args.brain_key)
        except ValueError as exc:
            ap.error(f"invalid --brain-key: {exc}")
    if args.artifacts:
        cfg["core"]["artifact_dir"] = args.artifacts
    if args.model_host:
        cfg["core"]["ollama_url"] = args.model_host
    if args.capabilities:
        cfg["worker"]["capabilities"] = [
            c.strip() for c in args.capabilities.split(",") if c.strip()
        ]
    if args.name:
        cfg["worker"]["id"] = args.name

    if args.probe_only:
        profile = probe(cfg)
        print(profile.describe())
        print(f"  id        : {profile.node_id}")
        print(f"  binaries  : {', '.join(profile.binaries) or 'none'}")
        print(f"  packages  : {', '.join(profile.python_pkgs) or 'none'}")
        from alfred.capabilities import eligible_for
        print(f"  could run : {', '.join(eligible_for(profile)) or 'nothing yet'}")
        return

    try:
        await resolve_url(cfg)
        await WorkerRuntime(build_bus(cfg), cfg).run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    asyncio.run(main())

"""The worker program.

This exact file runs on the Zenbook, the MacBook, the Pi, the Chromebook and
the desktop. Nothing in it is machine-specific. What varies is the config it
was handed, and therefore which handlers it registers and which tasks it is
willing to claim.
"""

from __future__ import annotations

import asyncio
import logging
import platform
import shutil
import time

from alfred import approvals
from alfred.bus.base import Bus
from alfred.bus.nats_bus import BusUnreachable
from alfred.contracts import Assignment, Task, TaskResult, WorkerAdvert
from alfred.probe import probe
from alfred.worker.handlers import get_handler, registered_capabilities

log = logging.getLogger("alfred.worker")

try:
    import psutil
except ImportError:  # optional; the Pi and Chromebook can skip it
    psutil = None


def telemetry() -> dict:
    """Live load. Feeds the scheduler's scoring function.

    Battery matters: sending a 40-minute CAD job to an unplugged laptop at
    14% is how you lose the work and the afternoon.
    """
    if psutil is None:
        return {"cpu_percent": 0.0, "ram_free_gb": 4.0, "on_ac_power": True}
    battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "ram_free_gb": round(psutil.virtual_memory().available / 1e9, 2),
        "battery_percent": battery.percent if battery else None,
        "on_ac_power": battery.power_plugged if battery else True,
    }


def vram_free_gb() -> float:
    if not shutil.which("nvidia-smi"):
        return 0.0
    import subprocess

    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip().splitlines()
        return round(max(int(line) for line in out) / 1024, 2)
    except Exception:
        return 0.0


class WorkerRuntime:
    def __init__(self, bus: Bus, cfg: dict) -> None:
        self.bus = bus
        self.cfg = cfg
        wcfg = cfg["worker"]
        self.worker_id: str = wcfg["id"]
        self.hands_opt_in: bool = bool(wcfg.get("hands_opt_in", False))
        self.concurrency: int = wcfg["concurrency"]
        self.long_capabilities: set[str] = set(
            wcfg.get("long_capabilities", ["media.watch"])
        )
        self.long_concurrency: int = int(wcfg.get("long_concurrency", 1))
        self.heartbeat_s: int = wcfg["heartbeat_s"]
        self.software: list[str] = wcfg["software"]

        # Advertise only what this machine declares AND has a handler for.
        # Stops a typo in a config from black-holing tasks.
        declared = set(wcfg["capabilities"])
        available = registered_capabilities()
        self.capabilities = sorted(
            c for c in declared
            if c in available or (c.endswith(".*") and any(a.startswith(c[:-1]) for a in available))
        )
        missing = declared - set(self.capabilities)
        if missing:
            log.warning("declared but unimplemented, not advertising: %s", sorted(missing))

        self._running = 0
        self._running_long = 0
        self._done_keys: dict[str, TaskResult] = {}
        self._used_approvals: dict[str, float] = {}
        self._stop = asyncio.Event()

        # The desktop is a fallback, not a competitor. Without this delay it
        # polls the same queue continuously, wins every race at t=0, and the
        # Zenbook never sees a task — the whole network reduced to one
        # machine that also happens to run four idle workers.
        self.claim_delay_s: float = wcfg.get("claim_delay_s", 0)

        # A node with nothing configured is not broken — it is new. It probes
        # itself, announces what it is, and waits to be told what it is for.
        self.profile = probe(cfg)
        self.enrolling = not declared
        if not self.enrolling:
            self._include_hands_capabilities()
        if self.enrolling:
            self.worker_id = self.profile.node_id

    # ---- liveness --------------------------------------------------------

    def advert(self) -> WorkerAdvert:
        full = []
        if self._running >= self.concurrency:
            full.extend(
                capability for capability in self.capabilities
                if capability not in self.long_capabilities
            )
        if self._running_long >= self.long_concurrency:
            full.extend(
                capability for capability in self.capabilities
                if capability in self.long_capabilities
            )
        return WorkerAdvert(
            worker_id=self.worker_id,
            host=platform.node(),
            node_id=self.profile.node_id,
            capabilities=self.capabilities,
            full=sorted(set(full)),
            queue_depth=self._running + self._running_long,
            vram_free_gb=vram_free_gb(),
            software=self.software,
            **telemetry(),
        )

    async def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            try:
                # Announce the machine itself as well as the worker. Alfred
                # uses the profile to decide what an unknown box is good for,
                # and to notice when a known one gains FreeCAD or a GPU.
                self.profile.seen_at = time.time()
                await self.bus.announce(self.profile)
                if self.capabilities:
                    await self.bus.heartbeat(self.advert())
            except Exception as exc:
                log.warning("heartbeat failed: %s", exc)
            await asyncio.sleep(self.heartbeat_s)

    async def _await_assignment(self) -> Assignment:
        """Wait to be given a name and a job.

        Deliberately patient rather than fatal: leave the machine plugged in,
        get to Alfred when convenient, and it joins the moment you do.
        """
        log.info("unassigned. announcing as %s and waiting for Alfred", self.profile.node_id)
        log.info("  %s", self.profile.describe())
        announced = False
        while not self._stop.is_set():
            self.profile.seen_at = time.time()
            await self.bus.announce(self.profile)
            assignment = await self.bus.get_assignment(self.profile.node_id)
            if assignment and assignment.capabilities:
                return assignment
            if not announced:
                log.info("  tell Alfred: a new machine has appeared")
                announced = True
            await asyncio.sleep(self.heartbeat_s)
        raise asyncio.CancelledError

    def _adopt(self, assignment: Assignment) -> None:
        implemented = registered_capabilities()
        self.worker_id = assignment.name or assignment.node_id
        self.capabilities = sorted(c for c in assignment.capabilities if c in implemented)
        self.concurrency = assignment.concurrency
        self.claim_delay_s = assignment.claim_delay_s
        refused = set(assignment.capabilities) - set(self.capabilities)
        if refused:
            # Alfred filters against the manifest, but the node has the final
            # say about itself. Better a refused capability than a worker
            # advertising something it cannot actually perform.
            log.warning("assigned but not implemented here: %s", sorted(refused))
        self._include_hands_capabilities()
        log.info("enrolled as '%s' offering: %s",
                 self.worker_id, ", ".join(self.capabilities))

    def _include_hands_capabilities(self) -> None:
        if not self.hands_opt_in:
            return
        hands_caps = {"ui.windows", "ui.act", "screen.grab"}
        self.capabilities = sorted(
            set(self.capabilities) | (hands_caps & registered_capabilities())
        )

    async def _someone_else_can(self, capabilities: list[str]) -> bool:
        try:
            workers = await self.bus.workers()
        except Exception:
            return True
        return any(
            w.worker_id != self.worker_id and any(w.can(c) for c in capabilities)
            for w in workers
        )

    # ---- work ------------------------------------------------------------

    async def _execute(self, task: Task) -> TaskResult:
        started = time.time()

        # Idempotency. A retried web search is harmless. A retried
        # "rotate joint 3 by 90 degrees" is not.
        key = task.idempotency_key
        if key and key in self._done_keys:
            log.info("task %s already done under key %s, replaying", task.id, key)
            cached = self._done_keys[key]
            return TaskResult(**{**cached.__dict__, "task_id": task.id})

        if task.capability in approvals.GATED_CAPABILITIES:
            reason = approvals.refusal(
                task, self.cfg, worker_id=self.worker_id)
            if reason:
                return TaskResult(
                    task_id=task.id, worker_id=self.worker_id,
                    status="rejected", error=reason,
                )
            now = time.time()
            self._used_approvals = {
                task_id: exp for task_id, exp in self._used_approvals.items()
                if exp > now
            }
            if task.id in self._used_approvals:
                return TaskResult(
                    task_id=task.id, worker_id=self.worker_id,
                    status="rejected", error="approval already used",
                )
            self._used_approvals[task.id] = float(task.approval["exp"])

        handler = get_handler(task.capability)
        if handler is None:
            return TaskResult(
                task_id=task.id, worker_id=self.worker_id, status="rejected",
                error=f"no handler for {task.capability}",
            )

        try:
            result = await asyncio.wait_for(
                handler(task, self.cfg), timeout=task.timeout_s
            )
        except asyncio.TimeoutError:
            result = TaskResult(
                task_id=task.id, worker_id=self.worker_id, status="error",
                error=f"timed out after {task.timeout_s}s",
            )
        except Exception as exc:
            log.exception("handler raised")
            result = TaskResult(
                task_id=task.id, worker_id=self.worker_id, status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        result.task_id = task.id
        result.worker_id = self.worker_id
        result.duration_s = round(time.time() - started, 2)
        if key and result.ok:
            self._done_keys[key] = result
        return result

    async def _run_one(self, task: Task) -> None:
        is_long = task.capability in self.long_capabilities
        if is_long:
            self._running_long += 1
        else:
            self._running += 1
        try:
            log.info("claimed %s (%s)", task.id, task.capability)
            result = await self._execute(task)
            await self.bus.complete(result)
            log.info("finished %s -> %s in %ss", task.id, result.status, result.duration_s)
        finally:
            if is_long:
                self._running_long -= 1
            else:
                self._running -= 1

    async def _connect_patiently(self) -> None:
        """A worker that starts before the desktop is normal. Say so once a
        while, in one line, and keep trying."""
        delay = 10
        while not self._stop.is_set():
            try:
                await self.bus.connect()
                return
            except BusUnreachable as exc:
                log.warning("%s -- retrying in %ss", exc, delay)
            await asyncio.sleep(delay)
        raise asyncio.CancelledError

    async def run(self) -> None:
        await self._connect_patiently()
        hb_early = None
        if self.enrolling:
            hb_early = asyncio.create_task(self._heartbeat_loop())
            try:
                self._adopt(await self._await_assignment())
            finally:
                hb_early.cancel()
        if not self.capabilities:
            log.error("no capabilities available; check the config or the assignment")
            return

        log.info("worker %s up, offering: %s", self.worker_id, ", ".join(self.capabilities))
        if self.claim_delay_s:
            log.info(
                "deferring %ss before each poll "
                "(fallback worker; skipped while no other worker offers the work)",
                self.claim_delay_s,
            )
        hb = asyncio.create_task(self._heartbeat_loop())
        inflight: set[asyncio.Task] = set()
        try:
            while not self._stop.is_set():
                claimable = []
                long_available = self._running_long < self.long_concurrency
                normal_available = self._running < self.concurrency
                if long_available:
                    claimable.extend(
                        capability for capability in self.capabilities
                        if capability in self.long_capabilities
                    )
                if normal_available:
                    claimable.extend(
                        capability for capability in self.capabilities
                        if capability not in self.long_capabilities
                    )
                if not claimable:
                    await asyncio.sleep(0.2)
                    continue
                if (
                    self.claim_delay_s
                    and await self._someone_else_can(claimable)
                ):
                    # Give a live peer first claim; skip this nap when no
                    # other live worker offers the work.
                    await asyncio.sleep(self.claim_delay_s)
                blocked_long = (
                    not long_available
                    and any(c in self.long_capabilities for c in self.capabilities)
                )
                blocked_normal = (
                    not normal_available
                    and any(c not in self.long_capabilities for c in self.capabilities)
                )
                wait_s = 0.2 if blocked_long or blocked_normal else 5.0
                task = await self.bus.claim(
                    claimable, self.worker_id, wait_s=wait_s)
                if task is None:
                    continue
                runner = asyncio.create_task(self._run_one(task))
                inflight.add(runner)
                runner.add_done_callback(inflight.discard)
        finally:
            hb.cancel()
            for runner in inflight:
                runner.cancel()
            await self.bus.close()

    def stop(self) -> None:
        self._stop.set()

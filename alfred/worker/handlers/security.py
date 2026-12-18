"""security.check: a read-only security check of this machine.

It looks and reports; it changes nothing. Each check comes back as ok,
warn, problem or unchecked, with a plain fix the owner can do himself.
Secret values found in files are masked.

Windows checks use PowerShell read-only cmdlets (Get-*), also from WSL through
powershell.exe. Where there is no PowerShell the
PC checks say "not checked on this system"; the folder scan works anywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from alfred.contracts import Task, TaskResult
from alfred.skills.codescan import SECRETS, mask
from alfred.worker.handlers import handler, ok

ROOT = Path(__file__).resolve().parents[3]
SKIP_DIRS = {".git", "tests", "test", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
TEXT_SUFFIXES = {".py", ".toml", ".json", ".yaml", ".yml", ".ini", ".cfg", ".env", ".txt", ".md",
                 ".js", ".ts", ".html", ".sh", ".ps1", ".bat", ""}


@dataclass
class Check:
    name: str
    status: str      # ok | warn | problem | unchecked
    detail: str
    fix: str = ""


def _list(data) -> list:
    if data is None:
        return []
    return data if isinstance(data, list) else [data]


# ---- parsers (pure, tested on sample output) ----

def firewall(data) -> Check:
    profiles = _list(data)
    if not profiles:
        return Check("Firewall", "unchecked", "Windows didn't report any firewall profiles")
    off = [str(p.get("Name")) for p in profiles if not p.get("Enabled")]
    if off:
        return Check("Firewall", "problem", f"off for: {', '.join(off)}",
                     "Windows Security > Firewall & network protection: turn it on for each network")
    return Check("Firewall", "ok", f"on for all {len(profiles)} network types")


def defender(data) -> list[Check]:
    if not isinstance(data, dict) or not data:
        return [Check("Antivirus", "unchecked", "Microsoft Defender didn't answer (another antivirus may be in charge)")]
    out = []
    if not data.get("RealTimeProtectionEnabled"):
        out.append(Check("Antivirus", "problem", "Defender real-time protection is off",
                         "Windows Security > Virus & threat protection > Manage settings: turn on Real-time protection"))
    else:
        out.append(Check("Antivirus", "ok", "Defender real-time protection is on"))
    age = data.get("AntivirusSignatureAge")
    if isinstance(age, (int, float)):
        if age > 7:
            out.append(Check("Virus definitions", "warn", f"{int(age)} days old",
                             "Windows Security > Virus & threat protection > Check for updates"))
        else:
            out.append(Check("Virus definitions", "ok", f"{int(age)} day(s) old"))
    return out


WINDOWS_OWN = {"system", "svchost", "lsass", "wininit", "services", "spoolsv", "smss", "csrss"}


def listening(data, names: dict | None = None) -> Check:
    """Ports open to the whole network. Windows' own services (file sharing,
    RPC) are counted but not listed; other programs are named, because those
    are the ones the owner can do something about."""
    names = names or {}
    rows = _list(data)
    exposed = {}
    for r in rows:
        if str(r.get("LocalAddress", "")) in ("0.0.0.0", "::"):
            exposed.setdefault(r.get("LocalPort"),
                               names.get(r.get("OwningProcess"), f"process {r.get('OwningProcess')}"))
    if not rows:
        return Check("Open ports", "unchecked", "no listening ports were reported")
    own = {p: n for p, n in exposed.items() if str(n).lower() in WINDOWS_OWN}
    others = {p: n for p, n in exposed.items() if p not in own}
    if not others:
        return Check("Open ports", "ok", "no programs listening to the whole network"
                     + (f" (only Windows' own services, {len(own)} port(s))" if own else ""))
    shown = ", ".join(f"{p} ({n})" for p, n in sorted(others.items(), key=lambda x: int(x[0] or 0))[:12])
    return Check("Open ports", "warn", f"{len(others)} program port(s) open to the network: {shown}"
                 + (f"; plus {len(own)} of Windows' own" if own else ""),
                 "If a program only needs this PC, set it to listen on 127.0.0.1; otherwise allow it "
                 "only on private networks in the firewall")


def updates(days: float | None) -> Check:
    if days is None:
        return Check("Windows updates", "unchecked", "couldn't read the last update date")
    days = int(days)
    if days > 45:
        return Check("Windows updates", "problem", f"last update installed {days} days ago",
                     "Settings > Windows Update > Check for updates")
    if days > 20:
        return Check("Windows updates", "warn", f"last update installed {days} days ago",
                     "Settings > Windows Update > Check for updates")
    return Check("Windows updates", "ok", f"last update installed {days} day(s) ago")


def uac(value) -> Check:
    if value is None:
        return Check("Admin prompts (UAC)", "unchecked", "couldn't read the setting")
    if int(value) == 0:
        return Check("Admin prompts (UAC)", "problem", "User Account Control is off",
                     "Control Panel > User Accounts > Change User Account Control settings: set it back to the default")
    return Check("Admin prompts (UAC)", "ok", "User Account Control is on")


def scan_folder(folder: Path, limit: int = 2000) -> list[Check]:
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        return [Check("Secrets in files", "unchecked", f"{folder} is not a folder")]
    hits, seen = [], 0
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            path = Path(dirpath) / fname
            if path.suffix.lower() not in TEXT_SUFFIXES or seen >= limit:
                continue
            seen += 1
            try:
                if path.stat().st_size > 512_000:
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if "environ" in line or "getenv" in line:
                    continue
                for rule, pattern in SECRETS:
                    m = pattern.search(line)
                    if m:
                        value = m.group(m.lastindex) if m.lastindex else m.group(0)
                        hits.append(f"{path.relative_to(folder)} line {number}: {rule} ({mask(value)})")
                        break
    if not hits:
        return [Check("Secrets in files", "ok", f"none found in {seen} file(s) under {folder}")]
    return [Check("Secrets in files", "problem", f"{len(hits)} found: " + "; ".join(hits[:8]),
                  "Move each one into an environment variable, then change the key, since it may have been seen")]


# ---- running the checks ----

def powershell() -> str | None:
    """Windows PowerShell, also when Alfred runs inside WSL (powershell.exe)."""
    return shutil.which("powershell") or shutil.which("powershell.exe") or shutil.which("pwsh")


async def _ps(command: str, timeout: int = 60):
    exe = powershell()
    if not exe:
        return None
    proc = await asyncio.create_subprocess_exec(
        exe, "-NoProfile", "-NonInteractive", "-Command", command,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    text = raw.decode(errors="replace").strip()
    if proc.returncode != 0 or not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


async def windows_checks() -> list[Check]:
    fw, av, ports, procs, hotfix, lua = await asyncio.gather(
        _ps("Get-NetFirewallProfile | Select-Object Name,Enabled | ConvertTo-Json"),
        _ps("Get-MpComputerStatus | Select-Object RealTimeProtectionEnabled,AntivirusSignatureAge | ConvertTo-Json"),
        _ps("Get-NetTCPConnection -State Listen | Select-Object LocalAddress,LocalPort,OwningProcess | ConvertTo-Json"),
        _ps("Get-Process | Select-Object Id,ProcessName | ConvertTo-Json"),
        _ps("$h = Get-HotFix | Where-Object InstalledOn | Sort-Object InstalledOn -Descending | "
            "Select-Object -First 1; if ($h) { [int]((Get-Date) - $h.InstalledOn).TotalDays | ConvertTo-Json }"),
        _ps("(Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Policies\\System')"
            ".EnableLUA | ConvertTo-Json"),
    )
    names = {p.get("Id"): p.get("ProcessName") for p in _list(procs) if isinstance(p, dict)}
    return [firewall(fw), *defender(av), listening(ports, names),
            updates(hotfix if isinstance(hotfix, (int, float)) else None), uac(lua)]


@handler("security.check")
async def security_check(task: Task, cfg: dict) -> TaskResult:
    folder = Path(task.inputs.get("folder") or ROOT)
    if sys.platform.startswith("win") or powershell():
        checks = await windows_checks()
    else:
        checks = [Check("This PC", "unchecked", f"PC checks are not written for {sys.platform} yet")]
    checks += scan_folder(folder)
    counts = {s: sum(c.status == s for c in checks) for s in ("ok", "warn", "problem", "unchecked")}
    lines = [f"{c.name}: {c.status} - {c.detail}" + (f" Fix: {c.fix}" if c.fix and c.status != "ok" else "")
             for c in sorted(checks, key=lambda c: ("problem", "warn", "unchecked", "ok").index(c.status))]
    summary = (f"Security check (looked only, changed nothing): {counts['problem']} problem(s), "
               f"{counts['warn']} warning(s), {counts['ok']} ok, {counts['unchecked']} not checked.\n"
               + "\n".join(lines))
    return ok(task, summary=summary, data={
        "checks": [asdict(c) for c in checks], "counts": counts,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})

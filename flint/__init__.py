"""Flint (Fast Local Intelligence, No Tethers): one coordinator, many hands."""
import os
from pathlib import Path

__version__ = "0.1.0"

OLD_PREFIX, NEW_PREFIX = "ALFRED_", "FLINT_"    # his name before December 2026


def carry_over_settings(environ=os.environ) -> list[str]:
    """Read any setting still under the old name as the new one, unless the
    new one is set. Returns the names carried over."""
    carried = []
    for key, value in list(environ.items()):
        if key.startswith(OLD_PREFIX):
            new = NEW_PREFIX + key[len(OLD_PREFIX):]
            if new not in environ:
                environ[new] = value
                carried.append(new)
    return carried


def carry_over_home(home: Path | None = None) -> str:
    """Move his saved data from ~/.alfred to ~/.flint, once. Returns what
    happened: "moved", "nothing", or "both" (both exist: ~/.flint is used,
    ~/.alfred is left alone). If the move fails he stops instead of
    starting with nothing, so no saved data is ever silently left behind."""
    home = Path(home or Path.home())
    old, new = home / ".alfred", home / ".flint"
    if not old.exists():
        return "nothing"
    if new.exists():
        return "both"
    try:
        old.rename(new)
    except OSError as exc:
        raise SystemExit(
            f"Flint keeps his saved data in {new}, but couldn't move it there "
            f"from {old} ({exc}). Close anything still using {old}, then start "
            "him again. Nothing has been changed.") from exc
    return "moved"


def carry_over() -> None:
    """Called first by every program that starts Flint."""
    carry_over_settings()
    carry_over_home()


carry_over_settings()   # harmless at import: tests and tools see the same settings

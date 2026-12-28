"""Whether content marking is off in an install's ``.env``, and whether faden.yaml records that decision.

The gateway and the backend switch marking on from ``.env``, and the compose file reads a missing switch as
false (shared/docker-compose.yaml). ``faden module disable provenance`` records in faden.yaml who switched it
off and when (``modules_switched_off``, commands/module.py). ``faden doctor`` and ``faden status`` name an off
switch that has no such record, with the commands that settle it.

The console's **Stop** on the Provenance card changes a stored setting and records itself in the audit log; it
does not change ``.env``, so these checks do not see it.
"""

from __future__ import annotations

from dataclasses import dataclass

from rich.markup import escape

from faden_cli.core.env_gen import read_env_file
from faden_cli.core.settings import FadenConfig

MODULE = "provenance"
#: The switches the gateway and the backend read (core/registry.py, the provenance module's env_vars).
KEYS = ("FADEN_GATEWAY_PROVENANCE_ENABLED", "FADEN_BACKEND_PROVENANCE_ENABLED")
#: The values the services read as true (pydantic's bool); any other value, or none, is off.
TRUE = frozenset({"1", "on", "t", "true", "y", "yes"})
FIX = (
    "To switch it on: faden module enable provenance, then faden up. "
    "To keep it off on record: faden module disable provenance."
)


@dataclass(frozen=True)
class Marking:
    """What ``.env`` and faden.yaml say about content marking."""

    #: Each switch that is not on, with its value in ``.env`` ("" when it is missing).
    off: dict[str, str]
    #: faden.yaml's record of who switched it off and when, if any.
    record: dict[str, str] | None

    @property
    def unrecorded(self) -> bool:
        """Off in ``.env``, with no decision recorded in faden.yaml."""
        return bool(self.off) and self.record is None

    def problem(self) -> str:
        """The line for an off switch without a recorded decision, with the commands that settle it."""
        switches = ", ".join(
            f"{key}={escape(value)}" if value else f"{key} missing" for key, value in self.off.items()
        )
        return f"AI marking: off without a recorded decision ({switches} in .env). {FIX}"

    def note(self) -> str:
        """The line for an off switch that faden.yaml records: who switched it off and when."""
        note = self.record or {}
        return (
            f"AI marking: off in .env, switched off by {escape(str(note.get('by', '?')))} at "
            f"{escape(str(note.get('at', '?')))} (faden.yaml). "
            "faden module enable provenance switches it on again."
        )


def _value(raw: str | None) -> str:
    return (raw or "").strip().strip("\"'")


def state(cfg: FadenConfig) -> Marking | None:
    """Marking as the install's ``.env`` and faden.yaml give it; None without an installed ``.env``."""
    if not cfg.install_dir or not cfg.env_path.is_file():
        return None
    env = read_env_file(cfg.env_path)
    off = {key: _value(env.get(key)) for key in KEYS if _value(env.get(key)).lower() not in TRUE}
    record = (cfg.modules_switched_off or {}).get(MODULE)
    return Marking(off=off, record=record if off else None)

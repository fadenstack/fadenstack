"""Tool name patterns, as admins write them for tool classes and tool rules, checked before they are kept.

The gateway matches them with ``fnmatch.fnmatchcase`` and nothing else (``tool_classes.py``,
``governance.py``): no regular expression from a person ever runs. So a pattern holds only the characters a
tool name may hold (the manifest's ``TOOL_NAME`` in the gateway's ``agent_manifests.py``) and ``*``:

- 1 to :data:`PATTERN_MAX` characters of ``A-Z a-z 0-9 _ . : -`` and ``*``;
- at most :data:`STARS_MAX` ``*``, never two in a row; no ``?`` and no ``[``, whose sets would match names an
  admin did not mean;
- an exact name, with no ``*``, where a row stands for one tool (an SDK tool accepted for one agent).

Input is checked at the boundary, against an allow-list of what is valid (ASVS 5.0 V2.2.1). Rows kept before
are not checked again on read; changing one checks it.
"""

from __future__ import annotations

import re

PATTERN_MAX = 128
STARS_MAX = 4
_ALLOWED = re.compile(r"[A-Za-z0-9_.:*-]+")


def check_pattern(value: str, *, exact: bool = False) -> str:
    """*value* when it is a valid tool name pattern (an exact name with *exact*); else ``ValueError``."""
    if not 1 <= len(value) <= PATTERN_MAX:
        msg = f"A tool pattern has 1 to {PATTERN_MAX} characters."
        raise ValueError(msg)
    if not _ALLOWED.fullmatch(value):
        msg = "A tool pattern holds letters, digits and _ . : - and * only."
        raise ValueError(msg)
    if exact and "*" in value:
        msg = "This needs the tool's exact name, without *."
        raise ValueError(msg)
    if "**" in value:
        msg = "A tool pattern never has two * in a row."
        raise ValueError(msg)
    if value.count("*") > STARS_MAX:
        msg = f"A tool pattern has at most {STARS_MAX} *."
        raise ValueError(msg)
    return value


def only_stars(value: str) -> bool:
    """Whether *value* matches every tool name (``*``, ``**`` is refused anyway)."""
    return set(value) == {"*"}

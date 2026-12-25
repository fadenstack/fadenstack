"""Whether the packet-filter rule for the service account is active, as the root job last said.

``pf.status`` is written by the root job ``com.fadenstack.pf`` (``darwin_pf.py``)
beside the marker, outside the service's own folder. It counts only when the
file and its folder belong to root and cannot be written by others, the answer
is fresh, and it names the rules that are installed (``anchor_sha`` is the
sha256 of ``expected.rules``, itself root's). Anything unreadable is "not
active"; :func:`inactive_reason` never raises.

A last answer that was "active" and is only old is a :class:`Late`: the job was
held up (a busy Mac, one that slept) and nobody said that the rule is gone, which
stays loaded in the kernel without the job. The manager waits a while for the
next answer before it acts on it; every other reason counts at once.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path

from faden_agent import darwin_pf

STATUS_PATH = Path("/var/db/fadenstack/pf.status")
EXPECTED_PATH = Path("/Library/Fadenstack/pf/expected.rules")
#: How old a status may be, and how far ahead of this clock.
MAX_AGE_S = 30.0
MAX_FUTURE_S = 5.0
#: How long the manager waits for the next answer once the last one is late: before it stops an engine, and
#: before it refuses a start. Then it fails closed (ASVS 5.0 V16.5.3).
LATE_STOP_S = 60.0
LATE_START_S = 30.0


class Late(str):
    """Why the rule is not known to be active when its last answer was "active" and only its time is off."""

    __slots__ = ()


def root_owned(st: os.stat_result) -> bool:
    return st.st_uid == 0


def _file_problem(path: Path, owner_ok: Callable[[os.stat_result], bool]) -> str | None:
    """Why *path* or its folder cannot be trusted as root's (None when they can)."""
    try:
        st = os.lstat(path)
        folder = os.lstat(path.parent)
    except OSError as exc:
        return f"{path} cannot be read ({exc.strerror})"
    if not stat.S_ISREG(st.st_mode):
        return f"{path} is not a regular file"
    if not owner_ok(st):
        return f"{path} is not owned by root"
    if st.st_mode & 0o022:
        return f"{path} can be written by others"
    if not stat.S_ISDIR(folder.st_mode) or not owner_ok(folder):
        return f"{path.parent} is not owned by root"
    if folder.st_mode & 0o022:
        return f"{path.parent} can be written by others"
    return None


def inactive_reason(
    status_path: Path = STATUS_PATH,
    expected_path: Path = EXPECTED_PATH,
    *,
    now: Callable[[], float] = time.time,
    owner_ok: Callable[[os.stat_result], bool] = root_owned,
) -> str | None:
    """Why the rule is not known to be active, or None when it is. Never raises."""
    try:
        return _inactive_reason(status_path, expected_path, now, owner_ok)
    except Exception as exc:  # noqa: BLE001 - what cannot be read is not active
        return f"the status could not be checked ({type(exc).__name__})"


def _inactive_reason(
    status_path: Path, expected_path: Path, now: Callable[[], float], owner_ok: Callable[[os.stat_result], bool]
) -> str | None:
    if not os.path.lexists(status_path):
        return "no status from the packet-filter job"
    problem = _file_problem(status_path, owner_ok)
    if problem:
        return problem
    try:
        status = darwin_pf.parse_status(status_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return "the status file cannot be read"
    if status.get("enabled") != "1":
        return "pf is not enabled"
    if status.get("rules_match") != "1":
        return "the loaded rules do not match the installed ones"
    try:
        checked = float(status.get("checked", ""))
    except ValueError:
        return "the status has no time"
    problem = _file_problem(expected_path, owner_ok)
    if problem:
        return problem
    try:
        sha = hashlib.sha256(expected_path.read_bytes()).hexdigest()
    except OSError:
        return "the installed rules cannot be read"
    if status.get("anchor_sha") != sha:
        return "the status is for other rules than the installed ones"
    # Last, so that "late" says that everything else about the answer is right.
    age = now() - checked
    if age > MAX_AGE_S:
        return Late(f"the status is {int(age)} s old")
    if age < -MAX_FUTURE_S:
        return Late("the status is dated in the future")
    return None


def age_text(status_path: Path = STATUS_PATH, *, now: Callable[[], float] = time.time) -> str:
    """For ``faden-agent status``: how long ago the root job last checked (empty when unknown)."""
    try:
        checked = float(darwin_pf.parse_status(status_path.read_text(encoding="utf-8")).get("checked", ""))
    except (OSError, ValueError, UnicodeError):
        return ""
    return str(max(0, int(now() - checked)))

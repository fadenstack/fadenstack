"""Reading the packet-filter status: when the rule counts as active.

The status file is read from a temporary folder with an owner check the test can set (a file of the
test's own counts as root's only where the test says so).
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

from faden_agent import __main__ as agent_main
from faden_agent.native import packet_filter

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX native worker")

ME = os.getuid()


# ── the status file ───────────────────────────────────────────────


class Status:
    """A status file and the rules it names, in a temporary folder."""

    def __init__(self, tmp_path: Path) -> None:
        self.folder = tmp_path / "state"
        self.rules_folder = tmp_path / "pf"
        self.folder.mkdir()
        self.rules_folder.mkdir()
        self.path = self.folder / "pf.status"
        self.expected = self.rules_folder / "expected.rules"
        self.expected.write_text("pass out quick proto { tcp udp } user 452 keep state\n")
        self.clock = 1_000_000.0
        self.write()

    def sha(self) -> str:
        return hashlib.sha256(self.expected.read_bytes()).hexdigest()

    def write(self, **changes: object) -> None:
        fields = {"enabled": 1, "rules_match": 1, "checked": int(self.clock) - 2, "anchor_sha": self.sha(), **changes}
        self.path.write_text("".join(f"{k}={v}\n" for k, v in fields.items() if v is not None))
        self.path.chmod(0o644)

    def why(self, **kw: object) -> str | None:
        kw.setdefault("owner_ok", lambda st: st.st_uid == ME)
        return packet_filter.inactive_reason(self.path, self.expected, now=lambda: self.clock, **kw)


@pytest.fixture()
def status(tmp_path: Path) -> Status:
    return Status(tmp_path)


def test_a_fresh_status_of_the_installed_rules_is_active(status: Status) -> None:
    assert status.why() is None


def test_a_file_of_your_own_is_not_root_s_by_default(status: Status) -> None:
    assert "not owned by root" in (status.why(owner_ok=packet_filter.root_owned) or "")


def test_a_missing_status_is_not_active(status: Status) -> None:
    status.path.unlink()
    assert "no status" in status.why()


@pytest.mark.parametrize(("age", "active"), [(0, True), (29, True), (30, True), (31, False), (3600, False)])
def test_a_status_older_than_thirty_seconds_is_late(status: Status, age: int, active: bool) -> None:
    status.write(checked=int(status.clock) - age)
    assert (status.why() is None) is active
    if not active:
        assert f"{age} s old" in status.why()
        assert isinstance(status.why(), packet_filter.Late)


@pytest.mark.parametrize("changes", [
    {"enabled": 0}, {"rules_match": 0}, {"anchor_sha": "0" * 64}, {"checked": None}, {"checked": "soon"},
])
def test_an_old_status_that_says_more_than_its_age_is_not_only_late(status: Status, changes: dict) -> None:
    status.write(**{"checked": int(status.clock) - 3600, **changes})
    assert status.why() is not None and not isinstance(status.why(), packet_filter.Late)


def test_an_old_status_that_others_can_write_is_not_only_late(status: Status) -> None:
    status.write(checked=int(status.clock) - 3600)
    status.path.chmod(0o666)
    assert "can be written by others" in status.why() and not isinstance(status.why(), packet_filter.Late)


@pytest.mark.parametrize(("ahead", "active"), [(4, True), (5, True), (6, False), (600, False)])
def test_a_status_dated_in_the_future_by_more_than_five_seconds_is_not_active(
    status: Status, ahead: int, active: bool
) -> None:
    status.write(checked=int(status.clock) + ahead)
    assert (status.why() is None) is active
    if not active:
        assert "future" in status.why() and isinstance(status.why(), packet_filter.Late)


def test_a_status_that_others_can_write_is_not_active(status: Status) -> None:
    for mode, who in ((0o664, "group"), (0o646, "others")):
        status.path.chmod(mode)
        assert "can be written by others" in status.why(), who
    status.path.chmod(0o644)
    assert status.why() is None


def test_a_status_in_a_folder_that_others_can_write_is_not_active(status: Status) -> None:
    status.folder.chmod(0o775)
    assert str(status.folder) in status.why()
    status.folder.chmod(0o755)
    status.rules_folder.chmod(0o777)
    assert str(status.rules_folder) in status.why()
    status.rules_folder.chmod(0o755)


def test_a_status_that_is_a_link_is_not_active(status: Status, tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    status.path.rename(real)
    status.path.symlink_to(real)
    assert "not a regular file" in status.why()


@pytest.mark.parametrize(("field", "text"), [
    ("enabled", "pf is not enabled"), ("rules_match", "do not match"),
])
def test_a_status_that_says_off_or_mismatched_is_not_active(status: Status, field: str, text: str) -> None:
    status.write(**{field: 0})
    assert text in status.why()


def test_a_status_for_other_rules_than_the_installed_ones_is_not_active(status: Status) -> None:
    status.expected.write_text("pass in quick all\n")
    assert "other rules" in status.why()
    status.write(anchor_sha="0" * 64)
    assert "other rules" in status.why()


def test_the_installed_rules_must_be_root_s_too(status: Status) -> None:
    status.expected.chmod(0o666)
    assert "can be written by others" in status.why()
    status.expected.chmod(0o644)
    status.expected.unlink()
    assert "cannot be read" in status.why()


@pytest.mark.parametrize("content", ["", "enabled=1\n", "garbage", "checked=soon\nenabled=1\nrules_match=1\n"])
def test_a_status_that_makes_no_sense_is_not_active(status: Status, content: str) -> None:
    status.path.write_text(content)
    assert status.why() is not None


def test_an_unreadable_status_is_not_active_and_never_raises(status: Status) -> None:
    status.path.chmod(0)
    try:
        assert status.why() is not None
    finally:
        status.path.chmod(0o644)

    def boom(_st: os.stat_result) -> bool:
        raise RuntimeError("odd")

    assert "could not be checked" in status.why(owner_ok=boom)
    assert packet_filter.inactive_reason(Path("/nonexistent/pf.status"), Path("/nonexistent/x")) is not None


def test_the_manager_reads_the_real_places_by_default() -> None:
    assert str(packet_filter.STATUS_PATH) == "/var/db/fadenstack/pf.status"
    assert str(packet_filter.EXPECTED_PATH) == "/Library/Fadenstack/pf/expected.rules"
    assert packet_filter.MAX_AGE_S == 30 and packet_filter.MAX_FUTURE_S == 5
    assert packet_filter.LATE_STOP_S == 60 and packet_filter.LATE_START_S == 30


def test_the_status_line_says_active_with_its_age_or_not_active_with_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(packet_filter, "inactive_reason", lambda: None)
    monkeypatch.setattr(packet_filter, "age_text", lambda: "3")
    assert agent_main._packet_filter_line() == "  Packet filter: active (checked 3 s ago)"
    monkeypatch.setattr(packet_filter, "inactive_reason", lambda: "pf is not enabled")
    assert agent_main._packet_filter_line() == "  Packet filter: NOT active: pf is not enabled"

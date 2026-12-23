"""The packet-filter rule for the Mac service account: its text, its callers, its install and removal, its check.

Everything runs against a temporary root, a stand-in runner and, for the check script, fake ``pfctl``,
``shasum`` and ``logger`` programs. Nothing here needs root or touches the real packet filter; the real
rule is proven on the installed service.
"""

from __future__ import annotations

import os
import plistlib
import re
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from faden_agent import darwin_pf as pf
from faden_agent import darwin_service as ds
from faden_agent.darwin_service import Layout, Result
from tests.test_darwin_service import Clock, FakeMac, _binary, _ready, _svc, layout, mac  # noqa: F401 - fixtures

VERSION = "0.2.12"
ME, MY_GROUP = os.getuid(), os.getgid()

# The job script runs against BSD stat and /usr/sbin/chown, which a Linux host does not have; the Mac gate runs these.
MAC_GATE_ONLY = pytest.mark.skipif(
    sys.platform != "darwin", reason="macOS only (BSD stat, /usr/sbin/chown); runs in the Mac gate"
)


# ── the anchor's text ─────────────────────────────────────────────


def test_the_anchor_text_for_v4_and_v6_callers() -> None:
    text = pf.anchor_text(452, ["2001:db8::5", "192.0.2.10", "192.0.2.9"], 9468)
    assert text == (
        "table <faden_loop> const { 127.0.0.1 ::1 }\n"
        "table <faden_callers> const { 192.0.2.9 192.0.2.10 2001:db8::5 }\n"
        "pass out quick proto { tcp udp } user 452 keep state\n"
        "pass in quick proto tcp from <faden_callers> to port 8100:8999 user 452 keep state\n"
        "pass in quick proto tcp from <faden_callers> to port 9468 user 452 keep state\n"
        "block drop in quick proto { tcp udp } from ! <faden_loop> user 452\n"
    )


def test_the_metrics_port_comes_from_the_configuration() -> None:
    assert "to port 9999 user 452" in pf.anchor_text(452, ["192.0.2.9"], 9999)
    assert "9468" not in pf.anchor_text(452, ["192.0.2.9"], 9999)
    # Disabled (0) or inside the model range: no rule of its own.
    for port in (0, 8500):
        lines = pf.anchor_text(452, ["192.0.2.9"], port).splitlines()
        assert len([ln for ln in lines if ln.startswith("pass in")]) == 1


def test_the_block_rule_has_no_family_covers_tcp_and_udp_and_negates_a_table_only() -> None:
    text = pf.anchor_text(450, ["192.0.2.9"], 9468)
    block = next(ln for ln in text.splitlines() if ln.startswith("block"))
    assert block == "block drop in quick proto { tcp udp } from ! <faden_loop> user 450"
    assert "inet" not in block and "inet6" not in block
    for line in text.splitlines():
        assert "! {" not in line and "!{" not in line  # a negated list is not what pf means by it


def test_with_no_callers_nothing_is_let_in_from_outside() -> None:
    text = pf.anchor_text(452, [], 9468)
    assert "pass in" not in text and "faden_callers" not in text
    assert "block drop in quick proto { tcp udp } from ! <faden_loop> user 452" in text


def test_the_anchor_sorts_after_apples_own() -> None:
    assert "200.AirDrop" < "250.ApplicationFirewall" < pf.ANCHOR.split("/", 1)[1]
    assert pf.ANCHOR == "com.apple/280.Fadenstack"


# ── the callers ───────────────────────────────────────────────────


def _fake_resolver(table: dict[str, list[str]]):  # noqa: ANN202
    def getaddrinfo(host, port, **_kw):  # noqa: ANN001, ANN202
        if host not in table:
            raise socket.gaierror(8, "nodename nor servname provided, or not known")
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in table[host]]

    return getaddrinfo


def test_a_host_gives_every_v4_and_v6_address_once_normalized() -> None:
    resolver = _fake_resolver({"backend.example": ["192.0.2.7", "2001:DB8:0:0::7", "2001:db8::7", "fe80::1%en0"]})
    assert pf.resolve("backend.example", getaddrinfo=resolver) == ["192.0.2.7", "2001:db8::7", "fe80::1"]


def test_an_unresolvable_host_is_an_error_naming_it() -> None:
    with pytest.raises(pf.CallerError, match="'nowhere.example'"):
        pf.resolve("nowhere.example", getaddrinfo=_fake_resolver({}))


def test_the_callers_are_ordered_v4_first_without_repeats() -> None:
    assert pf.order(["2001:db8::1", "192.0.2.10", "192.0.2.9", "192.0.2.9"]) == ["192.0.2.9", "192.0.2.10", "2001:db8::1"]


# ── the install ───────────────────────────────────────────────────


def _activate(mac: FakeMac, layout: Layout, tmp_path: Path, settings: pf.PfSettings | None, content: bytes = b"b") -> Clock:
    identity = _ready(mac, layout) if ds.SERVICE_USER not in mac.users else _svc()
    clock = Clock()
    ds.activate(mac, layout, identity, _binary(tmp_path, content), VERSION,
                say=lambda _m: None, sleep=clock.sleep, clock=clock, packet_filter=settings)
    return clock


def test_activate_writes_the_files_and_the_job_before_the_agent_job_starts(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9", "2001:db8::9"], 9468))
    assert mac.pf_events == ["bootstrap-pf", "bootstrap-agent"]
    uid = ME
    assert layout.pf_anchor_file.read_text() == pf.anchor_text(uid, ["192.0.2.9", "2001:db8::9"], 9468)
    assert layout.pf_callers.read_text() == "192.0.2.9\n2001:db8::9\n"
    assert layout.pf_script.read_text() == pf.CHECK_SCRIPT
    assert oct(layout.pf_dir.stat().st_mode & 0o777) == "0o755"
    assert oct(layout.pf_script.stat().st_mode & 0o777) == "0o755"
    for path in (layout.pf_anchor_file, layout.pf_callers, layout.pf_plist):
        assert oct(path.stat().st_mode & 0o777) == "0o644"
    job = plistlib.loads(layout.pf_plist.read_bytes())
    assert job["Label"] == "com.fadenstack.pf" and job["RunAtLoad"] is True and job["StartInterval"] == 10
    assert job["ProgramArguments"] == ["/bin/sh", "/Library/Fadenstack/pf/check.sh"]
    assert layout.real(layout.pf_plist) == "/Library/LaunchDaemons/com.fadenstack.pf.plist"
    # the files are given to root:wheel
    owned = [c for c in mac.calls if c[0] == ds.CHOWN and c[-1].startswith(str(layout.pf_dir))]
    assert {c[-1] for c in owned} >= {str(layout.pf_anchor_file), str(layout.pf_callers), str(layout.pf_script)}
    assert all(c[2] == "0:0" for c in owned)


def test_the_agent_job_is_not_started_when_the_status_never_comes_up(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    mac.pf_comes_up = False
    with pytest.raises(ds.DarwinServiceError, match=r"did not come up within 15 s.*The service was not started"):
        _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    assert mac.pf_events == ["bootstrap-pf"] and not mac.loaded


def test_a_status_that_says_pf_is_off_or_the_rules_differ_does_not_count(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    for line, why in (("enabled=0\nrules_match=1\n", "pf is not enabled"),
                      ("enabled=1\nrules_match=0\n", "do not match")):
        mac.pf_loaded = False
        mac.pf_events.clear()
        original = mac._write_pf_status

        def stale(line: str = line) -> None:
            original()
            layout.pf_status.write_text(line + "checked=1\nanchor_sha=x\n")

        mac._write_pf_status = stale  # type: ignore[method-assign]
        with pytest.raises(ds.DarwinServiceError, match=why):
            _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
        assert "bootstrap-agent" not in mac.pf_events
        mac._write_pf_status = original  # type: ignore[method-assign]


def test_an_old_status_and_old_rules_are_removed_before_the_job_starts(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    mac.pf_comes_up = False
    layout.pf_status.write_text("enabled=1\nrules_match=1\nchecked=1\nanchor_sha=old\n")
    with pytest.raises(ds.DarwinServiceError, match="did not come up"):
        _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.10"], 9468), content=b"other")
    assert not layout.pf_status.exists()
    assert "192.0.2.10" not in layout.pf_expected.read_text() and layout.pf_expected.read_text().startswith("pass out")
    assert layout.pf_callers.read_text() == "192.0.2.10\n"


def test_activate_with_no_settings_keeps_the_callers_the_last_install_stored(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    _activate(mac, layout, tmp_path, None, content=b"next")
    assert layout.pf_callers.read_text() == "192.0.2.9\n"


def test_a_pf_folder_that_others_can_write_is_refused(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    identity = _ready(mac, layout)
    layout.pf_dir.mkdir()
    layout.pf_dir.chmod(0o777)
    with pytest.raises(ds.DarwinServiceError, match="writable only by it"):
        ds.activate(mac, layout, identity, _binary(tmp_path, b"b"), VERSION, say=lambda _m: None,
                    packet_filter=pf.PfSettings(["192.0.2.9"], 9468))
    assert mac.pf_events == []


def test_stop_leaves_the_rule_and_its_job_alone(mac: FakeMac, layout: Layout, tmp_path: Path) -> None:  # noqa: F811
    _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    mac.calls.clear()
    ds.stop(mac, layout)
    assert mac.pf_loaded and layout.pf_plist.exists() and layout.pf_dir.exists()
    assert not [c for c in mac.calls if c[0] == ds.PFCTL]


def test_the_installer_records_the_reference_from_the_file_it_wrote(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    recorded = layout.pf_expected.read_text()
    assert recorded == "".join(ln + "\n" for ln in layout.pf_anchor_file.read_text().splitlines() if ln.startswith(("pass", "block")))
    assert oct(layout.pf_expected.stat().st_mode & 0o777) == "0o644"
    calls = [c[1:] for c in mac.calls if c[0] == ds.PFCTL]
    parse = next(i for i, c in enumerate(calls) if "-nvf" in c)
    load = next(i for i, c in enumerate(calls) if "-f" in c)
    assert parse < load


def test_the_installer_refuses_when_the_parse_and_the_readback_differ(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    mac.pf_readback_differs = True
    with pytest.raises(ds.DarwinServiceError, match="not the ones in the rule file.*The service was not started"):
        _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    assert not layout.pf_expected.exists()
    assert mac.pf_events == [] and not mac.loaded


def test_the_installer_refuses_a_table_that_is_not_the_callers_file(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    original = mac.run

    def run(argv, **kw):  # noqa: ANN001, ANN202
        if argv[0] == ds.PFCTL and argv[3:4] == ["-t"] and argv[4] == "faden_callers":
            return Result(0, "   198.51.100.1\n")
        return original(argv, **kw)

    mac.run = run  # type: ignore[method-assign]
    with pytest.raises(ds.DarwinServiceError, match="faden_callers"):
        _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    assert not layout.pf_expected.exists() and mac.pf_events == []


def test_the_installer_refuses_a_rule_file_pf_does_not_parse(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    original = mac.run

    def run(argv, **kw):  # noqa: ANN001, ANN202
        if argv[0] == ds.PFCTL and "-nvf" in argv:
            return Result(1, "", "syntax error")
        return original(argv, **kw)

    mac.run = run  # type: ignore[method-assign]
    with pytest.raises(ds.DarwinServiceError, match="did not accept the rule.*syntax error"):
        _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    assert mac.pf_events == []


# ── the removal ───────────────────────────────────────────────────


def _installed(mac: FakeMac, layout: Layout, tmp_path: Path) -> None:  # noqa: F811
    _activate(mac, layout, tmp_path, pf.PfSettings(["192.0.2.9"], 9468))
    layout.pf_token.write_text("1111\n2222\n")
    layout.pf_token.chmod(0o600)
    mac.calls.clear()


def _pfctl(mac: FakeMac) -> list[list[str]]:
    return [c[1:] for c in mac.calls if c[0] == ds.PFCTL]


def test_uninstall_removes_the_job_the_plist_the_folder_flushes_and_releases_tokens(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    _installed(mac, layout, tmp_path)
    mac.pf_enabled_after = False
    said: list[str] = []
    clock = Clock()
    assert ds.uninstall(mac, layout, say=said.append, sleep=clock.sleep) is True
    assert not mac.pf_loaded
    for gone in (layout.pf_plist, layout.pf_dir, layout.pf_status, layout.pf_token):
        assert not gone.exists(), gone
    calls = _pfctl(mac)
    assert ["-a", "com.apple/280.Fadenstack", "-F", "rules"] in calls
    assert ["-a", "com.apple/280.Fadenstack", "-F", "Tables"] in calls
    assert [c[c.index("-F") + 1] for c in calls if "-F" in c] == ["rules", "Tables"]  # never "all"
    assert ["-X", "1111"] in calls and ["-X", "2222"] in calls
    assert not any("-d" in c for c in calls)
    assert not any("still enabled" in line for line in said)


def test_uninstall_says_plainly_when_pf_stays_on_for_someone_else(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    _installed(mac, layout, tmp_path)
    mac.pf_enabled_after = True
    said: list[str] = []
    ds.uninstall(mac, layout, say=said.append, sleep=Clock().sleep)
    assert any("pf is still enabled" in line and "left as it is" in line for line in said)
    assert not any("-d" in c for c in _pfctl(mac))


def test_uninstall_releases_every_line_of_the_token_file_and_flushes_only_the_anchors_rules_and_tables(
    mac: FakeMac, layout: Layout, tmp_path: Path  # noqa: F811
) -> None:
    _installed(mac, layout, tmp_path)
    layout.pf_token.write_text("3333\n1111\n2222\n")
    assert ds.uninstall(mac, layout, say=lambda _m: None, sleep=Clock().sleep) is True
    calls = _pfctl(mac)
    assert [c for c in calls if c[0] == "-X"] == [["-X", "3333"], ["-X", "1111"], ["-X", "2222"]]
    flushes = [c for c in calls if "-F" in c]
    assert flushes == [["-a", "com.apple/280.Fadenstack", "-F", "rules"], ["-a", "com.apple/280.Fadenstack", "-F", "Tables"]]
    assert not any("all" in c for c in calls)


@pytest.mark.parametrize("module", [pf, ds])
def test_no_code_path_flushes_everything_pf_holds(module) -> None:  # noqa: ANN001
    text = Path(module.__file__).read_text()
    assert not re.search(r"""-F["',\s]+all\b""", text, re.IGNORECASE), module.__name__


@pytest.mark.parametrize("token_file", ["missing", "empty", "junk"])
def test_uninstall_copes_with_no_tokens(mac: FakeMac, layout: Layout, tmp_path: Path, token_file: str) -> None:  # noqa: F811
    _installed(mac, layout, tmp_path)
    layout.pf_token.unlink()
    if token_file == "empty":
        layout.pf_token.write_text("")
    elif token_file == "junk":
        layout.pf_token.write_text("\nnot a number\n")
    assert ds.uninstall(mac, layout, say=lambda _m: None, sleep=Clock().sleep) is True
    assert not any(c[0] == "-X" for c in _pfctl(mac))
    assert not layout.pf_dir.exists()


def test_an_anchor_that_cannot_be_flushed_is_reported_as_left(mac: FakeMac, layout: Layout, tmp_path: Path) -> None:  # noqa: F811
    _installed(mac, layout, tmp_path)
    original = mac.run

    def run(argv, **kw):  # noqa: ANN001, ANN202
        if argv[0] == ds.PFCTL and "-F" in argv:
            return Result(1, "", "pfctl: Operation not permitted")
        return original(argv, **kw)

    mac.run = run  # type: ignore[method-assign]
    said: list[str] = []
    assert ds.uninstall(mac, layout, say=said.append, sleep=Clock().sleep) is False
    assert any("Could not remove the rules of anchor com.apple/280.Fadenstack" in line for line in said)


# ── the check script, run with sh against fake tools ──────────────

FAKE_PFCTL = textwrap.dedent(
    '''\
    #!/bin/sh
    # A stand-in for pfctl: state in files under $FAKE_PF.
    PATH=/usr/bin:/bin
    d=$FAKE_PF
    echo "$*" >> "$d/calls"
    if [ "$1" = "-s" ] && [ "$2" = "info" ]; then
      if [ "$(cat "$d/enabled")" = 1 ]; then echo "Status: Enabled for 0 days 00:00:09"; else echo "Status: Disabled"; fi
      exit 0
    fi
    if [ "$1" = "-E" ]; then
      if [ -e "$d/E_fails" ]; then echo "pfctl: /dev/pf: Operation not permitted" >&2; exit 1; fi
      n=$(cat "$d/counter"); n=$((n + 1)); echo $n > "$d/counter"
      echo $n >> "$d/active"; echo 1 > "$d/enabled"
      echo "pf enabled" >&2; echo "Token : $n" >&2
      exit 0
    fi
    if [ "$1" = "-X" ]; then
      if grep -qx "$2" "$d/X_fails" 2>/dev/null; then echo "pfctl: Unable to release token" >&2; exit 1; fi
      grep -vx "$2" "$d/active" > "$d/active.new"; mv "$d/active.new" "$d/active"
      if [ ! -s "$d/active" ] && [ ! -e "$d/held_by_other" ]; then echo 0 > "$d/enabled"; fi
      exit 0
    fi
    if [ "$1" = "-a" ]; then
      shift 2
      case "$1" in
        -s) [ -e "$d/rules" ] && cat "$d/rules"; exit 0 ;;
        -f)
          [ -e "$d/load_fails" ] && exit 1
          grep -E '^(pass|block)' "$2" > "$d/rules"
          for t in faden_loop faden_callers; do
            sed -n "s/^table <$t> const { \\(.*\\) }.*/\\1/p" "$2" | tr ' ' '\\n' > "$d/table.$t"
          done
          exit 0 ;;
        -t) [ -s "$d/table.$2" ] && sed 's/^/   /' "$d/table.$2"; exit 0 ;;
      esac
    fi
    exit 0
    '''
)
FAKE_SHASUM = '#!/bin/sh\necho "sha-$(/usr/bin/wc -c < "$3" | /usr/bin/tr -d " ")  $3"\n'
FAKE_LOGGER = '#!/bin/sh\nPATH=/usr/bin:/bin\necho "$*" >> "$FAKE_PF/log"\n'
#: Records what it was asked to move, then does it.
FAKE_MV = '#!/bin/sh\necho "$*" >> "$FAKE_PF/mv"\nexec /bin/mv "$@"\n'


class Box:
    """A temporary root with the script's inputs and the fake tools; ``run()`` is one run of the job."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "root"
        self.fake = tmp_path / "fake"
        self.bin = tmp_path / "bin"
        self.pf_dir = self.root / "Library" / "Fadenstack" / "pf"
        self.state = self.root / "var" / "db" / "fadenstack"
        self.log_dir = self.root / "var" / "log" / "fadenstack"
        self.log_file = self.log_dir / "pf.log"
        for folder in (self.fake, self.bin, self.pf_dir, self.state, self.log_dir):
            folder.mkdir(parents=True, exist_ok=True)
        for name, text in (("pfctl", FAKE_PFCTL), ("shasum", FAKE_SHASUM), ("logger", FAKE_LOGGER), ("mv", FAKE_MV)):
            self.tool(name, text)
        (self.fake / "enabled").write_text("0\n")
        (self.fake / "counter").write_text("0\n")
        (self.fake / "active").write_text("")
        self.put(self.pf_dir / "check.sh", pf.CHECK_SCRIPT, 0o755)
        self.put(self.pf_dir / "fadenstack.anchor", pf.anchor_text(452, ["192.0.2.9", "2001:db8::9"], 9468))
        self.put(self.pf_dir / "callers", pf.callers_text(["192.0.2.9", "2001:db8::9"]))
        # what the installer records: the rules of the anchor file, as pfctl prints them back
        anchor = (self.pf_dir / "fadenstack.anchor").read_text()
        self.put(self.pf_dir / "expected.rules", "".join(ln + "\n" for ln in anchor.splitlines() if ln.startswith(("pass", "block"))))
        self.env = {
            "PATH": "/nonexistent",
            "FAKE_PF": str(self.fake),
            "FADEN_PF_PFCTL": str(self.bin / "pfctl"), "FADEN_PF_SHASUM": str(self.bin / "shasum"),
            "FADEN_PF_LOGGER": str(self.bin / "logger"), "FADEN_PF_MV": str(self.bin / "mv"),
            "FADEN_PF_DIR": str(self.pf_dir), "FADEN_PF_TOP": str(self.root / "Library"),
            "FADEN_PF_STATE_DIR": str(self.state),
            "FADEN_PF_LOG_FILE": str(self.log_file), "FADEN_PF_LOG_OWNER": f"{ME}:{MY_GROUP}",
            "FADEN_PF_DATE": "/bin/date", "FADEN_PF_STAT": "/usr/bin/stat", "FADEN_PF_CHOWN": "/usr/sbin/chown",
            "FADEN_PF_ROOT_UID": str(ME), "FADEN_PF_ROOT_GID": str(self.pf_dir.stat().st_gid),  # new folders take their parent's group
        }

    def tool(self, name: str, text: str) -> None:
        self.put(self.bin / name, text, 0o755)

    @staticmethod
    def put(path: Path, text: str, mode: int = 0o644) -> None:
        path.write_text(text)
        path.chmod(mode)

    def run(self) -> dict[str, str]:
        done = subprocess.run(["/bin/sh", str(self.pf_dir / "check.sh")], env=self.env, capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr
        return pf.parse_status((self.state / "pf.status").read_text())

    def calls(self) -> list[str]:
        path = self.fake / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def loads(self) -> int:
        return sum(1 for c in self.calls() if " -f " in f" {c} ")

    def log(self) -> list[str]:
        path = self.fake / "log"
        return path.read_text().splitlines() if path.exists() else []

    def tokens(self) -> list[str]:
        return [t for t in (self.state / "pf.token").read_text().split() if t]

    def active(self) -> list[str]:
        return (self.fake / "active").read_text().split()

    @property
    def enabled(self) -> bool:
        return (self.fake / "enabled").read_text().strip() == "1"


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _sha_of_fake(path: Path) -> str:
    return f"sha-{len(path.read_bytes())}"


@MAC_GATE_ONLY
def test_the_first_run_loads_and_enables_what_the_installer_recorded(box: Box) -> None:
    recorded = (box.pf_dir / "expected.rules").read_text()
    status = box.run()
    assert (status["enabled"], status["rules_match"]) == ("1", "1")
    assert status["anchor_sha"] == _sha_of_fake(box.pf_dir / "expected.rules")
    assert abs(int(status["checked"]) - __import__("time").time()) < 30
    assert (box.pf_dir / "expected.rules").read_text() == recorded  # the script never writes it
    assert box.tokens() == ["1"] and box.active() == ["1"]
    assert oct((box.state / "pf.token").stat().st_mode & 0o777) == "0o600"
    assert oct((box.state / "pf.status").stat().st_mode & 0o777) == "0o644"
    assert "-a com.apple/280.Fadenstack -f " + str(box.pf_dir / "fadenstack.anchor") in box.calls()


@MAC_GATE_ONLY
def test_a_missing_expected_rules_gives_rules_match_zero_with_no_load_and_no_write(box: Box) -> None:
    (box.pf_dir / "expected.rules").unlink()
    status = box.run()
    assert status["rules_match"] == "0" and status["anchor_sha"] == ""
    assert box.loads() == 0 and "-E" not in box.calls() and not (box.state / "pf.token").exists()
    assert not (box.pf_dir / "expected.rules").exists()
    assert any("nothing is loaded" in line for line in box.log())


@MAC_GATE_ONLY
def test_an_empty_callers_file_with_a_live_callers_table_gives_rules_match_zero(box: Box) -> None:
    box.run()
    (box.pf_dir / "callers").write_text("")
    (box.pf_dir / "fadenstack.anchor").write_text(pf.anchor_text(452, [], 9468))
    (box.fake / "table.faden_callers").write_text("192.0.2.9\n")
    (box.fake / "load_fails").write_text("")  # the reload cannot fix it
    status = box.run()
    assert status["rules_match"] == "0"
    assert any("callers table differs" in line for line in box.log())


@MAC_GATE_ONLY
def test_a_second_run_with_everything_in_place_changes_nothing(box: Box) -> None:
    box.run()
    box.run()
    assert box.loads() == 1 and box.active() == ["1"] and box.tokens() == ["1"]


@MAC_GATE_ONLY
def test_pf_found_disabled_is_reported_then_reloaded_with_one_token(box: Box) -> None:
    box.run()
    (box.fake / "enabled").write_text("0\n")
    (box.fake / "held_by_other").write_text("")  # releasing our token must not decide pf's state
    status = box.run()
    assert (status["enabled"], status["rules_match"]) == ("1", "1")
    assert any("pf was disabled" in line and "-t fadenstack-pf" in line for line in box.log())
    assert box.loads() == 2
    assert box.active() == ["2"] and box.tokens() == ["2"]  # the old one released, only the new one held


@MAC_GATE_ONLY
def test_the_new_reference_is_taken_before_the_old_one_is_released(box: Box) -> None:
    box.run()
    (box.fake / "enabled").write_text("0\n")
    box.run()
    calls = box.calls()
    enables = [i for i, c in enumerate(calls) if c == "-E"]
    assert calls.count("-E") == 2 and calls.index("-X 1") > enables[-1]
    assert calls.index("-a com.apple/280.Fadenstack -f " + str(box.pf_dir / "fadenstack.anchor")) < enables[0]
    assert box.tokens() == ["2"] and box.active() == ["2"]


@MAC_GATE_ONLY
def test_an_enable_that_fails_keeps_the_old_token_file_and_logs_it(box: Box) -> None:
    box.run()
    before = (box.state / "pf.token").read_text()
    (box.fake / "enabled").write_text("0\n")
    (box.fake / "E_fails").write_text("")
    status = box.run()
    assert (box.state / "pf.token").read_text() == before == "1\n"
    assert not any(c.startswith("-X") for c in box.calls())  # nothing released: the old reference stays
    assert any("gave no token" in line and "left as it was" in line for line in box.log())
    assert status["enabled"] == "0"
    assert oct((box.state / "pf.token").stat().st_mode & 0o777) == "0o600"


@MAC_GATE_ONLY
def test_an_enable_that_gives_no_token_keeps_the_old_token_file_and_logs_it(box: Box) -> None:
    box.run()
    (box.fake / "enabled").write_text("0\n")
    box.tool("pfctl", FAKE_PFCTL.replace('echo "Token : $n" >&2', 'echo "pf enabled" >&2'))
    box.run()
    assert box.tokens() == ["1"] and (box.state / "pf.token").read_text() == "1\n"
    assert not any(c.startswith("-X") for c in box.calls())
    assert any("gave no token" in line for line in box.log())


@MAC_GATE_ONLY
def test_a_release_that_fails_stays_in_the_file_and_the_next_pass_tries_again(box: Box) -> None:
    box.run()
    (box.fake / "enabled").write_text("0\n")
    (box.fake / "held_by_other").write_text("")
    (box.fake / "X_fails").write_text("1\n")
    box.run()
    assert box.tokens() == ["2", "1"] and (box.state / "pf.token").read_text() == "2\n1\n"  # the current one is line 1
    assert box.active() == ["1", "2"] or box.active() == ["2", "1"]
    assert any("releasing pf token 1 failed" in line for line in box.log())
    assert oct((box.state / "pf.token").stat().st_mode & 0o777) == "0o600"
    before = box.calls().count("-X 1")
    box.run()  # still failing: it tries, and keeps the line
    assert box.calls().count("-X 1") == before + 1 and box.tokens() == ["2", "1"]
    assert box.loads() == 2  # no reload was needed for that
    (box.fake / "X_fails").unlink()
    box.run()
    assert box.tokens() == ["2"] and (box.state / "pf.token").read_text() == "2\n" and box.active() == ["2"]
    assert oct((box.state / "pf.token").stat().st_mode & 0o777) == "0o600"


@MAC_GATE_ONLY
def test_a_reload_while_a_release_is_pending_tries_the_pending_one_again_and_keeps_the_new_current(box: Box) -> None:
    box.run()
    (box.fake / "held_by_other").write_text("")
    (box.fake / "X_fails").write_text("1\n")
    (box.fake / "rules").write_text("something else\n")
    box.run()
    assert box.tokens() == ["2", "1"]
    (box.fake / "rules").write_text("something else again\n")
    box.run()  # a new reference (3); 2 is released, 1 still cannot be
    assert box.tokens() == ["3", "1"] and "2" not in box.active()


@MAC_GATE_ONLY
def test_a_token_file_that_others_can_write_is_not_read(box: Box) -> None:
    box.run()
    (box.state / "pf.token").write_text("1\n77\n")
    (box.state / "pf.token").chmod(0o666)
    box.run()
    assert not any(c == "-X 77" for c in box.calls())


@MAC_GATE_ONLY
def test_many_reloads_never_hold_more_than_one_token(box: Box) -> None:
    box.run()
    for _ in range(4):
        (box.fake / "rules").write_text("something else\n")
        box.run()
        assert len(box.active()) == 1 and len(box.tokens()) == 1


@MAC_GATE_ONLY
def test_rules_that_differ_are_reloaded_and_the_reason_is_logged(box: Box) -> None:
    box.run()
    (box.fake / "rules").write_text("pass in quick all\n")
    status = box.run()
    assert (status["enabled"], status["rules_match"]) == ("1", "1")
    assert any(line.startswith("-t fadenstack-pf anchor rules differ") for line in box.log())
    assert box.loads() == 2


@MAC_GATE_ONLY
def test_a_callers_table_that_differs_is_reloaded_and_the_reason_is_logged(box: Box) -> None:
    box.run()
    (box.fake / "table.faden_callers").write_text("198.51.100.1\n")
    status = box.run()
    assert status["rules_match"] == "1"
    assert any("callers table differs" in line for line in box.log())
    assert (box.fake / "table.faden_callers").read_text().split() == ["192.0.2.9", "2001:db8::9"]


@MAC_GATE_ONLY
def test_the_loopback_table_is_checked_too(box: Box) -> None:
    box.run()
    (box.fake / "table.faden_loop").write_text("127.0.0.1\n")
    box.run()
    assert any("loopback table differs" in line for line in box.log())


@MAC_GATE_ONLY
def test_a_load_that_fails_leaves_rules_match_at_zero(box: Box) -> None:
    box.run()
    (box.fake / "rules").write_text("pass in quick all\n")
    (box.fake / "load_fails").write_text("")
    status = box.run()
    assert status["enabled"] == "1" and status["rules_match"] == "0"
    assert any("loading the anchor failed" in line for line in box.log())


@MAC_GATE_ONLY
def test_pf_disabled_and_unloadable_says_enabled_zero(box: Box) -> None:
    box.run()
    (box.fake / "enabled").write_text("0\n")
    (box.fake / "load_fails").write_text("")
    # pfctl -E would still enable pf; make it refuse as well
    box.tool("pfctl", FAKE_PFCTL.replace('if [ "$1" = "-E" ]; then', 'if [ "$1" = "-E" ]; then exit 1'))
    status = box.run()
    assert (status["enabled"], status["rules_match"]) == ("0", "0")


@MAC_GATE_ONLY
@pytest.mark.parametrize("name", ["check.sh", "fadenstack.anchor", "callers", "expected.rules"])
@pytest.mark.parametrize("how", ["group", "others", "link"])
def test_an_input_that_others_can_write_stops_the_load(box: Box, name: str, how: str) -> None:
    box.run()
    path = box.pf_dir / name
    before = box.loads()
    (box.fake / "enabled").write_text("0\n")  # a reason to load, were the inputs trusted
    if how == "link":
        real = path.with_name(name + ".real")
        path.rename(real)
        path.symlink_to(real)
    else:
        path.chmod(0o664 if how == "group" else 0o646)
    status = box.run()
    assert status["rules_match"] == "0"
    assert box.loads() == before and status["anchor_sha"] == ""
    assert any("nothing is loaded" in line and line.startswith("-t fadenstack-pf") for line in box.log())


@MAC_GATE_ONLY
@pytest.mark.parametrize("where", ["pf", "Fadenstack", "Library"])
def test_a_folder_above_the_inputs_that_others_can_write_stops_the_load(box: Box, where: str) -> None:
    box.run()
    folder = {"pf": box.pf_dir, "Fadenstack": box.pf_dir.parent, "Library": box.pf_dir.parent.parent}[where]
    before = box.loads()
    (box.fake / "enabled").write_text("0\n")
    folder.chmod(0o775)
    try:
        status = box.run()
    finally:
        folder.chmod(0o755)
    assert status["rules_match"] == "0" and box.loads() == before
    assert any("nothing is loaded" in line for line in box.log())


@MAC_GATE_ONLY
def test_a_file_owned_by_someone_else_is_not_root_s(box: Box) -> None:
    box.run()
    (box.state / "pf.status").unlink()
    box.env["FADEN_PF_ROOT_UID"] = str(ME + 1)  # as if the files belonged to a user, not to root
    done = subprocess.run(["/bin/sh", str(box.pf_dir / "check.sh")], env=box.env, check=False, capture_output=True)
    assert done.returncode == 0
    assert any("nothing is loaded" in line for line in box.log())
    assert box.loads() == 1  # no load by this run
    assert not (box.state / "pf.status").exists()  # the state folder is not root's either: no status at all


@MAC_GATE_ONLY
def test_a_state_folder_that_others_can_write_gets_no_status(box: Box) -> None:
    box.run()
    (box.state / "pf.status").unlink()
    box.state.chmod(0o777)
    try:
        done = subprocess.run(["/bin/sh", str(box.pf_dir / "check.sh")], env=box.env, check=False, capture_output=True)
    finally:
        box.state.chmod(0o755)
    assert done.returncode == 0 and not (box.state / "pf.status").exists()
    assert any("is not owned by root: no status written" in line for line in box.log())


@MAC_GATE_ONLY
def test_the_status_is_replaced_by_a_rename_in_its_own_folder(box: Box) -> None:
    box.run()
    moves = (box.fake / "mv").read_text().splitlines()
    status_moves = [m.split() for m in moves if str(box.state / "pf.status") in m]
    assert status_moves, moves
    flag, source, target = status_moves[-1]
    assert flag == "-f" and target == str(box.state / "pf.status")
    assert Path(source).parent == box.state and Path(source).name.startswith("pf.status.tmp.")
    assert [p.name for p in box.state.iterdir() if ".tmp" in p.name] == []  # nothing left over


@MAC_GATE_ONLY
def test_a_pass_that_loads_the_anchor_writes_a_dated_line_to_the_log_file(box: Box) -> None:
    box.run()
    lines = box.log_file.read_text().splitlines()
    assert lines and all(re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S", line) for line in lines)
    assert any("pf was disabled" in line for line in lines)
    assert oct(box.log_file.stat().st_mode & 0o777) == "0o640"
    assert any("pf was disabled" in line and "-t fadenstack-pf" in line for line in box.log())  # logger is still called


@MAC_GATE_ONLY
def test_a_link_at_the_log_path_gets_no_line_and_is_not_followed(box: Box, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("kept\n")
    box.log_file.symlink_to(target)
    box.run()
    assert target.read_text() == "kept\n" and box.log_file.is_symlink()
    assert any("pf was disabled" in line for line in box.log())  # logger is still called


def test_the_script_takes_every_tool_from_a_variable_with_an_absolute_default() -> None:
    defaults = dict(
        line.split("=${", 1)[1].rstrip("}").split(":-", 1)
        for line in pf.CHECK_SCRIPT.splitlines()
        if line.startswith(("PFCTL=", "SHASUM=", "MV=", "RM=", "LOGGER=", "DATE=", "SORT=", "SED=", "STAT="))
    )
    assert {v for _k, v in defaults.items()} >= {
        "/sbin/pfctl", "/usr/bin/shasum", "/bin/mv", "/usr/bin/logger", "/bin/date",
    }
    assert all(v.startswith("/") for v in defaults.values())
    # no bare command name is run: every tool is called through its variable or is a shell builtin
    for line in pf.CHECK_SCRIPT.splitlines():
        stripped = line.strip()
        assert not stripped.startswith(("pfctl ", "cat ", "date ", "mv ", "logger ", "shasum "))


def test_the_script_reads_nothing_of_the_services() -> None:
    assert "/var/db/fadenstack/agent" not in pf.CHECK_SCRIPT and "source " not in pf.CHECK_SCRIPT
    assert not any(line.strip().startswith(". ") for line in pf.CHECK_SCRIPT.splitlines())


def test_the_script_has_the_log_tag_and_the_three_reasons() -> None:
    for text in ("fadenstack-pf", "pf was disabled", "anchor rules differ", "callers table differs"):
        assert text in pf.CHECK_SCRIPT
    assert sys.platform  # (the script itself is run above)


# ── the join: callers taken at install ────────────────────────────

from faden_agent import __main__ as agent_main  # noqa: E402
from tests.test_darwin_cli import on_a_mac, runner  # noqa: E402, F401 - fixtures


@pytest.fixture()
def joined(on_a_mac: list[str], runner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):  # noqa: ANN001, ANN201, F811
    """A join on a Mac whose ``activate`` runs the real packet-filter install against the stand-in launchd."""
    layout = Layout(tmp_path / "root", root_uid=ME)
    fake = FakeMac()
    fake.layout = layout
    monkeypatch.setattr(ds, "Layout", lambda: layout)
    seen: dict[str, object] = {}

    def activate(_runner, lay, identity, _source, _version, **kw):  # noqa: ANN001, ANN202
        on_a_mac.append("activate")
        seen["settings"] = kw["packet_filter"]
        ds.install_packet_filter(fake, lay, ds.Identity(ds.SERVICE_USER, ME, MY_GROUP), kw["packet_filter"],
                                 say=lambda _m: None, sleep=Clock().sleep, clock=Clock())

    monkeypatch.setattr(ds, "activate", activate)
    monkeypatch.setattr(agent_main, "_save_env_file", lambda env: Path("/dev/null"))
    monkeypatch.setattr(agent_main, "_local_addresses", lambda: {"192.0.2.77"})
    runner.rc = agent_main._DARWIN_JOIN_MEMBER
    monkeypatch.setattr(agent_main, "_PF_CALLERS", None)

    async def never(_config):  # noqa: ANN001, ANN202
        raise AssertionError("root ran the join")

    monkeypatch.setattr(agent_main, "_join_flow", never)
    seen["layout"] = layout
    return seen


def _dns(monkeypatch: pytest.MonkeyPatch, table: dict[str, list[str]]) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver(table))


def test_the_join_stores_every_address_of_the_backend_and_of_each_caller(
    joined: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _dns(monkeypatch, {
        "backend.example": ["192.0.2.7", "2001:db8::7"],
        "gateway.example": ["192.0.2.20"],
        "prom.example": ["198.51.100.4", "2001:db8::44"],
    })
    agent_main.cmd_join("http://backend.example:8000", callers=["gateway.example", "prom.example"])
    layout: Layout = joined["layout"]  # type: ignore[assignment]
    assert layout.pf_callers.read_text().split() == [
        "192.0.2.7", "192.0.2.20", "198.51.100.4", "2001:db8::7", "2001:db8::44",
    ]
    assert joined["settings"].metrics_port == 9468
    shown = capsys.readouterr().out
    assert "192.0.2.7" in shown and "2001:db8::44" in shown  # the list is printed at join


def test_a_loopback_backend_adds_nothing(joined: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _dns(monkeypatch, {"localhost": ["127.0.0.1", "::1"]})
    agent_main.cmd_join("http://localhost:8000")
    layout: Layout = joined["layout"]  # type: ignore[assignment]
    assert layout.pf_callers.read_text() == ""
    assert "pass in" not in layout.pf_anchor_file.read_text()


def test_a_loopback_backend_still_takes_the_callers_given(joined: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _dns(monkeypatch, {"localhost": ["127.0.0.1"], "gateway.example": ["192.0.2.20"]})
    agent_main.cmd_join("http://localhost:8000", callers=["gateway.example"])
    layout: Layout = joined["layout"]  # type: ignore[assignment]
    assert layout.pf_callers.read_text() == "192.0.2.20\n"


def test_an_unresolvable_caller_fails_the_join_with_a_sentence(
    joined: dict, on_a_mac: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _dns(monkeypatch, {"backend.example": ["192.0.2.7"]})
    with pytest.raises(SystemExit) as stop:
        agent_main.cmd_join("http://backend.example:8000", callers=["typo.example"])
    assert stop.value.code == 1
    assert "Could not resolve 'typo.example' to an address" in capsys.readouterr().out
    assert "activate" not in on_a_mac and "join-as-service" not in on_a_mac


def test_a_backend_on_this_mac_keeps_its_address_and_the_output_says_so(
    joined: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _dns(monkeypatch, {"this-mac.example": ["192.0.2.77"]})
    agent_main.cmd_join("http://this-mac.example:8000")
    layout: Layout = joined["layout"]  # type: ignore[assignment]
    assert layout.pf_callers.read_text() == "192.0.2.77\n"
    assert "192.0.2.77 is in that list (the backend's host is this Mac)" in capsys.readouterr().out


def test_a_start_without_a_join_keeps_the_stored_callers_and_reads_the_metrics_port(
    joined: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout: Layout = joined["layout"]  # type: ignore[assignment]
    layout.pf_callers.parent.mkdir(parents=True)
    layout.pf_callers.write_text("192.0.2.9\n")
    settings = agent_main._darwin_pf_settings({"FADEN_NODE_AGENT_NATIVE_METRICS_PORT": "9999"})
    assert settings.callers == ["192.0.2.9"] and settings.metrics_port == 9999


def test_the_join_takes_caller_more_than_once() -> None:
    monkey = pytest.MonkeyPatch()
    seen: dict[str, object] = {}
    monkey.setattr(agent_main, "cmd_join", lambda backend, **kw: seen.update(backend=backend, **kw))
    monkey.setattr(sys, "argv", ["faden-agent", "join", "http://b:8000", "--caller", "a.example", "--caller", "b.example"])
    try:
        agent_main.main()
    finally:
        monkey.undo()
    assert seen["callers"] == ["a.example", "b.example"]

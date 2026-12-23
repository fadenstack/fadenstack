"""The Mac service: its account, files, launchd job, upgrade and uninstall.

A stand-in runner plays dscl, dseditgroup, launchctl, chown and pkill, and
every path lives under a temporary root, so nothing here touches a real
account, job or system directory.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from faden_agent import __version__
from faden_agent import darwin_service as ds
from faden_agent.darwin_service import Layout, Result

VERSION = "0.2.12"
#: The tests cannot chown, so "root" and the service account are this user: what is
#: checked is that root's code never reaches into the service's directory.
ME, MY_GROUP = os.getuid(), os.getgid()


def _svc() -> ds.Identity:
    return ds.Identity(ds.SERVICE_USER, ME, MY_GROUP)


class FakeMac:
    """A directory service and a launchd, as far as darwin_service uses them."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, str]] = {"_oahd": {"UniqueID": "441", "PrimaryGroupID": "441"}}
        self.groups: dict[str, dict[str, str]] = {"com.apple.access_remote_ae": {"PrimaryGroupID": "400"}}
        self.directory_names: set[str] = set()
        self.member_of: set[str] = set()
        self.calls: list[list[str]] = []
        self.fail_on: tuple[str, ...] | None = None
        self.unwritable = False
        self.mkdirs: list[tuple[list[str], int | None, int | None]] = []
        # launchd
        self.loaded = False
        self.healthy_builds: set[str] | None = None  # None: every build is healthy
        self.layout: Layout | None = None
        self.pid = 0
        self.runs = 0
        self.last_exit: int | None = None
        self.version_out = f"faden-agent {VERSION}"
        self.bootstrap_fails_for: set[str] = set()
        self.search_fails = False
        # the packet-filter job and pfctl
        self.pf_loaded = False
        self.pf_comes_up = True  # False: the job loads but never writes a status
        self.pf_enabled_after = True  # `pfctl -s info` after the removal
        self.pf_readback_differs = False  # what pf reports back is not what the file says
        self.pf_loaded_rules = ""
        self.pf_tables: dict[str, list[str]] = {}
        self.pf_events: list[str] = []  # "bootstrap-pf", "bootstrap-agent", in order

    # what darwin_service sees
    def run(self, argv, *, uid=None, gid=None) -> Result:  # noqa: ANN001
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if self.fail_on and tuple(argv[: len(self.fail_on)]) == self.fail_on:
            return Result(1, "", "eDSPermissionError")
        prog = argv[0]
        if prog == ds.DSCL:
            return self._dscl(argv[1:])
        if prog == ds.DSEDITGROUP:
            return Result(0 if argv[-1] in self.member_of else 1)
        if prog == ds.LAUNCHCTL:
            return self._launchctl(argv[1:])
        if prog == ds.PFCTL:
            if argv[3:4] == ["-nvf"]:
                return Result(0, "".join(ln + "\n" for ln in Path(argv[4]).read_text().splitlines() if ln.startswith(("pass", "block"))))
            if argv[3:4] == ["-f"]:
                text = Path(argv[4]).read_text()
                self.pf_loaded_rules = "".join(ln + "\n" for ln in text.splitlines() if ln.startswith(("pass", "block")))
                if self.pf_readback_differs:
                    self.pf_loaded_rules += "pass in quick all\n"
                import re as _re  # noqa: PLC0415
                self.pf_tables = {m.group(1): m.group(2).split() for m in _re.finditer(r"table <(\w+)> const \{ (.*) \}", text)}
                return Result(0)
            if argv[3:5] == ["-s", "rules"]:
                return Result(0, self.pf_loaded_rules)
            if argv[3:4] == ["-t"]:
                return Result(0, "".join(f"   {a}\n" for a in self.pf_tables.get(argv[4], [])))
            if argv[1:3] == ["-s", "info"]:
                return Result(0, "Status: Enabled for 0 days 00:01:00\n" if self.pf_enabled_after else "Status: Disabled\n")
            return Result(0)
        if prog == ds.MKDIR:
            self.mkdirs.append((argv, uid, gid))
            if self.unwritable:
                return Result(1, "", "Permission denied")
            os.mkdir(argv[-1], int(argv[2], 8))
            os.chmod(argv[-1], int(argv[2], 8))
            return Result(0)
        if prog in (ds.TOUCH, ds.TEST):
            return Result(1 if self.unwritable else 0)
        if prog == ds.DITTO:  # -x -k archive folder
            assert os.stat(argv[-1]).st_mode & 0o777 == 0o700
            program = Path(argv[-1]) / "Fadenstack Agent.app" / "Contents" / "MacOS" / "fadenstack-agent"
            program.parent.mkdir(parents=True)
            program.write_bytes(Path(argv[3]).read_bytes())
            return Result(0)
        if prog == ds.ID:
            return Result(0, "_fadenagent everyone localaccounts com.apple.sharepoint.group.1 _lpoperator\n")
        if prog == ds.PGREP:
            return Result(1)
        if argv[1:] == ["--version"]:
            return Result(0, self.version_out + "\n")
        return Result(0)

    def _dscl(self, args: list[str]) -> Result:
        as_plist = args[0] == "-plist"
        if as_plist:
            args = args[1:]
        node, verb = args[0], args[1]
        if verb == "-read":
            collection, name = args[2].strip("/").split("/")
            table = self.users if collection == "Users" else self.groups
            if name not in table:
                return Result(56, "", "<dscl_cmd> DS Error: -14136 (eDSRecordNotFound)")
            record = {"RecordName": name, **table[name]}
            wanted = args[3:] or list(record)
            if not as_plist:  # only the existence check reads text
                return Result(0, "".join(f"{a}: {record[a]}\n" for a in wanted if a in record))
            # As real dscl writes it: IsHidden is a native attribute, the rest standard.
            out = {
                ("dsAttrTypeNative:" if a == "IsHidden" else "dsAttrTypeStandard:") + a: [record[a]]
                for a in wanted if a in record
            }
            return Result(0, plistlib.dumps(out).decode())
        if verb == "-search":
            if self.search_fails:
                return Result(70, "", "eDSNodeNotFound")
            collection, attr, value = args[2].strip("/"), args[3], args[4]
            if attr == "RecordName":
                return Result(0, f"{value}\t\tRecordName = (\n    {value}\n)\n" if value in self.directory_names else "")
            table = self.users if collection == "Users" else self.groups
            hits = [n for n, rec in table.items() if rec.get(attr) == value]
            return Result(0, "".join(f"{n}\t\t{attr} = (\n    {value}\n)\n" for n in hits))
        if verb in ("-create", "-delete"):
            assert node == "."
            collection, name = args[2].strip("/").split("/")
            table = self.users if collection == "Users" else self.groups
            if verb == "-delete":
                table.pop(name, None)
            else:
                rec = table.setdefault(name, {})
                if len(args) > 3:
                    rec[args[3]] = args[4]
            return Result(0)
        raise AssertionError(args)

    def _build_now(self) -> str | None:
        assert self.layout is not None
        try:
            return os.readlink(self.layout.current)
        except OSError:
            return None

    def _write_pf_status(self) -> None:
        assert self.layout is not None
        layout = self.layout
        expected = layout.pf_dir / "expected.rules"
        layout.pf_status.write_text(
            f"enabled=1\nrules_match=1\nchecked=1\nanchor_sha={ds._sha256(expected)}\n"
        )

    def _pf_launchctl(self, args: list[str]) -> Result:
        verb = args[0]
        if verb == "print":
            return Result(0, f"system/{ds.PF_LABEL} = {{\n}}\n") if self.pf_loaded else Result(113, "", "Could not find service")
        if verb == "bootstrap":
            self.pf_loaded = True
            self.pf_events.append("bootstrap-pf")
            if self.pf_comes_up:
                self._write_pf_status()
            return Result(0)
        if verb == "bootout":
            self.pf_loaded = False
        return Result(0)

    def _launchctl(self, args: list[str]) -> Result:
        verb = args[0]
        if ds.PF_LABEL in " ".join(args):
            return self._pf_launchctl(args)
        if verb == "bootstrap":
            self.pf_events.append("bootstrap-agent")
        if verb == "print":
            if not self.loaded:
                return Result(113, "", "Could not find service")
            healthy = self.healthy_builds is None or self._build_now() in self.healthy_builds
            if not healthy:  # crash-looping: a new process each look, a failed exit
                self.runs += 1
                self.pid += 1
                self.last_exit = 1
            exit_text = "(never exited)" if self.last_exit is None else str(self.last_exit)
            return Result(0, f"system/{ds.LABEL} = {{\n\tpid = {self.pid}\n\truns = {self.runs}\n"
                             f"\tlast exit code = {exit_text}\n}}\n")
        if verb == "bootstrap":
            if self._build_now() in self.bootstrap_fails_for:
                return Result(5, "", "Bootstrap failed: 5: Input/output error")
            self.loaded, self.pid, self.runs, self.last_exit = True, 1000, 1, None
            return Result(0)
        if verb == "bootout":
            self.loaded = False
            return Result(0)
        return Result(0)

    def verbs(self, prog: str) -> list[str]:
        return [c[1] for c in self.calls if c[0] == prog]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture()
def mac(tmp_path: Path) -> FakeMac:
    fake = FakeMac()
    fake.layout = Layout(tmp_path / "root", root_uid=ME)
    return fake


@pytest.fixture()
def layout(mac: FakeMac) -> Layout:
    assert mac.layout is not None
    return mac.layout


def _install_account(mac: FakeMac, layout: Layout, number: int = 452) -> None:
    mac.users[ds.SERVICE_USER] = {
        "UniqueID": str(number), "PrimaryGroupID": str(number), "UserShell": "/usr/bin/false",
        "IsHidden": "1", "NFSHomeDirectory": layout.real(layout.state_dir), "Password": "*",
        "RealName": "Fadenstack Node Agent",
    }
    mac.groups[ds.SERVICE_USER] = {"PrimaryGroupID": str(number)}
    layout.marker.parent.mkdir(parents=True, exist_ok=True)
    layout.marker.write_text(f"name={ds.SERVICE_USER}\nid={number}\n")


# ── the account ───────────────────────────────────────────────────


class TestTheAccount:
    def test_a_new_account_is_hidden_unprivileged_and_takes_the_first_free_id(
        self, mac: FakeMac, layout: Layout
    ) -> None:
        mac.users["someone"] = {"UniqueID": "450"}
        mac.groups["something"] = {"PrimaryGroupID": "451"}
        identity = ds.ensure_account(mac, layout, VERSION, environ={})
        assert (identity.uid, identity.gid) == (452, 452)
        user = mac.users[ds.SERVICE_USER]
        assert user["UniqueID"] == user["PrimaryGroupID"] == "452"
        assert user["IsHidden"] == "1"
        assert user["UserShell"] == "/usr/bin/false"
        assert user["Password"] == "*"
        assert user["NFSHomeDirectory"] == "/var/db/fadenstack/agent"
        assert mac.groups[ds.SERVICE_USER]["PrimaryGroupID"] == "452"
        assert ds.read_marker(layout)["id"] == "452"
        # recorded, not refused: inherited through nested groups
        assert "com.apple.sharepoint.group.1" in identity.groups

    def test_the_marker_is_written_before_the_account_exists(self, mac: FakeMac, layout: Layout) -> None:
        seen: list[bool] = []
        original = mac._dscl

        def spy(args: list[str]) -> Result:
            if args[1] == "-create":
                seen.append(layout.marker.exists())
            return original(args)

        mac._dscl = spy  # type: ignore[method-assign]
        ds.ensure_account(mac, layout, VERSION, environ={})
        assert seen and all(seen)

    def test_the_markers_directory_is_checked_before_it_is_used(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        os.chmod(elsewhere, 0o777)
        layout.marker.parent.parent.mkdir(parents=True)
        layout.marker.parent.symlink_to(elsewhere)
        with pytest.raises(ds.DarwinServiceError, match="not a directory owned by root"):
            ds.ensure_account(mac, layout, VERSION, environ={})
        assert oct(elsewhere.stat().st_mode & 0o777) == "0o777"
        assert ds.SERVICE_USER not in mac.users

    def test_a_fleet_range_is_honoured(self, mac: FakeMac, layout: Layout) -> None:
        identity = ds.ensure_account(mac, layout, VERSION, environ={ds.ID_RANGE_ENV: "420-425"})
        assert identity.uid == 420

    @pytest.mark.parametrize("bad", ["450", "500-510", "460-450", "100-120"])
    def test_a_malformed_range_is_refused(self, bad: str) -> None:
        with pytest.raises(ds.DarwinServiceError):
            ds.id_range({ds.ID_RANGE_ENV: bad})

    def test_a_full_range_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        for n in range(450, 500):
            mac.users[f"u{n}"] = {"UniqueID": str(n)}
        with pytest.raises(ds.DarwinServiceError, match="No UID/GID free"):
            ds.ensure_account(mac, layout, VERSION, environ={})
        assert ds.SERVICE_USER not in mac.users

    def test_an_account_fadenstack_did_not_create_is_never_used_or_changed(
        self, mac: FakeMac, layout: Layout
    ) -> None:
        mac.users[ds.SERVICE_USER] = {"UniqueID": "470", "PrimaryGroupID": "470"}
        with pytest.raises(ds.DarwinServiceError, match="did not create it"):
            ds.ensure_account(mac, layout, VERSION, environ={})
        assert ["-create"] not in [c[2:3] for c in mac.calls if c[0] == ds.DSCL]
        assert not any("-create" in c or "-delete" in c for c in mac.calls)

    def test_a_directory_account_of_that_name_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        mac.directory_names.add(ds.SERVICE_USER)
        with pytest.raises(ds.DarwinServiceError, match="directory account"):
            ds.ensure_account(mac, layout, VERSION, environ={})

    def test_an_upgrade_reuses_the_recorded_account(self, mac: FakeMac, layout: Layout) -> None:
        _install_account(mac, layout, 455)
        identity = ds.ensure_account(mac, layout, VERSION, environ={})
        assert identity.uid == 455
        assert not any("-create" in c for c in mac.calls)

    def test_an_account_whose_id_changed_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        _install_account(mac, layout, 455)
        mac.users[ds.SERVICE_USER]["UniqueID"] = "456"
        with pytest.raises(ds.DarwinServiceError, match="created it as 455"):
            ds.ensure_account(mac, layout, VERSION, environ={})

    def test_an_id_claimed_by_a_later_macos_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        _install_account(mac, layout, 455)
        mac.users["_newapple"] = {"UniqueID": "455"}
        with pytest.raises(ds.DarwinServiceError, match="also used by _newapple"):
            ds.ensure_account(mac, layout, VERSION, environ={})

    def test_an_account_with_a_login_shell_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        _install_account(mac, layout, 455)
        mac.users[ds.SERVICE_USER]["UserShell"] = "/bin/zsh"
        with pytest.raises(ds.DarwinServiceError, match="UserShell"):
            ds.ensure_account(mac, layout, VERSION, environ={})

    @pytest.mark.parametrize("group", ["admin", "staff", "com.apple.access_ssh"])
    def test_membership_of_a_privileged_group_is_refused(self, mac: FakeMac, layout: Layout, group: str) -> None:
        mac.member_of.add(group)
        with pytest.raises(ds.DarwinServiceError, match=group):
            ds.ensure_account(mac, layout, VERSION, environ={})

    def test_a_creation_that_fails_halfway_takes_back_what_it_made(self, mac: FakeMac, layout: Layout) -> None:
        mac.fail_on = (ds.DSCL, ".", "-create", f"/Users/{ds.SERVICE_USER}", "IsHidden")
        with pytest.raises(ds.DarwinServiceError):
            ds.ensure_account(mac, layout, VERSION, environ={})
        assert ds.SERVICE_USER not in mac.users
        assert ds.SERVICE_USER not in mac.groups
        assert not layout.marker.exists()

    def test_a_marker_left_without_an_account_is_replaced(self, mac: FakeMac, layout: Layout) -> None:
        layout.marker.parent.mkdir(parents=True)
        layout.marker.write_text("name=_fadenagent\nid=499\n")
        identity = ds.ensure_account(mac, layout, VERSION, environ={})
        assert identity.uid == 450
        assert ds.read_marker(layout)["id"] == "450"


# ── files and the job definition ──────────────────────────────────


def _chowns(mac: FakeMac) -> list[list[str]]:
    return [c for c in mac.calls if c[0] == ds.CHOWN]


class TestFiles:
    def test_a_fresh_state_dir_is_private_to_the_service_and_the_rest_is_roots(
        self, mac: FakeMac, layout: Layout
    ) -> None:
        ds.prepare_files(mac, layout, _svc())
        assert oct(layout.state_dir.stat().st_mode & 0o777) == "0o700"
        assert oct(layout.models.stat().st_mode & 0o777) == "0o700"
        assert oct(layout.library.stat().st_mode & 0o777) == "0o755"
        assert oct(layout.log_file.stat().st_mode & 0o777) == "0o640"
        owner = f"{ME}:{MY_GROUP}"
        chowns = _chowns(mac)
        # the two directories themselves, the models one first, and nothing recursive
        assert chowns.index([ds.CHOWN, "-h", owner, str(layout.models)]) < chowns.index(
            [ds.CHOWN, "-h", owner, str(layout.state_dir)]
        )
        assert all(c[1] == "-h" and "-R" not in c for c in chowns)
        assert not any(str(layout.library) in " ".join(c) for c in chowns)

    def test_an_existing_state_dir_is_only_checked(self, mac: FakeMac, layout: Layout) -> None:
        ds.prepare_files(mac, layout, _svc())
        (layout.state_dir / "state.json").write_text("{}")
        mac.calls.clear()
        ds.prepare_files(mac, layout, _svc())
        assert not any(str(layout.state_dir) in " ".join(c) for c in _chowns(mac))

    def test_a_fresh_install_gets_the_agents_temporary_folder_made_by_the_service(
        self, mac: FakeMac, layout: Layout
    ) -> None:
        ds.prepare_files(mac, layout, _svc())
        assert layout.agent_tmp == layout.state_dir / "tmp"
        assert oct(layout.agent_tmp.stat().st_mode & 0o777) == "0o700"
        assert layout.agent_tmp.stat().st_uid == ME
        assert mac.mkdirs == [([ds.MKDIR, "-m", "700", str(layout.agent_tmp)], ME, MY_GROUP)]

    def test_an_existing_install_without_the_temporary_folder_gets_it_as_the_service(
        self, mac: FakeMac, layout: Layout
    ) -> None:
        ds.prepare_files(mac, layout, _svc())
        layout.agent_tmp.rmdir()
        mac.mkdirs.clear()
        mac.calls.clear()
        ds.prepare_files(mac, layout, _svc())
        assert oct(layout.agent_tmp.stat().st_mode & 0o777) == "0o700"
        assert mac.mkdirs == [([ds.MKDIR, "-m", "700", str(layout.agent_tmp)], ME, MY_GROUP)]
        assert not any(str(layout.agent_tmp) in " ".join(c) for c in _chowns(mac))

    def test_an_existing_temporary_folder_is_only_checked(self, mac: FakeMac, layout: Layout) -> None:
        ds.prepare_files(mac, layout, _svc())
        (layout.agent_tmp / "_MEI123").mkdir()
        mac.mkdirs.clear()
        ds.prepare_files(mac, layout, _svc())
        assert mac.mkdirs == [] and (layout.agent_tmp / "_MEI123").is_dir()

    def test_a_temporary_folder_that_cannot_be_made_is_an_error_naming_it(self, mac: FakeMac, layout: Layout) -> None:
        mac.unwritable = True
        with pytest.raises(ds.DarwinServiceError, match="could not create its temporary folder .*agent/tmp"):
            ds.prepare_files(mac, layout, _svc())

    @pytest.mark.parametrize("plant", ["symlink", "file", "open mode", "other owner"])
    def test_a_temporary_folder_that_is_not_the_services_private_folder_is_refused(
        self, mac: FakeMac, layout: Layout, tmp_path: Path, plant: str
    ) -> None:
        ds.prepare_files(mac, layout, _svc())
        layout.agent_tmp.rmdir()
        identity = _svc()
        if plant == "symlink":
            target = tmp_path / "elsewhere"
            target.mkdir(mode=0o700)
            layout.agent_tmp.symlink_to(target)
        elif plant == "file":
            layout.agent_tmp.write_text("x")
        elif plant == "open mode":
            layout.agent_tmp.mkdir(mode=0o755)
            os.chmod(layout.agent_tmp, 0o755)
        else:
            layout.agent_tmp.mkdir(mode=0o700)
            identity = ds.Identity(ds.SERVICE_USER, ME + 1000, MY_GROUP + 1000)
        mac.mkdirs.clear()
        with pytest.raises(ds.DarwinServiceError, match="private directory"):
            ds.prepare_files(mac, layout, identity)
        assert mac.mkdirs == []

    def test_a_hardlink_planted_in_the_state_dir_is_never_touched(self, mac: FakeMac, layout: Layout,
                                                                  tmp_path: Path) -> None:
        """macOS lets any user hardlink a root-owned file; a recursive chown would hand it over."""
        identity = _svc()
        ds.prepare_files(mac, layout, identity)
        clock = Clock()
        _install_account(mac, layout, 452)
        ds.activate(mac, layout, identity, _binary(tmp_path, b"build"), VERSION,
                    say=lambda _m: None, sleep=clock.sleep, clock=clock)
        binary = layout.builds / ds.current_build(layout) / "faden-agent"  # type: ignore[operator]
        os.link(binary, layout.state_dir / "x")
        os.link(layout.plist, layout.state_dir / "y")
        planted = (layout.state_dir / "x", layout.state_dir / "y")
        before = [(os.lstat(p).st_mode, os.lstat(p).st_uid) for p in planted]
        mac.calls.clear()
        ds.prepare_files(mac, layout, identity)
        ds.activate(mac, layout, identity, _binary(tmp_path, b"build"), VERSION,
                    say=lambda _m: None, sleep=clock.sleep, clock=clock)
        touched = " ".join(" ".join(c) for c in _chowns(mac))
        assert str(layout.state_dir) not in touched
        # the planted inodes keep their owner and mode (root's binary and plist, on a Mac)
        assert [(os.lstat(p).st_mode, os.lstat(p).st_uid) for p in planted] == before
        # and the files root uses now are not the planted inodes: rewrites replace, never write through
        assert os.lstat(layout.plist).st_ino != os.lstat(planted[1]).st_ino

    def test_a_state_dir_replaced_by_a_symlink_is_refused_and_not_followed(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        target = tmp_path / "elsewhere"
        target.mkdir(mode=0o755)
        os.chmod(target, 0o755)
        layout.state_dir.parent.mkdir(parents=True)
        layout.state_dir.symlink_to(target)
        with pytest.raises(ds.DarwinServiceError, match="private directory"):
            ds.prepare_files(mac, layout, _svc())
        assert oct(target.stat().st_mode & 0o777) == "0o755"
        assert not any(str(layout.state_dir) in " ".join(c) for c in _chowns(mac))

    def test_a_models_symlink_inside_an_existing_state_dir_is_not_followed(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        ds.prepare_files(mac, layout, _svc())
        target = tmp_path / "root-dir"
        target.mkdir()
        os.chmod(target, 0o755)
        layout.models.rmdir()
        layout.models.symlink_to(target)
        ds.prepare_files(mac, layout, _svc())
        assert oct(target.stat().st_mode & 0o777) == "0o755"

    @pytest.mark.parametrize("left", ["empty", "with-models"])
    def test_a_hand_over_cut_short_is_finished(
        self, mac: FakeMac, layout: Layout, monkeypatch: pytest.MonkeyPatch, left: str
    ) -> None:
        """A run stopped between mkdir and chown leaves root's empty directory: finish it."""
        other = ds.Identity(ds.SERVICE_USER, ME + 1000, MY_GROUP + 1000)  # "root" is ME here
        layout.state_dir.mkdir(parents=True)
        if left == "with-models":
            layout.models.mkdir()
        monkeypatch.setattr(ds, "_check_service_dir", lambda *_a: None)  # the fake cannot chown
        monkeypatch.setattr(ds, "_service_log", lambda *_a: None)
        ds.prepare_files(mac, layout, other)
        owner = f"{ME + 1000}:{MY_GROUP + 1000}"
        assert [ds.CHOWN, "-h", owner, str(layout.models)] in _chowns(mac)
        assert [ds.CHOWN, "-h", owner, str(layout.state_dir)] in _chowns(mac)

    def test_a_root_state_dir_with_anything_in_it_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        other = ds.Identity(ds.SERVICE_USER, ME + 1000, MY_GROUP + 1000)
        layout.state_dir.mkdir(parents=True, mode=0o700)
        (layout.state_dir / "state.json").write_text("{}")
        with pytest.raises(ds.DarwinServiceError, match="private directory"):
            ds.prepare_files(mac, layout, other)
        assert not any(str(layout.state_dir) in " ".join(c) for c in _chowns(mac))

    def test_a_log_launchd_made_as_root_is_handed_over(self, mac: FakeMac, layout: Layout) -> None:
        other = ds.Identity(ds.SERVICE_USER, ME + 1000, MY_GROUP + 1000)
        layout.log_dir.mkdir(parents=True)
        layout.launchd_log.write_text("from launchd\n")
        os.chmod(layout.launchd_log, 0o644)
        ds._service_log(mac, layout, layout.launchd_log, other)
        assert oct(layout.launchd_log.stat().st_mode & 0o777) == "0o640"
        assert [ds.CHOWN, "-h", f"{ME + 1000}:{MY_GROUP + 1000}", str(layout.launchd_log)] in _chowns(mac)

    def test_a_state_dir_open_to_others_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        ds.prepare_files(mac, layout, _svc())
        os.chmod(layout.state_dir, 0o755)
        with pytest.raises(ds.DarwinServiceError, match="private directory"):
            ds.prepare_files(mac, layout, _svc())

    @pytest.mark.parametrize("plant", ["symlink", "hardlink"])
    def test_a_planted_log_file_is_refused(self, mac: FakeMac, layout: Layout, tmp_path: Path, plant: str) -> None:
        victim = tmp_path / "victim"
        victim.write_text("root's")
        layout.log_dir.mkdir(parents=True)
        os.chmod(layout.log_dir, 0o755)
        if plant == "symlink":
            layout.log_file.symlink_to(victim)
        else:
            os.link(victim, layout.log_file)
        with pytest.raises(ds.DarwinServiceError, match="plain log file"):
            ds.prepare_files(mac, layout, _svc())
        assert not any(str(layout.log_file) in " ".join(c) for c in _chowns(mac))

    def test_a_root_directory_others_can_write_is_refused(self, mac: FakeMac, layout: Layout) -> None:
        layout.library.mkdir(parents=True)
        os.chmod(layout.library, 0o775)
        with pytest.raises(ds.DarwinServiceError, match="owned by root and writable only by it"):
            ds.prepare_files(mac, layout, _svc())

    def test_a_root_directory_that_is_a_symlink_is_refused(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> None:
        (tmp_path / "real").mkdir()
        layout.library.parent.mkdir(parents=True)
        layout.library.symlink_to(tmp_path / "real")
        with pytest.raises(ds.DarwinServiceError, match="not a directory owned by root"):
            ds.prepare_files(mac, layout, _svc())

    def test_the_logs_are_rotated(self, mac: FakeMac, layout: Layout) -> None:
        ds.prepare_files(mac, layout, _svc())
        conf = layout.newsyslog.read_text()
        assert "/var/log/fadenstack/agent.log  _fadenagent:_fadenagent  640" in conf
        assert oct(layout.newsyslog.stat().st_mode & 0o777) == "0o644"
        assert "/var/log/fadenstack/pf.log  root:admin  640  7  1024  *  Z\n" in conf

    def test_the_probe_is_made_and_removed_by_the_service(self, mac: FakeMac, layout: Layout) -> None:
        ds.prepare_files(mac, layout, _svc())
        mac.calls.clear()
        ds.probe_state_dir(mac, layout, _svc())
        assert [c[0] for c in mac.calls] == [ds.TOUCH, ds.TEST, ds.RM]

    def test_a_state_dir_the_service_cannot_write_stops_the_join(self, mac: FakeMac, layout: Layout) -> None:
        ds.prepare_files(mac, layout, _svc())
        mac.unwritable = True
        with pytest.raises(ds.DarwinServiceError, match="Nothing was filed"):
            ds.probe_state_dir(mac, layout, _svc())

    def test_the_config_is_never_readable_by_others(
        self, mac: FakeMac, layout: Layout, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It can hold an enrollment token: 0600 from creation, 0640 only once it is the service's group."""
        _install_account(mac, layout, 452)
        ds.prepare_files(mac, layout, _svc())
        modes: list[int] = []
        real_open, real_chmod = ds.os.open, ds.os.chmod

        def opening(path, flags, mode=0o777, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
            if "agent.env" in str(path):
                modes.append(mode)
            return real_open(path, flags, mode, *a, **k)

        def chmodding(path, mode, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
            if "agent.env" in str(path):
                assert [ds.CHOWN, "-h", "0:452"] == [c for c in _chowns(mac) if "agent.env" in c[-1]][-1][:3]
                modes.append(mode)
            return real_chmod(path, mode, *a, **k)

        monkeypatch.setattr(ds.os, "open", opening)
        monkeypatch.setattr(ds.os, "chmod", chmodding)
        ds.write_env_file(mac, layout, "FADEN_NODE_AGENT_ENROLLMENT_TOKEN=tok\n")
        assert modes == [0o600, 0o640]
        assert oct(layout.env_file.stat().st_mode & 0o777) == "0o640"
        assert all(m & 0o007 == 0 for m in modes)


class TestThePlist:
    def test_is_the_reviewed_job_and_never_sets_number_of_files(self, layout: Layout) -> None:
        job = plistlib.loads(ds.plist_content(layout, ds.Identity(ds.SERVICE_USER, 452, 452)))
        assert job["Label"] == "com.fadenstack.agent"
        assert job["AssociatedBundleIdentifiers"] == ["com.fadenstack.agent"]
        assert job["UserName"] == job["GroupName"] == "_fadenagent"
        assert job["ProgramArguments"] == ["/Library/Fadenstack/agent/current/faden-agent", "run"]
        assert job["KeepAlive"] is True
        assert job["ThrottleInterval"] == 15
        assert job["ExitTimeOut"] == 45
        assert job["WorkingDirectory"] == job["EnvironmentVariables"]["HOME"] == "/var/db/fadenstack/agent"
        assert job["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
        assert job["EnvironmentVariables"]["TMPDIR"] == "/var/db/fadenstack/agent/tmp/"
        assert job["EnvironmentVariables"]["FADEN_NODE_AGENT_LOG_FILE"] == "/var/log/fadenstack/agent.log"
        assert "NumberOfFiles" not in str(job)
        assert "SoftResourceLimits" not in job and "HardResourceLimits" not in job


class TestTheApp:
    """System Settings lists a job under the app it names; the check's shell script under "sh" without one."""

    @pytest.fixture
    def archive(self, tmp_path: Path) -> Path:
        path = tmp_path / "agent-app.zip"
        path.write_bytes(b"app 1")
        return path

    def _pf_job(self, mac: FakeMac, layout: Layout) -> dict:
        ds.install_packet_filter(mac, layout, _svc(), ds.PfSettings(()), say=lambda _: None, sleep=lambda _: None)
        return plistlib.loads(layout.pf_plist.read_bytes())

    def test_is_placed_by_root_and_made_known_and_the_check_starts_through_it(
        self, mac: FakeMac, layout: Layout, archive: Path
    ) -> None:
        said: list[str] = []
        for content in (b"app 1", b"app 2"):  # an update replaces it
            archive.write_bytes(content)
            ds.install_app(mac, layout, archive, say=said.append)
            assert layout.app_program.read_bytes() == content
        assert said == []
        assert [p.name for p in layout.library.iterdir() if ".tmp" in p.name] == []
        assert [ds.LSREGISTER, "-f", str(layout.app)] in mac.calls
        verified = next(i for i, c in enumerate(mac.calls) if c[0] == ds.CODESIGN)
        owned = next(i for i, c in enumerate(mac.calls) if c[:4] == [ds.CHOWN, "-R", "-h", "0:0"])
        placed = next(i for i, c in enumerate(mac.calls) if c[0] == ds.LSREGISTER)
        assert verified < owned < placed
        assert mac.calls[verified][1:5] == ["--verify", "--strict", "-R", ds.APP_REQUIREMENT]
        assert ".tmp/" in mac.calls[verified][5]  # before it is moved into place
        job = self._pf_job(mac, layout)
        assert job["ProgramArguments"] == [
            "/Library/Fadenstack/Fadenstack Agent.app/Contents/MacOS/fadenstack-agent", "check-packet-filter"]
        assert job["AssociatedBundleIdentifiers"] == ["com.fadenstack.agent"]

    @pytest.mark.parametrize("broken", [ds.DITTO, ds.CODESIGN, ds.CHOWN])
    def test_a_failure_is_said_and_the_check_runs_as_before(
        self, mac: FakeMac, layout: Layout, archive: Path, broken: str
    ) -> None:
        said: list[str] = []
        mac.fail_on = (broken,)
        ds.install_app(mac, layout, archive, say=said.append)
        mac.fail_on = None
        assert len(said) == 1 and "without its name" in said[0]
        assert not layout.app.exists() and [p for p in layout.library.iterdir() if ".tmp" in p.name] == []
        job = self._pf_job(mac, layout)
        assert job["ProgramArguments"] == ["/bin/sh", "/Library/Fadenstack/pf/check.sh"]
        assert "AssociatedBundleIdentifiers" not in job

    def test_a_build_without_the_app_installs_without_it(self, mac: FakeMac, layout: Layout) -> None:
        assert ds.bundled_app() is None  # a source checkout
        ds.install_app(mac, layout, None)
        assert mac.calls == []

    def test_its_sources_name_what_the_installer_expects(self) -> None:
        folder = Path(ds.__file__).parents[1] / "macos" / "app"
        info = plistlib.loads((folder / "Info.plist").read_bytes())
        real = Layout()
        assert info["CFBundleIdentifier"] == ds.APP_ID
        assert info["CFBundleExecutable"] == real.app_program.name
        assert f"{info['CFBundleName']}.app" == real.app.name
        assert f'"{real.pf_script}"' in (folder / "main.c").read_text()
        assert f'identifier "{ds.APP_ID}"' in ds.APP_REQUIREMENT

    @pytest.mark.skipif(sys.platform != "darwin" or shutil.which("xcrun") is None, reason="needs a Mac with clang")
    def test_builds_signed_and_does_nothing_when_opened(self, tmp_path: Path) -> None:
        folder = Path(ds.__file__).parents[1] / "macos" / "app"
        out = tmp_path / "app.zip"
        env = {k: v for k, v in os.environ.items() if k != "FADEN_MAC_CODESIGN_IDENTITY"}
        subprocess.run(["/bin/sh", str(folder / "build.sh"), str(out)], check=True, env=env, capture_output=True)
        subprocess.run([ds.DITTO, "-x", "-k", str(out), str(tmp_path / "x")], check=True)
        app = tmp_path / "x" / Layout().app.name
        subprocess.run([ds.CODESIGN, "--verify", "--strict", str(app)], check=True)
        assert plistlib.loads((app / "Contents" / "Info.plist").read_bytes())["CFBundleVersion"] == __version__
        # Signed, but not by the publisher: the installer does not take it.
        refused = subprocess.run([ds.CODESIGN, "--verify", "--strict", "-R", ds.APP_REQUIREMENT, str(app)],
                                 capture_output=True, text=True, check=False)
        assert refused.returncode != 0 and "requirement" in refused.stderr
        done = subprocess.run([str(app / "Contents" / "MacOS" / "fadenstack-agent")], capture_output=True, check=False)
        assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")


class TestDirectorySearch:
    def test_a_failing_search_is_an_error_not_a_free_id(self, mac: FakeMac, layout: Layout) -> None:
        mac.search_fails = True
        with pytest.raises(ds.DarwinServiceError, match="Could not search"):
            ds.allocate_id(mac, 450, 499)

    def test_a_users_primary_group_number_is_not_free(self, mac: FakeMac) -> None:
        mac.users["someone"] = {"UniqueID": "600", "PrimaryGroupID": "450"}
        assert ds.allocate_id(mac, 450, 499) == 451


# ── activation, upgrade and rollback ──────────────────────────────


def _binary(tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / f"src-{len(content)}-{content[:4].hex()}" / "faden-agent"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _ready(mac: FakeMac, layout: Layout) -> ds.Identity:
    _install_account(mac, layout, 452)
    identity = _svc()
    ds.prepare_files(mac, layout, identity)
    return identity


class TestActivation:
    def test_a_first_start_stages_links_and_bootstraps_once(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        ds.activate(mac, layout, identity, _binary(tmp_path, b"build one"), VERSION,
                    say=lambda _m: None, sleep=clock.sleep, clock=clock)
        build = ds.current_build(layout)
        assert build is not None and build.startswith(f"{VERSION}-")
        assert (layout.builds / build / "faden-agent").read_bytes() == b"build one"
        assert os.readlink(layout.cli_link) == "/Library/Fadenstack/agent/current/faden-agent"
        assert oct(layout.plist.stat().st_mode & 0o777) == "0o644"
        assert mac.pf_events.count("bootstrap-agent") == 1
        assert clock.t >= ds.HEALTHY_FOR_SECONDS

    def test_the_cli_copy_of_an_older_install_becomes_a_link(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> None:
        identity = _ready(mac, layout)
        layout.cli_link.parent.mkdir(parents=True)
        layout.cli_link.write_bytes(b"old copy")
        clock = Clock()
        ds.activate(mac, layout, identity, _binary(tmp_path, b"b"), VERSION,
                    say=lambda _m: None, sleep=clock.sleep, clock=clock)
        assert layout.cli_link.is_symlink()

    def test_a_build_that_does_not_run_as_this_version_is_not_started_nor_kept(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        identity = _ready(mac, layout)
        mac.version_out = "faden-agent 0.0.1"
        source = _binary(tmp_path, b"b")
        with pytest.raises(ds.DarwinServiceError, match="does not run as agent"):
            ds.activate(mac, layout, identity, source, VERSION, say=lambda _m: None)
        assert "bootstrap" not in mac.verbs(ds.LAUNCHCTL)
        assert [p.name for p in layout.builds.iterdir()] == []
        # a retry checks again rather than trusting what is there
        with pytest.raises(ds.DarwinServiceError, match="does not run as agent"):
            ds.stage_binary(mac, layout, source, VERSION)

    def test_a_staged_build_is_checked_again_on_every_use(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> None:
        _ready(mac, layout)
        source = _binary(tmp_path, b"b")
        ds.stage_binary(mac, layout, source, VERSION)
        ds.stage_binary(mac, layout, source, VERSION)
        assert sum(1 for c in mac.calls if c[1:] == ["--version"]) == 2

    def test_an_upgrade_that_crash_loops_is_rolled_back(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        quiet = {"say": lambda _m: None, "sleep": clock.sleep, "clock": clock}
        ds.activate(mac, layout, identity, _binary(tmp_path, b"good"), VERSION, **quiet)
        good = ds.current_build(layout)
        mac.healthy_builds = {good}
        with pytest.raises(ds.DarwinServiceError, match=f"Rolled back to {good}, which is running again"):
            ds.activate(mac, layout, identity, _binary(tmp_path, b"bad build"), VERSION, **quiet)
        assert ds.current_build(layout) == good
        assert mac.loaded

    def test_an_upgrade_launchd_will_not_load_is_rolled_back(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        quiet = {"say": lambda _m: None, "sleep": clock.sleep, "clock": clock}
        ds.activate(mac, layout, identity, _binary(tmp_path, b"good"), VERSION, **quiet)
        good = ds.current_build(layout)
        bad_source = _binary(tmp_path, b"unloadable")
        bad = f"{VERSION}-{ds._sha256(bad_source)[:12]}"
        mac.bootstrap_fails_for = {bad}
        with pytest.raises(ds.DarwinServiceError, match=f"could not be loaded.*Rolled back to {good}, which is running again"):
            ds.activate(mac, layout, identity, bad_source, VERSION, **quiet)
        assert ds.current_build(layout) == good
        assert mac.loaded

    def test_a_reinstall_launchd_will_not_load_is_tried_again_then_reported_as_down(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        quiet = {"say": lambda _m: None, "sleep": clock.sleep, "clock": clock}
        source = _binary(tmp_path, b"same")
        ds.activate(mac, layout, identity, source, VERSION, **quiet)
        mac.bootstrap_fails_for = {ds.current_build(layout)}
        mac.calls.clear()
        mac.pf_events.clear()
        with pytest.raises(ds.DarwinServiceError, match="It is not running.*sudo faden-agent start"):
            ds.activate(mac, layout, identity, source, VERSION, **quiet)
        assert mac.pf_events.count("bootstrap-agent") == 2
        assert not mac.loaded

    def test_a_reinstall_whose_first_load_fails_once_still_starts(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        quiet = {"say": lambda _m: None, "sleep": clock.sleep, "clock": clock}
        source = _binary(tmp_path, b"same")
        ds.activate(mac, layout, identity, source, VERSION, **quiet)
        original = mac._launchctl
        failed = []

        def once(args: list[str]) -> Result:
            if args[0] == "bootstrap" and ds.PF_LABEL not in " ".join(args) and not failed:
                failed.append(True)
                return Result(5, "", "Bootstrap failed: 5: Input/output error")
            return original(args)

        mac._launchctl = once  # type: ignore[method-assign]
        ds.activate(mac, layout, identity, source, VERSION, **quiet)
        assert mac.loaded

    def test_a_good_upgrade_keeps_the_previous_build_and_no_older(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        quiet = {"say": lambda _m: None, "sleep": clock.sleep, "clock": clock}
        names = []
        for content in (b"one", b"two!", b"three"):
            ds.activate(mac, layout, identity, _binary(tmp_path, content), VERSION, **quiet)
            names.append(ds.current_build(layout))
        kept = sorted(p.name for p in layout.builds.iterdir() if p.name != "current")
        assert kept == sorted(names[1:])

    def test_a_restart_of_the_same_build_keeps_the_rollback_target(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        # Live run on .22: upgrade kept two builds, then stop + start pruned the older one.
        identity = _ready(mac, layout)
        clock = Clock()
        quiet = {"say": lambda _m: None, "sleep": clock.sleep, "clock": clock}
        ds.activate(mac, layout, identity, _binary(tmp_path, b"old"), VERSION, **quiet)
        old = ds.current_build(layout)
        new_source = _binary(tmp_path, b"new build")
        ds.activate(mac, layout, identity, new_source, VERSION, **quiet)
        new = ds.current_build(layout)
        assert ds.stop(mac, layout)
        ds.activate(mac, layout, identity, new_source, VERSION, **quiet)
        kept = sorted(p.name for p in layout.builds.iterdir() if p.name != "current")
        assert kept == sorted([old, new])
        assert ds.current_build(layout) == new


class TestHealth:
    def _state(self, mac: FakeMac, script: list[tuple[int | None, int, int | None]]):  # noqa: ANN202
        it = iter(script)
        last = script[-1]

        def run(argv, **_kw):  # noqa: ANN001, ANN202
            pid, runs, code = next(it, last)
            exit_text = "(never exited)" if code is None else str(code)
            pid_line = f"\tpid = {pid}\n" if pid else ""
            return Result(0, f"{pid_line}\truns = {runs}\n\tlast exit code = {exit_text}\n")

        mac.run = run  # type: ignore[method-assign]

    def test_a_steady_process_is_healthy(self, mac: FakeMac) -> None:
        self._state(mac, [(7, 1, None)])
        clock = Clock()
        assert ds.wait_healthy(mac, sleep=clock.sleep, clock=clock)[0]

    def test_a_new_pid_is_not(self, mac: FakeMac) -> None:
        self._state(mac, [(7, 1, None)] * 5 + [(8, 1, None)])
        clock = Clock()
        assert not ds.wait_healthy(mac, sleep=clock.sleep, clock=clock)[0]

    def test_a_rising_run_count_is_not(self, mac: FakeMac) -> None:
        self._state(mac, [(7, 1, None)] * 3 + [(7, 2, None)])
        clock = Clock()
        ok, why = ds.wait_healthy(mac, sleep=clock.sleep, clock=clock)
        assert not ok and "restarted" in why

    def test_a_failed_exit_is_not(self, mac: FakeMac) -> None:
        self._state(mac, [(7, 1, 78)])
        clock = Clock()
        assert not ds.wait_healthy(mac, sleep=clock.sleep, clock=clock)[0]

    def test_no_process_at_all_is_not(self, mac: FakeMac) -> None:
        self._state(mac, [(None, 3, 1)])
        clock = Clock()
        ok, why = ds.wait_healthy(mac, sleep=clock.sleep, clock=clock)
        assert not ok and "no process" in why


# ── stop and uninstall ────────────────────────────────────────────


def _kills(mac: FakeMac) -> list[list[str]]:
    return [c for c in mac.calls if c[0] in (ds.PKILL, ds.PGREP)]


class TestStopAndUninstall:
    def test_stop_unloads_the_job_and_removes_its_definition(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        ds.activate(mac, layout, identity, _binary(tmp_path, b"b"), VERSION,
                    say=lambda _m: None, sleep=clock.sleep, clock=clock)
        assert ds.stop(mac, layout) is True
        assert not mac.loaded and not layout.plist.exists()
        # the account and state stay for a later start
        assert ds.SERVICE_USER in mac.users and layout.state_dir.exists()

    def test_uninstall_stops_the_accounts_processes_before_deleting_it(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        identity = _ready(mac, layout)
        clock = Clock()
        ds.activate(mac, layout, identity, _binary(tmp_path, b"b"), VERSION,
                    say=lambda _m: None, sleep=clock.sleep, clock=clock)
        mac.calls.clear()
        layout.pf_log.write_text("2026-12-19T00:00:00Z a line\n")
        (layout.log_dir / "pf.log.0.gz").write_bytes(b"x")
        assert ds.uninstall(mac, layout, say=lambda _m: None, sleep=clock.sleep) is True
        flat = [" ".join(c) for c in mac.calls]
        bootout = next(i for i, c in enumerate(flat) if "bootout" in c)
        pkill = flat.index(f"{ds.PKILL} -TERM -U 452")
        delete = flat.index(f"{ds.DSCL} . -delete /Users/{ds.SERVICE_USER}")
        assert bootout < pkill < delete
        assert ds.SERVICE_USER not in mac.users and ds.SERVICE_USER not in mac.groups
        for gone in (layout.state_dir, layout.log_dir, layout.pf_log, layout.log_dir / "pf.log.0.gz", layout.library,
                     layout.plist, layout.newsyslog, layout.marker, layout.cli_link):
            assert not gone.exists() and not gone.is_symlink(), gone

    def test_uninstall_removes_native_watermark_key(self, mac: FakeMac, layout: Layout) -> None:
        from faden_agent.native import NativePaths

        _ready(mac, layout)
        paths = NativePaths.for_state_path(layout.state_dir / "state.json")
        key_path = paths.watermark_key("example")
        key_path.parent.mkdir(parents=True, mode=0o700)
        key_path.write_text("4242\n")
        assert ds.uninstall(mac, layout, say=lambda _m: None, sleep=lambda _s: None) is True
        assert not key_path.exists()

    def test_uninstall_never_touches_an_account_it_did_not_create(self, mac: FakeMac, layout: Layout) -> None:
        mac.users[ds.SERVICE_USER] = {"UniqueID": "470", "PrimaryGroupID": "470"}
        mac.groups[ds.SERVICE_USER] = {"PrimaryGroupID": "470"}
        said: list[str] = []
        ds.uninstall(mac, layout, say=said.append, sleep=lambda _s: None)
        assert ds.SERVICE_USER in mac.users
        assert not any("-delete" in c for c in mac.calls)
        assert _kills(mac) == []
        assert any("did not create it" in s for s in said)

    def test_a_user_whose_uid_changed_is_neither_killed_nor_deleted(self, mac: FakeMac, layout: Layout) -> None:
        """The marker's number may now be someone else's: killing by it would kill their processes."""
        _install_account(mac, layout, 452)
        mac.users[ds.SERVICE_USER]["UniqueID"] = "460"
        said: list[str] = []
        ds.uninstall(mac, layout, say=said.append, sleep=lambda _s: None)
        assert _kills(mac) == []
        assert ds.SERVICE_USER in mac.users
        assert ds.SERVICE_USER not in mac.groups, "the group still has the marker's number"
        assert layout.marker.exists(), "the marker stays while the account does"
        assert any("account" in s and "not the 452 Fadenstack created" in s for s in said)

    def test_a_group_whose_gid_changed_is_kept(self, mac: FakeMac, layout: Layout) -> None:
        _install_account(mac, layout, 452)
        mac.groups[ds.SERVICE_USER]["PrimaryGroupID"] = "460"
        said: list[str] = []
        ds.uninstall(mac, layout, say=said.append, sleep=lambda _s: None)
        assert ds.SERVICE_USER not in mac.users
        assert ds.SERVICE_USER in mac.groups
        assert any("group" in s and "not the 452 Fadenstack created" in s for s in said)

    def test_a_group_left_by_an_interrupted_uninstall_is_removed_next_time(
        self, mac: FakeMac, layout: Layout
    ) -> None:
        _install_account(mac, layout, 452)
        del mac.users[ds.SERVICE_USER]
        assert ds.uninstall(mac, layout, say=lambda _m: None, sleep=lambda _s: None) is True
        assert ds.SERVICE_USER not in mac.groups
        assert _kills(mac) == [], "no user record: nobody's processes are killed by number"
        assert not layout.marker.exists()

    def test_uninstall_after_the_account_is_gone_kills_nothing(self, mac: FakeMac, layout: Layout) -> None:
        layout.marker.parent.mkdir(parents=True)
        layout.marker.write_text("name=_fadenagent\nid=441\n")  # _oahd's number, say
        assert ds.uninstall(mac, layout, say=lambda _m: None, sleep=lambda _s: None) is True
        assert _kills(mac) == []
        assert not layout.marker.exists()

    def test_what_uninstall_cannot_remove_is_reported_and_the_marker_kept(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        identity = _ready(mac, layout)
        stuck = layout.state_dir / "stuck"
        stuck.mkdir()
        (stuck / "file").write_text("x")
        os.chmod(stuck, 0o500)
        said: list[str] = []
        try:
            assert ds.uninstall(mac, layout, say=said.append, sleep=lambda _s: None) is False
        finally:
            os.chmod(stuck, 0o700)
        assert any("Could not remove" in s and "stuck" in s for s in said)
        assert layout.marker.exists()
        assert identity

    def test_a_cli_link_elsewhere_is_left_alone(self, mac: FakeMac, layout: Layout) -> None:
        layout.cli_link.parent.mkdir(parents=True)
        layout.cli_link.symlink_to("/opt/homebrew/bin/faden-agent")
        ds.uninstall(mac, layout, say=lambda _m: None, sleep=lambda _s: None)
        assert layout.cli_link.is_symlink()


# ── real dscl output (tests/fixtures/dscl, captured on macOS 27.2.1) ─────────

FIXTURES = Path(__file__).parent / "fixtures" / "dscl"


class RealDscl:
    """Answers dscl reads and searches with the captured output, as the Mac did."""

    def __init__(self, reads: dict[str, str], searches: dict[tuple[str, str, str], str] | None = None) -> None:
        self.reads = {path: (FIXTURES / name).read_text() for path, name in reads.items()}
        self.searches = {k: (FIXTURES / v).read_text() for k, v in (searches or {}).items()}
        self.calls: list[list[str]] = []

    def run(self, argv, *, uid=None, gid=None) -> Result:  # noqa: ANN001
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if argv[:4] == [ds.DSCL, "-plist", "/Search", "-read"]:
            text = self.reads.get(argv[4])
            if text is None:
                return Result(56, "", "<dscl_cmd> DS Error: -14136 (eDSRecordNotFound)")
            wanted = argv[5:]
            if wanted:  # dscl returns the asked attributes only; the fixture holds them all
                full = plistlib.loads(text.encode())
                text = plistlib.dumps({k: v for k, v in full.items() if k.rsplit(":", 1)[-1] in wanted}).decode()
            return Result(0, text)
        if argv[:3] == [ds.DSCL, "/Search", "-read"]:
            return Result(0 if argv[3] in self.reads else 56)
        if argv[:3] == [ds.DSCL, "/Search", "-search"]:
            return Result(0, self.searches.get((argv[3], argv[4], argv[5]), ""))
        if argv[0] == ds.DSEDITGROUP:
            return Result(67, f"no {argv[4]} is NOT a member of {argv[5]}\n")
        if argv[0] == ds.ID:
            return Result(0, "_fadenagent everyone localaccounts com.apple.sharepoint.group.1 _lpoperator\n")
        return Result(0)


def test_the_text_form_is_why_attributes_are_read_as_a_plist() -> None:
    """The failure on the first live Mac: the text form says ``dsAttrTypeNative:IsHidden: 1``."""
    text = (FIXTURES / "users-fadenagent.txt").read_text()
    assert "dsAttrTypeNative:IsHidden: 1" in text
    assert "\nIsHidden:" not in text
    assert "RealName:\n Fadenstack Node Agent" in text


def test_attributes_are_read_from_the_real_plist(layout: Layout) -> None:
    mac = RealDscl({"/Users/_fadenagent": "users-fadenagent.plist", "/Users/_oahd": "users-oahd.plist"})
    read = ds._read_attr
    assert read(mac, "Users", "_fadenagent", "IsHidden") == "1"  # native attribute
    assert read(mac, "Users", "_fadenagent", "UniqueID") == "450"
    assert read(mac, "Users", "_fadenagent", "RealName") == "Fadenstack Node Agent"  # multi-word
    assert read(mac, "Users", "_fadenagent", "Password") == "*"
    assert read(mac, "Users", "_oahd", "IsHidden") == ""  # the record lacks it
    assert read(mac, "Users", "_nobody", "UniqueID") is None  # no record
    assert mac.calls[0][:2] == [ds.DSCL, "-plist"]


def test_the_real_subset_and_missing_attribute_outputs_parse() -> None:
    subset = plistlib.loads((FIXTURES / "search-read-subset.plist").read_bytes())
    missing = plistlib.loads((FIXTURES / "oahd-missing-attr.plist").read_bytes())
    assert "dsAttrTypeNative:IsHidden" in subset and "dsAttrTypeStandard:UniqueID" in subset
    assert list(missing) == ["dsAttrTypeStandard:UniqueID"]


def test_searches_parse_the_real_output() -> None:
    mac = RealDscl({}, {
        ("/Users", "UniqueID", "450"): "search-users-uniqueid-450.txt",
        ("/Groups", "PrimaryGroupID", "450"): "search-groups-pgid-450.txt",
        ("/Users", "UniqueID", "451"): "search-users-uniqueid-451-none.txt",
    })
    assert ds._holders(mac, "Users", "UniqueID", 450) == ["_fadenagent"]
    assert ds._holders(mac, "Groups", "PrimaryGroupID", 450) == ["_fadenagent"]
    assert ds._holders(mac, "Users", "UniqueID", 451) == []


def test_the_account_the_installer_made_on_a_real_mac_is_reused(layout: Layout) -> None:
    """Regression: the live join refused its own account ("IsHidden '', expected '1'")."""
    mac = RealDscl(
        {"/Users/_fadenagent": "users-fadenagent.plist", "/Groups/_fadenagent": "groups-fadenagent.plist"},
        {
            ("/Users", "UniqueID", "450"): "search-users-uniqueid-450.txt",
            ("/Groups", "PrimaryGroupID", "450"): "search-groups-pgid-450.txt",
        },
    )
    layout.marker.parent.mkdir(parents=True)
    layout.marker.write_text("name=_fadenagent\nid=450\ncreated=2026-11-27T19:58:31+0100\nversion=0.2.12\n")
    identity = ds.ensure_account(mac, layout, VERSION, environ={})
    assert (identity.uid, identity.gid) == (450, 450)
    assert not any("-create" in c or "-delete" in c for c in mac.calls)


class TestResumingAnInterruptedInstall:
    """The state the live Mac was left in: account, marker, directories, logs, rotation, a staged
    build -- and no plist, no job, no ``current`` and no command link."""

    def _left_behind(self, mac: FakeMac, layout: Layout, tmp_path: Path) -> str:
        _install_account(mac, layout, 450)
        ds.prepare_files(mac, layout, _svc())
        old = ds.stage_binary(mac, layout, _binary(tmp_path, b"the build that stopped"), VERSION)
        assert not layout.plist.exists() and ds.current_build(layout) is None and not layout.cli_link.exists()
        mac.calls.clear()
        return old

    def test_running_the_same_join_again_reuses_everything_and_starts(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        old = self._left_behind(mac, layout, tmp_path)
        identity = ds.ensure_account(mac, layout, VERSION, environ={})
        ds.prepare_files(mac, layout, _svc())
        ds.probe_state_dir(mac, layout, _svc())
        assert identity.uid == 450
        assert not any("-create" in c or "-delete" in c for c in mac.calls), "the account is reused"
        assert not any(c[0] == ds.CHOWN and str(layout.state_dir) in c for c in mac.calls)
        clock = Clock()
        ds.activate(mac, layout, _svc(), _binary(tmp_path, b"the fixed build"), VERSION,
                    say=lambda _m: None, sleep=clock.sleep, clock=clock)
        new = ds.current_build(layout)
        assert new != old and mac.loaded
        assert mac.pf_events.count("bootstrap-agent") == 1
        assert os.readlink(layout.cli_link) == "/Library/Fadenstack/agent/current/faden-agent"
        # the build left by the interrupted run is pruned once the new one runs
        assert sorted(p.name for p in layout.builds.iterdir()) == sorted(["current", new])

    def test_the_marker_written_by_the_interrupted_run_is_kept(
        self, mac: FakeMac, layout: Layout, tmp_path: Path
    ) -> None:
        self._left_behind(mac, layout, tmp_path)
        before = layout.marker.read_text()
        ds.ensure_account(mac, layout, VERSION, environ={})
        assert layout.marker.read_text() == before


class TestOpenFileLimit:
    """``launchctl procinfo`` cannot show it, so the agent's log says it (live run on .22)."""

    @pytest.fixture
    def limits(self, monkeypatch: pytest.MonkeyPatch) -> dict:
        import resource

        state: dict = {"now": (256, resource.RLIM_INFINITY), "fail": None}

        def getrlimit(_which: int) -> tuple[int, int]:
            return state["now"]

        def setrlimit(_which: int, value: tuple[int, int]) -> None:
            if state["fail"]:
                raise state["fail"]
            state["now"] = value

        monkeypatch.setattr(resource, "getrlimit", getrlimit)
        monkeypatch.setattr(resource, "setrlimit", setrlimit)
        return state

    def test_a_raise_is_one_info_line(self, limits: dict) -> None:
        import logging

        level, line = ds.raise_open_file_limit()
        assert level == logging.INFO
        assert line == "Open-file limit: soft 65536 (raised from 256), hard unlimited"
        assert limits["now"][0] == 65536

    def test_a_high_enough_limit_is_reported_as_it_is(self, limits: dict) -> None:
        import logging

        limits["now"] = (70000, 100000)
        assert ds.raise_open_file_limit() == (logging.INFO, "Open-file limit: soft 70000, hard 100000")

    def test_a_refused_raise_is_a_warning(self, limits: dict) -> None:
        import logging

        limits["fail"] = ValueError("not allowed")
        level, line = ds.raise_open_file_limit()
        assert level == logging.WARNING
        assert line.startswith("Open-file limit not raised: soft 256 to 65536 failed (not allowed)")


class TestOldUnpackFolders:
    BOOT = 1_000_000.0

    @staticmethod
    def _folder(root: Path, name: str, mtime: float) -> Path:
        folder = root / name
        (folder / "inner").mkdir(parents=True)
        (folder / "inner" / "lib.so").write_text("x")
        os.utime(folder, (mtime, mtime))
        return folder

    def test_folders_from_before_the_boot_are_removed(self, tmp_path: Path) -> None:
        old = self._folder(tmp_path, "_MEIabc123", self.BOOT - 100)
        notes = ds.remove_old_unpack_folders(tmp_path, None, self.BOOT)
        assert not old.exists()
        assert notes[-1][1].startswith("Removed 1 unpacked copies")

    def test_its_own_folder_is_kept_even_when_old(self, tmp_path: Path) -> None:
        own = self._folder(tmp_path, "_MEIown", self.BOOT - 100)
        other = self._folder(tmp_path, "_MEIold", self.BOOT - 100)
        ds.remove_old_unpack_folders(tmp_path, str(own), self.BOOT)
        assert own.exists() and not other.exists()

    def test_a_folder_newer_than_the_boot_is_kept(self, tmp_path: Path) -> None:
        new = self._folder(tmp_path, "_MEInew", self.BOOT + 100)
        ds.remove_old_unpack_folders(tmp_path, None, self.BOOT)
        assert new.exists()

    def test_a_link_named_like_an_unpack_folder_is_kept_and_not_followed(self, tmp_path: Path) -> None:
        outside = self._folder(tmp_path / "..", "outside-" + tmp_path.name, self.BOOT - 100)
        here = tmp_path / "here"
        here.mkdir()
        link = here / "_MEIlink"
        link.symlink_to(outside)
        ds.remove_old_unpack_folders(here, None, self.BOOT)
        assert link.is_symlink()
        assert (outside / "inner" / "lib.so").read_text() == "x"

    def test_a_file_named_like_an_unpack_folder_is_kept(self, tmp_path: Path) -> None:
        file = tmp_path / "_MEIfile"
        file.write_text("x")
        os.utime(file, (self.BOOT - 100, self.BOOT - 100))
        ds.remove_old_unpack_folders(tmp_path, None, self.BOOT)
        assert file.read_text() == "x"

    def test_other_names_are_kept(self, tmp_path: Path) -> None:
        kept = [self._folder(tmp_path, name, self.BOOT - 100) for name in ("other", "xMEI1", "mei1")]
        ds.remove_old_unpack_folders(tmp_path, None, self.BOOT)
        assert all(path.exists() for path in kept)

    def test_one_that_cannot_be_removed_is_reported_and_the_rest_go(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        first = self._folder(tmp_path, "_MEI1", self.BOOT - 100)
        second = self._folder(tmp_path, "_MEI2", self.BOOT - 100)
        real = ds.shutil.rmtree

        def rmtree(path: str, *args: object, **kwargs: object) -> None:
            if str(path).endswith("_MEI1"):
                raise PermissionError(1, "Operation not permitted")
            real(path)

        monkeypatch.setattr(ds.shutil, "rmtree", rmtree)
        notes = ds.remove_old_unpack_folders(tmp_path, None, self.BOOT)
        assert first.exists() and not second.exists()
        assert any("not removed" in text for _, text in notes)
        assert notes[-1][1].startswith("Removed 1 unpacked copies")

    def test_a_missing_folder_is_reported_not_raised(self, tmp_path: Path) -> None:
        notes = ds.remove_old_unpack_folders(tmp_path / "none", None, self.BOOT)
        assert len(notes) == 1 and "not cleared" in notes[0][1]

    def test_it_applies_only_to_the_packaged_build_with_the_services_temporary_folder(self, tmp_path: Path) -> None:
        layout = Layout(root=tmp_path)
        layout.agent_tmp.mkdir(parents=True)
        assert ds.unpack_cleanup_applies(True, str(layout.agent_tmp), layout)
        assert ds.unpack_cleanup_applies(True, str(layout.agent_tmp) + "/", layout)
        assert not ds.unpack_cleanup_applies(False, str(layout.agent_tmp), layout)
        assert not ds.unpack_cleanup_applies(True, str(tmp_path / "elsewhere"), layout)

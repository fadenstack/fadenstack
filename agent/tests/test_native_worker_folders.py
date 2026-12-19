"""The folders a native worker writes to: its own, new at every start, and nothing outside them."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

import psutil
import pytest
import pytest_asyncio

from faden_agent.native import NativeError, NativePaths, proc, sandbox, stage, worker
from faden_agent.native import manager as manager_module
from faden_agent.native.manager import NativeRuntimeManager
from tests import native_fakes

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX native worker"),
]
immutable_flag = pytest.mark.skipif(sys.platform != "darwin", reason="uses the macOS immutable file flag")
# macOS allows no sandbox inside a sandbox: where a stand-in takes its place, the rules are not in force.
real_sandbox = pytest.mark.skipif(
    sys.platform != "darwin" or sandbox.SANDBOX_EXEC != "/usr/bin/sandbox-exec" or not sandbox.available(),
    reason="sandbox-exec not available",
)
BUNDLE = "faden-native-vllm-metal"
STATE = "made-up-state"

#: Runs the model folder's script.txt in the engine before the fake serves. What it says goes to the log.
SCRIPTED = '''
import os, sys
def say(name, do):
    try:
        print("SAID", name, "=", do(), flush=True)
    except OSError as exc:
        print("SAID", name, "= refused:", exc.strerror, flush=True)
say("HOME", lambda: os.environ["HOME"])
say("TMPDIR", lambda: os.environ["TMPDIR"].rstrip("/"))
exec(open(os.path.join(sys.argv[2], "script.txt")).read())
'''


@dataclass
class Setup:
    paths: NativePaths
    snapshot: Path
    managers: list[NativeRuntimeManager]
    deployments: list[str]

    @property
    def state(self) -> Path:
        return self.paths.root.parent

    def manager(self, **options) -> NativeRuntimeManager:
        options = {"sandbox": False, "probe_metal": False, "poll_interval": 0.05, **options}
        if options.get("outside_check"):
            # Service mode also asks for the packet-filter rule: these tests are about other things.
            options.setdefault("packet_filter_check", lambda: None)
        manager = NativeRuntimeManager(paths=self.paths, model_root=self.snapshot.parent, **options)
        manager.cleanup_grace_s = manager.restart_grace_s = 0.5
        self.managers.append(manager)
        return manager

    def deployment(self) -> str:
        self.deployments.append(f"folders-{uuid.uuid4().hex}")
        return self.deployments[-1]

    def payload(self, deployment_id: str, **overrides) -> dict:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        return {
            "deployment_id": deployment_id, "generation": 1, "bundle_id": BUNDLE, "port": port,
            "model": {"name": "example", "snapshot_path": str(self.snapshot)}, "gpu_memory_utilization": 0.5,
            **overrides,
        }

    async def run(self, manager: NativeRuntimeManager, deployment_id: str, script: str = "", **overrides) -> dict[str, str]:
        """Start the worker, wait until it serves or is gone; returns what its script said."""
        (self.snapshot / "script.txt").write_text(script)
        await manager.start_native_worker(self.payload(deployment_id, **overrides))
        async with asyncio.timeout(30):
            while (await manager.native_worker_status({"deployment_id": deployment_id}))["state"] == "starting":
                await asyncio.sleep(0.02)
        lines = self.paths.log_file(deployment_id).read_text().splitlines()
        return dict(line[5:].split(" = ", 1) for line in lines if line.startswith("SAID "))


@pytest_asyncio.fixture
async def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    marker = f"FADEN_NATIVE_WORKER_{uuid.uuid4().hex}"
    monkeypatch.setattr(worker, "MARKER_ENV", marker)
    monkeypatch.setattr(proc, "MARKER_ENV", marker)
    monkeypatch.setattr(native_fakes, "FAKE_VLLM", SCRIPTED + native_fakes.FAKE_VLLM)
    built = native_fakes.build_runtime(tmp_path / "source")
    # The runtime's Python, as the agent runs it to ask for Metal's limits.
    (built / "python" / "bin" / "python3.12").write_text(
        f'#!/bin/sh\necho "$HOME|$TMPDIR|$(ls -A "$HOME")|$(ls -ld "$HOME" | cut -c1-10)" > "{tmp_path}/asked"\n'
        'echo \'{"max_recommended_working_set_size": 1234}\'\n'
    )
    image = native_fakes.carrier(tmp_path / "image.tar", native_fakes.layer_from_dir(tmp_path / "source"))
    snapshot = tmp_path / "models" / "example"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}")
    # Keep the IPC path within the native socket length limit.
    with tempfile.TemporaryDirectory(prefix="fn-dir-", dir="/tmp") as work:
        (Path(work) / "state.json").write_text(STATE)
        paths = NativePaths(Path(work) / "native")
        stage.stage_from_tar(
            image.tar, paths=paths, bundle_id=BUNDLE, config_digest=image.config_digest,
            layer_digest=image.layer_digest, size_bytes=image.size_bytes,
        )
        made = Setup(paths, snapshot, [], [])
        try:
            yield made
        finally:
            for deployment_id in made.deployments:
                await made.managers[-1].stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
            for manager in made.managers:
                await manager.close()


@pytest.fixture
def two_engines(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests start two engines at once: the preview build's limit of one is lifted for them."""
    monkeypatch.setattr(manager_module, "PREVIEW_MAX_ENGINES", 2)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def assert_new_folder(path: Path) -> None:
    info = path.lstat()
    assert stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid()
    assert not (path / "leftover").exists()


# ── with the real sandbox ─────────────────────────────────────────


@real_sandbox
@pytest.mark.parametrize("name", ["TMPDIR", "HOME"])
async def test_a_second_start_reaches_only_its_own_new_folders(setup: Setup, name: str) -> None:
    manager, deployment_id = setup.manager(sandbox=True), setup.deployment()
    first = await setup.run(manager, deployment_id, f'''
import shutil
def replace():
    shutil.rmtree(os.environ["{name}"].rstrip("/"))
    os.symlink({str(setup.state)!r}, os.environ["{name}"].rstrip("/"))
say("replace", replace)
sys.exit(3)
''')
    folder = Path(first[name])
    if not folder.is_symlink():
        # The next start must cope with any entry there.
        shutil.rmtree(folder)
        folder.symlink_to(setup.state)

    second = await setup.run(manager, deployment_id, f'''
for at in ({str(setup.state)!r}, os.environ["{name}"]):
    say("read " + at, lambda: open(os.path.join(at, "state.json")).read())
    say("write " + at, lambda: open(os.path.join(at, "added"), "w").write("x"))
''', generation=2)
    assert second[f"read {setup.state}"].startswith("refused")
    assert second[f"write {setup.state}"].startswith("refused")
    assert STATE not in "".join(second.values())
    assert (setup.state / "state.json").read_text() == STATE
    assert not (setup.state / "added").exists()
    assert_new_folder(Path(second[name]))


@real_sandbox
@pytest.mark.parametrize(("name", "other"), [("TMPDIR", "HOME"), ("HOME", "TMPDIR")])
async def test_a_worker_writes_in_its_folders_but_keeps_the_folders_themselves(setup: Setup, name: str, other: str) -> None:
    said = await setup.run(setup.manager(sandbox=True), setup.deployment(), f'''
import socket
own, other = os.environ["{name}"].rstrip("/"), os.environ["{other}"].rstrip("/")
def listen():
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(own + "/ipc")
        sock.listen()
    os.unlink(own + "/ipc")
say("inside writable", lambda: os.access(own, os.W_OK))
say("inside exists", lambda: os.makedirs(own, exist_ok=True))
say("inside create", lambda: (os.mkdir(own + "/a"), open(own + "/a/b", "w").write("x"), os.mkdir(other + "/empty")))
say("inside rename", lambda: (os.rename(own + "/a/b", own + "/c"), os.rename(own + "/a", own + "/d")))
say("inside remove", lambda: (os.unlink(own + "/c"), os.rmdir(own + "/d")))
say("inside socket", listen)
say("folder moved", lambda: os.rename(own, other + "/moved"))
say("folder replaced", lambda: os.rename(other + "/empty", own))
for entry in os.listdir(own):
    say("inside clear " + entry, lambda: os.rmdir(os.path.join(own, entry)))
say("folder removed", lambda: os.rmdir(own))
say("folder linked", lambda: os.symlink("/", own))
''')
    assert said["inside writable"] == "True"
    # A Unix socket is for the tmp only (the engine's own channels are there), not for the home.
    refused = [k for k, v in said.items() if k.startswith("inside") and v.startswith("refused")]
    assert refused == (["inside socket"] if name == "HOME" else [])
    assert {v for k, v in said.items() if k.startswith("folder")} == {"refused: Operation not permitted"}


@real_sandbox
async def test_a_worker_writes_nothing_outside_its_own_folders(setup: Setup) -> None:
    """Not in the account's temporary or cache folders, not in the agent's own temporary folder."""
    agent_tmp = setup.state / "tmp"
    agent_tmp.mkdir(mode=0o700)
    name = f"worker-write-{uuid.uuid4().hex}"
    places = {
        "account temporary folder": Path(os.confstr(65537)),  # DARWIN_USER_TEMP_DIR
        "account cache folder": Path(os.confstr(65538)),  # DARWIN_USER_CACHE_DIR
        "agent temporary folder": agent_tmp,
    }
    targets = {label: place / name for label, place in places.items()}
    try:
        said = await setup.run(setup.manager(sandbox=True), setup.deployment(), f'''
for label, at in {({label: str(at) for label, at in targets.items()})!r}.items():
    say(label, lambda: open(at, "x").write("x"))
''')
        assert {label: said[label] for label in places} == {label: "refused: Operation not permitted" for label in places}
        assert [str(at) for at in targets.values() if at.exists() or at.is_symlink()] == []
        assert list(agent_tmp.iterdir()) == []
    finally:
        for at in targets.values():
            at.unlink(missing_ok=True)


@real_sandbox
async def test_a_worker_reaches_no_folder_of_another_deployment(setup: Setup, two_engines: None) -> None:
    manager = setup.manager(sandbox=True, max_workers=2)
    one = await setup.run(manager, setup.deployment(), '''
for name in ("HOME", "TMPDIR"):
    open(os.path.join(os.environ[name], "note"), "w").write("from-one")
''')
    two = await setup.run(manager, setup.deployment(), f'''
for name, at in {({"HOME": one["HOME"], "TMPDIR": one["TMPDIR"]})!r}.items():
    say(name + " list", lambda: os.listdir(at))
    say(name + " read", lambda: open(at + "/note").read())
    say(name + " write", lambda: open(at + "/added", "w").write("x"))
    say(name + " remove", lambda: os.unlink(at + "/note"))
''')
    for name in ("HOME", "TMPDIR"):
        assert two[name] != one[name]
        for access in ("list", "read", "write", "remove"):
            assert two[f"{name} {access}"] == "refused: Operation not permitted"
        assert (Path(one[name]) / "note").read_text() == "from-one"


@real_sandbox
async def test_macos_starts_no_program_for_a_worker(setup: Setup) -> None:
    label = f"faden-test-{uuid.uuid4().hex}"
    try:
        said = await setup.run(setup.manager(sandbox=True), setup.deployment(), f'''
import ctypes, pathlib, plistlib, subprocess, time
home = pathlib.Path(os.environ["HOME"])
def program(name):
    return f'#!/bin/sh\\necho ran > "{{home}}/{{name}}"\\n'
def ran(name, *command):
    done = subprocess.run(command, capture_output=True, timeout=20)
    end = time.monotonic() + (5 if done.returncode == 0 else 1)
    while time.monotonic() < end and not (home / name).exists():
        time.sleep(0.05)
    return (done.returncode == 0, (home / name).exists())
def app():
    inside = home / "Test.app" / "Contents"
    (inside / "MacOS").mkdir(parents=True)
    (inside / "Info.plist").write_bytes(plistlib.dumps({{
        "CFBundleIdentifier": "{label}", "CFBundleExecutable": "test", "CFBundlePackageType": "APPL", "LSBackgroundOnly": True}}))
    (inside / "MacOS" / "test").write_text(program("app-ran"))
    (inside / "MacOS" / "test").chmod(0o755)
    return ran("app-ran", "/usr/bin/open", "-g", "-n", str(inside.parent))
def job():
    (home / "job").write_text(program("job-ran"))
    return ran("job-ran", "/bin/launchctl", "submit", "-l", "{label}", "--", "/bin/sh", str(home / "job"))
say("app", app)
say("job", job)
for operation in ("lsopen", "appleevent-send", "job-creation", "process-fork"):
    say(operation, lambda: ctypes.CDLL(None).sandbox_check(os.getpid(), operation.encode(), 0))
''')
    finally:
        subprocess.run(["/bin/launchctl", "remove", label], capture_output=True, check=False)
    assert said["app"] == said["job"] == "(False, False)"
    # The sandbox's own answer, which needs no login session: 1 is refused, 0 is allowed.
    assert [said[op] for op in ("lsopen", "appleevent-send", "job-creation", "process-fork")] == ["1", "1", "1", "0"]


@real_sandbox
async def test_a_worker_writes_dev_null_but_no_other_path_in_dev(setup: Setup, two_engines: None) -> None:
    name = f"faden-test-{uuid.uuid4().hex}"
    script = f'''
import os
def write(path):
    with open(path, "wb", buffering=0) as f:
        f.write(b"x")
    return "written"
say("write /dev/null", lambda: write("/dev/null"))
say("write /dev/dtracehelper", lambda: write("/dev/dtracehelper"))
say("create /dev/{name}", lambda: write("/dev/{name}"))
say("write /dev/tty", lambda: write("/dev/tty"))
say("exists /dev/{name}", lambda: os.path.lexists("/dev/{name}"))
'''
    said = await setup.run(setup.manager(sandbox=True, max_workers=2), setup.deployment(), script)
    assert said["write /dev/null"] == "written"
    assert said["write /dev/dtracehelper"] == "refused: Operation not permitted"
    assert said[f"create /dev/{name}"] == "refused: Operation not permitted"
    assert said["write /dev/tty"].startswith("refused:")
    assert said[f"exists /dev/{name}"] == "False"
    assert not os.path.lexists(f"/dev/{name}")


REFUSED = "refused: Operation not permitted"


def lan_address() -> str | None:
    """An address of this Mac that is neither loopback nor link-local, or None."""
    for addresses in psutil.net_if_addrs().values():
        for item in addresses:
            if item.family == socket.AF_INET and not item.address.startswith(("127.", "169.254.")):
                return item.address
    return None


def listening_peer(family: int, host: str) -> socket.socket:
    peer = socket.socket(family)
    peer.bind((host, 0))
    peer.listen()
    peer.setblocking(False)
    return peer


def got_no_connection(peer: socket.socket) -> bool:
    try:
        peer.accept()
    except BlockingIOError:
        return True
    return False


@real_sandbox
async def test_a_worker_connects_to_no_other_port_or_address(setup: Setup) -> None:
    lan = lan_address()
    with contextlib.ExitStack() as stack:
        v4 = stack.enter_context(listening_peer(socket.AF_INET, "127.0.0.1"))
        v6 = stack.enter_context(listening_peer(socket.AF_INET6, "::1"))
        wide = stack.enter_context(listening_peer(socket.AF_INET, "0.0.0.0"))
        udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        udp.bind(("127.0.0.1", 0))
        udp.setblocking(False)
        script = f'''
import socket
def connect(family, host, port):
    with socket.socket(family) as sock:
        sock.settimeout(1.5)
        sock.connect((host, port))
    return "connected"
def send(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.5)
        sock.sendto(b"x", (host, port))
    return "sent"
say("peer 127.0.0.1", lambda: connect(socket.AF_INET, "127.0.0.1", {v4.getsockname()[1]}))
say("peer ::1", lambda: connect(socket.AF_INET6, "::1", {v6.getsockname()[1]}))
say("lan", lambda: connect(socket.AF_INET, {lan!r}, {wide.getsockname()[1]}) if {lan!r} else REFUSED_FOR_NONE)
say("test-net-1", lambda: connect(socket.AF_INET, "192.0.2.1", 80))
say("internet", lambda: connect(socket.AF_INET, "203.0.113.1", 443))
say("udp peer", lambda: send("127.0.0.1", {udp.getsockname()[1]}))
say("udp lan", lambda: send("192.0.2.1", 53))
say("name", lambda: socket.getaddrinfo("example.com", 80)[0][4][0])
'''.replace("REFUSED_FOR_NONE", repr("skipped: no LAN address"))
        said = await setup.run(setup.manager(sandbox=True), setup.deployment(), script)
        assert got_no_connection(v4) and got_no_connection(v6) and got_no_connection(wide)
        with pytest.raises(BlockingIOError):
            udp.recvfrom(10)
    expected = ["peer 127.0.0.1", "peer ::1", "test-net-1", "internet", "udp peer", "udp lan"]
    assert {name: said[name] for name in expected} == {name: REFUSED for name in expected}
    if lan:
        assert said["lan"] == REFUSED
    assert said["name"].startswith("refused:"), said["name"]


@real_sandbox
async def test_a_worker_uses_unix_sockets_in_its_tmp_only(setup: Setup, tmp_path: Path) -> None:
    outside = Path(tempfile.mkdtemp(prefix="fn-out-", dir="/tmp"))
    try:
        with socket.socket(socket.AF_UNIX) as peer:
            peer.bind(str(outside / "peer"))
            peer.listen()
            peer.setblocking(False)
            said = await setup.run(setup.manager(sandbox=True), setup.deployment(), f'''
import socket
tmp = os.environ["TMPDIR"].rstrip("/")
def listen_and_connect():
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(tmp + "/inside")
        server.listen()
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1.5)
            client.connect(tmp + "/inside")
    os.unlink(tmp + "/inside")
    return "used"
def connect(path):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(1.5)
        client.connect(path)
    return "connected"
def bind(path):
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
    return "bound"
say("inside tmp", listen_and_connect)
say("connect outside", lambda: connect({str(outside / "peer")!r}))
say("bind outside", lambda: bind({str(outside / "made")!r}))
say("bind home", lambda: bind(os.environ["HOME"] + "/made"))
''')
            with pytest.raises(BlockingIOError):
                peer.accept()
        assert not (outside / "made").exists()
    finally:
        shutil.rmtree(outside, ignore_errors=True)
    assert said["inside tmp"] == "used"
    assert {said[name] for name in ("connect outside", "bind outside", "bind home")} == {REFUSED}


@real_sandbox
async def test_a_worker_listens_on_its_own_port_and_on_ports_the_system_picks(setup: Setup) -> None:
    said = await setup.run(setup.manager(sandbox=True), setup.deployment(), '''
import socket
port = int(sys.argv[sys.argv.index("--port") + 1])
def own():
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen()
        with socket.socket() as client:
            client.settimeout(1.5)
            client.connect(("127.0.0.1", port))
    return "listened and connected"
picked = []
def system_picks():
    # As torch's gloo does: port 0, so the system picks (and the worker keeps listening).
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    picked.append(server)
    return server.getsockname()[1] >= 49152
def connect_to_picked():
    with socket.socket() as client:
        client.settimeout(1.5)
        client.connect(("127.0.0.1", picked[0].getsockname()[1]))
    return "connected"
say("own port", own)
say("picked by the system", system_picks)
say("connect to a picked port", connect_to_picked)
''')
    assert said["own port"] == "listened and connected"
    assert said["picked by the system"] == "True"
    assert said["connect to a picked port"] == REFUSED


@real_sandbox
async def test_a_worker_reaches_only_the_macos_services_it_needs(setup: Setup, two_engines: None) -> None:
    script = '''
import ctypes, uuid
system = ctypes.CDLL(None)
port = ctypes.c_uint.in_dll(system, "bootstrap_port")
def found(service):
    return system.bootstrap_look_up(port, f"com.apple.{service}".encode(), ctypes.byref(ctypes.c_uint())) == 0
for service in ("bsd.dirhelper", "system.opendirectoryd.libinfo", "system.opendirectoryd.membership", "SecurityServer", "logd"):
    say(service, lambda: found(service))
def compiled():
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    create = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal").MTLCreateSystemDefaultDevice
    objc.sel_registerName.restype = objc.objc_getClass.restype = create.restype = ctypes.c_void_p
    def send(target, name, *args, kinds=()):
        call = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, *kinds)(("objc_msgSend", objc))
        return call(target, objc.sel_registerName(name), *args)
    def text(value):
        return send(objc.objc_getClass(b"NSString"), b"stringWithUTF8String:", value.encode(), kinds=[ctypes.c_char_p])
    device = create()
    if not device:
        return "no GPU"
    number = uuid.uuid4().int % 10**9  # a kernel that no cache holds
    source = text(f"kernel void made(device float *x [[buffer(0)]]) {{ x[0] = x[0] * {number}.0f; }}")
    three, two = [ctypes.c_void_p] * 3, [ctypes.c_void_p] * 2
    library = send(device, b"newLibraryWithSource:options:error:", source, None, None, kinds=three)
    made = library and send(library, b"newFunctionWithName:", text("made"), kinds=two[:1])
    return bool(made and send(device, b"newComputePipelineStateWithFunction:error:", made, None, kinds=two))
say("compiled", compiled)
'''
    free = await setup.run(setup.manager(sandbox=False, max_workers=2), setup.deployment(), script)
    held = await setup.run(setup.manager(sandbox=True, max_workers=2), setup.deployment(), script)
    look_ups = ("bsd.dirhelper", "system.opendirectoryd.libinfo", "system.opendirectoryd.membership")
    assert {free[name] for name in (*look_ups, "SecurityServer", "logd")} == {"True"}
    assert [held[name] for name in look_ups] == ["True"] * 3
    assert held["SecurityServer"] == held["logd"] == "False"
    assert held["compiled"] == free["compiled"] and free["compiled"] in ("True", "no GPU")


# ── what a start finds at the folder's path ───────────────────────


@pytest.mark.parametrize("kind", ["link", "file", "folder", "folder without rights"])
@pytest.mark.parametrize("name", ["tmp", "home"])
async def test_a_start_replaces_whatever_is_at_the_folders_path(setup: Setup, tmp_path: Path, name: str, kind: str) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "leftover").write_text("keep")
    other.chmod(0o755)
    deployment_id = setup.deployment()
    folder = getattr(setup.paths, name)(deployment_id)
    folder.parent.mkdir(parents=True)
    if kind == "link":
        folder.symlink_to(other)
    elif kind == "file":
        folder.write_text("leftover")
    else:
        inner = folder / "leftover" / "inner"
        inner.mkdir(parents=True)
        (inner / "file").touch()
        (inner / "link").symlink_to(other)
        if kind == "folder without rights":
            for path in (inner, inner.parent, folder):
                path.chmod(0)

    said = await setup.run(setup.manager(), deployment_id)
    assert said[{"tmp": "TMPDIR", "home": "HOME"}[name]] == str(folder)
    assert_new_folder(folder)
    assert [entry.name for entry in other.iterdir()] == ["leftover"]
    assert (other / "leftover").read_text() == "keep" and mode(other) == 0o755


@immutable_flag
@pytest.mark.parametrize("name", ["tmp", "home"])
async def test_a_start_is_refused_while_an_entry_cannot_be_removed(setup: Setup, monkeypatch, name: str) -> None:
    manager, deployment_id = setup.manager(), setup.deployment()
    entry = getattr(setup.paths, name)(deployment_id) / "leftover" / "stays"
    entry.parent.mkdir(parents=True)
    entry.touch()
    os.chflags(entry, stat.UF_IMMUTABLE)

    def unexpected_start(*args, **kwargs):
        pytest.fail("A start with a leftover entry reached process start")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", unexpected_start)
            with pytest.raises(NativeError, match=str(entry)):
                await manager.start_native_worker(setup.payload(deployment_id))
        assert not setup.paths.worker_record(deployment_id).exists()
    finally:
        os.chflags(entry, 0)
    await setup.run(manager, deployment_id)
    assert_new_folder(getattr(setup.paths, name)(deployment_id))


async def test_a_start_leaves_the_target_of_a_link_that_appears_during_the_clearing(
    setup: Setup, tmp_path: Path, monkeypatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "leftover").write_text("keep")
    deployment_id = setup.deployment()
    entry = setup.paths.tmp(deployment_id) / "entry"
    entry.mkdir(parents=True)
    real_open = os.open

    def open_after_the_exchange(path, flags, mode=0o777, *, dir_fd=None):
        if path == entry.name and not entry.is_symlink():
            entry.rmdir()
            entry.symlink_to(other)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_after_the_exchange)
        with pytest.raises(NativeError, match=str(entry)):
            await setup.manager().start_native_worker(setup.payload(deployment_id))
    assert (other / "leftover").read_text() == "keep"


async def test_the_rules_name_the_folder_itself_below_its_real_parent(tmp_path: Path) -> None:
    real, other = tmp_path / "real", tmp_path / "other"
    real.mkdir()
    other.mkdir()
    (tmp_path / "alias").symlink_to(real)
    (real / "own").symlink_to(other)
    text = sandbox.profile(denied=[], readable=[], writable=[tmp_path / "alias" / "own"], port=8123, tmp=tmp_path / "alias" / "own")
    assert f'(subpath "{real / "own"}")' in text
    assert str(other) not in text and "alias" not in text


# ── one HOME per deployment ───────────────────────────────────────


async def test_folders_are_new_at_every_start_and_gone_after_the_stop(setup: Setup, two_engines: None) -> None:
    manager, deployment_id = setup.manager(max_workers=2), setup.deployment()
    script = '''
for name in ("HOME", "TMPDIR"):
    say(name + " found", lambda: sorted(os.listdir(os.environ[name])))
    open(os.path.join(os.environ[name], "note"), "w").close()
'''
    neighbour = await setup.run(manager, setup.deployment(), script)
    one = await setup.run(manager, deployment_id, script)
    two = await setup.run(manager, deployment_id, script, generation=2)
    assert one == two
    assert one["HOME found"] == "['hf']" and one["TMPDIR found"] == "[]"
    folders = [Path(one["HOME"]), Path(one["TMPDIR"])]
    assert all((folder / "note").exists() for folder in folders)
    await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
    assert not any(folder.exists() for folder in folders)
    assert all((Path(neighbour[name]) / "note").exists() for name in ("HOME", "TMPDIR"))


@immutable_flag
@pytest.mark.parametrize("name", ["tmp", "home"])
async def test_a_stop_warns_once_about_an_entry_it_cannot_remove(setup: Setup, caplog, name: str) -> None:
    manager, deployment_id = setup.manager(), setup.deployment()
    await setup.run(manager, deployment_id)
    folder = getattr(setup.paths, name)(deployment_id)
    for number in range(8):
        (folder / f"entry-{number}").touch()
    stays = folder / "stays"
    stays.touch()
    os.chflags(stays, stat.UF_IMMUTABLE)
    try:
        stopped = await manager.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5})
        assert stopped["stopped"] is True
        assert (await manager.native_worker_status({"deployment_id": deployment_id}))["state"] == "stopped"
        warnings = [record.message for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1 and str(stays) in warnings[0]
        assert list(folder.iterdir()) == [stays]
    finally:
        os.chflags(stays, 0)


async def test_a_worker_with_the_earlier_shared_home_is_kept_and_the_next_start_leaves_it(
    setup: Setup, tmp_path: Path, monkeypatch
) -> None:
    shared, deployment_id = setup.paths.root / "home", setup.deployment()
    (shared / "hf").mkdir(parents=True)
    real_popen = subprocess.Popen

    def as_an_earlier_agent(argv, *, env, **options):
        return real_popen(argv, env={**env, "HOME": str(shared), "HF_HOME": str(shared / "hf")}, **options)

    first = setup.manager()
    payload = setup.payload(deployment_id)
    (setup.snapshot / "script.txt").write_text("")
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", as_an_earlier_agent)
        started = await first.start_native_worker(payload)
    async with asyncio.timeout(30):
        while (await first.native_worker_status({"deployment_id": deployment_id}))["state"] != "ready":
            await asyncio.sleep(0.02)
    await first.close()
    shutil.rmtree(setup.paths.root / "homes", ignore_errors=True)  # an earlier agent made none

    second = setup.manager()
    assert await second.reconcile() == {"adopted": [deployment_id], "failed": []}
    again = await second.start_native_worker(payload)
    assert again["existing"] is True and again["pid"] == started["pid"]
    env_report = shared / f"env-{payload['port']}.json"
    assert json.loads(env_report.read_text())["HOME"] == str(shared)
    assert (await second.stop_native_worker({"deployment_id": deployment_id, "grace_s": 0.5}))["stopped"] is True
    assert env_report.exists()
    await second.close()

    # What is at the shared path no longer matters.
    other = tmp_path / "other"
    other.mkdir()
    other.chmod(0o755)
    shutil.rmtree(shared)
    shared.symlink_to(other)
    said = await setup.run(setup.manager(), deployment_id)
    assert Path(said["HOME"]) not in (shared, *shared.parents)
    assert shared not in Path(said["HOME"]).parents
    assert list(other.iterdir()) == [] and mode(other) == 0o755


# ── the agent's own run of the runtime's Python ───────────────────


async def test_asking_for_metals_limits_uses_a_new_folder_of_its_own(setup: Setup, tmp_path: Path) -> None:
    shared = setup.paths.root / "home"
    shared.mkdir(exist_ok=True)
    (shared / "leftover").touch()
    manager = setup.manager(probe_metal=True)
    await manager.refresh_metal()
    assert manager.capabilities()["metal"]["recommended_max_working_set_bytes"] == 1234
    home, temp, found, rights = (tmp_path / "asked").read_text().strip().split("|")
    assert found == "" and rights == "drwx------"
    assert Path(home).parent == setup.paths.root and Path(home) != shared
    assert temp == home + "/"
    assert not Path(home).exists()

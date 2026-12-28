"""The Mac's metrics-only pass-through: only ``GET /metrics``, the worker's page unchanged, 503 with no worker."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import socket
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from faden_agent.native.engine_socket import EngineSocket
from faden_agent.native_metrics import DEFAULT_PORT, MetricsPassthrough, Worker, running_worker

BIG = b"# HELP vllm:x x\n" + b"vllm:num_requests_running{model_name=\"m\",engine=\"0\"} 1.0\n" * 120_000  # ~7 MB


class _Upstream:
    """A worker on a Unix socket answering ``/metrics`` (and recording what it was asked)."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.requests: list[bytes] = []
        self._loop = asyncio.new_event_loop()
        self.folder = Path(tempfile.mkdtemp(prefix="fn-up-", dir="/tmp"))
        self.socket = EngineSocket(self.folder / "api.sock")
        started = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(self._loop)

            async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
                self.requests.append(await r.readuntil(b"\r\n\r\n"))
                w.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/plain\r\ncontent-length: %d\r\nconnection: close\r\n\r\n" % len(self.body))
                w.write(self.body)
                await w.drain()
                w.close()

            async def main() -> None:
                await asyncio.start_unix_server(handle, str(self.socket.path))
                self.socket.path.chmod(0o600)
                started.set()

            self._loop.run_until_complete(main())
            self._loop.run_forever()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        started.wait(5)

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        shutil.rmtree(self.folder, ignore_errors=True)


def _get(port: int, request: bytes) -> tuple[bytes, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(request)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return head, body


def _req(method: str = "GET", target: str = "/metrics", *headers: str) -> bytes:
    extra = "".join(f"{h}\r\n" for h in headers)
    return f"{method} {target} HTTP/1.1\r\nHost: x\r\n{extra}Connection: close\r\n\r\n".encode()


@pytest.fixture()
def rig() -> Iterator[tuple[_Upstream, dict[str, Worker | None], MetricsPassthrough]]:
    up = _Upstream(BIG)
    source: dict[str, Worker | None] = {"worker": Worker(up.socket)}
    server = MetricsPassthrough(lambda: source["worker"], port=0, bind_hosts=("127.0.0.1",))
    server.start()
    try:
        yield up, source, server
    finally:
        server.stop()
        up.close()


def test_a_large_metrics_page_streams_through_unchanged(rig) -> None:  # noqa: ANN001
    up, _, server = rig
    head, body = _get(server.port, _req())
    assert head.startswith(b"HTTP/1.1 200")
    assert body == BIG
    # What the worker saw was built by the agent, not by the client.
    assert up.requests[0].startswith(b"GET /metrics HTTP/1.1\r\nHost: localhost\r\n")


def test_a_query_string_is_still_metrics_and_is_not_forwarded(rig) -> None:  # noqa: ANN001
    up, _, server = rig
    head, _ = _get(server.port, _req(target="/metrics?x=1"))
    assert head.startswith(b"HTTP/1.1 200")
    assert b"x=1" not in up.requests[-1]


@pytest.mark.parametrize("target", ["/v1/models", "/health", "/metrics/", "/metrics/x", "/", "//metrics", "/v1/chat/completions"])
def test_every_other_path_is_refused_without_touching_the_worker(rig, target: str) -> None:  # noqa: ANN001
    up, _, server = rig
    head, _ = _get(server.port, _req(target=target))
    assert head.startswith(b"HTTP/1.1 403")
    assert up.requests == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
def test_every_other_method_is_refused(rig, method: str) -> None:  # noqa: ANN001
    up, _, server = rig
    head, _ = _get(server.port, _req(method=method))
    assert head.startswith(b"HTTP/1.1 405") and b"Allow: GET" in head
    assert up.requests == []


TOKEN = "t0ken-of-the-server"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()


@pytest.mark.parametrize("headers", [
    (), (f"Authorization: Basic {TOKEN}",), ("Authorization: Bearer",), ("Authorization: Bearer wrong",),
    (f"Authorization: {TOKEN}",), (f"Authorization: Bearer {DIGEST}",),
    (f"Authorization: Bearer {TOKEN}", "Authorization: Bearer wrong"),
])
def test_with_a_token_the_page_is_for_its_holder_only(rig, headers: tuple[str, ...]) -> None:  # noqa: ANN001
    """ASVS 5.0 V13.2.1: the server's token, not the network alone."""
    up, source, server = rig
    source["worker"] = Worker(up.socket, DIGEST)
    head, body = _get(server.port, _req("GET", "/metrics", *headers))
    assert head.startswith(b"HTTP/1.1 401") and b"WWW-Authenticate: Bearer" in head
    assert b"vllm" not in body and up.requests == []


@pytest.mark.parametrize("header", [f"Authorization: Bearer {TOKEN}", f"authorization:  bearer {TOKEN}"])
def test_the_token_opens_the_page_and_is_not_forwarded(rig, header: str) -> None:  # noqa: ANN001
    up, source, server = rig
    source["worker"] = Worker(up.socket, DIGEST)
    head, body = _get(server.port, _req("GET", "/metrics", header))
    assert head.startswith(b"HTTP/1.1 200") and body == BIG
    assert TOKEN.encode() not in up.requests[-1]


def test_a_damaged_digest_opens_for_no_one(rig) -> None:  # noqa: ANN001
    up, source, server = rig
    source["worker"] = Worker(up.socket, "")
    head, _ = _get(server.port, _req("GET", "/metrics", f"Authorization: Bearer {TOKEN}"))
    assert head.startswith(b"HTTP/1.1 401")


def test_a_garbled_request_is_refused(rig) -> None:  # noqa: ANN001
    _, _, server = rig
    head, _ = _get(server.port, b"nonsense\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 400")


def test_no_worker_is_503(rig) -> None:  # noqa: ANN001
    _, source, server = rig
    source["worker"] = None
    head, _ = _get(server.port, _req())
    assert head.startswith(b"HTTP/1.1 503")


def test_a_dead_worker_is_503(rig) -> None:  # noqa: ANN001
    up, source, server = rig
    source["worker"] = Worker(EngineSocket(up.folder / "gone.sock"))
    head, _ = _get(server.port, _req())
    assert head.startswith(b"HTTP/1.1 503")


def test_the_default_port_clears_the_proxy_ranges() -> None:
    from faden_agent.config import AgentConfig  # noqa: F401

    assert not 8100 <= DEFAULT_PORT < 9000 and not 28100 <= DEFAULT_PORT < 29000


def test_the_running_worker_is_the_ready_one() -> None:
    class M:
        def __init__(self, records: list[dict]) -> None:
            self.r = records

        def _records(self) -> list[dict]:
            return self.r

        def _leader(self, record: dict) -> object | None:
            return None if record.get("dead") else object()

        def engine_socket(self, port: int) -> str:
            return f"socket of {port}"

    assert running_worker(M([])) is None
    assert running_worker(M([{"state": "starting", "port": 28100}])) is None
    assert running_worker(M([{"state": "ready", "port": 28100, "dead": True}])) is None
    assert running_worker(M([{"state": "stopped", "port": 1}, {"state": "ready", "port": 28101}])) == ("socket of 28101", None)
    with_token = {"state": "ready", "port": 28101, "metrics_token_sha256": "ab"}
    assert running_worker(M([with_token])) == ("socket of 28101", "ab")


def _service(native: object | None, port: int, *, loopback_only: bool = False):  # noqa: ANN202
    from types import SimpleNamespace

    from faden_agent.service import NodeAgentService

    svc = NodeAgentService.__new__(NodeAgentService)
    svc._native = native  # noqa: SLF001
    svc._metrics_passthrough = None  # noqa: SLF001
    svc._config = SimpleNamespace(native_metrics_port=port, loopback_only=loopback_only)  # noqa: SLF001
    return svc


def test_linux_never_advertises_native_metrics() -> None:
    caps: dict = {}
    _service(None, 9468)._start_native_metrics(caps)  # noqa: SLF001
    assert "native_metrics" not in caps


def test_a_mac_advertises_the_bound_port_and_switch_off_is_honoured() -> None:
    class Native:
        def _records(self) -> list[dict]:
            return []

    caps: dict = {}
    svc = _service(Native(), 0)
    svc._start_native_metrics(caps)  # noqa: SLF001
    assert caps == {}, "0 turns it off"

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    svc = _service(Native(), free)
    svc._start_native_metrics(caps)  # noqa: SLF001
    try:
        assert caps == {"native_metrics": {"port": free, "token": True}}
        head, _ = _get(free, _req())
        assert head.startswith(b"HTTP/1.1 503"), "no worker running"
    finally:
        svc._metrics_passthrough.stop()  # noqa: SLF001


@pytest.mark.parametrize("loopback_only", [True, False])
def test_with_the_server_on_this_machine_the_port_is_on_loopback_alone(loopback_only: bool) -> None:
    class Native:
        def _records(self) -> list[dict]:
            return []

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    svc = _service(Native(), free, loopback_only=loopback_only)
    svc._start_native_metrics({})  # noqa: SLF001
    try:
        bound = {server.sockets[0].getsockname()[0] for server in svc._metrics_passthrough._servers}  # noqa: SLF001
        assert bound == ({"127.0.0.1"} if loopback_only else {"0.0.0.0", "::"})  # noqa: S104
    finally:
        svc._metrics_passthrough.stop()  # noqa: SLF001


def _idle(port: int, n: int) -> list[socket.socket]:
    """*n* connections that send nothing: still in the head phase."""
    socks = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(n)]
    import time

    time.sleep(0.3)  # let the server accept them
    return socks


def _closed_at_once(s: socket.socket) -> bool:
    s.settimeout(2)
    try:
        return s.recv(1) == b""
    except (ConnectionError, OSError):
        return True
    except TimeoutError:
        return False


def test_the_seventeenth_concurrent_connection_is_closed_at_once_and_a_slot_frees() -> None:
    up = _Upstream(b"vllm:x 1\n")
    server = MetricsPassthrough(lambda: Worker(up.socket), port=0, bind_hosts=("127.0.0.1",), max_per_ip=100)
    server.start()
    held: list[socket.socket] = []
    try:
        held = _idle(server.port, 16)  # head phase counts
        extra = _idle(server.port, 1)[0]
        assert _closed_at_once(extra)
        extra.close()
        held.pop().close()  # one finishes
        import time

        time.sleep(0.3)
        head, body = _get(server.port, _req())
        assert head.startswith(b"HTTP/1.1 200") and body == b"vllm:x 1\n"
    finally:
        for s in held:
            s.close()
        server.stop()
        up.close()


def test_one_address_holds_at_most_four() -> None:
    up = _Upstream(b"ok\n")
    server = MetricsPassthrough(lambda: Worker(up.socket), port=0, bind_hosts=("127.0.0.1",))
    server.start()
    held: list[socket.socket] = []
    try:
        held = _idle(server.port, 4)
        fifth = _idle(server.port, 1)[0]
        assert _closed_at_once(fifth)
        fifth.close()
        for s in held:
            s.close()
        import time

        time.sleep(0.3)
        head, _ = _get(server.port, _req())
        assert head.startswith(b"HTTP/1.1 200")
    finally:
        for s in held:
            s.close()
        server.stop()
        up.close()

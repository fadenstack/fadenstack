"""Server and model on one Mac: which address containers dial, and what memory is left for models."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from faden_backend.services.inference.drivers.vllm_metal import admission
from faden_backend.services.inference.drivers.vllm_metal.metrics import scrape_target
from faden_backend.services.machine_tls import store
from faden_backend.services.marketplace import fit as fit_mod
from faden_backend.services.marketplace.hardware import metal_from_node
from faden_backend.services.nodes import this_host
from faden_backend.settings import Settings, settings
from faden_backend.web.api.node_files.views import store_names

GiB = 1024**3
R64 = 55_662_788_608
THIS = "host.docker.internal"


_READ_GATEWAYS = this_host._default_gateways


@pytest.fixture(autouse=True)
def gateways(monkeypatch: pytest.MonkeyPatch) -> set[Any]:
    """The default gateways a test gives the container; the real route table is never read."""
    given: set[Any] = set()
    monkeypatch.setattr(this_host, "_default_gateways", lambda: frozenset(given))
    return given


def _node(
    host: str | None = "127.0.0.1", unified: int = 64, working_set: int = R64, *, marked: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        id="n", agent_id="studio", host=host, labels_json=this_host.marked(None, this_host=marked),
        capabilities_json={
            "metal": {"unified_memory_bytes": unified * GiB, "recommended_max_working_set_bytes": working_set},
            "native_metrics": {"port": 9468},
        },
    )


@pytest.fixture()
def one_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "this_host_address", THIS)
    monkeypatch.setattr(settings, "model_memory_bytes", 30 * GiB)


def test_the_settings_are_empty_unless_the_install_names_them(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FADEN_BACKEND_THIS_HOST_ADDRESS", "FADEN_BACKEND_MODEL_MEMORY_BYTES"):
        monkeypatch.delenv(name, raising=False)
    plain = Settings(_env_file=None)
    assert (plain.this_host_address, plain.model_memory_bytes) == ("", None)
    monkeypatch.setenv("FADEN_BACKEND_MODEL_MEMORY_BYTES", "")
    assert Settings(_env_file=None).model_memory_bytes is None
    monkeypatch.setenv("FADEN_BACKEND_MODEL_MEMORY_BYTES", str(30 * GiB))
    assert Settings(_env_file=None).model_memory_bytes == 30 * GiB


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "[::1]", "::ffff:127.0.0.1", "localhost"])
def test_the_marked_machine_at_loopback_is_this_host(host: str, one_mac: None) -> None:
    assert this_host.is_this_host(_node(host))
    assert this_host.dial_host(_node(host)) == THIS


@pytest.mark.parametrize("labels", [{}, None, {"this_host": False}, {"this_host": "true"}, {"rack": "a"}])
def test_a_machine_that_only_says_loopback_gains_nothing(labels: dict[str, Any] | None, one_mac: None) -> None:
    """Any machine may report 127.0.0.1: not dialled as this host, no share of its memory, no scrape there."""
    node = _node()
    node.labels_json = labels
    assert not this_host.is_this_host(node)
    assert this_host.dial_host(node) == "127.0.0.1"
    assert store_names(node) == ["127.0.0.1"]
    assert this_host.model_budget_bytes(node) is None
    target = scrape_target(node)
    assert target is not None and target.address == "127.0.0.1"


def test_the_mark_is_a_new_dictionary_and_leaves_the_other_labels() -> None:
    before = {"rack": "a"}
    after = this_host.marked(before, this_host=True)
    assert (before, after) == ({"rack": "a"}, {"rack": "a", "this_host": True})
    assert this_host.marked(after, this_host=False) == {"rack": "a"}


@pytest.mark.parametrize("host", ["10.0.0.9", "mac.example", "", None])
def test_any_other_host_is_dialled_as_before(host: str | None, one_mac: None) -> None:
    assert not this_host.is_this_host(_node(host))
    assert this_host.dial_host(_node(host)) == host


def test_the_address_behind_this_hosts_name_is_reserved_too(one_mac: None, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def getaddrinfo(name: str, _port: None) -> list[Any]:
        asked.append(name)
        if len(asked) <= 2:  # this host's name and Docker's gateway
            raise OSError("not yet")
        return [(2, 1, 6, "", ("192.168.65.254", 0)), (30, 1, 6, "", ("fdc4:f303:9324::254", 0, 0, 0))]

    monkeypatch.setattr(this_host.socket, "getaddrinfo", getaddrinfo)
    now = [1000.0]
    monkeypatch.setattr(this_host.time, "monotonic", lambda: now[0])
    this_host._answers.clear()
    try:
        assert not this_host.is_reserved("192.168.65.254")  # no name is known yet
        now[0] += this_host._FAILED_SECONDS
        for host in ("192.168.65.254", "::ffff:192.168.65.254", "host=192.168.65.254", "FDC4:F303:9324:0::254", THIS, f"{THIS}."):
            assert this_host.is_reserved(host), host
        for host in ("192.168.66.25", "10.0.0.9", "127.0.0.1", "", None):
            assert not this_host.is_reserved(host), host
        assert asked == [THIS, "gateway.docker.internal"] * 2
        monkeypatch.setattr(settings, "this_host_address", "")
        assert not this_host.is_reserved("192.168.65.254")
        assert asked == [THIS, "gateway.docker.internal"] * 2
    finally:
        this_host._answers.clear()


def _resolver(monkeypatch: pytest.MonkeyPatch, known: dict[str, str]) -> tuple[list[str], list[float]]:
    """A resolver that knows *known* only, and a clock to move."""
    asked: list[str] = []
    now = [1000.0]

    def getaddrinfo(name: str, _port: None) -> list[Any]:
        asked.append(name)
        if name not in known:
            raise OSError("unknown")
        return [(2, 1, 6, "", (known[name], 0))]

    monkeypatch.setattr(this_host.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(this_host.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(this_host, "_answers", {})
    return asked, now


def test_the_addresses_behind_dockers_names_are_reserved_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """ASVS 5.0 V8.3.1: refusing the name alone leaves the address behind it."""
    _resolver(monkeypatch, {THIS: "192.168.65.254", "gateway.docker.internal": "192.168.65.1", "own.example": "10.9.8.7"})
    monkeypatch.setattr(settings, "this_host_address", "own.example")
    for host in ("10.9.8.7", "192.168.65.254", "192.168.65.1"):
        assert this_host.is_reserved(host), host
    assert not this_host.is_reserved("192.168.1.20")  # the host's address in the LAN


@pytest.mark.parametrize("host", ["fe80::1%eth0", "[fe80::1%eth0]", "host=fe80::1%25", "FE80:0::1%12"])
def test_a_zone_id_does_not_get_a_reserved_address_through(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """ASVS 5.0 V2.2.1."""
    _resolver(monkeypatch, {THIS: "fe80::1%en0"})
    monkeypatch.setattr(settings, "this_host_address", THIS)
    assert this_host.is_reserved(host)
    assert this_host.is_loopback("::1%lo0") and this_host.is_loopback("[::1%lo0]")


def test_with_an_address_for_this_host_another_machine_joins_with_an_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """ASVS 5.0 V8.3.1: what a name stands for can change between the check and the dial."""
    asked, _ = _resolver(monkeypatch, {THIS: "192.168.65.254", "mac.example": "192.168.1.20"})
    monkeypatch.setattr(settings, "this_host_address", THIS)
    assert this_host.is_reserved("mac.example") and this_host.is_reserved("nowhere.example")
    assert not this_host.is_reserved("localhost") and not this_host.is_reserved("192.168.1.20")
    assert "mac.example" not in asked
    monkeypatch.setattr(settings, "this_host_address", "")
    assert not this_host.is_reserved("mac.example")


@pytest.mark.parametrize("host", ["3232252414", "0xc0a841fe", "0300.0250.0101.0376", "192.168.16894"])
def test_other_spellings_of_a_reserved_ipv4_address_are_reserved(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """ASVS 5.0 V2.2.1: the resolver reads these as 192.168.65.254, so the check does too."""
    _resolver(monkeypatch, {THIS: "192.168.65.254"})
    monkeypatch.setattr(settings, "this_host_address", THIS)
    assert this_host.is_reserved(host)
    assert this_host.is_loopback("127.1") and this_host.is_loopback("2130706433")


@pytest.mark.parametrize("host", [
    "x@host.docker.internal", "host.docker.internal:8000", "192.0.2.10:8000", "10.0.0.1/24", "a b.example",
    "http://192.0.2.10", "mac.example#", "-mac.example", "a" * 64 + ".example",
    "10.0.0.1%@host.docker.internal", "fe80::1%@host.docker.internal", "10.0.0.1%:22", "10.0.0.1%eth0", "[10.0.0.1]",
    "[fe80::1", "fe80::1]", "[[fe80::1]]", "fe80::1%", "fe80::1%a/b", "ho\u017ft.docker.internal", "\u212aey.example",
    "host=10.0.0.9", "mac..example",
])
def test_what_is_no_address_or_host_name_is_refused(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """ASVS 5.0 V2.2.1: the reported host goes into the address the server dials, with or without a server name."""
    _resolver(monkeypatch, {})
    for own in ("", THIS):
        monkeypatch.setattr(settings, "this_host_address", own)
        assert not this_host.well_formed(host)
        assert this_host.is_reserved(host), (own, host)


@pytest.mark.parametrize("host", [
    "Sachi-MacBook-Pro.local", "my_host", "dgx01", "192.168.1.20", "fe80::1%en0", "[fe80::1%25en0]", "[::1]", "mac.example.",
])
def test_what_machines_report_is_well_formed(host: str) -> None:
    assert this_host.well_formed(host)


def test_answers_and_failures_are_kept_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    known = {"a.example": "10.0.0.1"}
    asked, now = _resolver(monkeypatch, known)
    for _ in range(2):
        assert this_host._addresses_of("a.example")
        with pytest.raises(OSError):
            this_host._addresses_of("b.example")
    assert asked == ["a.example", "b.example"]
    now[0] += this_host._FAILED_SECONDS
    known["b.example"] = "10.0.0.2"
    assert this_host._addresses_of("b.example") and this_host._addresses_of("a.example")
    assert asked == ["a.example", "b.example", "b.example"]
    now[0] += this_host._FOUND_SECONDS
    del known["a.example"]  # a failure after an answer keeps the answer
    assert this_host._addresses_of("a.example") == this_host._addresses_of("a.example")
    assert asked[-2:] == ["b.example", "a.example"]
    for number in range(3 * this_host._MOST_ANSWERS):
        with pytest.raises(OSError):
            this_host._addresses_of(f"n{number}.example")
    assert len(this_host._answers) == this_host._MOST_ANSWERS


def test_a_failed_lookup_keeps_what_another_thread_found_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two lookups at once: the one that failed must not write back its older ``None`` over the answer."""
    _, now = _resolver(monkeypatch, {})

    def getaddrinfo(name: str, _port: None) -> list[Any]:
        this_host._answers[name] = (now[0] + this_host._FOUND_SECONDS, frozenset({this_host._address("10.0.0.7")}))
        raise OSError("timed out")  # the other thread stored its answer while this one waited

    monkeypatch.setattr(this_host.socket, "getaddrinfo", getaddrinfo)
    assert this_host._addresses_of("a.example") == {this_host._address("10.0.0.7")}


def test_without_an_address_for_this_host_loopback_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "this_host_address", "")
    assert this_host.dial_host(_node()) == "127.0.0.1"
    assert store_names(_node()) == ["127.0.0.1"]


def test_the_certificate_of_this_host_also_names_what_containers_dial(one_mac: None) -> None:
    assert store_names(_node()) == ["127.0.0.1", THIS]
    assert store_names(_node("10.0.0.9")) == ["10.0.0.9"]
    assert store.machine_names("host=127.0.0.1", this_host=True) == ["127.0.0.1", THIS]
    assert store.machine_names("127.0.0.1") == ["127.0.0.1"]
    assert store.machine_names(None, this_host=True) == []


def test_prometheus_scrapes_this_host_through_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "this_host_address", "")  # Prometheus is in a container either way
    for host in ("127.0.0.1", "::1"):
        target = scrape_target(_node(host))
        assert target is not None
        assert (target.address, target.url) == (THIS, f"http://{THIS}:9468/metrics")
    other = scrape_target(_node("Mac.example"))
    assert other is not None and other.url == "http://Mac.example:9468/metrics"


@pytest.mark.parametrize("host", [
    "::192.168.65.254", "[::192.168.65.254]", "::c0a8:41fe", "64:ff9b::c0a8:41fe", "64:ff9b::192.168.65.254",
])
def test_ipv6_forms_of_a_reserved_ipv4_address_are_reserved(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """ASVS 5.0 V2.2.1: IPv4-compatible and NAT64 carry an IPv4 address."""
    _resolver(monkeypatch, {THIS: "192.168.65.254"})
    monkeypatch.setattr(settings, "this_host_address", THIS)
    assert this_host.is_reserved(host)
    assert str(this_host._address(host)) == "192.168.65.254"


def test_unspecified_and_loopback_ipv6_are_not_read_as_ipv4() -> None:
    assert str(this_host._address("::")) == "::"
    assert str(this_host._address("::1")) == "::1"
    assert this_host.is_loopback("::1") and this_host.is_loopback("::")  # unspecified: the machine itself too


def test_the_containers_gateway_is_reserved(monkeypatch: pytest.MonkeyPatch, gateways: set[Any]) -> None:
    """ASVS 5.0 V8.3.1: on a Docker network the default gateway is the host; its LAN address stays allowed."""
    _resolver(monkeypatch, {})
    gateways.add(this_host._address("172.18.0.1"))
    monkeypatch.setattr(settings, "this_host_address", THIS)
    assert this_host.is_reserved("172.18.0.1") and this_host.is_reserved("::ffff:172.18.0.1")
    assert not this_host.is_reserved("172.18.0.2") and not this_host.is_reserved("192.168.1.20")
    monkeypatch.setattr(settings, "this_host_address", "")
    assert not this_host.is_reserved("172.18.0.1")


def test_the_gateway_is_read_from_the_default_route(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    table = tmp_path / "route"
    monkeypatch.setattr(this_host, "_ROUTES", table)
    assert _READ_GATEWAYS() == frozenset()  # no table: not Linux
    table.write_text(
        "Iface\tDestination\tGateway\tFlags\n"
        "eth0\t00000000\t010012AC\t0003\n"
        "eth0\t000012AC\t00000000\t0001\n"
        "tun0\t00000000\t00000000\t0001\n"
        "bad\t00000000\tnothex\t0003\n",
        encoding="ascii",
    )
    assert _READ_GATEWAYS() == {this_host._address("172.18.0.1")}


@pytest.mark.parametrize(("behind", "whole"), [("192.168.65.254", True), ("172.17.0.1", False)])
def test_docker_desktops_range_is_reserved_where_dockers_name_is_in_it(
    behind: str, whole: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASVS 5.0 V8.3.1."""
    _resolver(monkeypatch, {THIS: behind})
    monkeypatch.setattr(settings, "this_host_address", THIS)
    for host in ("192.168.65.0", "192.168.65.3", "192.168.65.255"):
        assert this_host.is_reserved(host) is whole, host
    assert not this_host.is_reserved("192.168.64.1") and not this_host.is_reserved("192.168.66.1")


@pytest.mark.parametrize("host", [" 10.0.0.9", "10.0.0.9 ", "mac.example\n", "\tlocalhost", " ", "   ", "\n"])
def test_surrounding_space_is_not_well_formed(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """ASVS 5.0 V2.2.1: the raw text is what gets stored and dialled."""
    _resolver(monkeypatch, {})
    for own in ("", THIS):
        monkeypatch.setattr(settings, "this_host_address", own)
        assert not this_host.well_formed(host)
        assert this_host.is_reserved(host), (own, host)


@pytest.mark.parametrize("host", ["127.0.0.1.", "localhost.", "LOCALHOST."])
def test_one_final_dot_still_means_loopback(host: str) -> None:
    assert this_host.is_loopback(host)


# --- memory ---------------------------------------------------------------------------------------


def _needs(weights_gib: float) -> fit_mod.ModelNeeds:
    return fit_mod.ModelNeeds(weights_bytes=int(weights_gib * GiB), kv_bytes_per_token=100_000, max_context=8192)


def test_the_budget_counts_only_on_this_host(one_mac: None) -> None:
    assert this_host.model_budget_bytes(_node()) == 30 * GiB
    assert this_host.model_budget_bytes(_node("10.0.0.9")) is None
    assert "model_budget_bytes" not in metal_from_node(_node("10.0.0.9"))
    assert metal_from_node(_node())["model_budget_bytes"] == 30 * GiB
    assert admission.memory_ceiling(_node("10.0.0.9"))[1] == fit_mod.metal_ceiling_share(R64, 64 * GiB)


def test_plan_and_admission_give_the_same_lower_ceiling(one_mac: None) -> None:
    share = admission.memory_ceiling(_node())[1]
    assert share == int(30 * GiB / R64 * 10_000) / 10_000
    fit = fit_mod.plan_metal(_needs(26), metal_from_node(_node()))
    assert fit.status == "fits" and fit.suggested_gpu_memory_utilization <= share
    assert fit.metal["ceiling_bytes"] == admission.memory_ceiling(_node())[0]
    admitted = admission.memory_budget(_node(), None, fit.suggested_gpu_memory_utilization)
    assert admitted["gpu_memory_utilization"] == pytest.approx(fit.suggested_gpu_memory_utilization)
    assert admission.memory_budget(_node(), None)["gpu_memory_utilization"] == share
    assert fit_mod.plan_metal(_needs(32), metal_from_node(_node())).status == "too_large"


def test_a_mac_with_the_server_is_offered_fewer_chats_and_keeps_the_choice(one_mac: None) -> None:
    small = _needs(1)
    alone = fit_mod.plan_metal(small, metal_from_node(_node("10.0.0.9")))
    shared = fit_mod.plan_metal(small, metal_from_node(_node()))
    assert (alone.max_num_seqs, shared.max_num_seqs) == (8, 4)
    assert "sequences_reduced" not in shared.notes  # it is the suggestion, nothing was cut
    assert shared.suggested_gpu_memory_utilization < alone.suggested_gpu_memory_utilization
    asked = fit_mod.plan_metal(small, metal_from_node(_node()), sequences=8)
    assert (asked.status, asked.max_num_seqs) == ("fits", 8)


def test_a_budget_above_todays_ceiling_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    before = (admission.memory_budget(_node(), None), admission.memory_ceiling(_node()))
    monkeypatch.setattr(settings, "model_memory_bytes", 500 * GiB)
    assert (admission.memory_budget(_node(), None), admission.memory_ceiling(_node())) == before


def test_a_refusal_the_budget_causes_says_why(one_mac: None) -> None:
    with pytest.raises(ValueError, match=r"at most about 30\.0 GiB.*also runs the Fadenstack server"):
        admission.memory_budget(_node(), "40Gi")


def test_a_budget_too_small_for_the_least_share_is_never_lifted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "model_memory_bytes", 2 * GiB)  # under 0.05 of the working set
    for memory, share in ((None, None), ("1Gi", None), (None, 0.01)):
        with pytest.raises(ValueError, match="also runs the Fadenstack server"):
            admission.memory_budget(_node(), memory, share)
    monkeypatch.setattr(settings, "model_memory_bytes", 4 * GiB)  # under 0.10: the plan's least
    assert fit_mod.plan_metal(_needs(0.5), metal_from_node(_node())).status == "too_large"
    for nothing_left in (0, -GiB):
        monkeypatch.setattr(settings, "model_memory_bytes", nothing_left)
        assert fit_mod.plan_metal(_needs(0.5), metal_from_node(_node())).status == "too_large"
        with pytest.raises(ValueError, match=r"leaves a model 0\.0 GiB"):
            admission.memory_budget(_node(), None)


@pytest.mark.parametrize(("claimed", "stored"), [
    ("10.1", "10.0.0.1"), ("167772161", "10.0.0.1"), ("[::1]", "::1"), ("::ffff:192.0.2.1", "192.0.2.1"),
    ("FE80:0::1%en0", "fe80::1"), ("spark.lan", None), ("x@192.0.2.1", None),
])
def test_an_address_is_stored_in_one_form(claimed: str, stored: str | None) -> None:
    """ASVS 5.0 V2.2.1: the raw text would reach the dial URL and the certificate's names."""
    assert this_host.canonical_address(claimed) == stored


def test_unspecified_addresses_mean_the_machine_itself() -> None:
    assert this_host.is_loopback("0.0.0.0") and this_host.is_loopback("::")


def test_an_ignored_address_is_logged_once_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    from faden_backend.services.nodes import service as node_service  # noqa: PLC0415

    now = [5000.0]
    monkeypatch.setattr(node_service.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(node_service, "_IGNORED_LOGGED", {})
    said = [node_service._first_in_a_while("a", "172.18.0.1") for _ in range(3)]
    assert said == [True, False, False]
    assert node_service._first_in_a_while("a", "172.18.0.9")
    # Alternating between the two says nothing new within the hour.
    assert not any(node_service._first_in_a_while("a", h) for h in ("172.18.0.1", "172.18.0.9") * 3)
    assert node_service._first_in_a_while("b", "172.18.0.1")
    now[0] += node_service._IGNORED_EVERY_S
    assert node_service._first_in_a_while("a", "172.18.0.9")


def test_the_ignored_address_log_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from faden_backend.services.nodes import service as node_service  # noqa: PLC0415

    monkeypatch.setattr(node_service, "_IGNORED_LOGGED", {})
    for n in range(3000):
        node_service._first_in_a_while(f"agent-{n}", "172.18.0.1")
    assert len(node_service._IGNORED_LOGGED) == 1024
    assert ("agent-2999", "172.18.0.1") in node_service._IGNORED_LOGGED


@pytest.mark.parametrize(("host", "written"), [
    ("192.0.2.10", "192.0.2.10"), ("2001:db8::7", "[2001:db8::7]"), ("::1", "[::1]"),
    ("[2001:db8::7]", "[2001:db8::7]"), ("spark.lan", "spark.lan"), (" 2001:db8::7 ", "[2001:db8::7]"), ("", ""),
])
def test_an_ipv6_host_goes_into_a_url_in_brackets(host: str, written: str) -> None:
    assert this_host.in_url(host) == written


def test_a_machine_on_ipv6_is_dialled_and_scraped_by_a_valid_url() -> None:
    node = SimpleNamespace(id="n1", host="2001:db8::7", labels_json={},
                           capabilities_json={"native_metrics": {"port": 9468}})
    target = scrape_target(node)
    assert target is not None
    assert target.url == "http://[2001:db8::7]:9468/metrics"
    assert httpx.URL(f"https://{this_host.in_url(this_host.dial_host(node))}:8443").host == "2001:db8::7"


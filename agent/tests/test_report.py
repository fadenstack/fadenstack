"""``faden-agent report``: enough to find a fault, and nothing that names a person, a machine or what was said."""

from __future__ import annotations

import json
import re
import time
import unicodedata
from pathlib import Path

import pytest

from faden_agent import __main__ as cli
from faden_agent import darwin_service as ds
from faden_agent import report

UUID = "44b2efde-ecee-45b7-a1e2-1ae934ea49c6"
LOG = f"""\
2026-12-25 08:00:00,001 INFO [faden_agent.service] Static capabilities: {{'hostname': 'alex-mac.local'}}
2026-12-25 08:00:01,001 WARNING [faden_agent.service] Node stream unavailable: https://fadenstack.example.com:443/ws?token=abc refused 192.0.2.17; retrying in 2 s.
2026-12-25 08:00:09,001 WARNING [faden_agent.service] Node stream unavailable: https://fadenstack.example.com:443/ws?token=abc refused 192.0.2.17; retrying in 30 s.
2026-12-25 08:01:00,001 ERROR [faden_agent.stream_client] Handling command {UUID} failed
Traceback (most recent call last):
  File "/Users/alex/build/faden_agent/dispatcher.py", line 104, in handle
    await self._run(secret_thing="my own words")
  File "/Users/alex/build/faden_agent/native/manager.py", line 540, in start
    raise NativeError("Acme/secret-model for alex@example.com")
faden_agent.native.common.NativeError: Acme/secret-model for alex@example.com is not there
2026-12-25 08:02:00,001 WARNING [faden_agent.native.manager] Native worker {UUID} exited: ERROR 12-25 [serving.py:10] input_value='please keep my diagnosis private'
pydantic_core.ValidationError: 1 validation error, input_value='my diagnosis'
RuntimeError: [METAL] Command buffer execution failed: Insufficient Memory
2026-12-25 08:03:00,001 WARNING [faden_agent.service] Cannot write /Users/alex/x or /Volumes/Alex Disk/y at fe80::1c2b:3aff:fe4d:5e6f%en0 for my-chat (models--Acme--secret-model) with key sk-abcdefghijklmnopqrstuvwxyz012345
"""
PRIVATE = ("alex", "example", "192.0.2", "acme", "secret", "diagnosis", "own words", "fe80", "my-chat", "sk-", UUID[:8], "token")


class Runner(ds.Runner):
    ANSWERS = {
        "-productVersion": "27.3\n", "-buildVersion": "26D123\n", "machdep.cpu.brand_string": "Apple M5 Pro\n",
        "hw.ncpu": "18\n", "hw.memsize": f"{64 * 2**30}\n", "kern.boottime": "{ sec = 1000, usec = 5 } Fri\n",
    }

    def run(self, argv, *, uid=None, gid=None):  # noqa: ANN001, ANN201
        if "print" in argv:
            return ds.Result(0, "\tpid = 77\n\truns = 3\n", "")
        return ds.Result(0, self.ANSWERS[argv[-1]], "")


@pytest.fixture()
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ds.Layout:
    layout = ds.Layout(tmp_path)
    layout.log_dir.mkdir(parents=True)
    layout.log_file.write_text(LOG, encoding="utf-8")
    (layout.models / "models--Acme--secret-model").mkdir(parents=True)
    native = layout.state_dir / "native"
    (native / "workers").mkdir(parents=True)
    (native / "runtimes" / "metal-0.35").mkdir(parents=True)
    record(layout, "a", state="failed", exit_code=1, ready_at=None,
           last_error=f"No room for Acme/secret-model in /Users/alex/models {UUID}\nValueError: 440 GiB needed")
    record(layout, "b", state="failed", exit_code=-9, ready_at=5.0, last_error="RuntimeError: 'my diagnosis' of alex")
    monkeypatch.setenv("SUDO_USER", "alex")
    monkeypatch.setattr(report.socket, "gethostname", lambda: "alex-mac.local")
    return layout


def record(layout: ds.Layout, name: str, **values: object) -> None:
    path = layout.state_dir / "native" / "workers" / f"{name}.json"
    path.write_text(json.dumps({"served_model_name": "my-chat", "model": {"bytes": 2**31}, **values}), encoding="utf-8")


def text(layout: ds.Layout, **env: str) -> str:
    settings = {"FADEN_NODE_AGENT_BACKEND_URL": "https://fadenstack.example.com", "FADEN_NODE_AGENT_LOG_LEVEL": "DEBUG", **env}
    return report.make(version="0.3.1", layout=layout, runner=Runner(), env=settings,
                       status=["  Packet filter: active (checked 5 s ago)"], store=layout.models, now=4600)


def test_nothing_private_is_in_it(layout: ds.Layout) -> None:
    made = text(layout, FADEN_NODE_AGENT_TLS_CA_BUNDLE="/Users/alex/ca.crt").lower()
    assert [word for word in PRIVATE if word in made] == []


def test_it_says_what_the_mac_is(layout: ds.Layout) -> None:
    made = text(layout)
    for line in ("Agent: 0.3.1", "macOS: 27.3 (26D123)", "Up for 3600 seconds", "Server: on another machine",
                 "Service: running, started 3 times since the Mac started", "Engine: metal-0.35",
                 "Settings made: BACKEND_URL, LOG_LEVEL", "Packet filter: active (checked 5 s ago)"):
        assert line in made.splitlines()
    assert "Mac: Apple M5 Pro, 18 cores, 64 GB memory" in made


def test_the_server_on_the_same_mac_is_told(layout: ds.Layout) -> None:
    assert "Server: on this Mac" in text(layout, FADEN_NODE_AGENT_BACKEND_URL="https://localhost")


def test_a_start_that_failed_keeps_the_engines_words(layout: ds.Layout) -> None:
    made = text(layout)
    assert "1. state failed, model files 2.0 GB, exit code 1, never became ready" in made
    assert "    ValueError: 440 GiB needed" in made


def test_a_model_people_used_gives_only_the_errors_names(layout: ds.Layout) -> None:
    made = text(layout)
    assert "exit code -9, answered before\n    errors named: RuntimeError\n" in made
    assert "a model's engine exited: ValidationError, RuntimeError" in made


def test_a_word_that_looks_like_an_errors_name_is_not_told(layout: ds.Layout) -> None:
    record(layout, "d", state="failed", exit_code=1, ready_at=5.0, last_error="ValueError: MyDivorceError and AlexTimeout")
    layout.log_file.write_text(
        "2026-12-25 08:00:00,001 WARNING [faden_agent.native.manager] Native worker x exited: MyDivorceError\n", encoding="utf-8")
    made = text(layout)
    assert "    errors named: ValueError, another error\n" in made
    assert "a model's engine exited: another error" in made
    assert "Divorce" not in made and "AlexTimeout" not in made


def test_the_agents_own_errors_are_known() -> None:
    package = Path(report.__file__).parent
    ours = {name for path in package.rglob("*.py")
            for name in re.findall(r"^\s*class ([A-Z]\w*(?:Error|Refused|Timeout))\b", path.read_text(encoding="utf-8"), re.MULTILINE)}
    assert "NativeError" in ours
    assert {name for name in ours if not name.startswith("Ray")} <= report.KNOWN_ERRORS  # Ray's are never on a Mac


def test_what_repeats_is_told_once(layout: ds.Layout) -> None:
    lines = [line for line in text(layout).splitlines() if "Node stream unavailable" in line]
    assert lines == ["2026-12-25 08:00:09 (2 times) WARNING [faden_agent.service] "
                     "Node stream unavailable: <address> refused <address>; retrying in 30 s."]


def test_an_error_keeps_the_places_in_our_code(layout: ds.Layout) -> None:
    assert "    native/manager.py:540 start\n    NativeError\n" in text(layout)


@pytest.mark.parametrize("kept", [
    "The packet-filter check is late: no answer for 12 s", "440.1 GiB needed, 40.1 GiB allowed",
    "[faden_agent.service] stopped", "config.json has an auto_map key", "api.sock is gone, see agent.log",
    "10:15:20 build 26D123", "vllm_metal/engine.py line 40", "HTTP 503 from the server, version 0.35.0",
    "torch.nn.functional failed", "no model.safetensors.index.json here", "libmlx.so and README.md, e.g. in 3.5GiB.",
])
def test_plain_facts_stay(kept: str) -> None:
    assert report.Scrub(names=["alex", ""], models=[])(kept) == kept


@pytest.mark.parametrize(("private", "hidden"), [
    ("müller.fritz.box", "müller"), ("jörg-macbook.local", "jörg"), ("gpu01.lab42", "gpu01"), ("nas.site1:8443", "site1"),
    ("ip-10-0-0-5", "10-0"), ("/net/nas.office.lan/share", "office"), ("zhāng.wèi.example", "zhāng"),
    ("ip-10-0-0-5.corp.acme.com", "acme"), ("ip-10-0-0-5.corp.acme.com", "10-0"), ("config.site1", "site1"),
    ("model.lab42.zz", "lab42"), ("config.site1:8443", "site1"), ("ray.office1.lab:8443", "office1"),
    ("mu\u0308ller-nas.fritz.box", "ller"), ("\u0938\u0930\u094d\u0935\u0930.\u0918\u0930", "\u0938\u0930"),
    ("/net/nas.acme.xyz/x", "acme"), ("/mnt/gpu01.lab42/", "gpu01"), ("model.acme-corp.se", "acme"),
    ("config.lab42.priv:9000", "lab42"), ("args.acme-corp.zz", "acme"), ("ip-10-0-0-5.us-west-2.compute.internal", "west"),
    ("nas.acme.corp\u2192config.json", "acme"), ("nas.acme.corp\uff0cconfig.json", "acme"),
    ("nas.office.lan\u219210.0.0.5", "office"), ("ray.office.lan\u201d", "office"), ("api.acme.app/v1", "acme"),
    ("/net/nas.acme.app/x", "acme"), ("/net/acme.app/x", "acme"), ("ray.acme-lab.zz", "acme"),
    ("...nas.acme.lan", "acme"), ("-nas.acme.lab42", "acme"), ("nas.acme.lan->10.0.0.5", "acme"),
    ("nas.acme.lan-", "acme"), ("nas.acme.lab42-", "acme"), ("nas.acme.lan--word", "acme"),
    ("--nas.office.lan", "office"), ("---gpu01.lab42---", "gpu01"), ("-https://u:p@nas/x", "u:p"),
    ("...https://nas/x", "nas/"), ("1.https://nas/x", "nas/"), ("failed.-nas.office.lan", "office"),
    ("x.-gpu01.lab42", "gpu01"), ("db.acme.lan.-nas.office.lan", "office"), ("*.office.lan", "office"),
    ("NO_PROXY=localhost,.office.lan,.corp.acme.com", "office"), ("NO_PROXY=localhost,.corp.acme.com", "acme"),
    (" .corp.acme.com", "acme"), ("x:.gpu01.lab42", "gpu01"), ("/.nas.office.lan", "office"),
    ("._nas.office.lan", "office"), ("w-.gpu01.lab42", "gpu01"), ("worker-ip-10-0-0-5", "10-0"),
    ("-ip-10-0-0-5", "10-0"), ("x.-ip-10-0-0-5", "10-0"), ("ip-10-0-0-5-x", "10-0"), ("nas.office.lan.1", "office"),
    ("gpu01.lab42.x", "gpu01"), ("nas.office.lan._", "office"), ("foo().nas.corp.com", "corp"),
    ("x[0].nas.office.lan", "office"), ("(10.0.0.5).nas.office.lan", "office"), ("node_ip-10-0-0-5", "10-0"),
    ("from .nas.office.lan import x", "office"), ("gpu01.lab42.1", "gpu01"), ("gpu01.lab42.8443", "gpu01"),
    ("nas.acme.xyz.443", "acme"), ("refused from .gpu01.lab42", "gpu01"), ("from .nas.acme.lab42:8443", "acme"),
    ("from .nas.acme.lab42 failed", "acme"), ("model.gpu01.lab42.1", "gpu01"), ("x.acme-lab.zz.1", "acme"),
])
def test_host_names_in_any_script_with_digits_or_in_a_path_are_replaced(private: str, hidden: str) -> None:
    out = report.Scrub()(f"Cannot use {private} now")
    assert hidden not in out and "<address>" in out, out


@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_a_name_is_found_however_its_letters_are_composed(form: str) -> None:
    name = unicodedata.normalize("NFD", "J\u00f6rg M\u00fcller")  # as macOS may give it
    out = report.Scrub(names=[name])("by " + unicodedata.normalize(form, "J\u00f6rg M\u00fcller") + " today")
    assert out == "by <name> today", out


@pytest.mark.parametrize("kept", [
    "self.config is None", "KeyError: model.embed_tokens.weight", "cls.registry is empty", "kwargs.max_tokens unset",
    "x[0].weight.data_ptr", "foo().bar_baz.qux_x", "see e.g. the log", "model.layers.12", "x.shape.1",
    "from .engine.core import EngineCore", "from ..engine.core import X", "qwen3-0.6b-q4.gguf.part",
    "model.safetensors.incomplete", "zip-10-0-0-5",
    "/Applications/Docker.app/Contents/MacOS is old", "see /opt/faden/agent.json and vllm_metal/engine.py:40",
])
def test_names_in_the_code_stay(kept: str) -> None:
    assert report.Scrub()(kept) == kept


@pytest.mark.parametrize("private", [
    "password=hunter2", "'token': 'ab12'", '"api_key": "short one"', "Authorization: Bearer ab12cd", "sent Bearer ab12cd34",
    "FADEN_NODE_AGENT_ENROLLMENT_TOKEN=ab12", "passphrase: hunter2", "nas.office.lan", "db01.internal", "mail.hunter2.de",
    "10.88.10.7", "10.88.10.7.", "10.88.10.7, then", "ab12.fritz.box", "api.ab12.app", "ab12.office.whatever", "mail.ab12.sh",
    "ab12.example.berlin.", "[fd00::ab12]:443", "hunter2@mail.example.org", "/Users/hunter2/Documents", "Hunter2 was here",
])
def test_what_must_not_be_posted_is_replaced(private: str) -> None:
    out = report.Scrub(names=["hunter2"])(f"Cannot use {private} now").lower().replace("<e-mail>", "")
    assert not [w for w in ("hunter2", "ab12", "short one", "office", "db01", "10.88", "fd00", "mail") if w in out], out
    assert out.startswith("cannot use")


def test_the_other_people_of_this_mac_are_not_named(layout: ds.Layout) -> None:
    (layout.root / "Users" / "robin").mkdir(parents=True)
    (layout.root / "Users" / "Shared").mkdir()
    layout.log_file.write_text("2026-12-25 08:00:00,001 ERROR [x] Shared by robin\n", encoding="utf-8")
    assert "ERROR [x] Shared by <name>" in text(layout)


HOSTILE = "\x1b]52;c;cm0gLXJm\x07\x1b]0;title\x1b\\\x1b[2J\x1b[31m\x9b1mred\x1b[0m\x08\x07\x00\u202edrow\u2066\u200b\x1bc\rover"


def test_nothing_a_terminal_acts_on_is_shown(layout: ds.Layout) -> None:
    record(layout, "c", state=f"failed{HOSTILE}", exit_code=f"1{HOSTILE}", ready_at=None, last_error=f"ValueError {HOSTILE}")
    layout.log_file.write_text(
        f"2026-12-25 08:00:00,001 ERROR [x] said {HOSTILE}\n2026-12-25 08:00:01,001 ERROR [x] pass\x1b[0mword\u200b=hunter2\n",
        encoding="utf-8",
    )
    (layout.state_dir / "native" / "runtimes" / "e\x1b[2Jngine").mkdir()
    made = text(layout, **{"FADEN_NODE_AGENT_\x1b[2JX": "1"})
    assert [c for c in made if c != "\n" and not c.isprintable()] == []
    assert "said red" in made and "cm0gLXJm" not in made and "title" not in made
    assert "hunter2" not in made and "password=<secret>" in made


def test_a_very_long_line_is_cut_between_words_and_quickly() -> None:
    code = "k" * 40
    line = "a b " * 997 + code  # the cut falls into the code
    assert "kkk" not in report.Scrub()(line)
    assert report.Scrub()("x" * 2_000_000) == "<code>"


def test_a_link_in_place_of_the_log_is_not_followed(layout: ds.Layout, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text("2026-12-25 08:00:00,001 ERROR [x] of another file\n", encoding="utf-8")
    layout.log_file.unlink()
    layout.log_file.symlink_to(other)
    assert text(layout).endswith("Warnings and errors of the agent\nnone\n")


def test_a_second_name_for_another_file_is_not_read(layout: ds.Layout, tmp_path: Path) -> None:
    """A hard link is no link to look at: the file has two names."""
    other = tmp_path / "other"
    other.write_text("2026-12-25 08:00:00,001 ERROR [x] of another file\n", encoding="utf-8")
    layout.log_file.unlink()
    layout.log_file.hardlink_to(other)
    assert text(layout).endswith("Warnings and errors of the agent\nnone\n")


def test_a_bare_mac_still_gets_a_report(tmp_path: Path) -> None:
    made = report.make(version="0.3.1", layout=ds.Layout(tmp_path), runner=Runner(), env={}, status=[],
                       store=tmp_path / "none", now=1)
    assert "Engine: none yet" in made and "unknown free for models" in made


def test_the_command_needs_root_and_a_mac(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "_IS_DARWIN", False)
    with pytest.raises(SystemExit) as stopped:
        cli.cmd_report()
    assert stopped.value.code == 2
    monkeypatch.setattr(cli, "_IS_DARWIN", True)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 501)
    with pytest.raises(SystemExit):
        cli.cmd_report()
    assert "sudo" in capsys.readouterr().out


def test_long_crafted_lines_are_scrubbed_quickly() -> None:
    """A pattern tried at every character of a long word took seconds per line (ASVS 5.0 V16.4.1: the report runs)."""
    scrub = report.Scrub(names=["hunter2"])
    lines = ["a-" * 2000, "a.b-c.d-" * 500, "a" * 4000, "ab-c-" * 800, "-." * 2000, "a.-" * 1333, "x+y." * 1000]
    started = time.perf_counter()
    for line in lines:
        scrub(line)
    assert time.perf_counter() - started < 1.0  # about 10 ms here; before, over a second


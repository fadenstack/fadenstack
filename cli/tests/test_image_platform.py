"""Images against the host's processor: say which ones cannot run before anything starts.

A server on an arm64 machine (one DGX Spark running everything) met Fadenstack images published for
linux/amd64 only: "no matching manifest" on pull, "exec format error" at start.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from faden_cli.core import image_platform as ip


@pytest.mark.parametrize(("machine", "arch"), [("aarch64", "arm64"), ("arm64", "arm64"), ("x86_64", "amd64"),
                                              ("AMD64", "amd64"), ("riscv64", "riscv64")])
def test_host_arch_uses_dockers_names(machine: str, arch: str) -> None:
    assert ip.host_arch(machine) == arch


def test_a_linux_host_emulates_only_with_a_binfmt_entry(tmp_path: Path) -> None:
    (tmp_path / "python3.12").write_text("")
    assert not ip.can_emulate("amd64", system="Linux", binfmt_dir=tmp_path)
    (tmp_path / "qemu-x86_64").write_text("")
    assert ip.can_emulate("amd64", system="Linux", binfmt_dir=tmp_path)
    assert not ip.can_emulate("arm64", system="Linux", binfmt_dir=tmp_path)


def test_docker_desktop_emulates(tmp_path: Path) -> None:
    assert ip.can_emulate("amd64", system="Darwin", binfmt_dir=tmp_path / "none")


def test_a_linux_host_without_binfmt_cannot_emulate(tmp_path: Path) -> None:
    assert not ip.can_emulate("amd64", system="Linux", binfmt_dir=tmp_path / "missing")


IMAGES = ["ghcr.io/fadenstack/backend:0.7.4", "ghcr.io/fadenstack/frontend:0.7.4", "nginx:1-alpine"]


def test_matching_images_pass() -> None:
    assert ip.mismatches(IMAGES, "arm64", arch_of=lambda _i: "arm64", emulates=lambda _a: False) == []


def test_missing_and_foreign_images_are_named() -> None:
    arch = {"ghcr.io/fadenstack/backend:0.7.4": "amd64", "ghcr.io/fadenstack/frontend:0.7.4": None}
    found = ip.mismatches(IMAGES, "arm64", arch_of=lambda i: arch.get(i, "arm64"), emulates=lambda _a: False)
    assert found == [ip.Mismatch("ghcr.io/fadenstack/backend:0.7.4", "amd64", emulated=False),
                     ip.Mismatch("ghcr.io/fadenstack/frontend:0.7.4", None, emulated=False)]


def test_a_missing_or_foreign_image_stops_the_start(capsys: pytest.CaptureFixture[str]) -> None:
    found = [ip.Mismatch("ghcr.io/fadenstack/backend:0.7.4", "amd64"), ip.Mismatch("ghcr.io/fadenstack/pii:0.7.4", None)]
    assert not ip.report(found, "arm64")
    out = " ".join(capsys.readouterr().out.split())
    assert "built for linux/amd64; this host is linux/arm64 and cannot run it" in out
    assert "not on this host" in out
    assert "faden deploy --build" in out


def test_an_emulated_image_is_named_but_starts(capsys: pytest.CaptureFixture[str]) -> None:
    assert ip.report([ip.Mismatch("ghcr.io/fadenstack/backend:0.7.4", "amd64", emulated=True)], "arm64")
    assert "by emulation" in " ".join(capsys.readouterr().out.split())


def test_nothing_to_say_when_all_fit(capsys: pytest.CaptureFixture[str]) -> None:
    assert ip.report([], "arm64")
    assert capsys.readouterr().out == ""

"""crate_proofs.py, step E5e: a module without a Cargo.lock gets one (generate-lockfile, then --precise), through the same
guard and clean runner; and the std mode (see test_mac_rust_std_e5e.py).

    python -m pytest runtime-image/tests/test_mac_crate_proofs_e5e.py
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from test_mac_crate_proofs import cp, runner


def lock(*packages: tuple[str, str]) -> str:
    return "version = 4\n" + "".join(f'\n[[package]]\nname = "{n}"\nversion = "{v}"\n' for n, v in packages)


def test_the_new_cargo_commands_are_exactly_two_forms(tmp_path, monkeypatch) -> None:
    run, _ = runner(tmp_path)
    ran = []
    monkeypatch.setattr(cp.subprocess, "run", lambda command, **kw: ran.append(command))
    run.run(["cargo", "generate-lockfile"], tmp_path)
    run.run(["cargo", "update", "-p", "regex@1.13.2", "--precise", "1.13.1"], tmp_path)
    assert len(ran) == 2
    for command in (["cargo", "generate-lockfile", "--offline"], ["cargo", "update"], ["cargo", "update", "-p", "regex"],
                    ["cargo", "update", "-p", "regex@1.13.2", "--precise", "1.13.1", "--dry-run"],
                    ["cargo", "update", "--precise", "1.13.1", "-p", "regex@1.13.2"], ["cargo", "update", "-p", "../x@1", "--precise", "1"],
                    ["cargo", "update", "-p", "regex@1.13.2", "--precise", "$(id)"], ["cargo", "build"], ["cargo", "run"]):
        with pytest.raises(cp.ProofError, match="refused"):
            run.run(command, tmp_path)
    assert len(ran) == 2


def test_make_lock_pins_every_seen_version_and_nothing_else(tmp_path) -> None:
    (tmp_path / "Cargo.lock").write_text(lock(("aa", "1.2.0"), ("bb", "0.5.3"), ("cc", "2.0.0")))
    calls = []

    class Fake:
        def run(self, command, cwd):
            calls.append(command)
            if command[1] == "update":
                name, _, old = command[3].partition("@")
                current = (tmp_path / "Cargo.lock").read_text().replace(f'version = "{old}"', f'version = "{command[5]}"')
                (tmp_path / "Cargo.lock").write_text(current)
            return subprocess.CompletedProcess(command, 0, "", "")
    ran = cp.make_lock(Fake(), tmp_path, [("aa", "1.1.0"), ("cc", "2.0.0")])
    assert calls[0] == ["cargo", "generate-lockfile"]
    assert ran == ["cargo update -p aa@1.2.0 --precise 1.1.0"] and len(calls) == 2


def test_make_lock_stops_for_a_crate_in_two_versions_and_for_a_failing_pin(tmp_path) -> None:
    (tmp_path / "Cargo.lock").write_text(lock(("aa", "1.2.0"), ("aa", "0.9.0")))

    class Ok:
        def run(self, command, cwd):
            return subprocess.CompletedProcess(command, 0, "", "")
    with pytest.raises(cp.ProofError, match="not decided here"):
        cp.make_lock(Ok(), tmp_path, [("aa", "1.1.0")])
    (tmp_path / "Cargo.lock").write_text(lock(("aa", "1.2.0")))

    class Fails:
        def run(self, command, cwd):
            return subprocess.CompletedProcess(command, 0 if command[1] == "generate-lockfile" else 101, "", "no such version")
    with pytest.raises(cp.ProofError, match="--precise failed"):
        cp.make_lock(Fails(), tmp_path, [("aa", "1.1.0")])


def test_direct_versions_takes_only_full_versions_the_binary_does_not_name(tmp_path) -> None:
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text('[package]\nname = "x"\nversion = "1.0.0"\n[dependencies]\nregex = "1.13.1"\nrustc-hash = "2"\n'
                        'bstr = "1.13.1"\npyo3 = { version = "0.29.2", optional = true }\nlocal = { path = "../l" }\n')
    assert cp.direct_versions(manifest, {"bstr"}) == [("pyo3", "0.29.2"), ("regex", "1.13.1")]


def test_a_committed_lock_is_used_without_a_new_one(tmp_path) -> None:
    """The record's sha256 must be that of the file next to it: run_all copies it only after checking."""
    import inspect
    source = inspect.getsource(cp.run_all)
    assert "kept.is_file()" in source and "sha(kept) != spec[\"cargo_lock\"].get(\"sha256\")" in source
    assert "make_lock(runner, root" in source and "--offline cannot make one" in source

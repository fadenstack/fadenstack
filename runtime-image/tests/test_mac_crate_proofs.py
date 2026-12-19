"""crate_proofs.py: the cargo configs of an unpacked sdist are data (only rustflags pass) and cargo runs with a clean env.

    python -m pytest runtime-image/tests/test_mac_crate_proofs.py
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

import test_mac_third_party as base

cp = base._load("crate_proofs")

#: the file of pydantic_core 2.50.5 (sha256 a811527e...78c2), byte for byte
PYDANTIC = '[build]\nrustflags = []\n\n# Keep frame pointers so that native profilers can unwind through pydantic-core,\n# matching CPython 3.15+ (see https://peps.python.org/pep-0831/).\n# Note: this is ignored if `RUSTFLAGS` or `CARGO_ENCODED_RUSTFLAGS` is set.\n[target.\'cfg(not(target_family = "wasm"))\']\nrustflags = ["-C", "force-frame-pointers=yes"]\n\n# see https://pyo3.rs/main/building_and_distribution.html#macos\n[target.x86_64-apple-darwin]\nrustflags = [\n  "-C", "link-arg=-undefined",\n  "-C", "link-arg=dynamic_lookup",\n]\n\n[target.aarch64-apple-darwin]\nrustflags = [\n  "-C", "link-arg=-undefined",\n  "-C", "link-arg=dynamic_lookup",\n]\n'
PYDANTIC_SHA = "a811527e3f8db2c5672ccf76bf1399ce9519b8fcb12ba7f0bbd7121dbf2f78c2"


def make(tmp: Path, config: str | None, where: str = ".cargo", name: str = "config.toml", manifest: str = "m") -> tuple[Path, Path]:
    root = tmp / "pkg-1.0.0"
    (root / manifest).mkdir(parents=True)
    if config is not None:
        (root / where).mkdir(parents=True, exist_ok=True)
        (root / where / name).write_text(config)
    return root, root / manifest


def test_the_exact_file_of_pydantic_core_passes_and_is_recorded(tmp_path) -> None:
    assert hashlib.sha256(PYDANTIC.encode()).hexdigest() == PYDANTIC_SHA
    root, manifest = make(tmp_path, PYDANTIC, manifest=".")
    found = cp.cargo_configs(root, manifest)
    assert [p.name for p in found] == ["config.toml"]
    assert cp.config_record(root, found) == {"path": "pkg-1.0.0/.cargo/config.toml", "sha256": PYDANTIC_SHA}


@pytest.mark.parametrize("config,key", [
    ('[build]\nrustc = "/tmp/x"\n', "build.rustc"),
    ('[build]\nrustc-wrapper = "/tmp/x"\n', "build.rustc-wrapper"),
    ('[build]\nrustflags = []\ntarget = "x"\n', "build.target"),
    ('[source.crates-io]\nreplace-with = "x"\n', "source"),
    ('[registry]\nglobal-credential-providers = ["/tmp/x"]\n', "registry"),
    ('[registries.x]\nindex = "https://x"\ncredential-provider = ["/tmp/x"]\n', "registries"),
    ('[net]\noffline = false\n', "net"),
    ('[http]\nproxy = "x"\n', "http"),
    ('[env]\nRUSTC_WRAPPER = "x"\n', "env"),
    ('[alias]\nt = "build"\n', "alias"),
    ('[target.x86_64-apple-darwin]\nlinker = "/tmp/x"\n', "target.x86_64-apple-darwin.linker"),
    ('[target.x86_64-apple-darwin]\nrunner = "/tmp/x"\n', "runner"),
    ('[build]\nrustflags = ["--cfg", "x"]\n', "--cfg"),
    ('[build]\nrustflags = ["-C", "target-feature=+x"]\n', "target-feature"),
    ('[build]\nrustflags = ["-Ctarget-cpu=native"]\n', "target-cpu"),
    ('[build]\nrustflags = ["--target", "x86_64-apple-darwin"]\n', "--target"),
    ('[target.x86_64-apple-darwin]\nrustflags = ["-C", "target-feature=+x"]\n', "target-feature"),
    ('[build]\nrustflags = ["--cfg=x"]\n', "--cfg"),
    ('[target.\'cfg(unix)\']\nrustflags = ["--cfg", "x"]\n', "--cfg"),
    ('[build]\nrustflags = "-C x"\n', "list of strings"),
    ('[build]\nrustflags = [1]\n', "list of strings"),
    ("not toml [", "TOML"),
])
def test_a_config_with_any_other_key_stops_with_the_file_and_the_key(tmp_path, config, key) -> None:
    root, manifest = make(tmp_path, config)
    with pytest.raises(cp.ProofError) as error:
        cp.cargo_configs(root, manifest)
    assert "config.toml" in str(error.value) and key in str(error.value)


def test_the_name_config_without_toml_is_read_too(tmp_path) -> None:
    root, manifest = make(tmp_path, '[build]\nrustc = "/tmp/x"\n', name="config")
    with pytest.raises(cp.ProofError, match="build.rustc"):
        cp.cargo_configs(root, manifest)


def test_a_nested_cargo_folder_in_a_subfolder_is_read(tmp_path) -> None:
    root, manifest = make(tmp_path, None)
    nested = root / "deep/er/.cargo"
    nested.mkdir(parents=True)
    (nested / "config.toml").write_text('[build]\nrustc = "/tmp/x"\n')
    with pytest.raises(cp.ProofError, match="deep/er/.cargo/config.toml"):
        cp.cargo_configs(root, manifest)


def test_a_config_in_a_parent_of_the_manifest_folder_is_read(tmp_path) -> None:
    root, manifest = make(tmp_path, '[build]\nrustc = "/tmp/x"\n', manifest="a/b")
    with pytest.raises(cp.ProofError, match="build.rustc"):
        cp.cargo_configs(root, manifest)


def test_a_config_above_the_unpack_folder_is_refused(tmp_path) -> None:
    root, manifest = make(tmp_path, None)
    (tmp_path / ".cargo").mkdir()
    (tmp_path / ".cargo/config.toml").write_text("[build]\nrustflags = []\n")
    with pytest.raises(cp.ProofError, match="above the unpack folder"):
        cp.cargo_configs(root, manifest)


def test_a_symlinked_cargo_folder_or_config_file_is_refused(tmp_path) -> None:
    root, manifest = make(tmp_path, None)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/config.toml").write_text("[build]\nrustflags = []\n")
    os.symlink(tmp_path / "elsewhere", root / ".cargo")
    with pytest.raises(cp.ProofError, match="symlinked .cargo folder"):
        cp.cargo_configs(root, manifest)
    (root / ".cargo").unlink()
    (root / "sub/.cargo").mkdir(parents=True)
    os.symlink(tmp_path / "elsewhere/config.toml", root / "sub/.cargo/config.toml")
    with pytest.raises(cp.ProofError, match="symlinked cargo config"):
        cp.cargo_configs(root, manifest)


def test_no_config_is_none(tmp_path) -> None:
    root, manifest = make(tmp_path, None)
    assert cp.config_record(root, cp.cargo_configs(root, manifest)) is None


# -- the env cargo runs with ----------------------------------------------------------------------------------------

def runner(tmp_path):
    toolchain = tmp_path / "tc"
    (toolchain / "bin").mkdir(parents=True)
    return cp.Runner(tmp_path / "cargo-home", toolchain, tmp_path / "work", True), toolchain


def test_cargo_runs_by_its_absolute_path_with_a_clean_env(tmp_path, monkeypatch) -> None:
    for name in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUSTC_WRAPPER", "CARGO_BUILD_RUSTFLAGS", "RUSTC", "CARGO_TARGET_DIR"):
        monkeypatch.setenv(name, "inherited")
    run, toolchain = runner(tmp_path)
    seen = {}

    def fake(command, **kwargs):
        seen.update(command=command, **kwargs)
        return None
    monkeypatch.setattr(cp.subprocess, "run", fake)
    run.run(["cargo", "tree", "--locked"], tmp_path)
    assert seen["command"][0] == str(toolchain / "bin/cargo") and Path(seen["command"][0]).is_absolute()
    env = seen["env"]
    assert set(env) == {"PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME", "RUSTC", "CARGO_BUILD_RUSTC", "RUSTC_WRAPPER",
                        "RUSTC_WORKSPACE_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
                        "CARGO_ENCODED_RUSTFLAGS", "CARGO_HTTP_USER_AGENT"}
    for name in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER"):
        assert env[name] == ""
    assert env["RUSTC"] == env["CARGO_BUILD_RUSTC"] == str(toolchain / "bin/rustc")
    assert env["PATH"] == f"{toolchain / 'bin'}:/usr/bin:/bin"
    assert env["CARGO_ENCODED_RUSTFLAGS"] == ""
    assert set(name for name in env if "RUSTFLAGS" in name) == {"CARGO_ENCODED_RUSTFLAGS"}


def test_rustup_home_is_an_empty_folder_and_a_file_in_it_stops_the_run(tmp_path, monkeypatch) -> None:
    run, _ = runner(tmp_path)
    assert run.rustup_home.is_dir() and list(run.rustup_home.iterdir()) == []
    monkeypatch.setattr(cp.subprocess, "run", lambda *a, **k: None)
    (run.rustup_home / "settings.toml").write_text("x")
    with pytest.raises(cp.ProofError, match="RUSTUP_HOME must be empty"):
        run.run(["cargo", "fetch"], tmp_path)


def test_no_cargo_command_but_fetch_tree_and_version_runs(tmp_path) -> None:
    run, _ = runner(tmp_path)
    for command in (["cargo", "build"], ["cargo", "check"], ["cargo", "metadata"], ["cargo", "install", "x"]):
        with pytest.raises(cp.ProofError, match="refused"):
            run.run(command, tmp_path)

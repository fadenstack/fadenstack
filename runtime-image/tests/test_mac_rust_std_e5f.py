"""Step E5f: the Rust standard library per toolchain: the std mode of crate_proofs.py (RUSTC_BOOTSTRAP only there, the exact vendor
config skipped, a cargo of the toolchain's own version) and the cover rules of third_party.py over the committed rust-std.json.

    python -m pytest runtime-image/tests/test_mac_rust_std_e5f.py
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import io
import json
import tarfile
from pathlib import Path

import pytest

import test_mac_third_party as base
from test_mac_crate_proofs import cp, runner

tp = base.tp
COMMITTED = base.MAC / "third-party"
MACHO = b"\xcf\xfa\xed\xfe" + b"\0" * 28


def committed() -> list[dict]:
    return json.loads((COMMITTED / "index.json").read_text())


def document() -> dict:
    return tp.load_rust_std(COMMITTED / "proofs")


def fake_tree(tmp_path: Path, commit: str, deps: tuple[str, ...] = ()) -> Path:
    site = tmp_path / "venv/lib/python3.12/site-packages/mod"
    site.mkdir(parents=True)
    body = f"/rustc/{commit}/library/core/src/x.rs".encode() + b"".join(f"\0/rust/deps/{d}/src/lib.rs".encode() for d in deps)
    (site / "mod.so").write_bytes(MACHO + body)
    return tmp_path


def first_toolchain(doc: dict) -> tuple[str, dict]:
    version = "1.99.1"
    return version, doc["versions"][version]


def test_crate_mode_never_sets_rustc_bootstrap(tmp_path) -> None:
    run, _ = runner(tmp_path)
    assert "RUSTC_BOOTSTRAP" not in run.env
    assert "bootstrap" not in inspect.getsource(cp.run_all).lower()
    assert "bootstrap=True" in inspect.getsource(cp.run_std)
    on = cp.Runner(tmp_path / "ch", tmp_path / "tc", tmp_path / "w", True, bootstrap=True)
    assert on.env["RUSTC_BOOTSTRAP"] == "1"


def _rust_src(folder: Path, version: str, files: dict[str, bytes]) -> Path:
    folder.mkdir(parents=True)
    path = folder / "rust-src.tar.xz"
    with tarfile.open(path, "w:xz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"rust-src-{version}/{cp.STD_LIBRARY}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_only_the_exact_vendor_config_and_the_vendor_folder_are_skipped(tmp_path) -> None:
    files = {"Cargo.toml": b"[workspace]\n", ".cargo/config.toml": cp.STD_VENDOR_CONFIG, "vendor/x/lib.rs": b"x", "core/lib.rs": b"y"}
    library, skipped = cp.std_unpack_library(_rust_src(tmp_path / "a", "1.97.1", files), "1.97.1", tmp_path / "a-out")
    assert sorted(p.name for p in library.rglob("*") if p.is_file()) == ["Cargo.toml", "lib.rs"]
    assert not (library / "vendor").exists() and not (library / ".cargo").exists()
    assert sorted(skipped["paths"]) == ["library/.cargo/config.toml", "library/vendor/"]
    assert skipped["config_sha256"] == hashlib.sha256(cp.STD_VENDOR_CONFIG).hexdigest()
    others = (cp.STD_VENDOR_CONFIG + b"\n", b'[build]\nrustflags = ["-Cx"]\n', cp.STD_VENDOR_CONFIG.replace(b'"vendor"', b'"elsewhere"'))
    for number, other in enumerate(others):
        with pytest.raises(cp.ProofError, match="not the known vendor"):
            cp.std_unpack_library(_rust_src(tmp_path / f"o{number}", "1.97.1", {".cargo/config.toml": other}), "1.97.1", tmp_path / f"o{number}-out")
    with pytest.raises(cp.ProofError, match="without the known vendor config"):
        cp.std_unpack_library(_rust_src(tmp_path / "v", "1.97.1", {"vendor/x/lib.rs": b"x"}), "1.97.1", tmp_path / "v-out")


def test_a_library_without_the_vendor_config_is_unpacked_whole(tmp_path) -> None:
    library, skipped = cp.std_unpack_library(_rust_src(tmp_path / "s", "1.92.0", {"Cargo.toml": b"a", "core/lib.rs": b"y"}), "1.92.0", tmp_path / "out")
    assert skipped == {"paths": [], "config_sha256": None} and (library / "core/lib.rs").is_file()


def test_the_tree_packages_are_read_with_their_origin() -> None:
    text = "std v0.0.0 (<library>/std)\naddr2line v0.27.1\nalloc v0.0.0 (<library>/alloc) (*)\n"
    found = cp.std_tree_packages(text, Path("/x"))
    assert [(p["name"], p["origin"]) for p in found] == [("addr2line", "registry"), ("alloc", "path"), ("std", "path")]
    assert found[1]["dir"] == "alloc"


def test_the_committed_proofs_hold_together_for_eight_toolchains() -> None:
    doc = document()
    assert tp.rust_std_problems(doc) == []
    assert sorted(doc["versions"], key=tp._version_key) == ["1.92.0", "1.95.0", "1.97.1", "1.98.1", "1.99.0", "1.99.1", "1.100.0", "1.100.1"]
    for version, item in doc["versions"].items():
        assert item["environment"]["RUSTC_BOOTSTRAP"] == "1" and item["cargo"]["version"].startswith(f"cargo {version} (")
        assert len(item["kept"]) == 20 and item["rust_std"]["sha256"] == item["rust_std"]["xz_hash"]
    assert doc["commands"]["tree"].startswith("cargo tree --locked --offline -p std --target aarch64-apple-darwin -e normal --all-features")


def _problems(tmp_path: Path, doc: dict, entries: list[dict], commit: str, deps: tuple[str, ...] = ()) -> list[str]:
    return tp.rust_std_cover_problems(fake_tree(tmp_path, commit, deps), COMMITTED, entries, doc)


def test_a_module_whose_toolchain_has_no_std_proof_fails(tmp_path) -> None:
    doc = document()
    problems = _problems(tmp_path, doc, committed(), "f" * 40)
    assert any("no std proof for the toolchain of " + "f" * 40 in p for p in problems)


def test_a_rust_deps_crate_that_is_not_kept_fails_and_a_kept_one_passes(tmp_path) -> None:
    doc = document()
    version, item = first_toolchain(doc)
    ok = f"gimli-{next(k['version'] for k in item['kept'] if k['name'] == 'gimli')}"
    assert not [p for p in _problems(tmp_path / "a", doc, committed(), item["commit"], (ok,)) if "/rust/deps" in p]
    for bad in ("gimli-0.1.0", "serde-1.0.0"):
        problems = _problems(tmp_path / bad, doc, committed(), item["commit"], (bad,))
        assert any(f"/rust/deps/{bad} is not a kept crate of the toolchain {version}" in p for p in problems)


def test_a_rust_text_whose_commit_list_leaves_out_a_toolchain_fails(tmp_path) -> None:
    doc = document()
    version, item = first_toolchain(doc)
    entries = copy.deepcopy(committed())
    for entry in entries:
        if entry["kind"] == "rust-text" and entry["file"] == "LICENSE-MIT":
            entry["toolchains"] = [t for t in entry["toolchains"] if t["version"] != version]
    problems = _problems(tmp_path, doc, entries, item["commit"])
    assert any(f"rust {version}: 0 entries for LICENSE-MIT name the toolchain" in p for p in problems)


def test_an_rlib_list_that_does_not_match_the_tarball_sha256_fails() -> None:
    doc = document()
    version, item = first_toolchain(doc)
    item["rust_std"]["sha256"] = item["rust_std"]["xz_hash"] = "0" * 64
    assert any("was not read from the tarball with sha256" in p for p in tp.rust_std_problems(doc))


def test_a_kept_list_that_is_not_the_candidates_with_an_rlib_fails() -> None:
    doc = document()
    version, item = first_toolchain(doc)
    item["kept"] = [k for k in item["kept"] if k["name"] != "gimli"]
    assert any("kept is not the candidates whose rlib is in the component" in p for p in tp.rust_std_problems(doc))
    doc = document()
    doc["versions"][version]["environment"] = {}
    assert any("RUSTC_BOOTSTRAP=1" in p for p in tp.rust_std_problems(doc))
    doc = document()
    doc["versions"][version]["cargo"]["version"] = "cargo 1.100.1 (x)"
    assert any("cargo" in p and version in p for p in tp.rust_std_problems(doc))


def test_the_std_entries_in_the_index_use_the_component_wording_and_never_the_word_linked() -> None:
    entries = committed()
    std = [e for e in entries if "rust-std component" in str(e.get("listed_by"))]
    assert std and all("linked" not in e["listed_by"] for e in std)
    assert all(e["listed_by"].endswith("aarch64-apple-darwin)") for e in std)
    registry = [e for e in entries if e["kind"] == "crate" and e.get("toolchains")]
    assert registry and all(t["rust_std_component"]["url"].startswith("https://static.rust-lang.org/dist/")
                            and len(t["rust_std_component"]["sha256"]) == 64 for e in registry for t in e["toolchains"])
    llvm = [e for e in entries if e["kind"] == "rust-std" and "WITH LLVM-exception" in e["licence"] and e["file"] in tp.RUST_TEXT_FILES]
    # E5h: the reason sits on the compiler-rt part (llvm_exception_part), not on the MIT and Apache texts that ship.
    assert llvm and all("no_text_reason" not in e and e["llvm_exception_part"] == {
        "part": "compiler-rt", "licence": "Apache-2.0 WITH LLVM-exception", "no_text_reason": "LLVM exception: no notice duty for object form"}
                        for e in llvm)

"""Step E5h: the licence folder on the tree without the twelve left-out packages, and Compliance's two fixes (the LLVM-exception reason
on the compiler-rt part only, the full KleidiAI commit).

    python -m pytest runtime-image/tests/test_mac_third_party_e5h.py
"""

from __future__ import annotations

import copy
import json

import pytest

import test_mac_rust_std_e5f as std
import test_mac_third_party as base
from test_mac_third_party_e5g import COMMITTED, committed, spec

tp = base.tp
MAC = base.MAC
FASTAR_AND_RIGNORE = {
    ("zstd", "2.0.16+zstd.1.5.7", "bundled-c"), ("zstd", "0.13.3", "crate"), ("zstd-safe", "7.2.4", "crate"), ("zstd-sys", "2.0.16+zstd.1.5.7", "crate"),
    ("filetime", "0.2.27", "crate"), ("flate2", "1.1.9", "crate"), ("simd-adler32", "0.3.9", "crate"), ("tar", "0.4.45", "crate"), ("xattr", "1.6.1", "crate"),
    ("globset", "0.4.18", "crate"), ("ignore", "0.4.24", "crate"), ("log", "0.4.28", "crate"), ("pyo3", "0.29.1", "crate"), ("pyo3-ffi", "0.29.1", "crate"),
    ("pyo3-macros", "0.29.1", "crate"), ("pyo3-macros-backend", "0.29.1", "crate"), ("quote", "1.0.41", "crate"), ("syn", "2.0.108", "crate"),
    ("unicode-ident", "1.0.20", "crate"),
}
RUSTC_1_96_0 = "ac68faa20c58cbccd01ee7208bf3b6e93a7d7f96"
KLEIDI = "f68e4feebff1599632cdd900d1acf3ba9808aece"


def test_no_entry_is_left_for_the_crates_and_the_c_library_of_fastar_and_rignore() -> None:
    present = {(e["component"], e["version"], e["kind"]) for e in committed()}
    assert not present & FASTAR_AND_RIGNORE


def test_no_entry_names_a_file_of_one_of_the_twelve_packages() -> None:
    packages = json.loads((MAC / "left-out-packages.json").read_text())["packages"]
    prefixes = tuple(f"venv/lib/python3.12/site-packages/{top}/" for p in packages for top in p["top_level"])
    dist_infos = tuple(f"venv/lib/python3.12/site-packages/{p['name'].replace('-', '_')}-{p['version']}.dist-info" for p in packages)
    for entry in committed():
        for inside in entry.get("inside", []):
            assert not inside.startswith(prefixes + dist_infos), (entry["component"], inside)


def test_the_toolchain_1_96_0_is_in_no_entry_and_has_no_proof() -> None:
    for entry in committed():
        assert RUSTC_1_96_0 not in json.dumps(entry.get("toolchains", [])), (entry["component"], entry["version"])
        assert "1.96.0" not in entry.get("listed_by", "") and "1.96.0" not in str(entry["version"]) or entry["kind"] == "crate" and "1.96.0" in entry["version"], entry["component"]
    assert not (COMMITTED / "proofs/rust-std-1.96.0").exists()
    assert not [e for e in committed() if e["path"].startswith("proofs/rust-std-1.96.0/")]
    assert "1.96.0" not in json.loads((COMMITTED / "proofs/rust-std.json").read_text())["versions"]


def test_the_folder_has_no_pyarrow_fastar_or_rignore_in_inside_and_cover_needs_no_entry_for_them() -> None:
    assert not [e for e in committed() if any(x in json.dumps(e.get("inside", [])) for x in ("/pyarrow/", "/fastar/", "/rignore/", "/pandas/"))]


# -- Compliance fix A: compiler_builtins -----------------------------------------------------------------------------------------------

CB_TEXTS = ("COPYRIGHT", "LICENSE-MIT", "LICENSE-APACHE")


def _cb_text_entries(entries: list[dict]) -> list[dict]:
    return [e for e in entries if e["kind"] == "rust-std" and e["component"] == "compiler_builtins" and e["file"] in CB_TEXTS]


def test_the_llvm_exception_reason_sits_on_the_compiler_rt_part_and_not_on_the_texts_that_ship() -> None:
    found = _cb_text_entries(committed())
    assert sorted(e["file"] for e in found) == sorted(CB_TEXTS)
    for entry in found:
        assert entry["licence"] == "MIT AND Apache-2.0 WITH LLVM-exception AND (MIT OR Apache-2.0)"
        assert "no_text_reason" not in entry
        assert entry["llvm_exception_part"] == {"part": "compiler-rt", "licence": "Apache-2.0 WITH LLVM-exception",
                                               "no_text_reason": "LLVM exception: no notice duty for object form"}
        assert entry["file"] in tp.RUST_TEXT_FILES and entry["sha256"]
    for entry in committed():
        if entry["component"] == "compiler_builtins":
            assert "no_text_reason" not in entry
        else:
            assert entry.get("no_text_reason") in (None, tp.LLVM_REASON)


def test_the_link_caveat_stays_on_the_two_repository_texts() -> None:
    repo = [e for e in committed() if e["component"] == "compiler_builtins" and e["file"] in tp.COMPILER_BUILTINS_TEXTS]
    assert len(repo) == 2 and all(e["link_caveat"] == "may be linked; not provable in stripped modules" for e in repo)
    assert not any("llvm_exception_part" in e for e in repo)


def _problems(tmp_path, change) -> list[str]:
    entries = copy.deepcopy(committed())
    change(entries)
    doc = std.document()
    version, item = std.first_toolchain(doc)
    return [p for p in std._problems(tmp_path, doc, entries, item["commit"]) if "compiler_builtins" in p]


def test_the_committed_entries_pass_cover_for_compiler_builtins(tmp_path) -> None:
    assert _problems(tmp_path, lambda entries: None) == []


def test_the_reason_on_a_text_that_ships_fails_cover(tmp_path) -> None:
    def change(entries):
        for entry in _cb_text_entries(entries):
            if entry["file"] == "LICENSE-MIT":
                entry["no_text_reason"] = tp.LLVM_REASON
    problems = _problems(tmp_path, change)
    assert any("LICENSE-MIT of 'MIT AND Apache-2.0 WITH LLVM-exception AND (MIT OR Apache-2.0)' needs no_text_reason on the part under the exception only" in p for p in problems)


@pytest.mark.parametrize("what", ["missing", "other part", "other reason"])
def test_a_compiler_rt_part_without_the_reason_fails_cover(tmp_path, what) -> None:
    def change(entries):
        for entry in _cb_text_entries(entries):
            if entry["file"] == "COPYRIGHT":
                if what == "missing":
                    del entry["llvm_exception_part"]
                elif what == "other part":
                    entry["llvm_exception_part"] = {**entry["llvm_exception_part"], "part": "all of it"}
                else:
                    entry["llvm_exception_part"] = {**entry["llvm_exception_part"], "no_text_reason": "none"}
    assert any("COPYRIGHT of" in p and "llvm_exception_part" in p for p in _problems(tmp_path / what.replace(" ", "-"), change))


def test_a_repository_text_with_the_reason_fails_cover(tmp_path) -> None:
    def change(entries):
        for entry in entries:
            if entry["component"] == "compiler_builtins" and entry.get("file") == "library/compiler-builtins/LICENSE.txt":
                entry["no_text_reason"] = tp.LLVM_REASON
    assert any("ships; it carries no no_text_reason or llvm_exception_part" in p for p in _problems(tmp_path, change))


def test_a_licence_that_is_the_exception_alone_keeps_the_reason_on_the_text() -> None:
    assert tp.llvm_fields("other", "Apache-2.0 WITH LLVM-exception") == {"no_text_reason": tp.LLVM_REASON, "llvm_exception_part": "Apache-2.0 WITH LLVM-exception"}
    assert tp.llvm_fields("other", "MIT") == {}
    assert tp.llvm_fields("compiler_builtins", "MIT AND Apache-2.0 WITH LLVM-exception AND (MIT OR Apache-2.0)") == {
        "llvm_exception_part": {"part": "compiler-rt", "licence": "Apache-2.0 WITH LLVM-exception", "no_text_reason": tp.LLVM_REASON}}
    with pytest.raises(tp.ThirdPartyError):
        tp.llvm_fields("other", "MIT AND Apache-2.0 WITH LLVM-exception")


# -- Compliance fix B: KleidiAI ---------------------------------------------------------------------------------------------------------

def test_kleidiai_names_the_full_commit_in_its_version_text() -> None:
    (text,) = [t for t in spec()["texts"] if t["component"] == "KleidiAI (in libtorch_cpu)"]
    assert text["pin"] == KLEIDI
    assert text["version"] == f"commit {KLEIDI} (CMake project version 1.31.0, not released at that commit; the bytes state none)"
    (entry,) = [e for e in committed() if e["component"] == "KleidiAI (in libtorch_cpu)"]
    assert entry["version"] == text["version"] and entry["pin"] == KLEIDI
    assert "f68e4fee " not in entry["version"] and KLEIDI in entry["path"]

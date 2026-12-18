"""The licence folder of the Mac runtime image (third_party.py) and its place in the build and the release record.

Fixtures only: fake crate archives, fake sparse-index lines, fake source archives; the network is a dict and never
opened. The committed ``third-party/`` folder is checked as it is.

    python -m pytest runtime-image/tests/test_mac_third_party.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import shutil
import sys
import tarfile
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
sys.path.insert(0, str(MAC))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tp = _load("third_party")
records = _load("release_record")

MIT = b"""MIT License

Copyright (c) 2020 Someone

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction.

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
"""
APACHE = b"""                                 Apache License
                           Version 2.0, January 2004

   TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION
"""
ISC = b"""Copyright 2015 Someone

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted.
"""
BSD3 = b"""Copyright (c) Somebody

Redistribution and use in source and binary forms, with or without modification, are permitted provided that
the following conditions are met. Neither the name of the copyright holder nor the names of its contributors may be used.
"""
GPL2 = b"                    GNU GENERAL PUBLIC LICENSE\n                       Version 2, June 1991\n"
GPL3 = b"                    GNU GENERAL PUBLIC LICENSE\n                       Version 3, 29 June 2007\n"
NOT_A_TEXT = b"../LICENSE"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def crate_archive(name: str, version: str, files: dict[str, bytes], expression: str | None, *, vcs: dict | None = None,
                  repository: str | None = "https://github.com/owner/repo") -> bytes:
    manifest = f'[package]\nname = "{name}"\nversion = "{version}"\n'
    if expression is not None:
        manifest += f'license = "{expression}"\n'
    if repository:
        manifest += f'repository = "{repository}"\n'
    members = {"Cargo.toml": manifest.encode(), **files}
    if vcs is not None:
        members[".cargo_vcs_info.json"] = json.dumps(vcs).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, data in sorted(members.items()):
            info = tarfile.TarInfo(f"{name}-{version}/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def tar_gz(root: str, files: dict[str, bytes], path: Path, mode: str = "w:gz") -> str:
    with tarfile.open(path, mode) as tar:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(f"{root}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return sha256(path.read_bytes())


class Net:
    """A dict for a network: answers by URL, records every URL asked for."""

    def __init__(self) -> None:
        self.answers: dict[str, bytes] = {}
        self.asked: list[str] = []

    def __call__(self, url: str):
        self.asked.append(url)
        return self.answers.get(url)

    def add_crate(self, name: str, version: str, data: bytes, *, cksum: str | None = None) -> None:
        self.answers[tp.crate_url(name, version)] = data
        line = json.dumps({"name": name, "vers": version, "cksum": cksum or sha256(data)})
        url = tp.index_url(name)
        self.answers[url] = self.answers.get(url, b"") + line.encode() + b"\n"


CRATES = {
    ("alpha", "1.0.0"): ("MIT OR Apache-2.0", {"LICENSE-MIT": MIT, "LICENSE-APACHE": APACHE}),
    ("beta", "2.0.0"): ("MIT", {"LICENSE": MIT}),
    ("ringy", "0.1.0"): ("Apache-2.0 AND ISC", {"LICENSE-APACHE": APACHE, "LICENSE-ISC": ISC}),
    ("zstd-sys", "2.1.2+zstd.1.5.7"): ("MIT/Apache-2.0", {
        "LICENSE": MIT, "zstd/LICENSE": BSD3, "zstd/COPYING": GPL2, "zstd/lib.c": b"int x;",
        "zstd/lib/zstd.h": b"#define ZSTD_VERSION_MAJOR    1\n#define ZSTD_VERSION_MINOR    5\n#define ZSTD_VERSION_RELEASE  7\n",
    }),
}


@pytest.fixture
def world(tmp_path: Path) -> dict:
    """A fake runtime tree, a fake network with the crates above, fake swap archives and a fake gcc archive."""
    runtime = tmp_path / "runtime"
    site = runtime / "venv/lib/python3.12/site-packages"
    for path in ("setuptools/_vendor/autocommand-2.2.2.dist-info/LICENSE", "lark/__pyinstaller/hook-lark.py",
                 "tvm_ffi/3rdparty/libbacktrace/LICENSE"):
        (site / path).parent.mkdir(parents=True, exist_ok=True)
        (site / path).write_bytes(b"x")
    net = Net()
    for (name, version), (expression, files) in CRATES.items():
        net.add_crate(name, version, crate_archive(name, version, files, expression))
    swaps = tmp_path / "swaps"
    swaps.mkdir()
    pins = {}
    archives = {
        "openssl": ("openssl-4.1.1.tar.gz", "openssl-4.1.1", {"LICENSE.txt": APACHE}),
        "brotli": ("brotli-1.2.1.tar.gz", "brotli-1.2.1", {"LICENSE": MIT}),
        "libjpeg_turbo": ("libjpeg-turbo-3.2.1.tar.gz", "libjpeg-turbo-3.2.1",
                          {"LICENSE.md": BSD3 + b"\nindependent jpeg group\n", "README.ijg": b"the Independent JPEG Group\n"}),
    }
    for key, (file, root, files) in archives.items():
        digest = tar_gz(root, files, swaps / file)
        pins[key] = {"file": file, "sha256": digest, "version": root.rsplit("-", 1)[1], "url": f"https://example.invalid/{file}",
                     "targets": {f"lib/{key}.dylib": "0" * 64}}
    deps = tmp_path / "deps.json"
    deps.write_text(json.dumps({"sources": pins}))
    gcc = tmp_path / "gcc"
    gcc.mkdir()
    tar_gz("gcc-13.4.0", {"COPYING": GPL2, "COPYING3": GPL3}, gcc / "gcc-13.4.0.tar.xz", "w:xz")
    (gcc / "sha512.sum").write_text(f"{hashlib.sha512((gcc / 'gcc-13.4.0.tar.xz').read_bytes()).hexdigest()}  gcc-13.4.0.tar.xz\n")
    return {"runtime": runtime, "net": net, "deps": deps, "swaps": swaps, "gcc": gcc, "tmp": tmp_path}


def tree_of(world: dict, monkeypatch, crates=None):
    """collect_crate_sources of the fake tree: every crate of CRATES in one module file."""
    chosen = list(CRATES) if crates is None else crates
    file = "venv/lib/python3.12/site-packages/mod/mod.so"
    found = {(file, name, version): [{"origin": "registry", "ref": None, "kind": "bytes", "text": ""}] for name, version in chosen}
    monkeypatch.setattr(tp.supply_chain, "collect_crate_sources", lambda runtime, rust_crates=None: found)
    return file


def run_collect(world: dict, monkeypatch, name: str = "out", crates=None):
    tree_of(world, monkeypatch, crates)
    out = world["tmp"] / name
    out.mkdir()
    entries, unresolved = tp.collect(world["runtime"], out, world["net"], deps=world["deps"], swaps_dir=world["swaps"],
                                     gcc_dir=world["gcc"])
    return out, entries, unresolved


@pytest.fixture
def collected(world, monkeypatch):
    out, entries, unresolved = run_collect(world, monkeypatch)
    assert unresolved == []
    return out


def cover_of(world: dict, folder: Path) -> list[str]:
    return tp.cover(world["runtime"], folder, deps=world["deps"])


def edit_index(folder: Path, change) -> None:
    entries = json.loads((folder / "index.json").read_text())
    change(entries)
    (folder / "index.json").write_text(json.dumps(entries, indent=2) + "\n")


# -- the folder and its check -----------------------------------------------------------------------------------------

def test_a_collected_folder_passes_check_and_cover(world, collected) -> None:
    assert tp.check(collected) == []
    assert cover_of(world, collected) == []


def test_the_index_is_a_sorted_array_of_one_object_per_component_and_text(collected) -> None:
    entries = json.loads((collected / "index.json").read_text())
    assert [e["path"] for e in entries] == sorted(e["path"] for e in entries)
    for entry in entries:
        assert set(tp.REQUIRED_KEYS) <= set(entry)
        assert (collected / entry["path"]).is_file()
    alpha = [e for e in entries if e["component"] == "alpha"]
    assert {e["source"]["member"] for e in alpha} == {"alpha-1.0.0/LICENSE-MIT", "alpha-1.0.0/LICENSE-APACHE"}
    assert all(e["licence"] == "MIT OR Apache-2.0" and e["source"]["sha256"] and e["inside"] for e in alpha)


def test_check_fails_for_a_missing_file(collected) -> None:
    path = next(e["path"] for e in json.loads((collected / "index.json").read_text()) if e["component"] == "beta")
    (collected / path).unlink()
    assert any(path in p and "named in index.json" in p for p in tp.check(collected))


def test_check_fails_for_a_wrong_hash(collected) -> None:
    target = next(path for path in (collected / "crates").rglob("*") if path.is_file())
    target.write_bytes(target.read_bytes() + b"changed")
    assert any("sha256 differs" in p for p in tp.check(collected))


def test_check_fails_for_an_extra_file(collected) -> None:
    (collected / "crates/extra.txt").write_text("not in the index")
    assert any("extra.txt" in p and "not named" in p for p in tp.check(collected))


def test_check_fails_for_a_symbolic_link_and_for_an_index_out_of_order(collected) -> None:
    (collected / "link").symlink_to("index.json")
    assert any("symbolic link" in p for p in tp.check(collected))
    (collected / "link").unlink()
    edit_index(collected, lambda entries: entries.reverse())
    assert any("not in path order" in p for p in tp.check(collected))


def test_check_fails_without_an_index_and_for_an_unsafe_path(collected) -> None:
    edit_index(collected, lambda entries: entries[0].update(path="../x"))
    assert any("unsafe path" in p for p in tp.check(collected))
    (collected / "index.json").unlink()
    assert tp.check(collected)


def test_identical_bytes_are_stored_once_and_both_entries_stay(collected) -> None:
    entries = json.loads((collected / "index.json").read_text())
    mit = [e for e in entries if e["sha256"] == sha256(MIT) and e["kind"] == "crate"]
    assert {e["component"] for e in mit} >= {"alpha", "beta"}
    assert len({e["path"] for e in mit}) == 1
    stored = [p for p in (collected / "crates").rglob("*") if p.is_file() and p.read_bytes() == MIT]
    assert len(stored) == 1


# -- the crate archives -------------------------------------------------------------------------------------------------

def test_a_crate_archive_with_a_wrong_cksum_is_refused(world, monkeypatch) -> None:
    name, version = "alpha", "1.0.0"
    data = crate_archive(name, version, {"LICENSE-MIT": MIT}, "MIT")
    world["net"].answers.pop(tp.index_url(name))
    world["net"].add_crate(name, version, data, cksum="0" * 64)
    with pytest.raises(tp.ThirdPartyError, match="is not the index's cksum"):
        tp.fetch_crate(world["net"], name, version)


def test_a_crate_archive_is_read_without_extracting_and_a_member_outside_it_is_refused(tmp_path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("evil-1.0.0/../escape")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(tp.ThirdPartyError, match="outside"):
        tp.read_crate(buffer.getvalue(), "evil", "1.0.0")
    assert not (tmp_path / "escape").exists()


def test_the_network_is_only_the_three_hosts(monkeypatch) -> None:
    for url in ("https://example.com/x", "http://static.crates.io/x", "https://crates.io/x"):
        with pytest.raises(tp.ThirdPartyError):
            tp.http_fetch(url)


def test_a_crate_without_a_licence_file_takes_the_text_from_the_repository_at_the_commit(world, monkeypatch) -> None:
    commit = "a" * 40
    data = crate_archive("nolic", "0.3.0", {}, "MIT", vcs={"git": {"sha1": commit}, "path_in_vcs": "crates/nolic"})
    world["net"].add_crate("nolic", "0.3.0", data)
    world["net"].answers[f"https://raw.githubusercontent.com/owner/repo/{commit}/LICENSE-MIT"] = MIT
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("nolic", "0.3.0")])
    assert unresolved == []
    entry = next(e for e in entries if e["component"] == "nolic")
    assert entry["source"]["kind"] == "repository" and entry["source"]["commit"] == commit
    assert entry["source"]["url"].endswith(f"/{commit}/LICENSE-MIT") and entry["source"]["no_text_in_archive"] is True
    assert entry["sha256"] == sha256(MIT)


def test_a_crate_with_no_text_anywhere_is_reported_and_one_without_vcs_info_too(world, monkeypatch) -> None:
    world["net"].add_crate("empty", "1.0.0", crate_archive("empty", "1.0.0", {}, "MIT", vcs={"git": {"sha1": "b" * 40}}))
    world["net"].add_crate("novcs", "1.0.0", crate_archive("novcs", "1.0.0", {}, "MIT"))
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("empty", "1.0.0"), ("novcs", "1.0.0")])
    assert any(line.startswith("empty 1.0.0") for line in unresolved)
    assert any(line.startswith("novcs 1.0.0") and "no .cargo_vcs_info.json" in line for line in unresolved)


def test_a_pointer_file_is_not_a_text_and_the_repository_text_sits_beside_it(world, monkeypatch) -> None:
    commit = "c" * 40
    data = crate_archive("pointer", "0.1.0", {"LICENSE": NOT_A_TEXT}, "MIT", vcs={"git": {"sha1": commit}, "path_in_vcs": ""})
    world["net"].add_crate("pointer", "0.1.0", data)
    world["net"].answers[f"https://raw.githubusercontent.com/owner/repo/{commit}/LICENSE"] = MIT
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("pointer", "0.1.0")])
    assert unresolved == []
    assert tp.check(out) == []
    paths = {e["path"] for e in entries if e["component"] == "pointer"}
    assert len(paths) == 2
    assert any((out / p).read_bytes() == NOT_A_TEXT for p in paths) and any((out / p).read_bytes() == MIT for p in paths)


# -- cover ------------------------------------------------------------------------------------------------------------

def test_cover_fails_for_a_crate_of_the_tree_without_an_entry(world, collected, monkeypatch) -> None:
    tree_of(world, monkeypatch, [*CRATES, ("gamma", "3.0.0")])
    assert any("gamma 3.0.0: no licence text" in p for p in cover_of(world, collected))


def test_cover_fails_when_the_tree_says_another_module_carries_the_crate(world, collected, monkeypatch) -> None:
    found = {("venv/other.so", "beta", "2.0.0"): [{"origin": "registry", "ref": None}]}
    for name, version in CRATES:
        found[("venv/lib/python3.12/site-packages/mod/mod.so", name, version)] = [{"origin": "registry", "ref": None}]
    monkeypatch.setattr(tp.supply_chain, "collect_crate_sources", lambda runtime, rust_crates=None: found)
    assert any("beta 2.0.0" in p and "the tree says" in p for p in cover_of(world, collected))


def test_cover_fails_for_an_and_expression_missing_one_text(world, collected) -> None:
    def drop(entries):
        entries[:] = [e for e in entries if not (e["component"] == "ringy" and "ISC" in e["text_of"])]
    edit_index(collected, drop)
    problems = cover_of(world, collected)
    assert any("ringy 0.1.0" in p and "ISC" in p for p in problems)


def test_collect_reports_an_and_expression_whose_text_was_not_found(world, monkeypatch) -> None:
    world["net"].add_crate("half", "1.0.0", crate_archive("half", "1.0.0", {"LICENSE": ISC}, "ISC AND Apache-2.0"))
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("half", "1.0.0")])
    assert any(line.startswith("half 1.0.0") and "Apache-2.0" in line for line in unresolved)


def test_an_or_expression_needs_only_the_texts_the_crate_ships(world, collected) -> None:
    edit_index(collected, lambda entries: entries.__setitem__(slice(None), [
        e for e in entries if not (e["component"] == "alpha" and "Apache-2.0" in e["text_of"])]))
    assert not [p for p in cover_of(world, collected) if "alpha" in p]


def test_cover_fails_for_a_sys_crate_with_bundled_c_and_no_c_licence(world, collected) -> None:
    edit_index(collected, lambda entries: entries.__setitem__(slice(None), [e for e in entries if e["kind"] != "bundled-c"]))
    assert any("zstd-sys" in p and "bundles the C library zstd" in p for p in cover_of(world, collected))


def test_cover_requires_the_three_known_c_libraries_even_if_the_index_does_not_say_the_crate_bundles_c(world, collected) -> None:
    def forget(entries):
        entries[:] = [e for e in entries if e["kind"] != "bundled-c"]
        for entry in entries:
            entry.pop("bundles_c", None)
    edit_index(collected, forget)
    assert any("zstd-sys" in p and "bundles the C library zstd" in p for p in cover_of(world, collected))


def test_collect_reports_a_sys_crate_with_c_sources_and_no_licence_beside_them(world, monkeypatch) -> None:
    files = {"LICENSE": MIT, "bundledlib/code.c": b"int y;"}
    world["net"].add_crate("foo-sys", "1.0.0", crate_archive("foo-sys", "1.0.0", files, "MIT"))
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("foo-sys", "1.0.0")])
    assert any(line.startswith("foo-sys 1.0.0") and "bundledlib/" in line for line in unresolved)


def test_a_sys_crate_with_c_sources_that_has_a_licence_beside_them_gets_a_bundled_entry(world, monkeypatch) -> None:
    files = {"LICENSE": MIT, "bundledlib/code.c": b"int y;", "bundledlib/COPYING": BSD3,
             "bundledlib/version.h": b'#define FOO_VERSION "2.3.4"\n'}
    monkeypatch.setitem(tp.BUNDLED, "foo-sys", {"header": "bundledlib/version.h", "string_macro": "FOO_VERSION"})
    world["net"].add_crate("foo-sys", "1.0.0", crate_archive("foo-sys", "1.0.0", files, "MIT"))
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("foo-sys", "1.0.0")])
    assert unresolved == []
    bundled = [e for e in entries if e["kind"] == "bundled-c"]
    assert [(e["component"], e["bundled_in"]) for e in bundled] == [("bundledlib", "foo-sys 1.0.0")]
    assert [p for p in cover_of(world, out) if "foo-sys" in p] == []


def test_the_zstd_entry_names_the_bsd_option_and_cover_checks_it(world, collected) -> None:
    entries = json.loads((collected / "index.json").read_text())
    zstd = [e for e in entries if e["kind"] == "bundled-c" and e["component"] == "zstd"]
    assert zstd and all(e["option"] == "BSD-3-Clause" and e["licence"] == "BSD-3-Clause OR GPL-2.0-only" for e in zstd)
    edit_index(collected, lambda items: [e.pop("option", None) for e in items if e["kind"] == "bundled-c"])
    assert any("option BSD-3-Clause" in p for p in cover_of(world, collected))


def test_cover_fails_when_a_gpl_text_is_missing(world, collected) -> None:
    edit_index(collected, lambda entries: entries.__setitem__(slice(None), [
        e for e in entries if not (e["kind"] == "text" and e["component"] == "GPL-3.0")]))
    assert any("GPL-3.0: the licence text is not in the index" in p for p in cover_of(world, collected))


def test_the_gpl_texts_come_from_the_gcc_archive_after_its_sha512_is_checked(world, monkeypatch) -> None:
    (world["gcc"] / "sha512.sum").write_text("0" * 128 + "  gcc-13.4.0.tar.xz\n")
    with pytest.raises(tp.ThirdPartyError, match="sha512"):
        run_collect(world, monkeypatch)


def test_a_swap_archive_that_is_not_the_deps_pin_is_refused_and_a_missing_swap_fails_cover(world, collected, monkeypatch) -> None:
    edit_index(collected, lambda entries: entries.__setitem__(slice(None), [e for e in entries if e["component"] != "brotli"]))
    assert any("brotli 1.2.1: the native swap has no entry" in p for p in cover_of(world, collected))
    archive = world["swaps"] / "openssl-4.1.1.tar.gz"
    archive.write_bytes(archive.read_bytes() + b"x")
    with pytest.raises(tp.ThirdPartyError, match="deps.json pin"):
        run_collect(world, monkeypatch, name="again")


def test_the_esaxx_crate_must_record_where_its_cpp_code_comes_from(world, monkeypatch) -> None:
    readme = b"This code is taken from ![sentencepiece](https://github.com/google/sentencepiece) \nand more\n"
    cpp = b"// Copyright (c) 2008-2009 Yuta Mori All Rights Reserved.\nint x;\n"
    files = {"LICENSE-APACHE": APACHE, "README.md": readme, "src/esaxx.cpp": cpp}
    world["net"].add_crate("esaxx-rs", "0.1.10", crate_archive("esaxx-rs", "0.1.10", files, "Apache-2.0"))
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("esaxx-rs", "0.1.10")])
    entry = next(e for e in entries if e["component"] == "esaxx-rs")
    assert entry["origin"]["repository"] == "https://github.com/google/sentencepiece"
    assert entry["origin"]["copyright_in_sources"] == {"Yuta Mori 2008-2009": ["src/esaxx.cpp"]}
    edit_index(out, lambda items: [e.pop("origin", None) for e in items])
    assert any("esaxx-rs 0.1.10" in p and "origin" in p for p in cover_of(world, out))


# -- the copies of the native swaps ---------------------------------------------------------------------------------------

def _copies(world: dict, folder: Path) -> Path:
    copies = world["tmp"] / "licences"
    shutil.copytree(folder / "native/libjpeg-turbo-3.2.1", copies / "libjpeg-turbo-3.2.1")
    return copies


def test_the_libjpeg_copies_of_native_swaps_equal_the_files_of_the_folder(world, collected) -> None:
    assert tp.swap_copy_problems(collected, _copies(world, collected)) == []


def test_a_changed_libjpeg_copy_is_found(world, collected) -> None:
    copies = _copies(world, collected)
    (copies / "libjpeg-turbo-3.2.1/LICENSE.md").write_bytes(b"changed")
    assert any("LICENSE.md" in p and "differs" in p for p in tp.swap_copy_problems(collected, copies))


def test_a_missing_or_extra_libjpeg_copy_is_found(world, collected) -> None:
    copies = _copies(world, collected)
    (copies / "libjpeg-turbo-3.2.1/README.ijg").unlink()
    assert any("README.ijg" in p and "not among" in p for p in tp.swap_copy_problems(collected, copies))
    (copies / "libjpeg-turbo-3.2.1/EXTRA").write_text("x")
    assert any("EXTRA" in p for p in tp.swap_copy_problems(collected, copies))
    assert tp.swap_copy_problems(collected, world["tmp"] / "nowhere")


def test_the_command_line_has_check_cover_copies_and_report(world, collected, monkeypatch, capsys) -> None:
    tree_of(world, monkeypatch)
    assert tp.main(["check", str(collected)]) == 0
    assert tp.main(["report", str(collected)]) == 0
    assert "crate versions per licence expression" in capsys.readouterr().out
    (collected / "crates/extra").write_text("x")
    assert tp.main(["check", str(collected)]) == 1


# -- expressions and texts ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("expression, have, loose, expected", [
    ("MIT OR Apache-2.0", {"MIT"}, False, True),
    ("MIT/Apache-2.0", {"Apache-2.0"}, False, True),
    ("MIT OR Apache-2.0", set(), False, False),
    ("MIT OR Apache-2.0", set(), True, True),
    ("Apache-2.0 AND ISC", {"ISC"}, False, False),
    ("Apache-2.0 AND ISC", {"ISC"}, True, False),
    ("ISC AND (Apache-2.0 OR ISC)", {"ISC"}, False, True),
    ("(MIT OR Apache-2.0) AND Unicode-3.0", {"MIT"}, False, False),
    ("(MIT OR Apache-2.0) AND Unicode-3.0", {"MIT", "Unicode-3.0"}, False, True),
    ("Apache-2.0 WITH LLVM-exception OR MIT", {"Apache-2.0"}, False, True),
    ("GPL-2.0-only", {"GPL-2.0"}, False, True),
    ("MPL-2.0+", {"MPL-2.0"}, False, True),
])
def test_an_expression_is_covered_by_the_texts_it_names(expression, have, loose, expected) -> None:
    assert tp.covered(expression, have, loose) is expected


def test_texts_are_identified_by_their_words() -> None:
    assert tp.identify(MIT) == ["MIT"]
    assert tp.identify(APACHE) == ["Apache-2.0"]
    assert tp.identify(ISC) == ["ISC"]
    assert tp.identify(BSD3) == ["BSD-3-Clause"]
    assert tp.identify(GPL2) == ["GPL-2.0"] and tp.identify(GPL3) == ["GPL-3.0"]
    assert tp.identify(b"MIT or Apache-2.0") == []
    assert tp.identify(MIT + ISC) == ["MIT", "ISC"]


def test_a_broken_expression_is_refused() -> None:
    for text in ("MIT AND", "(MIT", "MIT WITH", "OR MIT"):
        with pytest.raises(tp.ThirdPartyError):
            tp.parse_expression(text)


# -- the committed folder, the build and the release record ----------------------------------------------------------------

def test_the_committed_licence_folder_is_what_its_index_says() -> None:
    assert tp.check(MAC / "third-party") == []


def test_the_committed_folder_names_the_texts_compliance_asked_for() -> None:
    entries = json.loads((MAC / "third-party/index.json").read_text())
    by = {(e["component"], e["version"]) for e in entries}
    assert {("openssl", "4.1.1"), ("brotli", "1.2.1"), ("libjpeg-turbo", "3.2.1"), ("GPL-2.0", "2.0"), ("GPL-3.0", "3.0"),
            ("colored", "3.1.1")} <= by
    colored = next(e for e in entries if e["component"] == "colored")
    assert colored["sha256"] == "fab3dd6bdab226f1c08630b1dd917e11fcb4ec5e1e020e2c16f83a0a13863e85"
    assert colored["source"]["sha256"] == "faf9468729b8cbcea668e36183cb69d317348c2e08e994829fb56ebfdfbaac34"
    assert (MAC / "third-party/texts/GPL-2.0").is_file() and (MAC / "third-party/texts/GPL-3.0").is_file()
    esaxx = [e for e in entries if e["component"] == "esaxx-rs"]
    assert esaxx and all(e["origin"]["repository"] for e in esaxx)
    assert {e["option"] for e in entries if e["kind"] == "bundled-c" and e["component"] == "zstd"} == {"BSD-3-Clause"}


def test_deps_json_holds_the_colored_crate_source() -> None:
    deps = json.loads((MAC / "deps.json").read_text())
    pin = deps["sources"]["colored_crate"]
    assert pin["sha256"] == "faf9468729b8cbcea668e36183cb69d317348c2e08e994829fb56ebfdfbaac34"
    assert pin["url"] == "https://static.crates.io/crates/colored/colored-3.1.1.crate"
    assert pin["file"] == pin["asset"] == "colored-3.1.1.crate"


def _script_lines() -> list[str]:
    return (MAC / "build_mac_runtime.sh").read_text().splitlines()


def test_the_build_checks_the_licence_folder_after_the_native_swaps_and_stops_on_a_failure() -> None:
    lines = _script_lines()
    swaps = next(i for i, line in enumerate(lines) if "native_swaps.py\" apply" in line)
    manifest = next(i for i, line in enumerate(lines) if line.startswith('echo "== manifest"'))
    steps = {name: next(i for i, line in enumerate(lines) if f'third_party.py" {name}' in line) for name in ("check", "cover", "copies")}
    assert swaps < steps["check"] < steps["cover"] < steps["copies"] < manifest
    assert any(line.startswith('cp -R "$HERE/third-party" "$RT/licenses"') for line in lines[swaps:manifest])
    assert "set -euo pipefail" in lines
    for index in steps.values():
        assert not re.search(r"\|\||;|&\s*$|\|\s*\w", lines[index]), lines[index]
    assert 'cover --runtime "$RT" "$RT/licenses"' in lines[steps["cover"]]
    assert 'copies "$RT/licenses" "$OUT/licences"' in lines[steps["copies"]]


# -- paths from archives and URLs stay inside the cache and the licence folder ---------------------------------------------

def _bad_crate(world, monkeypatch, **kwargs):
    files = kwargs.pop("files", {"LICENSE": MIT})
    data = crate_archive("bad", "1.0.0", files, "MIT", **kwargs)
    world["net"].add_crate("bad", "1.0.0", data)
    return lambda: run_collect(world, monkeypatch, crates=[("bad", "1.0.0")])


def test_a_path_in_vcs_that_climbs_out_is_refused(world, monkeypatch) -> None:
    run = _bad_crate(world, monkeypatch, files={}, vcs={"git": {"sha1": "a" * 40}, "path_in_vcs": "../../x"})
    with pytest.raises(tp.ThirdPartyError, match="path_in_vcs"):
        run()


def test_a_vcs_commit_that_is_not_40_hex_characters_is_refused(world, monkeypatch) -> None:
    run = _bad_crate(world, monkeypatch, files={}, vcs={"git": {"sha1": "../x"}, "path_in_vcs": ""})
    with pytest.raises(tp.ThirdPartyError, match="sha1"):
        run()


def test_a_license_file_that_climbs_out_is_refused(world) -> None:
    for value in ("a/../../x", "../../x"):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            text = f'[package]\nname = "bad"\nversion = "1.0.0"\nlicense-file = "{value}"\n'.encode()
            for name, data in (("bad-1.0.0/Cargo.toml", text), ("bad-1.0.0/x", MIT)):   # "x": what lstrip("./") would find
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        with pytest.raises(tp.ThirdPartyError, match="license-file"):
            tp.read_crate(buffer.getvalue(), "bad", "1.0.0")


def test_a_member_that_climbs_out_of_the_crate_folder_is_refused(world) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in (("crate-1.0/Cargo.toml", b'[package]\nname = "crate"\nversion = "1.0"\n'),
                           ("crate-1.0/../../x", b"x")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(tp.ThirdPartyError, match="outside"):
        tp.read_crate(buffer.getvalue(), "crate", "1.0")


def test_a_licence_member_with_an_odd_name_is_refused_before_it_is_copied(world) -> None:
    data = crate_archive("odd", "1.0.0", {"LICENSE bad name": MIT}, "MIT")
    with pytest.raises(tp.ThirdPartyError, match="plain segments"):
        tp.read_crate(data, "odd", "1.0.0")


def test_the_cache_refuses_a_url_that_climbs_out_and_writes_nothing_outside(tmp_path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    get = tp.cached(lambda url: b"data", cache)
    for url in (f"https://raw.githubusercontent.com/o/r/{'a' * 40}/../../../x",
                "https://raw.githubusercontent.com/o/r/%2e%2e/x", "https://raw.githubusercontent.com/o/r//x",
                "https://raw.githubusercontent.com/o/r/a%2Fb", "https://raw.githubusercontent.com/o/r/a\\b"):
        with pytest.raises(tp.ThirdPartyError):
            get(url)
    assert list(cache.rglob("*")) == [] and not (tmp_path / "x").exists()
    assert get("https://raw.githubusercontent.com/o/r/LICENSE") == b"data"


def test_the_cache_refuses_a_target_that_resolves_outside_it(tmp_path) -> None:
    cache = tmp_path / "cache"
    (cache / "raw.githubusercontent.com").mkdir(parents=True)
    (cache / "raw.githubusercontent.com" / "o").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere").mkdir()
    with pytest.raises(tp.ThirdPartyError, match="outside"):
        tp.cached(lambda url: b"data", cache)("https://raw.githubusercontent.com/o/r/LICENSE")
    assert list((tmp_path / "elsewhere").rglob("*")) == []


def test_check_refuses_a_path_that_resolves_outside_the_folder(collected) -> None:
    edit_index(collected, lambda entries: entries[0].update(path="crates/../../x"))
    assert any("unsafe path" in p for p in tp.check(collected))

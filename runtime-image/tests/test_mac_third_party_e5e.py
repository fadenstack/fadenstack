"""Step E5e: a chosen licence for an OR with a GPL-family option, the C library's own version in every bundled-c entry,
one test per AND expression of the index, full commits.

    python -m pytest runtime-image/tests/test_mac_third_party_e5e.py
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

import test_mac_third_party as base
from test_mac_third_party import APACHE, BSD3, MAC, MIT, cover_of, crate_archive, run_collect, world  # noqa: F401

tp = base.tp
COMMITTED = MAC / "third-party"
CODE = {"zstd/lib/zstd.h": b"#define ZSTD_VERSION_MAJOR    1\n#define ZSTD_VERSION_MINOR    5\n#define ZSTD_VERSION_RELEASE  7\n"}
GPL_OR = "Apache-2.0 OR GPL-2.0-only"


def committed() -> list[dict]:
    return json.loads((COMMITTED / "index.json").read_text())


def cover_committed(tmp_path: Path, monkeypatch, entries: list[dict], keep: set[tuple[str, str]]) -> list[str]:
    """cover of a copy of the committed folder whose index is *entries*; the tree has only the crates *keep* (with the
    places the index gives)."""
    folder = tmp_path / "copy"
    if not folder.exists():
        shutil.copytree(COMMITTED, folder)
    (folder / "index.json").write_bytes(tp.render_index(entries))
    places = {}
    for entry in committed():
        if (entry["component"], entry["version"]) in keep and entry["kind"] in ("crate", "not-built"):
            places[(entry["component"], entry["version"])] = {"files": entry["inside"], "origin": "registry", "ref": None}
    monkeypatch.setattr(tp, "tree_crates", lambda runtime, rust_crates=None: places)
    return tp.cover(tmp_path, folder)


def of(problems: list[str], word: str) -> list[str]:
    return [p for p in problems if word in p]


# -- fix 1: a chosen licence ---------------------------------------------------------------------------------------------

def test_the_committed_self_cell_chooses_apache_and_is_treated_as_built(tmp_path, monkeypatch) -> None:
    mine = [e for e in committed() if e["component"] == "self_cell"]
    assert mine and all(e["chosen"] == "Apache-2.0" and e["treated_as_built"] is True
                        and e["why"] == "no cargo tree proof for this module" for e in mine)
    assert all("built" not in e and "built_proof" not in e for e in mine)
    assert of(cover_committed(tmp_path, monkeypatch, committed(), {("self_cell", "1.3.0")}), "self_cell") == []


def _self_cell(change) -> list[dict]:
    entries = copy.deepcopy(committed())
    change([e for e in entries if e["component"] == "self_cell"], entries)
    return entries


def test_self_cell_without_chosen_fails_cover(tmp_path, monkeypatch) -> None:
    entries = _self_cell(lambda mine, _: [e.pop("chosen") for e in mine])
    assert of(cover_committed(tmp_path, monkeypatch, entries, {("self_cell", "1.3.0")}), "no single chosen licence")


@pytest.mark.parametrize("value", ["MIT", "GPL-3.0", "Apache-2.0 OR GPL-2.0-only"])
def test_a_chosen_licence_that_is_not_an_option_fails_cover(tmp_path, monkeypatch, value) -> None:
    entries = _self_cell(lambda mine, _: [e.update(chosen=value) for e in mine])
    assert of(cover_committed(tmp_path, monkeypatch, entries, {("self_cell", "1.3.0")}), "is not an option")


def test_a_chosen_licence_without_its_text_fails_cover(tmp_path, monkeypatch) -> None:
    def drop(mine, entries):
        for entry in mine:
            entry["text_of"] = [identifier for identifier in entry["text_of"] if identifier != "Apache-2.0"]
    entries = _self_cell(drop)
    assert of(cover_committed(tmp_path, monkeypatch, entries, {("self_cell", "1.3.0")}), "self_cell")


def test_a_crate_without_a_tree_proof_needs_treated_as_built_and_why(tmp_path, monkeypatch) -> None:
    for field in ("treated_as_built", "why"):
        entries = _self_cell(lambda mine, _: [e.pop(field) for e in mine])
        assert of(cover_committed(tmp_path, monkeypatch, entries, {("self_cell", "1.3.0")}), "treated_as_built")


def test_a_not_built_crate_with_a_gpl_option_needs_no_choice(tmp_path, monkeypatch) -> None:
    refi = [e for e in committed() if e["component"] == "r-efi"]
    assert refi and all(e["kind"] == "not-built" and "GPL" in e["licence"] and "chosen" not in e for e in refi)
    assert of(cover_committed(tmp_path, monkeypatch, committed(), {("r-efi", "5.2.0"), ("r-efi", "5.3.0")}), "r-efi") == []


def test_zstd_option_is_checked_like_chosen(tmp_path, monkeypatch) -> None:
    entries = copy.deepcopy(committed())
    for entry in entries:
        if entry["kind"] == "bundled-c" and entry["component"] == "zstd":
            entry["option"] = "MIT"
    assert of(cover_committed(tmp_path, monkeypatch, entries, {("zstd-sys", "2.1.2+zstd.1.5.7")}), "zstd")


def test_gpl_options_finds_the_or_with_a_gpl_family_option() -> None:
    assert tp.gpl_options(GPL_OR) == [["Apache-2.0", "GPL-2.0"]]
    assert tp.gpl_options("MIT OR (LGPL-3.0-or-later AND BSD-3-Clause)") == [["MIT", "LGPL-3.0 + BSD-3-Clause"]] or tp.gpl_options("MIT OR LGPL-3.0-or-later")
    assert tp.gpl_options("MIT AND Zlib") == [] and tp.gpl_options("MIT OR Apache-2.0") == []


def test_collect_writes_chosen_for_a_gpl_or_crate_and_stops_for_one_it_does_not_know(world, monkeypatch) -> None:
    files = {"LICENSE-APACHE": APACHE, "LICENSE-GPL": base.GPL2}
    world["net"].add_crate("self_cell", "1.3.0", crate_archive("self_cell", "1.3.0", files, GPL_OR))
    out, entries, unresolved = run_collect(world, monkeypatch, crates=[("self_cell", "1.3.0")])
    assert unresolved == []
    mine = [e for e in entries if e["component"] == "self_cell"]
    assert mine and all(e["chosen"] == "Apache-2.0" and e["treated_as_built"] is True for e in mine)
    assert [p for p in cover_of(world, out) if "self_cell" in p] == []
    world["net"].add_crate("other", "1.0.0", crate_archive("other", "1.0.0", files, GPL_OR))
    _, _, unresolved = run_collect(world, monkeypatch, name="out2", crates=[("other", "1.0.0")])
    assert any(line.startswith("other 1.0.0") and "CHOSEN" in line for line in unresolved)


# -- fix 2: the C library's own version -----------------------------------------------------------------------------------

def test_the_committed_bundled_c_entries_carry_the_c_library_version() -> None:
    found = {(e["component"], e["version"]): e["c_version"] for e in committed() if e["kind"] == "bundled-c"}
    assert found == {("aws-lc", "0.35.0"): "1.66.0", ("aws-lc", "0.45.0"): "5.7.0",
                     ("zstd", "2.0.16+zstd.1.5.7"): "1.5.7", ("zstd", "2.1.2+zstd.1.5.7"): "1.5.7",
                     ("oniguruma", "69.9.1"): "commit 94877ac5901c30cc7022f4f464da393b04cd3375",
                     ("oniguruma", "69.9.3"): "commit 94877ac5901c30cc7022f4f464da393b04cd3375"}
    assert all(e["c_version_from"] and e["bundled_in"].split(" ")[1] == e["version"] for e in committed() if e["kind"] == "bundled-c")
    assert "6.9.10" not in json.dumps([e["c_version"] for e in committed() if e["kind"] == "bundled-c"])


def test_the_oniguruma_pin_names_the_rust_onig_repository_and_the_crate_commit() -> None:
    for entry in (e for e in committed() if e["kind"] == "bundled-c" and e["component"] == "oniguruma"):
        pin = tp.BUNDLED["onig_sys"]["pins"][entry["version"]]
        assert "rust-onig" in entry["c_version_from"] and pin["crate_commit"] in entry["c_version_from"]
        assert "onig_sys/oniguruma" in entry["c_version_from"]


def _bundled(change) -> list[dict]:
    entries = copy.deepcopy(committed())
    change([e for e in entries if e["kind"] == "bundled-c"])
    return entries


def test_a_bundled_c_entry_without_c_version_fails_cover(tmp_path, monkeypatch) -> None:
    for field in ("c_version", "c_version_from"):
        entries = _bundled(lambda mine: mine[0].pop(field))
        name = [e for e in entries if e["kind"] == "bundled-c" and field not in e][0]["bundled_in"].split(" ")[0]
        keep = {(e["component"], e["version"]) for e in committed() if e["kind"] == "crate" and e["component"] == name}
        assert of(cover_committed(tmp_path, monkeypatch, entries, keep), "c_version and c_version_from are both required")


def test_the_header_version_of_oniguruma_is_never_the_c_version(tmp_path, monkeypatch) -> None:
    def change(mine):
        for entry in mine:
            if entry["component"] == "oniguruma":
                entry["c_version"] = "6.9.10"
    entries = _bundled(change)
    problems = cover_committed(tmp_path, monkeypatch, entries, {("onig_sys", "69.9.1"), ("onig_sys", "69.9.3")})
    assert len(of(problems, "is not the pinned submodule commit")) == 2


def test_a_zstd_c_version_that_is_not_the_crate_suffix_fails_cover(tmp_path, monkeypatch) -> None:
    def change(mine):
        for entry in mine:
            if entry["component"] == "zstd":
                entry["c_version"] = "1.5.6"
    problems = cover_committed(tmp_path, monkeypatch, _bundled(change), {("zstd-sys", "2.1.2+zstd.1.5.7")})
    assert of(problems, "+zstd.<version>")


def _sys_world(world, monkeypatch, files, name="zstd-sys", version="2.5.0+zstd.1.5.7"):
    world["net"].add_crate(name, version, crate_archive(name, version, files, "MIT"))
    return run_collect(world, monkeypatch, name=f"out-{name}-{version}-{len(files)}", crates=[(name, version)])


def test_collect_reads_the_zstd_version_from_zstd_h(world, monkeypatch) -> None:
    files = {"LICENSE": MIT, "zstd/LICENSE": BSD3, "zstd/lib.c": b"int x;", **CODE}
    out, entries, unresolved = _sys_world(world, monkeypatch, files)
    bundled = [e for e in entries if e["kind"] == "bundled-c"]
    assert bundled and all(e["c_version"] == "1.5.7" and "ZSTD_VERSION_RELEASE" in e["c_version_from"] for e in bundled)


def test_collect_stops_when_the_header_is_missing_or_has_no_macro(world, monkeypatch) -> None:
    files = {"LICENSE": MIT, "zstd/LICENSE": BSD3, "zstd/lib.c": b"int x;"}
    with pytest.raises(tp.ThirdPartyError, match="zstd/lib/zstd.h is not in the archive"):
        _sys_world(world, monkeypatch, files)
    files["zstd/lib/zstd.h"] = b"#define ZSTD_VERSION_MAJOR 1\n#define ZSTD_VERSION_MINOR 5\n"
    with pytest.raises(tp.ThirdPartyError, match="ZSTD_VERSION_RELEASE"):
        _sys_world(world, monkeypatch, files, version="2.5.1+zstd.1.5.7")


def test_collect_stops_for_an_oniguruma_version_without_a_pin(world, monkeypatch) -> None:
    files = {"LICENSE": MIT, "oniguruma/COPYING": BSD3, "oniguruma/src.c": b"int x;"}
    with pytest.raises(tp.ThirdPartyError, match="no submodule commit"):
        _sys_world(world, monkeypatch, files, name="onig_sys", version="69.9.2")
    with pytest.raises(tp.ThirdPartyError, match="not .*ed05d7ac"):
        _sys_world(world, monkeypatch, files, name="onig_sys", version="69.9.1")


# -- fix 4: every AND expression of the index loses one part's text -----------------------------------------------------------

def _and_expressions() -> dict[str, tuple[str, str, str]]:
    found: dict[str, tuple[str, str, str]] = {}
    for entry in committed():
        if entry["kind"] in ("crate", "native-swap") and " AND " in entry["licence"]:
            found.setdefault(entry["licence"], (entry["kind"], entry["component"], entry["version"]))
    return found


def test_the_index_has_these_eight_and_expressions() -> None:
    assert len(_and_expressions()) == 8


@pytest.mark.parametrize("expression", sorted(_and_expressions()))
def test_cover_names_the_and_part_whose_text_is_missing(tmp_path, monkeypatch, expression) -> None:
    kind, component, version = _and_expressions()[expression]
    node = tp.parse_expression(expression)
    assert node[0] == "and"
    for number, part in enumerate(node[1]):
        ids = set(tp.expression_ids_of(part))
        entries = copy.deepcopy(committed())
        mine = [e for e in entries if e["kind"] == kind and e["component"] == component and e["version"] == version]
        assert mine and any(ids & set(e["text_of"]) for e in mine), (expression, ids)
        kept = [e for e in entries if not (e in mine and ids & set(e["text_of"]))]
        folder = tmp_path / f"part{number}"
        folder.mkdir()
        problems = cover_committed(folder, monkeypatch, kept, {(component, version)} if kind == "crate" else set())
        named = [p for p in problems if component in p]
        assert named, f"cover did not name {component} for the missing text of {sorted(ids)} in {expression!r}: {problems}"
        assert all(identifier in " ".join(named) or "no licence text" in " ".join(named) or "no entry" in " ".join(named)
                   for identifier in ids)


# -- fix 8: full commits ----------------------------------------------------------------------------------------------------

def test_the_committed_index_has_only_full_commits() -> None:
    for entry in committed():
        assert tp.commit_problems(entry["path"], entry) == []


@pytest.mark.parametrize("field", ["commit", "pin", "sha1"])
def test_a_short_commit_in_an_entry_fails_cover(tmp_path, monkeypatch, field) -> None:
    entries = copy.deepcopy(committed())
    entries[0].setdefault("source", {})[field] = "94877ac5901c"
    assert of(cover_committed(tmp_path, monkeypatch, entries, set()), "not a full 40-character commit")


def test_a_short_commit_in_c_version_fails_cover(tmp_path, monkeypatch) -> None:
    def change(mine):
        mine[0]["c_version"] = "commit 94877ac"
    assert of(cover_committed(tmp_path, monkeypatch, _bundled(change), set()), "not a full 40-character commit")


def test_a_repository_text_is_only_read_at_a_full_commit() -> None:
    with pytest.raises(tp.ThirdPartyError, match="full 40-character commit"):
        tp.fetch_repository_texts(lambda url: None, "https://github.com/o/r", "94877ac", "", "MIT")

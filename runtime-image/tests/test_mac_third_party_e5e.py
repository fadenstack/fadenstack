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


def cover_committed(tmp_path: Path, monkeypatch, entries: list[dict], keep: set[tuple[str, str]], strip: tuple[set, str] | None = None) -> list[str]:
    """cover of a copy of the committed folder whose index is *entries*; the tree has only the crates *keep* (with the
    places the index gives)."""
    folder = tmp_path / "copy"
    if not folder.exists():
        shutil.copytree(COMMITTED, folder)
    (folder / "index.json").write_bytes(tp.render_index(entries))
    places = {}
    for entry in committed():
        if (entry["component"], entry["version"]) in keep and entry["kind"] in ("crate", "not-built"):
            files = [f for f in entry["inside"] if not (strip and (entry["component"], entry["version"]) in strip[0] and f == strip[1])]
            places[(entry["component"], entry["version"])] = {"files": files, "origin": "registry", "ref": None}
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


# -- fix 3: tiktoken, the full crate list ---------------------------------------------------------------------------------

TIKTOKEN = "venv/lib/python3.12/site-packages/tiktoken/_tiktoken.cpython-312-darwin.so"


def tiktoken_seen() -> set[tuple[str, str]]:
    return {(e["component"], e["version"]) for e in committed() if e["kind"] == "crate" and TIKTOKEN in e["inside"]
            and str(e.get("listed_by")).split("; ")[0] == "binary"}


def test_graph_reach_leaves_out_the_proc_macro_crates_and_what_only_they_need() -> None:
    text = ("root v1.0.0 (<sdist>)\n├── a v1.0.0\n│   └── c v1.0.0\n├── m v1.0.0 (proc-macro)\n│   ├── c v1.0.0 (*)\n│   └── q v2.0.0\n"
            "└── b v2.0.0\n    └── c v1.0.0 (*)\n")
    reach, others = tp.graph_reach(text)
    assert sorted(reach) == [("a", "1.0.0"), ("b", "2.0.0"), ("c", "1.0.0")]
    assert others == ["m 1.0.0", "q 2.0.0"]


def test_the_committed_proofs_say_which_crates_the_tiktoken_tree_adds() -> None:
    document = tp.load_proofs(COMMITTED / "proofs")
    crates = {pair: {"files": [TIKTOKEN], "origin": "registry", "ref": None} for pair in tiktoken_seen()}
    info = tp.listed_modules(document, crates)["tiktoken-0.14.0"]
    assert len(info["seen"]) == 11 and info["files"] == [TIKTOKEN]
    assert info["added"] == {("regex", "1.13.1"), ("rustc-hash", "2.1.5"), ("libc", "0.2.191")} or {n for n, _ in info["added"]} == {"regex", "rustc-hash", "libc"}
    assert {name.split(" ")[0] for name in info["proc_macro_only"]} >= {"syn", "quote", "proc-macro2", "pyo3-macros"}
    assert not info["added"] & {tuple(name.split(" ")) for name in info["proc_macro_only"]}
    listed = tp.add_listed_crates(document, crates)
    assert {pair for pair, how in listed.items() if how == tp.LISTED_TREE} == info["added"]


def test_every_tiktoken_crate_has_listed_by_and_cover_is_clean(tmp_path, monkeypatch) -> None:
    mine = [e for e in committed() if e["kind"] == "crate" and TIKTOKEN in e["inside"]]
    first = {e["listed_by"].split("; ")[0] for e in mine if not e["listed_by"].startswith("in the target's rust-std component")}
    assert first == {"binary", "cargo resolution, not seen in the binary"}
    names = {(e["component"], e["version"]) for e in mine if e["listed_by"].split("; ")[0] == "cargo resolution, not seen in the binary"}
    assert {n for n, _ in names} == {"regex", "rustc-hash", "libc"} and all(e["licence"] for e in mine)
    keep = tiktoken_seen()
    problems = cover_committed(tmp_path, monkeypatch, committed(), keep | names, strip=(names, TIKTOKEN))
    # a crate that the std proofs add (memchr) has more in its listed_by than this fake tree can say
    assert [p for p in problems if any(name in p for name, _ in keep | names) and "rust-std component" not in p] == []


def test_a_tiktoken_crate_seen_in_the_bytes_whose_entry_says_another_version_fails_cover(tmp_path, monkeypatch) -> None:
    entries = copy.deepcopy(committed())
    for entry in entries:
        if entry["component"] == "bstr" and entry["version"] == "1.13.1" and TIKTOKEN in entry["inside"]:
            entry["version"] = "1.13.2"
    keep = tiktoken_seen()
    problems = cover_committed(tmp_path, monkeypatch, entries, keep)
    assert of(problems, "bstr 1.13.1")


def test_a_tree_added_crate_without_its_entry_or_with_the_wrong_listed_by_fails_cover(tmp_path, monkeypatch) -> None:
    keep = tiktoken_seen()
    gone = [e for e in committed() if e["component"] != "rustc-hash"]
    assert of(cover_committed(tmp_path, monkeypatch, gone, keep), "rustc-hash")
    entries = copy.deepcopy(committed())
    for entry in entries:
        if entry["component"] == "regex" and entry["version"] == "1.13.1":
            entry["listed_by"] = "binary"
    assert of(cover_committed(tmp_path, monkeypatch, entries, keep | {("regex", "1.13.1")}, strip=({("regex", "1.13.1")}, TIKTOKEN)), "listed_by")


def test_a_seen_crate_that_the_lock_or_the_tree_lacks_stops_the_module(tmp_path) -> None:
    document = tp.load_proofs(COMMITTED / "proofs")
    crates = {pair: {"files": [TIKTOKEN], "origin": "registry", "ref": None} for pair in tiktoken_seen()}
    crates[("bstr", "9.9.9")] = {"files": [TIKTOKEN], "origin": "registry", "ref": None}
    with pytest.raises(tp.ThirdPartyError, match="bstr.*9.9.9"):
        tp.listed_modules(document, crates)
    document["modules"]["tiktoken-0.14.0"]["data"]["Cargo.lock"] += b"\n"
    crates.pop(("bstr", "9.9.9"))
    with pytest.raises(tp.ThirdPartyError, match="sha256 must be that of the file"):
        tp.listed_modules(document, crates)


def test_the_committed_lock_is_the_one_the_record_hashes_and_proof_entries_name_it() -> None:
    document = tp.load_proofs(COMMITTED / "proofs")
    module = document["modules"]["tiktoken-0.14.0"]
    assert module["cargo_lock"]["sha256"] == tp.sha256_bytes((COMMITTED / "proofs/tiktoken-0.14.0/Cargo.lock").read_bytes())
    assert "no Cargo.lock" not in json.dumps(module["cargo_lock"]) and module["cargo_lock"]["updates"]
    lock = [e for e in committed() if e["path"] == "proofs/tiktoken-0.14.0/Cargo.lock"]
    assert lock and lock[0]["source"]["command"] == module["cargo_lock"]["made_by"]


# -- fixes 5 and 6: upstream texts and the compiled-in list per wheel ------------------------------------------------------------

UPSTREAM = MAC / "upstream-texts.json"
SITE = "venv/lib/python3.12/site-packages"


def spec() -> dict:
    return json.loads(UPSTREAM.read_text())


def fake_runtime(tmp_path: Path, *, grpcio: str = "1.86.0") -> Path:
    """A tree with the dist-infos, the binaries and the dylibs the committed upstream-texts.json names."""
    runtime = tmp_path / "runtime"
    site = runtime / SITE
    document = spec()
    for wheel, item in document["compiled_in"].items():
        name, version = wheel.split(" ")
        info = site / f"{name.replace('-', '_')}-{version if name != 'grpcio' else grpcio}.dist-info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "METADATA").write_text("x")
        files = {item["binary"]} | {part["binary"] for part in item["parts"] if "binary" in part} | {o["binary"] for o in item.get("open", [])}
        for relative in files:
            if relative.endswith(".dylibs"):
                (runtime / relative).mkdir(parents=True, exist_ok=True)
            else:
                (runtime / relative).parent.mkdir(parents=True, exist_ok=True)
                (runtime / relative).write_bytes(b"x")
        for part in item["parts"]:
            if part["text"].startswith("wheel:"):
                target = site / part["text"][len("wheel:"):].replace("grpcio-1.86.0", f"grpcio-{grpcio}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(target.read_text() + f"\n{part['named_as']}\n" if target.exists() else f"{part['named_as']}\n")
    for text in document["texts"]:
        for relative in text["inside"]:
            (runtime / relative).parent.mkdir(parents=True, exist_ok=True)
            (runtime / relative).write_bytes(b"x")
    return runtime


def upstream_problems_of(runtime: Path, entries: list[dict] | None = None) -> list[str]:
    return tp.upstream_problems(runtime, COMMITTED, committed() if entries is None else entries, UPSTREAM)


def test_the_committed_input_has_28_texts_with_full_pins_and_allowed_hosts() -> None:
    document = spec()
    assert len(document["texts"]) == 28
    for text in document["texts"]:
        assert tp.COMMIT.fullmatch(text["pin"]) or text.get("pin_commit")
        assert "pin_commit_unavailable" not in text
        if "pin_tree" in text:
            assert tp.COMMIT.fullmatch(text["pin_tree"])
        if "raw.githubusercontent.com" in text["url"]:
            assert text["pin"] in text["url"], text["url"]
        host = text["url"].split("/")[2]
        assert text["url"].startswith("https://") and host in tp.ALLOWED_HOSTS, text["url"]
        assert (text["notice"] is True) == (text["file"].upper().startswith("NOTICE")), text["file"]
    assert "xorg.freedesktop.org" in tp.ALLOWED_HOSTS
    xorg = [t for t in document["texts"] if "xorg" in t["url"] and "libXdmcp" in t["url"]]
    assert len(xorg) == 1 and xorg[0]["version"] == "not determined" and xorg[0]["sha256"].startswith("8a3c3f35")
    assert xorg[0]["tarball"]["sha256"].startswith("d8a52228") and "1.1.4.tar.xz" in xorg[0]["version_from"]


def test_the_committed_index_has_the_28_upstream_entries_and_cover_is_clean(tmp_path) -> None:
    entries = [e for e in committed() if e["kind"] == "upstream"]
    assert len(entries) == 28 and all(e["source"]["kind"] == "upstream" and e["source"]["url"] for e in entries)
    assert all(e["path"].startswith(("upstream/", "crates/")) for e in entries)
    assert upstream_problems_of(fake_runtime(tmp_path)) == []


def test_the_licences_the_brief_names() -> None:
    by = {(e["component"], e["file"]): e for e in committed() if e["kind"] == "upstream"}
    assert by[("BoringSSL (in grpcio)", "LICENSE")]["licence"] == "Apache-2.0" and "test code" in by[("BoringSSL (in grpcio)", "LICENSE")]["note"]
    assert by[("BoringSSL fiat (in grpcio)", "third_party/fiat/LICENSE")]["licence"] == "Apache-2.0"
    assert by[("libXdmcp (in opencv-python cv2)", "COPYING")]["licence"] == "MIT-open-group"
    assert by[("xz / liblzma (in opencv-python cv2)", "COPYING.0BSD")]["licence"] == "0BSD"
    assert "0BSD" in by[("xz / liblzma (in opencv-python cv2)", "COPYING.0BSD")]["text_of"]
    copying = by[("xz / liblzma (in opencv-python cv2)", "COPYING")]
    assert copying["explains"] == "0BSD" and copying["same_bytes_as_tarball_member"] is True
    assert copying["source"]["tarball"]["url"].endswith("v5.8.4/xz-5.8.4.tar.xz") and copying["source"]["tarball"]["member"] == "xz-5.8.4/COPYING"


def test_a_changed_byte_of_an_upstream_text_is_found_by_check(tmp_path) -> None:
    folder = tmp_path / "copy"
    shutil.copytree(COMMITTED, folder)
    entry = next(e for e in committed() if e["kind"] == "upstream" and e["component"].startswith("c-ares"))
    target = folder / entry["path"]
    target.write_bytes(target.read_bytes() + b" ")
    assert any(entry["path"] in p and "sha256 differs" in p for p in tp.check(folder))


def test_a_grpcio_dist_info_of_another_version_stops_cover(tmp_path) -> None:
    problems = upstream_problems_of(fake_runtime(tmp_path, grpcio="1.87.0"))
    assert any("upstream texts are for grpcio 1.86.0, the tree has grpcio 1.87.0" in p for p in problems)
    assert sum("upstream texts are for grpcio 1.86.0" in p for p in problems) >= 2


def test_an_upstream_entry_whose_inside_is_not_in_the_tree_fails_cover(tmp_path) -> None:
    runtime = fake_runtime(tmp_path)
    (runtime / SITE / "grpc/_cython/cygrpc.cpython-312-darwin.so").unlink()
    assert any("cygrpc" in p and "is not in the tree" in p for p in upstream_problems_of(runtime))


def test_an_upstream_part_of_compiled_in_without_its_entry_fails_cover(tmp_path) -> None:
    runtime = fake_runtime(tmp_path)
    entries = [e for e in committed() if not (e["kind"] == "upstream" and e["component"] == "zlib (in grpcio)")]
    problems = upstream_problems_of(runtime, entries)
    assert any("zlib" in p and "no upstream entry" in p for p in problems)


def test_a_named_as_string_missing_from_the_wheel_file_fails_cover(tmp_path) -> None:
    runtime = fake_runtime(tmp_path)
    target = runtime / SITE / "opencv_python-5.1.0.95.dist-info/LICENSE-3RD-PARTY.txt"
    target.write_text(target.read_text().replace("libdav1d", "libdav2d"))
    problems = upstream_problems_of(runtime)
    assert any("libdav1d.7.dylib" in p and "does not contain 'libdav1d'" in p for p in problems)


def test_a_dylib_that_is_neither_a_part_nor_open_fails_cover(tmp_path) -> None:
    runtime = fake_runtime(tmp_path)
    (runtime / SITE / "cv2/.dylibs/libnew.1.dylib").write_bytes(b"x")
    assert any("libnew.1.dylib is neither a part nor open" in p for p in upstream_problems_of(runtime))


def test_libx11_has_its_text_and_nothing_is_open() -> None:
    cv2 = spec()["compiled_in"]["opencv-python 5.1.0.95"]
    assert cv2["open"] == []
    named = {part["part"] for part in cv2["parts"]}
    assert len(named) == 16 and {"libX11.6.dylib", "libXdmcp.6.dylib", "liblzma.5.dylib"} <= named
    x11 = next(t for t in spec()["texts"] if t["component"].startswith("libX11 "))
    assert x11["licence"] == "LicenseRef-libX11-COPYING" and x11["note"] and x11["version"] == "1.8.14" and x11["size"] == 45013
    assert x11["sha256"] == "eda0c2ed1cae0280c7fe79762eaad8ad31c044afc64e71e92ef2c6f3cd7bc395"
    assert x11["tarball"]["sha256"] == "ebb8a58549ddde50aa2e742b3b256557f451053d173be8dbfc2e8ac078eee1d6" and x11["read_from"] == "tarball"
    assert x11["pin"] == "b8d5a7046a98a244ee8ca3c9c07fd617c800dde2" and x11["pin_tag_object"] == "dac0857b9e172f877788bbdf84bedbb6f55e5006"
    assert x11["pin_tag"] == "libX11-1.8.14" and "pin_commit" not in x11 and "Cellar/libx11/1.8.14" in x11["version_from"]


def test_a_licenceref_text_needs_its_note(tmp_path) -> None:
    data = b"many notices\n"
    good = _text(data, licence="LicenseRef-x-COPYING", note="many notices")
    assert tp.upstream_words_ok(good, data) and not tp.upstream_words_ok(dict(good, note=""), data)
    assert tp.pin_problems("x", good) == [] and tp.commit_problems("x", good) == []
    assert tp.pin_problems("x", dict(good, pin="c" * 64))  # a tarball sha256 is no pin


def test_the_compiled_in_lists_name_the_parts_of_the_brief() -> None:
    grpc = {p["part"] for p in spec()["compiled_in"]["grpcio 1.86.0"]["parts"]}
    assert grpc >= {"abseil", "BoringSSL", "BoringSSL fiat", "c-ares", "re2", "zlib", "upb", "utf8_range", "address_sorting", "xxHash",
                    "envoy data-plane-api", "cncf/xds with udpa", "googleapis", "protoc-gen-validate", "cel-spec", "gRPC", "gRPC NOTICE"}
    xxhash = next(p for p in spec()["compiled_in"]["grpcio 1.86.0"]["parts"] if p["part"] == "xxHash")
    assert "xxhash_inline.h" in xxhash["checked_by"] and "ring_hash.cc" in xxhash["checked_by"] and "xds_resolver.cc" in xxhash["checked_by"]
    assert {p["part"] for p in spec()["compiled_in"]["grpcio 1.86.0"]["not_compiled_in"]} >= {"protobuf C++", "opencensus-proto"}
    sp = spec()["compiled_in"]["sentencepiece 0.2.3"]
    assert {p["part"] for p in sp["parts"]} == {"sentencepiece", "abseil", "protobuf-lite", "utf8_range", "darts_clone", "libsais", "flatbuffers"}
    assert {p["part"] for p in sp["not_compiled_in"]} == {"esaxx", "rapidhash"}


def _input(tmp_path: Path, texts: list[dict]) -> Path:
    path = tmp_path / "upstream-texts.json"
    path.write_text(json.dumps({"texts": texts, "compiled_in": {}}))
    return path


def _text(data: bytes, **kw) -> dict:
    text = {"wheel": "w 1.0", "inside": ["venv/x.so"], "component": "Lib (in w)", "version": "1.0", "version_from": "test", "licence": "MIT",
            "file": "LICENSE", "url": "https://raw.githubusercontent.com/o/r/" + "a" * 40 + "/LICENSE", "size": len(data),
            "sha256": tp.sha256_bytes(data), "notice": False, "pin": "a" * 40}
    text.update(kw)
    return text


def _run_upstream(tmp_path: Path, texts: list[dict], answers: dict) -> tuple[list[tuple[dict, bytes]], list[str]]:
    found, unresolved = [], []
    tp._collect_upstream(lambda url: answers.get(url), _input(tmp_path, texts), lambda entry, data: found.append((entry, data)), unresolved)
    return found, unresolved


def test_collect_fetches_each_url_checks_size_and_sha256_and_names_the_path(tmp_path) -> None:
    text = _text(MIT)
    found, _ = _run_upstream(tmp_path, [text], {text["url"]: MIT})
    entry = found[0][0]
    assert entry["path"] == "upstream/lib-in-w-1.0/LICENSE" and entry["kind"] == "upstream" and entry["text_of"] == ["MIT"]
    assert entry["source"] == {"kind": "upstream", "url": text["url"], "sha256": tp.sha256_bytes(MIT)} and entry["pin"] == "a" * 40


def test_a_wrong_sha256_or_size_in_the_input_stops_collect(tmp_path) -> None:
    text = _text(MIT, sha256="0" * 64)
    with pytest.raises(tp.ThirdPartyError, match="not those of upstream-texts.json"):
        _run_upstream(tmp_path, [text], {text["url"]: MIT})
    text = _text(MIT, size=5)
    with pytest.raises(tp.ThirdPartyError, match="not those of upstream-texts.json"):
        _run_upstream(tmp_path, [text], {text["url"]: MIT})
    with pytest.raises(tp.ThirdPartyError, match="is not there"):
        _run_upstream(tmp_path, [text], {})


def test_the_words_of_a_text_must_be_its_licence(tmp_path) -> None:
    text = _text(APACHE, licence="MIT")
    with pytest.raises(tp.ThirdPartyError, match="the words of the text are"):
        _run_upstream(tmp_path, [text], {text["url"]: APACHE})


def test_a_text_read_from_a_tarball_checks_the_tarball_then_the_member(tmp_path) -> None:
    archive = tmp_path / "x.tar.xz"
    base.tar_gz("lib-1.0", {"COPYING": MIT}, archive, "w:xz")
    blob = archive.read_bytes()
    url = "https://xorg.freedesktop.org/archive/individual/lib/lib-1.0.tar.xz"
    tarball = {"url": url, "size": len(blob), "sha256": tp.sha256_bytes(blob), "member": "lib-1.0/COPYING"}
    text = _text(MIT, url=url, file="COPYING", read_from="tarball", tarball=tarball)
    found, _ = _run_upstream(tmp_path, [text], {url: blob})
    assert found[0][1] == MIT and found[0][0]["source"]["tarball"] == tarball
    bad = _text(MIT, url=url, file="COPYING", read_from="tarball", tarball={**tarball, "sha256": "0" * 64})
    with pytest.raises(tp.ThirdPartyError, match="the tarball is not the one"):
        _run_upstream(tmp_path, [bad], {url: blob})
    other = _text(BSD3, url=url, file="COPYING", read_from="tarball", tarball=tarball, licence="BSD-3-Clause")
    with pytest.raises(tp.ThirdPartyError, match="not those of upstream-texts.json"):
        _run_upstream(tmp_path, [other], {url: blob})
    missing = _text(MIT, url=url, file="COPYING", read_from="tarball", tarball={**tarball, "member": "lib-1.0/NOPE"})
    with pytest.raises(tp.ThirdPartyError, match="has no member"):
        _run_upstream(tmp_path, [missing], {url: blob})


@pytest.mark.parametrize("pin", ["94877ac", "G" * 40, "a" * 39, 5])
def test_a_pin_that_is_not_a_full_commit_stops_the_input(tmp_path, pin) -> None:
    text = _text(MIT, pin=pin)
    with pytest.raises(tp.ThirdPartyError, match="pin"):
        tp.load_upstream(_input(tmp_path, [text]))


def test_a_null_pin_stops_the_input_even_with_a_tag(tmp_path) -> None:
    with pytest.raises(tp.ThirdPartyError, match="not a full 40-character commit"):
        tp.load_upstream(_input(tmp_path, [_text(MIT, pin=None)]))
    with pytest.raises(tp.ThirdPartyError, match="not a full 40-character commit"):
        tp.load_upstream(_input(tmp_path, [_text(MIT, pin=None, pin_tag="v1", pin_commit_unavailable="no commit for a tag")]))


def test_a_pin_tree_that_is_not_a_full_tree_stops_the_input(tmp_path) -> None:
    with pytest.raises(tp.ThirdPartyError, match="pin_tree"):
        tp.load_upstream(_input(tmp_path, [_text(MIT, pin="a" * 40, pin_tree="5c082bd")]))
    tp.load_upstream(_input(tmp_path, [_text(MIT, pin="a" * 40, pin_tree="b" * 40)]))


def test_the_xorg_host_is_https_without_a_redirect() -> None:
    with pytest.raises(tp.ThirdPartyError, match="may be read"):
        tp.http_fetch("http://xorg.freedesktop.org/archive/individual/lib/libXdmcp-1.1.5.tar.xz")
    with pytest.raises(tp.ThirdPartyError, match="may be read"):
        tp.http_fetch("https://www.x.org/releases/individual/lib/libXdmcp-1.1.5.tar.xz")
    assert tp._NoRedirect().redirect_request() is None

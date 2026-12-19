"""Step E5c: which crates are built for aarch64-apple-darwin (proof folders), the texts of the objc2 group and hf-hub
0.4.1, the MPL crates in deps.json, and the esaxx upstream and its licence comment blocks (third_party.py).

Fixtures only: fake crate archives, fake cargo outputs, a dict for a network. The committed ``third-party/`` folder is
checked as it is.

    python -m pytest runtime-image/tests/test_mac_third_party_e5c.py
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import test_mac_third_party as base
from test_mac_third_party import (APACHE, MAC, MIT, cover_of, edit_index, sha256, world)  # noqa: F401

tp = base.tp


def crate_archive(name: str, version: str, files: dict, expression: str, *, vcs: dict | None = None,
                  repository: str = "https://github.com/owner/repo", extra_manifest: str = "") -> bytes:
    """base.crate_archive with extra lines in the [package] table of Cargo.toml (authors, for one)."""
    import io
    import tarfile
    manifest = f'[package]\nname = "{name}"\nversion = "{version}"\nlicense = "{expression}"\nrepository = "{repository}"\n{extra_manifest}'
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


FILE = "venv/lib/python3.12/site-packages/mod/mod.so"
KEY = "mod-1.0.0"

SPDX = (b"MIT License\n\nCopyright (c) <year> <copyright holders>\n\nPermission is hereby granted, free of charge, to any "
        b"person obtaining a copy of this software and associated documentation files (the \"Software\"), to deal in the "
        b"Software without restriction.\n\nThe above copyright notice and this permission notice shall be included in all "
        b"copies or substantial portions of the Software.\n")
OVERVIEW = (b"# License\n\nThe licensing is complicated.\n\nFurthermore, the crates are (usually automatically) derived from "
            b"Apple SDKs,\n\n## Apple SDKs\n\nThese crates are derived from Apple SDKs shipped with Xcode.\n")
COMMIT = "a" * 40


# -- proof folders -----------------------------------------------------------------------------------------------------

def _tree(listed) -> bytes:
    return "".join(f"{name} v{version}\n" for name, version in listed).encode() + b"mod v1.0.0 (<sdist>)\n"


OTHER = "{c} v{v}\n└── other v1.0.0 (<sdist>/other)\n"  # a why-file whose paths do not reach the module's crate
BUILD = ("{c} v{v}\n└── {c} feature \"default\"\n    [build-dependencies]\n    └── tool v1.0.0 (<sdist>/tool)\n"
         "        └── mod v1.0.0 (<sdist>)\n")
DEV = ("{c} v{v}\n└── {c} feature \"default\"\n    [dev-dependencies]\n    └── tool v1.0.0 (<sdist>/tool)\n"
       "        └── mod v1.0.0 (<sdist>)\n")
NORMAL = "{c} v{v}\n└── tool v1.0.0 (<sdist>/tool)\n    └── mod v1.0.0 (<sdist>)\n"


def make_proofs(tmp: Path, crates, *, aarch64=(), control=(), all_features=(), why=None, name: str = "proofs",
                lock=None, pruned: dict | None = None, feature_names: dict | None = None,
                why_texts: dict | None = None) -> Path:
    """A proof folder with one module ``mod`` 1.0.0: the three trees, a why-file for each listed crate that the aarch64
    tree does not list, proofs.json."""
    folder = tmp / name
    (folder / KEY).mkdir(parents=True)
    files = {"tree-aarch64-apple-darwin.txt": _tree(aarch64), "tree-all.txt": _tree(control),
             "tree-all-features.txt": _tree(all_features)}
    whys = {}
    for crate, version in crates:
        if (crate, version) in aarch64:
            continue
        template = (why_texts or {}).get((crate, version), OTHER)
        text = template.format(c=crate, v=version) if why is None or (crate, version) in why else "nothing to print\n"
        files[f"why-{crate}-{version}.txt"] = text.encode()
        whys[f"{crate} {version}"] = {"file": f"why-{crate}-{version}.txt",
                                      "command": tp.proof_commands([], crate, version)["why"], "lists_crate": True}
    if pruned:
        files["lock-pruned.txt"] = b"# removed entries\n"
    for file, data in files.items():
        (folder / KEY / file).write_bytes(data)
    lock_versions = {crate: [version] for crate, version in crates} if lock is None else lock
    module = {
        "dist": "mod", "version": "1.0.0",
        "sdist": {"filename": "mod-1.0.0.tar.gz", "url": "https://files.pythonhosted.org/packages/x/mod-1.0.0.tar.gz",
                  "sha256": "1" * 64, "pypi_json": "https://pypi.org/pypi/mod/1.0.0/json"},
        "cargo_lock": {"path_in_sdist": "mod-1.0.0/Cargo.lock", "sha256": "2" * 64, "pruned": pruned, "used_sha256": "3" * 64},
        "manifest_dir": ".", "features": [], "no_default_features": False,
        "features_from": [{"kind": "pyproject.toml", "key": "[tool.maturin] features"}],
        "cargo_version": "cargo 1.100.1 (test)", "cargo_config": None, "cwd": "<sdist>/.",
        "commands": {file: tp.proof_commands([], "x", "1")[role] for role, file in tp.TREE_FILES.items()},
        "why": whys, "files": sorted(files), "lock_versions": lock_versions, "path_note": "<sdist> replaces the unpack folder",
    }
    if feature_names:
        module["feature_names"] = feature_names
    (folder / "proofs.json").write_text(json.dumps({"crates": [list(c) for c in crates], "modules": {KEY: module}}))
    return folder


def collect_with(world: dict, monkeypatch, crates, proofs: Path, name: str = "out"):
    base.tree_of(world, monkeypatch, crates)
    out = world["tmp"] / name
    out.mkdir()
    entries, unresolved = tp.collect(world["runtime"], out, world["net"], deps=world["deps"], swaps_dir=world["swaps"],
                                     gcc_dir=world["gcc"], proofs=proofs)
    return out, entries, unresolved


def ghost(world: dict, name: str = "ghost", version: str = "1.0.0") -> tuple[str, str]:
    world["net"].add_crate(name, version, crate_archive(name, version, {}, "MIT OR Apache-2.0"))
    return name, version


def problems_with(world, out, text: str) -> list[str]:
    return [p for p in tp.check(out) + cover_of(world, out) if text in p]


@pytest.fixture
def not_built(world, monkeypatch):
    """ghost 1.0.0: no text anywhere, in tree-all only (a target reason); beta 2.0.0 has a text and is built."""
    crates = [ghost(world), ("beta", "2.0.0")]
    proofs = make_proofs(world["tmp"], crates, aarch64=[("beta", "2.0.0")], control=[("ghost", "1.0.0"), ("beta", "2.0.0")],
                         all_features=[("ghost", "1.0.0"), ("beta", "2.0.0")])
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    assert unresolved == []
    return out


# -- rule A: built or not ----------------------------------------------------------------------------------------------

def test_a_crate_that_is_not_built_needs_no_text_and_the_proof_files_are_in_the_index(world, not_built) -> None:
    out = not_built
    assert tp.check(out) == [] and cover_of(world, out) == []
    entries = json.loads((out / "index.json").read_text())
    entry = next(e for e in entries if e["component"] == "ghost")
    assert entry["kind"] == "not-built" and entry["built"] is False and not entry["text_of"]
    item = entry["built_proof"][0]
    assert item["reason"] == "target" and item["listed"] is False and item["control_listed"] is True
    assert set(item["files"]) == {"aarch64", "control", "all_features", "why"}
    named = {e["path"]: e["sha256"] for e in entries if e["kind"] == "proof"}
    assert all(named[ref["path"]] == ref["sha256"] for ref in item["files"].values())
    assert item["sdist"]["sha256"] and item["cargo_lock"]["sha256"] and item["features_from"] and item["command"]
    beta = next(e for e in entries if e["component"] == "beta")
    assert beta["built"] is True and beta["built_proof"][0]["listed"] is True


def test_built_is_true_when_the_aarch64_tree_of_one_module_lists_the_crate(world, monkeypatch) -> None:
    crates = [("beta", "2.0.0")]
    proofs = make_proofs(world["tmp"], crates, aarch64=crates, control=crates, all_features=crates)
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    assert {e["built"] for e in entries if e["component"] == "beta"} == {True}
    assert cover_of(world, out) == []


def test_cover_takes_a_crate_without_a_text_only_with_built_false_and_a_proof(world, not_built) -> None:
    edit_index(not_built, lambda entries: [e.pop("built_proof") for e in entries if e["component"] == "ghost"])
    assert problems_with(world, not_built, "ghost 1.0.0")
    edit_index(not_built, lambda entries: [e.update(kind="crate") for e in entries if e["component"] == "ghost"])
    assert problems_with(world, not_built, "ghost 1.0.0")


def test_built_is_checked_against_the_aarch64_trees(world, not_built) -> None:
    edit_index(not_built, lambda entries: [e.update(built=False) for e in entries if e["component"] == "beta"])
    assert problems_with(world, not_built, "beta 2.0.0")


def test_cover_refuses_not_built_without_the_entry(world, not_built) -> None:
    edit_index(not_built, lambda entries: entries.__delitem__(next(i for i, e in enumerate(entries) if e["component"] == "ghost")))
    assert problems_with(world, not_built, "no licence text in the index")


def test_a_changed_proof_file_is_found_by_check_and_by_cover(world, not_built) -> None:
    target = not_built / f"proofs/{KEY}/tree-all.txt"
    target.write_bytes(target.read_bytes() + b"ghost v1.0.0\n")
    assert any("sha256 differs" in p for p in tp.check(not_built))
    assert any("differs from its sha256" in p for p in cover_of(world, not_built))


def test_a_missing_proof_file_is_found(world, not_built) -> None:
    (not_built / f"proofs/{KEY}/why-ghost-1.0.0.txt").unlink()
    assert any("why-ghost" in p for p in tp.check(not_built))
    assert any("why-ghost" in p for p in cover_of(world, not_built))


def test_listed_is_checked_against_the_tree_file_not_trusted(world, not_built) -> None:
    def lie(entries):
        for e in entries:
            if e["component"] == "ghost":
                e["built_proof"][0]["listed"] = True
    edit_index(not_built, lie)
    assert problems_with(world, not_built, "listed is True")


def test_a_not_built_crate_listed_by_the_aarch64_tree_is_refused(world, not_built) -> None:
    target = not_built / f"proofs/{KEY}/tree-aarch64-apple-darwin.txt"
    target.write_bytes(target.read_bytes() + b"ghost v1.0.0\n")
    new = tp.sha256_bytes(target.read_bytes())

    def follow(entries):
        for e in entries:
            if e["kind"] == "proof" and e["path"] == f"proofs/{KEY}/tree-aarch64-apple-darwin.txt":
                e["sha256"] = new
            for item in e.get("built_proof", []):
                for ref in item["files"].values():
                    if ref["path"].endswith("tree-aarch64-apple-darwin.txt"):
                        ref["sha256"] = new
            if e["path"].endswith("tree-aarch64-apple-darwin.txt"):
                e["sha256"] = new
    edit_index(not_built, follow)
    assert problems_with(world, not_built, "ghost 1.0.0")


@pytest.mark.parametrize("reason", [None, "because", "feature"])
def test_a_missing_or_wrong_reason_is_found(world, not_built, reason) -> None:
    def change(entries):
        for e in entries:
            if e["component"] == "ghost":
                e["built_proof"][0]["reason"] = reason
    edit_index(not_built, change)
    assert problems_with(world, not_built, "reason")


def test_the_reasons_are_target_feature_and_other_workspace_member(world, monkeypatch) -> None:
    crates = [ghost(world, "t"), ghost(world, "f"), ghost(world, "o"), ("beta", "2.0.0")]
    proofs = make_proofs(world["tmp"], crates, aarch64=[("beta", "2.0.0")], control=[("t", "1.0.0")], all_features=[("t", "1.0.0"), ("f", "1.0.0")],
                         feature_names={"f 1.0.0": "extra"})
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    reasons = {e["component"]: e["built_proof"][0]["reason"] for e in entries if e["kind"] == "not-built"}
    assert reasons == {"t": "target", "f": "feature", "o": "other workspace member"}
    assert next(e for e in entries if e["component"] == "f")["built_proof"][0]["feature"] == "extra"
    assert cover_of(world, out) == []


def test_a_reason_of_feature_needs_the_feature_name(world, monkeypatch) -> None:
    crates = [ghost(world, "f")]
    proofs = make_proofs(world["tmp"], crates, all_features=[("f", "1.0.0")])
    with pytest.raises(tp.ThirdPartyError, match="feature's name"):
        collect_with(world, monkeypatch, crates, proofs)


def test_the_why_file_must_name_the_crate(world, monkeypatch) -> None:
    crates = [ghost(world, "w")]
    proofs = make_proofs(world["tmp"], crates, why=[])
    with pytest.raises(tp.ThirdPartyError, match="unexplained"):
        collect_with(world, monkeypatch, crates, proofs)


def test_cover_fails_when_the_why_file_does_not_name_the_crate(world, not_built) -> None:
    (not_built / f"proofs/{KEY}/why-ghost-1.0.0.txt").write_bytes(b"nothing to print\n")
    digest = tp.sha256_bytes(b"nothing to print\n")

    def follow(entries):
        for e in entries:
            if e["path"].endswith("why-ghost-1.0.0.txt"):
                e["sha256"] = digest
            for item in e.get("built_proof", []):
                if "why" in item["files"]:
                    item["files"]["why"]["sha256"] = digest
    edit_index(not_built, follow)
    assert problems_with(world, not_built, "does not name ghost 1.0.0")


def test_a_lock_version_that_is_not_the_index_version_stops_collect(world, monkeypatch) -> None:
    crates = [ghost(world, "l")]
    proofs = make_proofs(world["tmp"], crates, lock={"l": ["9.9.9"]}, control=[("l", "1.0.0")])
    with pytest.raises(tp.ThirdPartyError, match="Cargo.lock has"):
        collect_with(world, monkeypatch, crates, proofs)


def test_cover_fails_for_a_lock_version_that_is_not_the_index_version(world, not_built) -> None:
    def change(entries):
        for e in entries:
            if e["component"] == "ghost":
                e["built_proof"][0]["lock_version"] = "9.9.9"
    edit_index(not_built, change)
    assert problems_with(world, not_built, "Cargo.lock version")


def test_a_crate_of_the_tree_that_the_proof_does_not_name_gets_no_exemption(world, monkeypatch) -> None:
    crates = [ghost(world, "x"), ghost(world, "y")]
    proofs = make_proofs(world["tmp"], [crates[0]], control=[crates[0]])
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    assert any(line.startswith("y 1.0.0") for line in unresolved)
    assert any("y 1.0.0" in p and "no licence text" in p for p in cover_of(world, out))


def test_a_pruned_lock_needs_its_list_and_no_added_or_changed_entry(world, monkeypatch) -> None:
    crates = [ghost(world, "k")]
    pruned = {"sdist_lock_sha256": "4" * 64, "removed": 3, "added_or_changed": 0, "file": "lock-pruned.txt"}
    proofs = make_proofs(world["tmp"], crates, control=crates, pruned=pruned)
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    item = next(e for e in entries if e["component"] == "k")["built_proof"][0]
    assert item["files"]["lock_pruned"]["path"].endswith("lock-pruned.txt") and item["cargo_lock"]["pruned"]["removed"] == 3
    assert cover_of(world, out) == []

    def change(items):
        for e in items:
            if e["component"] == "k":
                e["built_proof"][0]["cargo_lock"]["pruned"]["added_or_changed"] = 1
    edit_index(out, change)
    assert problems_with(world, out, "pruned Cargo.lock")


def test_every_module_that_lists_the_crate_needs_an_item(world, not_built) -> None:
    def change(entries):
        for e in entries:
            if e["component"] == "ghost":
                e["built_proof"][0]["dist"] = "other"
    edit_index(not_built, change)
    assert problems_with(world, not_built, "built_proof has the modules")


# -- rule B: objc2 and hf-hub ----------------------------------------------------------------------------------------------

def objc2_world(world, monkeypatch, *, name="objc2", version="0.6.4", files=None, authors='authors = ["Mads Marquart <mads@example.invalid>"]\n'):
    monkeypatch.setattr(tp, "OVERVIEW_SHA256", sha256(OVERVIEW))
    monkeypatch.setattr(tp, "OVERVIEW_BYTES", len(OVERVIEW))
    archive = crate_archive(name, version, files or {}, "MIT", vcs={"git": {"sha1": COMMIT}, "path_in_vcs": f"crates/{name}"},
                            repository=tp.OBJC2_REPOSITORY, extra_manifest=authors)
    world["net"].add_crate(name, version, archive)
    world["net"].answers[tp.raw_url(tp.OBJC2_REPOSITORY, COMMIT, "LICENSE.md")] = OVERVIEW
    world["net"].answers[tp.SPDX_MIT_URL] = SPDX
    return [(name, version)]


def collect_objc2(world, monkeypatch, **kwargs):
    crates = objc2_world(world, monkeypatch, **kwargs)
    proofs = make_proofs(world["tmp"], crates, aarch64=crates, control=crates, all_features=crates)
    return collect_with(world, monkeypatch, crates, proofs)


def test_an_objc2_crate_gets_the_spdx_mit_text_and_the_overview_with_no_invented_copyright(world, monkeypatch) -> None:
    out, entries, unresolved = collect_objc2(world, monkeypatch)
    assert unresolved == [] and tp.check(out) == [] and cover_of(world, out) == []
    mit = next(e for e in entries if e.get("role") == "licence-text")
    text = (out / mit["path"]).read_bytes()
    assert text.endswith(SPDX) and text.startswith(b"No copyright line in objc2 0.6.4")
    assert b"Copyright (c) <year> <copyright holders>" in text and b"mads@" not in text and b"Mads Marquart" in text
    assert mit["chosen"] == "MIT" and mit["copyright"] == "no copyright line in the crate" and mit["authors"] == ["Mads Marquart"]
    assert mit["text_source"]["statement"] == f"LICENSE.md at {COMMIT} + SPDX MIT"
    assert mit["text_source"]["spdx"]["tag"] == tp.SPDX_TAG and mit["text_source"]["spdx"]["sha256"] == sha256(SPDX)
    assert mit["apple_sdk_caveat"] == tp.APPLE_SDK_CAVEAT
    assert mit["caveat_note"] == "the overview's caveat names no crate, so it is taken to cover this crate too."
    assert "hand-written" not in json.dumps(entries)
    overview = next(e for e in entries if e.get("role") == "overview")
    assert (out / overview["path"]).read_bytes() == OVERVIEW and overview["sha256"] == sha256(OVERVIEW)


def test_a_copyright_line_found_in_the_crate_fills_the_text_and_is_recorded(world, monkeypatch) -> None:
    out, entries, unresolved = collect_objc2(world, monkeypatch, files={"README.md": b"Copyright (c) 2021 Someone Real\n"})
    mit = next(e for e in entries if e.get("role") == "licence-text")
    assert mit["copyright"] == "Copyright (c) 2021 Someone Real"
    assert b"Copyright (c) 2021 Someone Real" in (out / mit["path"]).read_bytes() and mit["copyright_search"]["found"]
    assert cover_of(world, out) == []


def test_two_different_copyright_lines_are_left_to_a_person(world, monkeypatch) -> None:
    with pytest.raises(tp.ThirdPartyError, match="decide by hand"):
        collect_objc2(world, monkeypatch, files={"README.md": b"Copyright (c) 2021 A\n", "NOTES.md": b"Copyright (c) 2022 B\n"})


def test_an_invented_copyright_line_is_found_by_cover(world, monkeypatch) -> None:
    out, entries, unresolved = collect_objc2(world, monkeypatch)
    mit = next(e for e in entries if e.get("role") == "licence-text")
    (out / mit["path"]).write_bytes(SPDX.replace(b"<year> <copyright holders>", b"2020 Invented Person"))
    digest = sha256((out / mit["path"]).read_bytes())

    def change(items):
        for e in items:
            if e["path"] == mit["path"]:
                e["sha256"] = digest
                if e.get("role") == "licence-text":
                    e["copyright"] = "Copyright (c) 2020 Invented Person"
    edit_index(out, change)
    assert problems_with(world, out, "copyright line")


def test_a_missing_or_wrong_objc2_overview_is_found(world, monkeypatch) -> None:
    out, entries, unresolved = collect_objc2(world, monkeypatch)
    edit_index(out, lambda items: [i.update(role="other") for i in items if i.get("role") == "overview"])
    assert problems_with(world, out, "overview")


def test_the_overview_must_be_the_one_compliance_read(world, monkeypatch) -> None:
    objc2_world(world, monkeypatch)
    world["net"].answers[tp.raw_url(tp.OBJC2_REPOSITORY, COMMIT, "LICENSE.md")] = OVERVIEW + b"changed\n"
    crates = [("objc2", "0.6.4")]
    proofs = make_proofs(world["tmp"], crates, aarch64=crates, control=crates, all_features=crates)
    with pytest.raises(tp.ThirdPartyError, match="overview"):
        collect_with(world, monkeypatch, crates, proofs)


@pytest.mark.parametrize("key, value", [("caveat_note", "hand-written"), ("apple_sdk_caveat", {}), ("chosen", "Zlib"), ("authors", None)])
def test_cover_checks_the_objc2_record(world, monkeypatch, key, value) -> None:
    out, entries, unresolved = collect_objc2(world, monkeypatch)
    edit_index(out, lambda items: [i.update({key: value}) for i in items if i.get("role") == "licence-text"])
    assert problems_with(world, out, "objc2 0.6.4")


def test_an_objc2_crate_that_is_not_built_needs_no_text(world, monkeypatch) -> None:
    crates = objc2_world(world, monkeypatch)
    proofs = make_proofs(world["tmp"], crates, control=crates, all_features=crates)
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    assert [e["kind"] for e in entries if e["component"] == "objc2"] == ["not-built"] and cover_of(world, out) == []


def hf_hub_world(world, monkeypatch, *, notice=None, differs=False):
    archive = crate_archive("hf-hub", "0.4.1", {"README.md": b"hf"}, "Apache-2.0", vcs={"git": {"sha1": "e" * 40}, "path_in_vcs": ""},
                            repository=tp.HF_HUB_REPOSITORY)
    world["net"].add_crate("hf-hub", "0.4.1", archive)
    world["net"].add_crate("hf-hub", "0.4.3", crate_archive("hf-hub", "0.4.3", {"LICENSE": APACHE}, "Apache-2.0", repository=tp.HF_HUB_REPOSITORY))
    world["net"].answers[tp.raw_url(tp.HF_HUB_REPOSITORY, tp.HF_HUB_TEXT_COMMIT, "LICENSE")] = APACHE + (b"x" if differs else b"")
    if notice:
        world["net"].answers[tp.raw_url(tp.HF_HUB_REPOSITORY, "e" * 40, notice)] = b"notice text\n"
    crates = [("hf-hub", "0.4.1")]
    proofs = make_proofs(world["tmp"], crates, aarch64=crates, control=crates, all_features=crates)
    return collect_with(world, monkeypatch, crates, proofs)


def test_hf_hub_0_4_1_takes_the_apache_text_of_0_4_3_and_records_the_notice_check_with_its_404s(world, monkeypatch) -> None:
    out, entries, unresolved = hf_hub_world(world, monkeypatch)
    assert unresolved == [] and tp.check(out) == [] and cover_of(world, out) == []
    entry = next(e for e in entries if e["component"] == "hf-hub")
    assert (out / entry["path"]).read_bytes() == APACHE and entry["text_of"] == ["Apache-2.0"]
    assert entry["text_source"]["crate"] == "hf-hub 0.4.3" and entry["text_source"]["identical_at"]["commit"] == tp.HF_HUB_TEXT_COMMIT
    check = entry["notice_check"]
    assert check["archive"] == {"names": ["NOTICE", "NOTICE.md", "NOTICE.txt"], "found": []}
    assert [(c["name"], c["status"]) for c in check["repository"]["checked"]] == [("NOTICE", 404), ("NOTICE.md", 404), ("NOTICE.txt", 404)]
    assert check["repository"]["commit"] == "e" * 40


def test_hf_hub_0_4_1_text_must_equal_the_repository_text(world, monkeypatch) -> None:
    with pytest.raises(tp.ThirdPartyError, match="differs"):
        hf_hub_world(world, monkeypatch, differs=True)


def test_a_notice_in_the_repository_ships(world, monkeypatch) -> None:
    out, entries, unresolved = hf_hub_world(world, monkeypatch, notice="NOTICE.md")
    shipped = [e for e in entries if e.get("role") == "notice"]
    assert [e["path"].rsplit("/", 1)[-1] for e in shipped] == ["NOTICE.md"] and (out / shipped[0]["path"]).read_bytes() == b"notice text\n"
    assert cover_of(world, out) == []
    edit_index(out, lambda items: [i.__setitem__("role", "x") for i in items if i.get("role") == "notice"])
    assert problems_with(world, out, "must ship") or problems_with(world, out, "does not ship")


def test_cover_fails_when_the_hf_hub_notice_check_is_skipped(world, monkeypatch) -> None:
    out, entries, unresolved = hf_hub_world(world, monkeypatch)
    edit_index(out, lambda items: [i.pop("notice_check", None) for i in items])
    assert problems_with(world, out, "NOTICE check")

    out2 = world["tmp"] / "out-b"
    out2.mkdir()
    # a check that names only one file is not the check
    entries2, _ = tp.collect(world["runtime"], out2, world["net"], deps=world["deps"], swaps_dir=world["swaps"], gcc_dir=world["gcc"],
                             proofs=world["tmp"] / "proofs")
    edit_index(out2, lambda items: [i["notice_check"]["repository"].update(checked=i["notice_check"]["repository"]["checked"][:1])
                                    for i in items if "notice_check" in i])
    assert problems_with(world, out2, "NOTICE check")


# -- rule C: the MPL crates in deps.json ---------------------------------------------------------------------------------------

def test_deps_json_holds_option_ext_like_colored_and_not_smartstring() -> None:
    deps = json.loads((MAC / "deps.json").read_text())["sources"]
    pin = deps["option_ext_crate"]
    assert pin["file"] == pin["asset"] == "option-ext-0.2.0.crate" and pin["version"] == "0.2.0"
    assert pin["url"] == "https://static.crates.io/crates/option-ext/option-ext-0.2.0.crate"
    assert set(pin) == set(deps["colored_crate"]) and len(pin["sha256"]) == 64
    assert "smartstring_crate" not in deps


def test_the_option_ext_pin_is_the_cksum_in_the_committed_index() -> None:
    entries = json.loads((MAC / "third-party/index.json").read_text())
    pin = json.loads((MAC / "deps.json").read_text())["sources"]["option_ext_crate"]
    option_ext = [e for e in entries if e["component"] == "option-ext" and e["kind"] == "crate"]
    assert option_ext and {e["source"]["sha256"] for e in option_ext} == {pin["sha256"]} and option_ext[0]["built"] is True


# -- rule D: esaxx ------------------------------------------------------------------------------------------------------------

PERMISSION = (b" * Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated\n"
              b" * documentation files (the \"Software\"), to deal in the Software without restriction.\n"
              b" * The above copyright notice and this permission notice shall be included in all copies.\n")
BLOCK_A = b"/*\n * esa.hxx\n * Copyright (c) 2010 Daisuke Okanohara All Rights Reserved.\n" + PERMISSION + b" */\n"
BLOCK_B = b"/*\n * sais.hxx\n * Copyright (c) 2008-2009 Yuta Mori All Rights Reserved.\n" + PERMISSION + b" */\n"
COMMENTED = b"".join(b"//" + line for line in PERMISSION.splitlines(True))
CPP_BLOCK = b"// /*\n//  * Copyright (c) 2008-2009 Yuta Mori All Rights Reserved.\n" + COMMENTED + b"//  */\n"
CPP = b"// \n" + CPP_BLOCK + b"int x;\n"


def esaxx_world(world, monkeypatch, files=None):
    readme = b"This code is taken from ![sentencepiece](https://github.com/google/sentencepiece) \nand more\n"
    members = {"LICENSE": APACHE, "README.md": readme, "src/esa.hxx": BLOCK_A + b"int a;\n", "src/sais.hxx": BLOCK_B + b"int b;\n",
               "src/esaxx.cpp": CPP}
    members.update(files or {})
    world["net"].add_crate("esaxx-rs", "0.1.10", crate_archive("esaxx-rs", "0.1.10", members, "Apache-2.0"))
    return base.run_collect(world, monkeypatch, crates=[("esaxx-rs", "0.1.10")])


def test_esaxx_origin_carries_compliances_sentence_verbatim(world, monkeypatch) -> None:
    out, entries, unresolved = esaxx_world(world, monkeypatch)
    sentence = ("esaxx by Daisuke Okanohara, with sais by Yuta Mori, vendored in esaxx-rs 0.1.10; the crate says it comes from "
                "sentencepiece and gives no version.")
    esaxx = [e for e in entries if e["component"] == "esaxx-rs"]
    assert unresolved == [] and esaxx and all(e["origin"]["statement"] == sentence for e in esaxx)
    assert tp.ESAXX_STATEMENT == sentence


def test_the_esaxx_licence_blocks_are_shipped_byte_for_byte_each_as_its_own_file(world, monkeypatch) -> None:
    out, entries, unresolved = esaxx_world(world, monkeypatch)
    blocks = {e["source"]["member"].split("/", 1)[1]: e for e in entries if e.get("role") == "embedded-notice"}
    assert set(blocks) == {"src/esa.hxx", "src/esaxx.cpp", "src/sais.hxx"}
    assert (out / blocks["src/esa.hxx"]["path"]).read_bytes() == BLOCK_A
    assert (out / blocks["src/sais.hxx"]["path"]).read_bytes() == BLOCK_B
    assert (out / blocks["src/esaxx.cpp"]["path"]).read_bytes() == CPP_BLOCK
    assert blocks["src/esaxx.cpp"]["source"]["lines"] == [2, 2 + CPP_BLOCK.count(b"\n") - 1]
    assert all(b["text_of"] == ["MIT"] for b in blocks.values())
    assert tp.check(out) == []


def test_cover_fails_when_the_esaxx_statement_is_changed(world, monkeypatch) -> None:
    out, entries, unresolved = esaxx_world(world, monkeypatch)
    edit_index(out, lambda items: [i["origin"].update(statement="changed") for i in items if "origin" in i])
    assert problems_with(world, out, "origin.statement")


def test_cover_fails_when_the_licence_block_of_an_esaxx_file_is_missing(world, monkeypatch) -> None:
    out, entries, unresolved = esaxx_world(world, monkeypatch)
    assert cover_of(world, out) == []
    edit_index(out, lambda items: items.__setitem__(slice(None), [i for i in items if not (
        i.get("role") == "embedded-notice" and i["source"]["member"].endswith("src/sais.hxx"))]))
    assert [p for p in cover_of(world, out) if "src/sais.hxx" in p]


def test_esaxx_without_its_cpp_files_is_reported(world, monkeypatch) -> None:
    world["net"].add_crate("esaxx-rs", "0.1.10", crate_archive("esaxx-rs", "0.1.10", {
        "LICENSE": APACHE, "README.md": b"This code is taken from ![sentencepiece](https://github.com/google/sentencepiece) \n"}, "Apache-2.0"))
    out, entries, unresolved = base.run_collect(world, monkeypatch, crates=[("esaxx-rs", "0.1.10")])
    assert any("src/esa.hxx" in line for line in unresolved)


# -- the committed folder ----------------------------------------------------------------------------------------------------

COMMITTED = json.loads((MAC / "third-party/index.json").read_text())
NOT_BUILT = {("r-efi", "5.2.0"), ("r-efi", "5.3.0"), ("winapi-i686-pc-windows-gnu", "0.4.0"), ("winapi-x86_64-pc-windows-gnu", "0.4.0"),
             ("cbindgen", "0.29.2"), ("smartstring", "1.0.1")}
OBJC2 = {("objc2", "0.6.4"), ("block2", "0.6.2"), ("dispatch2", "0.3.1"), ("objc2-encode", "4.1.0"), ("objc2-core-foundation", "0.3.2"),
         ("objc2-foundation", "0.3.2"), ("objc2-io-kit", "0.3.2"), ("objc2-metal", "0.3.2"), ("objc2-open-directory", "0.3.2"),
         ("objc2-system-configuration", "0.3.2")}


def test_the_committed_folder_says_which_of_the_18_crates_are_built() -> None:
    built = {(e["component"], e["version"]): e["built"] for e in COMMITTED if "built" in e}
    assert {key for key, value in built.items() if not value} == NOT_BUILT
    assert {key for key, value in built.items() if value} == OBJC2 | {("hf-hub", "0.4.1"), ("option-ext", "0.2.0")}
    assert len(built) == 18


def test_every_committed_item_names_its_files_with_sha256_and_a_reason_when_not_listed() -> None:
    named = {e["path"]: e["sha256"] for e in COMMITTED if e["kind"] == "proof"}
    seen_modules = set()
    for entry in COMMITTED:
        for item in entry.get("built_proof", []):
            seen_modules.add(item["module"])
            assert all(named[ref["path"]] == ref["sha256"] for ref in item["files"].values())
            assert item["sdist"]["sha256"] and item["cargo_lock"]["sha256"] and item["cargo_version"].startswith("cargo ")
            assert item["lock_version"] == entry["version"]
            if not item["listed"]:
                assert item["reason"] in tp.REASONS or entry["built"] is True
    assert seen_modules == {"hf_xet-1.8.2", "safetensors-0.8.0", "kernels-0.19.1", "pydantic_core-2.50.5", "jiter-0.19.0",
                            "llguidance-1.7.6", "outlines_core-0.2.14"}


def test_the_pydantic_core_cargo_config_is_recorded_with_its_sha256() -> None:
    item = next(i for e in COMMITTED if e["component"] == "r-efi" and e["version"] == "5.2.0" for i in e["built_proof"])
    assert item["cargo_config"]["path"].endswith(".cargo/config.toml")
    assert item["cargo_config"]["sha256"] == "a811527e3f8db2c5672ccf76bf1399ce9519b8fcb12ba7f0bbd7121dbf2f78c2"


def test_kernels_pruned_lock_is_recorded_with_both_hashes_and_the_removed_list() -> None:
    items = [i for e in COMMITTED for i in e.get("built_proof", []) if i["module"] == "kernels-0.19.1"]
    assert items
    lock = items[0]["cargo_lock"]
    assert lock["sha256"].startswith("a70ab25a") and lock["used_sha256"].startswith("2ad8c593")
    assert lock["pruned"]["removed"] == 105 and lock["pruned"]["added_or_changed"] == 0
    assert (MAC / "third-party/proofs/kernels-0.19.1/lock-pruned.txt").is_file()


def test_dispatch2_is_recorded_as_it_is_in_hf_xet_and_built_through_safetensors() -> None:
    items = {i["module"]: i for e in COMMITTED if e["component"] == "dispatch2" for i in e.get("built_proof", [])}
    assert items["hf_xet-1.8.2"]["listed"] is False and items["hf_xet-1.8.2"]["control_listed"] is False
    assert items["safetensors-0.8.0"]["listed"] is True


def test_the_committed_objc2_group_has_the_overview_and_the_ruled_wording() -> None:
    overview = {e["sha256"] for e in COMMITTED if e.get("role") == "overview"}
    assert overview == {tp.OVERVIEW_SHA256}
    texts = [e for e in COMMITTED if e.get("role") == "licence-text" and (e["component"], e["version"]) in OBJC2]
    assert {(e["component"], e["version"]) for e in texts} == OBJC2
    assert all(e["caveat_note"] == tp.CAVEAT_NOTE and e["chosen"] == "MIT" and e["copyright"] == tp.NO_COPYRIGHT for e in texts)
    assert "hand-written" not in (MAC / "third-party/index.json").read_text()


def test_the_committed_hf_hub_notice_check_and_esaxx_statement() -> None:
    hub = next(e for e in COMMITTED if e["component"] == "hf-hub" and e["version"] == "0.4.1")
    assert [c["status"] for c in hub["notice_check"]["repository"]["checked"]] == [404, 404, 404]
    assert hub["notice_check"]["repository"]["commit"] == "e0718411ab036edd0d876d9e410719e4046db52f"
    esaxx = [e for e in COMMITTED if e["component"] == "esaxx-rs"]
    assert all(e["origin"]["statement"] == tp.ESAXX_STATEMENT for e in esaxx)
    members = {e["source"]["member"].split("/", 1)[1] for e in esaxx if e.get("role") == "embedded-notice"}
    assert members == {"src/esa.hxx", "src/esaxx.cpp", "src/sais.hxx"}

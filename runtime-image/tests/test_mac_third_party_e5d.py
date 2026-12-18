"""Step E5d: the review of E5b/E5c. Every proof file is tied to its module and crate, the reason is derived from what the
why-file shows, the cargo commands are the exact forms, the proof runner is in core, and a few hardening cases.

    python -m pytest runtime-image/tests/test_mac_third_party_e5d.py
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

import test_mac_third_party as base
from test_mac_third_party import MAC, cover_of, edit_index, world  # noqa: F401
from test_mac_third_party_e5c import (BUILD, DEV, KEY, NORMAL, OTHER, collect_with, crate_archive, ghost, make_proofs,
                                      problems_with)

tp = base.tp
COMMITTED = MAC / "third-party"


def _items(index: Path, component: str) -> list[dict]:
    return [e for e in json.loads((index / "index.json").read_text()) if e["component"] == component][0]["built_proof"]


# -- fix 1: a proof file belongs to its module and its crate ------------------------------------------------------------

def test_the_forged_objc2_0_6_4_not_built_entry_fails_cover(tmp_path, monkeypatch) -> None:
    """The reviewer's forge: built objc2 0.6.4 becomes a not-built entry. Its three trees are those of jiter, its why-file
    is the aarch64 tree of hf_xet (which lists objc2). check passes; cover must not."""
    folder = tmp_path / "forged"
    shutil.copytree(COMMITTED, folder)
    entries = json.loads((folder / "index.json").read_text())
    sha = {e["path"]: e["sha256"] for e in entries if e["kind"] == "proof"}
    objc2 = [e for e in entries if e["component"] == "objc2" and e["version"] == "0.6.4" and e["kind"] == "crate"]
    keep = [e for e in entries if e not in objc2]
    other = "proofs/jiter-0.19.0/"
    built = copy.deepcopy(objc2[0]["built_proof"])
    for item in built:
        own = f"proofs/{item['module']}/"
        for role, name in (("aarch64", "tree-aarch64-apple-darwin.txt"), ("control", "tree-all.txt"),
                           ("all_features", "tree-all-features.txt")):
            item["files"][role] = {"path": other + name, "sha256": sha[other + name]}
        item["files"]["why"] = {"path": own + "tree-aarch64-apple-darwin.txt", "sha256": sha[own + "tree-aarch64-apple-darwin.txt"]}
        item.update(listed=False, control_listed=False, all_features_listed=False, reason="other workspace member")
    first = built[0]["files"]["aarch64"]
    keep.append({"path": first["path"], "component": "objc2", "version": "0.6.4", "kind": "not-built", "licence": objc2[0]["licence"],
                 "sha256": first["sha256"], "inside": objc2[0]["inside"], "source": objc2[0]["source"], "text_of": [],
                 "built": False, "built_proof": built})
    for entry in objc2:
        if not any(k["path"] == entry["path"] for k in keep):
            (folder / entry["path"]).unlink()
    (folder / "index.json").write_bytes(tp.render_index(tp.sort_entries(keep)))
    assert tp.check(folder) == []
    monkeypatch.setattr(tp, "tree_crates", lambda runtime, rust_crates=None: {("objc2", "0.6.4"): {"files": objc2[0]["inside"], "origin": "registry", "ref": None}})
    problems = [p for p in tp.cover(tmp_path, folder) if "objc2 0.6.4" in p]
    assert problems, "cover accepted the forged objc2 0.6.4 entry"
    assert any("another module or crate" in p for p in problems)


def test_the_committed_objc2_0_6_4_is_clean_for_cover(tmp_path, monkeypatch) -> None:
    entries = json.loads((COMMITTED / "index.json").read_text())
    objc2 = next(e for e in entries if e["component"] == "objc2" and e["kind"] == "crate")
    monkeypatch.setattr(tp, "tree_crates", lambda runtime, rust_crates=None: {("objc2", "0.6.4"): {"files": objc2["inside"], "origin": "registry", "ref": None}})
    assert [p for p in tp.cover(tmp_path, COMMITTED) if "objc2 0.6.4" in p] == []


@pytest.fixture
def two(world, monkeypatch):
    """g1 and g2: in no tree of the module (other workspace member), beta is built."""
    crates = [ghost(world, "g1"), ghost(world, "g2"), ("beta", "2.0.0")]
    proofs = make_proofs(world["tmp"], crates, aarch64=[("beta", "2.0.0")], control=[("beta", "2.0.0")], all_features=[("beta", "2.0.0")])
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    assert unresolved == [] and cover_of(world, out) == []
    return out


def _point(out: Path, component: str, role: str, path: str, digest: str | None = None) -> None:
    def change(entries):
        for e in entries:
            if e["component"] == component:
                ref = e["built_proof"][0]["files"][role]
                ref["path"] = path
                ref["sha256"] = digest or next(x["sha256"] for x in entries if x["path"] == path)
    edit_index(out, change)


def test_a_why_file_of_another_crate_is_refused(world, two) -> None:
    _point(two, "g1", "why", f"proofs/{KEY}/why-g2-1.0.0.txt")
    assert any("another module or crate" in p for p in problems_with(world, two, "g1 1.0.0"))


@pytest.mark.parametrize("role,name", [("aarch64", "tree-all.txt"), ("control", "tree-all-features.txt"), ("all_features", "tree-aarch64-apple-darwin.txt")])
def test_a_tree_file_in_the_wrong_role_is_refused(world, two, role, name) -> None:
    _point(two, "g1", role, f"proofs/{KEY}/{name}")
    assert any("another module or crate" in p for p in problems_with(world, two, "g1 1.0.0"))


def test_a_proof_path_of_another_module_is_refused(world, two) -> None:
    def change(entries):
        proof = next(e for e in entries if e["path"] == f"proofs/{KEY}/tree-all.txt")
        copy_ = dict(proof, path="proofs/jiter-0.19.0/tree-all.txt")
        entries.append(copy_)
        entries.sort(key=lambda e: e["path"])
    edit_index(two, change)
    (two / "proofs/jiter-0.19.0").mkdir()
    shutil.copy(two / f"proofs/{KEY}/tree-all.txt", two / "proofs/jiter-0.19.0/tree-all.txt")
    _point(two, "g1", "control", "proofs/jiter-0.19.0/tree-all.txt")
    assert any("proofs/jiter-0.19.0/tree-all.txt is not" in p for p in cover_of(world, two))


# -- fix 2: the reason follows the files --------------------------------------------------------------------------------

@pytest.mark.parametrize("template,reason", [(BUILD, "build-dependency only"), (DEV, "dev-dependency only"), (OTHER, "other workspace member")])
def test_the_reason_comes_from_the_paths_of_the_why_file(world, monkeypatch, template, reason) -> None:
    crates = [ghost(world, "w"), ("beta", "2.0.0")]
    proofs = make_proofs(world["tmp"], crates, aarch64=[("beta", "2.0.0")], why_texts={("w", "1.0.0"): template})
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)
    assert next(e for e in entries if e["component"] == "w")["built_proof"][0]["reason"] == reason
    assert cover_of(world, out) == []


def test_a_path_without_a_build_or_dev_edge_explains_nothing(world, monkeypatch) -> None:
    crates = [ghost(world, "w")]
    proofs = make_proofs(world["tmp"], crates, why_texts={("w", "1.0.0"): NORMAL})
    with pytest.raises(tp.ThirdPartyError, match="unexplained"):
        collect_with(world, monkeypatch, crates, proofs)


def test_one_path_without_a_build_edge_is_not_build_only(world, monkeypatch) -> None:
    text = "w v1.0.0\n├── mid v1.0.0\n│   [build-dependencies]\n│   └── mod v1.0.0 (<sdist>)\n└── mod v1.0.0 (<sdist>) (*)\n"
    assert tp.why_paths(text, "w", "1.0.0", "<sdist>") == {frozenset({"build"}), frozenset()}
    assert tp.proof_reason(False, False, False, text, "w", "1.0.0", "<sdist>") is None


def test_the_first_line_alone_is_not_a_why_file(world) -> None:
    assert tp.why_paths("w v1.0.0\n", "w", "1.0.0", "<sdist>") == set()
    assert tp.why_paths("", "w", "1.0.0", "<sdist>") is None
    assert tp.why_paths("other v1.0.0\n", "w", "1.0.0", "<sdist>") is None


@pytest.mark.parametrize("new", ["dev-dependency only", "target", "other workspace member", None])
def test_a_changed_reason_is_found_by_cover(world, monkeypatch, new) -> None:
    crates = [ghost(world, "w"), ("beta", "2.0.0")]
    proofs = make_proofs(world["tmp"], crates, aarch64=[("beta", "2.0.0")], why_texts={("w", "1.0.0"): BUILD})
    out, entries, unresolved = collect_with(world, monkeypatch, crates, proofs)

    def change(entries):
        for e in entries:
            if e["component"] == "w":
                e["built_proof"][0]["reason"] = new
    edit_index(out, change)
    assert problems_with(world, out, "reason")


def test_the_committed_reasons_follow_the_files() -> None:
    entries = json.loads((COMMITTED / "index.json").read_text())
    reasons = {(e["component"], e["version"], i["module"]): i["reason"] for e in entries if e.get("built") is False for i in e["built_proof"] if not i["listed"]}
    assert reasons[("cbindgen", "0.29.2", "llguidance-1.7.6")] == "build-dependency only"
    assert reasons[("smartstring", "1.0.1", "llguidance-1.7.6")] == "dev-dependency only"
    assert set(reasons.values()) <= set(tp.REASONS)
    assert "other workspace member" not in {reasons[k] for k in reasons if k[0] in ("cbindgen", "smartstring")}


# -- fix 3: the commands ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("field,old,new", [
    ("command", "aarch64-apple-darwin", "x86_64-apple-darwin"),
    ("command", "-e normal", "-e all"),
    ("control_command", "--target all", "--target aarch64-apple-darwin"),
    ("control_command", " --prefix none", ""),
    ("all_features_command", "--all-features", "--features x"),
    ("why_command", "-e all", "-e normal"),
    ("why_command", "--workspace ", ""),
])
def test_a_wrong_command_is_found_by_cover(world, two, field, old, new) -> None:
    def change(entries):
        for e in entries:
            if e["component"] in ("g1", "beta"):
                for item in e["built_proof"]:
                    if item.get(field):
                        item[field] = item[field].replace(old, new)
    edit_index(two, change)
    assert [p for p in cover_of(world, two) if f"{field} is" in p]


def test_a_feature_missing_from_the_command_is_found(world, two) -> None:
    def change(entries):
        for e in entries:
            if e["component"] in ("g1", "beta"):
                for item in e["built_proof"]:
                    item["features"] = ["pyo3/extension-module"]
    edit_index(two, change)
    assert [p for p in cover_of(world, two) if "command is" in p and "--features pyo3/extension-module" in p]


def test_the_command_forms_of_rule_a4() -> None:
    forms = tp.proof_commands(["a/b", "c"], "x", "1.2.3")
    assert forms["aarch64"] == "cargo tree --locked --offline --target aarch64-apple-darwin -e normal --features a/b,c --prefix none --format {p}"
    assert forms["control"] == "cargo tree --locked --offline --target all -e normal --features a/b,c --prefix none --format {p}"
    assert forms["all_features"] == "cargo tree --locked --offline --target all -e normal --all-features --prefix none --format {p}"
    assert forms["why"] == "cargo tree --locked --offline --workspace --all-features --target all -e all -i x@1.2.3"


def test_the_command_of_a_proof_entry_in_the_index_is_the_one_of_the_item(world, two) -> None:
    def change(entries):
        for e in entries:
            if e["path"] == f"proofs/{KEY}/tree-all.txt":
                e["source"]["command"] = "cargo tree"
    edit_index(two, change)
    assert any("as the command of" in p for p in cover_of(world, two))


# -- fix 4: the runner and the record are in core -----------------------------------------------------------------------

def test_the_runner_never_builds_and_has_a_usage_line() -> None:
    text = (MAC / "crate_proofs.py").read_text()
    assert "usage:" in text and "--toolchain" in text and "CARGO_HTTP_USER_AGENT" in text
    assert not re.search(r"\"cargo\",\s*\"(build|check|install|metadata)\"", text)  # no cargo subcommand but fetch and tree
    assert '"/Users/' not in text and "/private/" not in text


def test_the_committed_record_has_no_local_path_and_is_an_entry_of_the_index() -> None:
    record = (COMMITTED / "proofs/proofs.json").read_text()
    assert "/Users/" not in record and "/private/" not in record and "<sdist>" in record
    entries = json.loads((COMMITTED / "index.json").read_text())
    assert [e["sha256"] for e in entries if e["path"] == "proofs/proofs.json"] == [tp.sha256_bytes(record.encode())]


def test_collect_from_the_committed_record_makes_the_committed_proof_entries() -> None:
    document = tp.load_proofs(COMMITTED / "proofs")
    made = {entry["path"]: entry["sha256"] for entry, _ in tp.proof_entries(document)}
    made_std = {entry["path"]: entry["sha256"] for entry, _ in tp.std_proof_entries(tp.load_rust_std(COMMITTED / "proofs"))}
    made.update(made_std)
    entries = json.loads((COMMITTED / "index.json").read_text())
    assert made == {e["path"]: e["sha256"] for e in entries if e["kind"] == "proof"}


# -- fix 5: robustness --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("git", [None, [], "abc", 3])
def test_a_git_entry_that_is_not_an_object_is_a_third_party_error(git) -> None:
    data = crate_archive("odd", "1.0.0", {}, "MIT", vcs={"git": git})
    with pytest.raises(tp.ThirdPartyError, match="git"):
        tp.read_crate(data, "odd", "1.0.0")


def test_a_git_null_stops_collect_with_a_third_party_error(world, monkeypatch) -> None:
    world["net"].add_crate("odd", "1.0.0", crate_archive("odd", "1.0.0", {}, "MIT", vcs={"git": None}))
    with pytest.raises(tp.ThirdPartyError, match="git"):
        base.run_collect(world, monkeypatch, crates=[("odd", "1.0.0")])


@pytest.mark.parametrize("url", ["https:///x/y", "https://:443/x", "https://user@/x"])
def test_a_url_without_a_host_is_a_third_party_error(tmp_path, url) -> None:
    with pytest.raises(tp.ThirdPartyError):
        tp.cached(lambda u: b"x", tmp_path / "cache")(url)
    assert not (tmp_path / "cache").exists() or not any((tmp_path / "cache").rglob("*"))


# -- fix 6: the build step and the hosts --------------------------------------------------------------------------------

def _licence_lines() -> list[str]:
    lines = (MAC / "build_mac_runtime.sh").read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith('cp -R "$HERE/third-party" "$RT/licenses"'))
    end = next(i for i, line in enumerate(lines) if 'third_party.py" copies' in line)
    return lines[start:end + 1]


def _run_licence_step(tmp: Path, here: Path, runtime: Path) -> subprocess.CompletedProcess:
    out = tmp / "out"
    out.mkdir(exist_ok=True)
    script = "set -euo pipefail\nPY=%s\nHERE=%s\nRT=%s\nOUT=%s\n%s\necho REACHED-THE-END\n" % (
        sys.executable, here, runtime, out, "\n".join(_licence_lines()))
    return subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, check=False, timeout=300)


def _here(tmp: Path) -> Path:
    here = tmp / "mac"
    here.mkdir()
    for file in MAC.glob("*.py"):
        shutil.copy(file, here / file.name)
    return here


def test_the_build_stops_when_check_fails_on_a_broken_folder(tmp_path) -> None:
    here = _here(tmp_path)
    shutil.copytree(COMMITTED, here / "third-party")
    victim = next((here / "third-party/crates").rglob("LICENSE*"))
    victim.write_bytes(victim.read_bytes() + b"changed\n")
    runtime = tmp_path / "rt"
    runtime.mkdir()
    done = _run_licence_step(tmp_path, here, runtime)
    assert done.returncode != 0 and "REACHED-THE-END" not in done.stdout
    assert "sha256 differs" in done.stdout + done.stderr
    assert "third_party.py cover" not in done.stdout + done.stderr and "third_party.py copies" not in done.stdout + done.stderr
    assert not (tmp_path / "out/licences").exists()


def test_the_build_stops_when_cover_fails(tmp_path) -> None:
    here = _here(tmp_path)
    shutil.copytree(COMMITTED, here / "third-party")
    runtime = tmp_path / "rt"
    (runtime / "venv/lib/python3.12/site-packages/mod").mkdir(parents=True)
    done = _run_licence_step(tmp_path, here, runtime)
    assert done.returncode != 0 and "REACHED-THE-END" not in done.stdout
    assert "third_party.py check: ok" in done.stdout and not (tmp_path / "out/licences").exists()


@pytest.mark.parametrize("url", ["https://static.crates.io@evil.example/x", "https://static.crates.io:8443/x",
                                 "https://user:pw@static.crates.io/x", "https://static.crates.io.evil.example/x",
                                 "ftp://static.crates.io/x"])
def test_the_hosts_are_exactly_the_three_names(url, monkeypatch) -> None:
    def no_network(*handlers):
        raise AssertionError("a connection would have been made")
    monkeypatch.setattr(tp, "build_opener", no_network)
    with pytest.raises(tp.ThirdPartyError):
        tp.http_fetch(url)


def test_a_redirect_is_not_followed(monkeypatch) -> None:
    opened = []

    class Opener:
        def open(self, request, timeout=None):
            opened.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 302, "Found", {"Location": "https://evil.example/x"}, None)

    monkeypatch.setattr(tp, "build_opener", lambda *handlers: Opener())
    monkeypatch.setattr(tp.time, "sleep", lambda seconds: None)
    with pytest.raises(tp.ThirdPartyError, match="302"):
        tp.http_fetch("https://static.crates.io/x")
    assert set(opened) == {"https://static.crates.io/x"}
    handler = tp._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/x") is None


def test_a_redirecting_fake_fetch_through_cached_keeps_nothing_from_another_host(tmp_path) -> None:
    def fetch(url):
        raise tp.ThirdPartyError(f"{url}: redirected")
    with pytest.raises(tp.ThirdPartyError):
        tp.cached(fetch, tmp_path / "cache")("https://static.crates.io/crates/x/x-1.0.0.crate")
    assert not list((tmp_path / "cache").rglob("*.crate"))

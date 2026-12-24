"""The release record of a Mac runtime built on a workstation, and the checks of a prebuilt image.

Fixtures only: fake outputs of ``sw_vers``, ``xcrun clang``, ``fdesetup`` and ``softwareupdate`` (the commands
are never run), a temporary git checkout, and a small runtime tree packed with the real ``oci_pack.py``.

    python -m pytest runtime-image/tests/test_mac_release_record.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
WORKFLOW = MAC.parents[1] / ".github" / "workflows" / "mac-runtime-release.yml"
sys.path.insert(0, str(MAC))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


records = _load("release_record")
oci_pack = _load("oci_pack")
manifests = _load("runtime_manifest")

# Command outputs as the macOS tools print them, with made-up versions.
SW_VERS = "ProductName:\t\tmacOS\nProductVersion:\t\t27.2\nBuildVersion:\t\t27C5033\n"
CLANG = (
    "Apple clang version 21.0.0 (clang-2100.0.40.1)\nTarget: arm64-apple-darwin27.2.0\nThread model: posix\n"
    "InstalledDir: /Library/Developer/CommandLineTools/usr/bin\n"
)
VAULT_ON = "FileVault is On.\n"
VAULT_OFF = "FileVault is Off.\n"
UPDATES_NONE = "Software Update Tool\n\nFinding available software\nNo new software available.\n"
UPDATES_PENDING = (
    "Software Update Tool\n\nFinding available software\nSoftware Update found the following new or updated software:\n"
    "* Label: macOS 27.3-27D100\n\tTitle: macOS 27.3, Version: 27.3, Size: 3000000KiB, Recommended: YES, Action: restart,\n"
)
HOST = {
    "macos_version": "27.2",
    "macos_build": "27C5033",
    "command_line_tools": "Apple clang version 21.0.0 (clang-2100.0.40.1)",
    "filevault": "FileVault is On.",
    "software_update": "No new software available.",
}


def fake_commands(sw_vers=SW_VERS, clang=CLANG, vault=VAULT_ON, updates=UPDATES_NONE):
    """A runner: git is the real git (a temporary checkout), the four macOS commands answer with the given output."""
    answers = {"sw_vers": sw_vers, "xcrun": clang, "fdesetup": vault, "softwareupdate": updates}

    def run(argv):
        if argv[0] == "git":
            return records.run_command(argv)
        return 0, answers[argv[0]]

    return run


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path) -> dict:
    """A git checkout with the script and the pin files committed."""
    repo = tmp_path / "src"
    mac = repo / "runtime-image" / "mac"
    mac.mkdir(parents=True)
    _git(repo, "init", "-q")
    (mac / "build_mac_runtime.sh").write_text("#!/bin/bash\necho build\n")
    (mac / "deps.json").write_text('{"pins": 1}\n')
    (mac / "requirements-lock.txt").write_text("a==1 --hash=sha256:00\n")
    (mac / "native-libraries.json").write_text('{"libraries": []}\n')
    (mac / "rust-crates.json").write_text("[]\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "fixture")
    commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    return {"repo": repo, "mac": mac, "script": mac / "build_mac_runtime.sh", "out": tmp_path / "out", "commit": commit}


def _preflight(checkout: dict, run) -> None:
    records.preflight(checkout["repo"], checkout["out"], checkout["script"], checkout["mac"], run)


# -- the build host ------------------------------------------------------------------------------

def test_the_build_host_is_read_from_the_command_output_and_holds_no_path_or_name() -> None:
    host = records.collect_build_host(fake_commands())
    assert host == HOST
    assert "InstalledDir" not in json.dumps(host)


def test_a_host_that_passes_gives_no_problem_and_pending_updates_are_recorded() -> None:
    assert records.host_problems(HOST) == []
    pending = records.collect_build_host(fake_commands(updates=UPDATES_PENDING))
    assert pending["software_update"] == "Software Update found the following new or updated software:"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"vault": VAULT_OFF}, "FileVault is not on ('FileVault is Off.')"),
        ({"vault": ""}, "FileVault is not on ('unknown')"),
        ({"updates": UPDATES_PENDING}, "system updates are pending or unreadable ('Software Update found the following new or updated software:')"),
        ({"updates": ""}, "system updates are pending or unreadable ('unknown')"),
        ({"sw_vers": ""}, "macos_version could not be read"),
        ({"clang": ""}, "command_line_tools could not be read"),
        ({"clang": "xcrun: error: invalid active developer path (/Library/Developer/CommandLineTools), missing xcrun\n"}, "command_line_tools could not be read"),
        ({"clang": "clang version 21.0.0\n"}, "command_line_tools could not be read"),
        ({"clang": "Apple clang version 21.0.0 (clang-2100.0.40.1) /private/path\n"}, "command_line_tools could not be read"),
        ({"sw_vers": "ProductVersion:\t\t27.x\nBuildVersion:\t\t27C5033\n"}, "macos_version could not be read"),
        ({"sw_vers": "ProductVersion:\t\t27.2\nBuildVersion:\t\t27C50 33/x\n"}, "macos_build could not be read"),
    ],
)
def test_a_release_build_stops_when_filevault_is_off_updates_are_pending_or_a_value_cannot_be_read(checkout, kwargs, message) -> None:
    with pytest.raises(SystemExit, match=message.replace("(", r"\(").replace(")", r"\)")) as raised:
        _preflight(checkout, fake_commands(**kwargs))
    assert not checkout["out"].exists()
    assert "/Library" not in str(raised.value) and "/private" not in str(raised.value)


# -- source and output folder ----------------------------------------------------------------------

def test_preflight_on_a_clean_checkout_records_the_commit_the_script_and_the_pins(checkout) -> None:
    _preflight(checkout, fake_commands())
    source = json.loads((checkout["out"] / "release-source.json").read_text())
    assert source == {
        "commit": checkout["commit"],
        "clean": True,
        # The SHA-256 of each fixture file's text, from hashlib on the literal.
        "build_script_sha256": hashlib.sha256(b"#!/bin/bash\necho build\n").hexdigest(),
        "pin_files": {
            "deps.json": hashlib.sha256(b'{"pins": 1}\n').hexdigest(),
            "requirements-lock.txt": hashlib.sha256(b"a==1 --hash=sha256:00\n").hexdigest(),
            "native-libraries.json": hashlib.sha256(b'{"libraries": []}\n').hexdigest(),
            "rust-crates.json": hashlib.sha256(b"[]\n").hexdigest(),
        },
    }
    assert json.loads((checkout["out"] / "build-host.json").read_text()) == HOST


@pytest.mark.parametrize("change", ["untracked", "modified", "staged"])
def test_a_tree_with_any_change_is_refused_and_nothing_is_created(checkout, change) -> None:
    if change == "untracked":
        (checkout["mac"] / "new.txt").write_text("x")
    elif change == "modified":
        (checkout["mac"] / "deps.json").write_text("{}\n")
    else:
        (checkout["mac"] / "deps.json").write_text("{}\n")
        _git(checkout["repo"], "add", "runtime-image/mac/deps.json")
    with pytest.raises(SystemExit, match="not clean"):
        _preflight(checkout, fake_commands())
    assert not checkout["out"].exists()


def test_a_folder_that_is_not_a_git_checkout_is_refused(tmp_path, checkout) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(SystemExit, match="not a git checkout"):
        records.preflight(plain, checkout["out"], checkout["script"], checkout["mac"], fake_commands())


@pytest.mark.parametrize("kind", ["folder", "file", "link"])
def test_an_output_folder_that_exists_is_refused_and_left_as_it_was(checkout, kind) -> None:
    out = checkout["out"]
    if kind == "folder":
        out.mkdir()
        (out / "leftover").write_text("x")
    elif kind == "file":
        out.write_text("x")
    else:
        out.symlink_to(checkout["repo"])
    with pytest.raises(SystemExit, match="exists; a release build starts in a fresh folder"):
        _preflight(checkout, fake_commands())
    assert not (out / "release-source.json").exists()


def test_the_preflight_command_ends_with_exit_2_and_one_line(checkout, capsys) -> None:
    checkout["out"].mkdir()
    code = records.main(["preflight", "--repo", str(checkout["repo"]), "--out", str(checkout["out"]),
                         "--script", str(checkout["script"]), "--mac-dir", str(checkout["mac"])])
    assert code == 2
    assert capsys.readouterr().err.startswith("release_record preflight: the output folder out exists")


# -- the file list ---------------------------------------------------------------------------------

SHA_ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
SHA_EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
LIST_TEXT = f"{SHA_ABC}  a.txt\n{SHA_EMPTY}  b/c.txt\nlink  l -> a.txt\n"


LICENCES_INDEX = '[{"path": "texts/GPL-2.0"}]\n'


def _runtime(root: Path) -> Path:
    (root / "b").mkdir(parents=True)
    (root / "a.txt").write_text("abc")
    (root / "b" / "c.txt").write_text("")
    (root / "l").symlink_to("a.txt")
    return root


def test_the_file_list_has_one_sorted_line_per_file_and_leaves_out_the_manifest(tmp_path) -> None:
    runtime = _runtime(tmp_path / "runtime")
    (runtime / "RUNTIME-MANIFEST.json").write_text("{}")
    assert records.file_list(runtime) == LIST_TEXT


def test_the_file_list_command_writes_the_list_and_prints_its_sha256(tmp_path, capsys) -> None:
    runtime = _runtime(tmp_path / "runtime")
    assert records.main(["file-list", str(runtime), str(tmp_path / "list")]) == 0
    assert (tmp_path / "list").read_text() == LIST_TEXT
    assert capsys.readouterr().out.strip() == hashlib.sha256(LIST_TEXT.encode()).hexdigest()


def test_a_changed_file_gives_another_list() -> None:
    changed = LIST_TEXT.replace(SHA_ABC, SHA_EMPTY)
    assert hashlib.sha256(changed.encode()).hexdigest() != hashlib.sha256(LIST_TEXT.encode()).hexdigest()


# -- the manifest ----------------------------------------------------------------------------------

SMOKE = {
    "python": "3.12.12", "vllm": "0.35.0+cpu", "vllm_metal": "0.35.0", "mlx": "0.32.5",
    "mlx_lm": "0.32.3", "torch": "2.16.0", "transformers": "5.25.1",
}


def test_the_manifest_carries_the_build_host_and_the_file_list_sha256_only_for_a_release_build() -> None:
    plain = manifests.build(SMOKE, "a==1\n", "python/bin/python3", "27.0")
    assert "build_host" not in plain and "file_list_sha256" not in plain
    release = manifests.build(SMOKE, "a==1\n", "python/bin/python3", "27.0", build_host=HOST, file_list_sha256="f" * 64)
    assert release["build_host"] == HOST
    assert release["file_list_sha256"] == "f" * 64


@pytest.mark.parametrize("given", [{"build_host": HOST}, {"file_list_sha256": "f" * 64}])
def test_the_build_host_and_the_file_list_sha256_come_together(given) -> None:
    with pytest.raises(SystemExit, match="come together"):
        manifests.build(SMOKE, "a==1\n", "python/bin/python3", "27.0", **given)


# -- a built folder, the record, the checks of a prebuilt image ------------------------------------

IMAGE = "ghcr.io/example/mac-runtime-arm64:tag-1"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
SOURCE = {
    "commit": COMMIT, "clean": True, "build_script_sha256": "1" * 64,
    "pin_files": {"deps.json": "2" * 64, "requirements-lock.txt": "3" * 64, "native-libraries.json": hashlib.sha256((MAC / "native-libraries.json").read_bytes()).hexdigest()},
}


SWAPS = json.dumps([{"library": "orjson", "action": "removed", "files": {"orjson-3.13.0.dist-info/METADATA": "a" * 64}}])
ENGINE_CHECK = {
    "ran": True, "ok": True, "started": True, "problems": [],
    "switches": {"enable_scale_out": True, "limit_mm_per_prompt": {"video": 1, "audio": 1, "image": 1}, "VLLM_METAL_MULTIMODAL_MODE": "multimodal-native"},
    "probes": [{"route": "/v1/chat/completions", "case": "video_url", "status": 400, "message": "This engine accepts text and images only.", "exact_text": True}],
    "log_limits_line": ["INFO audio and video limits are 0"],
}


@pytest.fixture
def built(tmp_path) -> dict:
    """What ``build_mac_runtime.sh --release`` leaves in the output folder, made with the real packer."""
    out = tmp_path / "build"
    runtime = _runtime(out / "stage" / "runtime")
    listing = records.file_list(runtime)
    (out / "runtime-files.sha256").write_text(listing)
    list_sha = hashlib.sha256(listing.encode()).hexdigest()
    manifest = manifests.build(SMOKE, "a==1\n", "python/bin/python3", "27.0", build_host=HOST, file_list_sha256=list_sha)
    (runtime / "RUNTIME-MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    digests = oci_pack.pack(out / "stage", out / "mac-runtime.oci.tar", IMAGE)
    (out / "digests.json").write_text(json.dumps(digests, indent=2) + "\n")
    (out / "RUNTIME-MANIFEST.json").write_text((runtime / "RUNTIME-MANIFEST.json").read_text())
    (out / "release-source.json").write_text(json.dumps(SOURCE))
    (out / "build-host.json").write_text(json.dumps(HOST))
    (out / "engine-check.json").write_text(json.dumps(ENGINE_CHECK))
    (out / "native-swaps.json").write_text(SWAPS)
    (runtime / "licenses").mkdir()
    (runtime / "licenses" / "index.json").write_text(LICENCES_INDEX)
    assert records.main(["record", str(out), "--runtime", str(out / "stage" / "runtime")]) == 0
    return {
        "out": out, "tar": out / "mac-runtime.oci.tar", "digests": digests,
        "record": json.loads((out / "release-record.json").read_text()), "list_sha": list_sha,
        "tar_sha": hashlib.sha256((out / "mac-runtime.oci.tar").read_bytes()).hexdigest(),
    }


def test_the_release_record_holds_every_field_from_the_builds_own_output(built) -> None:
    record = built["record"]
    assert sorted(record) == [
        "build_host", "build_script_sha256", "clean", "commit", "crate_sources", "digests", "engine_check", "file_list_sha256",
        "inventory_scope", "licences_index_sha256", "native_swaps_sha256", "pin_files", "reproduced", "runtime_manifest_sha256", "schema_version", "tar_sha256", "unscanned_native",
    ]
    assert record["commit"] == COMMIT and record["clean"] is True
    assert record["build_script_sha256"] == "1" * 64
    assert record["pin_files"] == SOURCE["pin_files"]
    assert record["build_host"] == HOST
    assert record["tar_sha256"] == built["tar_sha"]
    assert record["digests"] == built["digests"]
    assert record["file_list_sha256"] == built["list_sha"] == hashlib.sha256(LIST_TEXT.encode()).hexdigest()
    assert record["runtime_manifest_sha256"] == hashlib.sha256((built["out"] / "RUNTIME-MANIFEST.json").read_bytes()).hexdigest()
    assert record["reproduced"] == "not done"
    assert record["native_swaps_sha256"] == hashlib.sha256(SWAPS.encode()).hexdigest()
    assert record["licences_index_sha256"] == hashlib.sha256(LICENCES_INDEX.encode()).hexdigest()
    assert record["engine_check"] == {k: v for k, v in ENGINE_CHECK.items() if k != "problems"}


@pytest.mark.parametrize(
    ("engine", "message"),
    [
        (None, "did not run"),
        ({**ENGINE_CHECK, "ran": False}, "did not pass"),
        ({**ENGINE_CHECK, "ok": False, "problems": ["a probe answered 200"]}, "a probe answered 200"),
        ({**ENGINE_CHECK, "problems": ["x"]}, "did not pass"),
        ({k: v for k, v in ENGINE_CHECK.items() if k != "ok"}, "did not pass"),
    ],
)
def test_no_record_is_written_when_the_engine_input_check_did_not_run_or_did_not_pass(built, engine, message, capsys) -> None:
    out = built["out"]
    (out / "release-record.json").unlink()
    if engine is None:
        (out / "engine-check.json").unlink()
    else:
        (out / "engine-check.json").write_text(json.dumps(engine))
    assert records.main(["record", str(out), "--runtime", str(out / "stage" / "runtime")]) == 1
    assert message in capsys.readouterr().err
    assert not (out / "release-record.json").exists()


@pytest.mark.parametrize("what", ["file_list_sha256", "build_host"])
def test_no_record_is_written_when_the_manifest_disagrees_with_the_files_of_the_build(built, what) -> None:
    out = built["out"]
    manifest = json.loads((out / "RUNTIME-MANIFEST.json").read_text())
    manifest[what] = "0" * 64 if what == "file_list_sha256" else {**HOST, "filevault": "FileVault is Off."}
    (out / "RUNTIME-MANIFEST.json").write_text(json.dumps(manifest))
    (out / "release-record.json").unlink()
    assert records.main(["record", str(out), "--runtime", str(out / "stage" / "runtime")]) == 1
    assert not (out / "release-record.json").exists()


def _check(built, **override) -> None:
    arguments = {
        "tar": built["tar"], "typed": built["tar_sha"], "record": built["record"], "digests": built["digests"], "image": IMAGE,
        "native_swaps": built["out"] / "native-swaps.json",
    }
    records.check_prebuilt(**{**arguments, **override})


def test_a_prebuilt_image_that_matches_the_input_the_record_and_the_digests_passes(built) -> None:
    _check(built)


def test_the_tar_is_refused_when_its_sha256_is_not_the_typed_one(built) -> None:
    with pytest.raises(SystemExit, match="not the typed " + "0" * 64):
        _check(built, typed="0" * 64)


@pytest.mark.parametrize("typed", ["", "ABC", "A" * 64, "z" * 64, "0" * 63])
def test_a_typed_value_that_is_not_64_lowercase_hex_is_refused(built, typed) -> None:
    with pytest.raises(SystemExit, match="64 lowercase hex"):
        _check(built, typed=typed)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"clean": False}, "clean is not true"),
        ({"clean": "yes"}, "clean is not true"),
        ({"clean": None}, "clean is not true"),
        ({"engine_check": None}, "engine input check did not run"),
        ({"engine_check": {**ENGINE_CHECK, "ran": False}}, "engine input check did not run"),
        ({"engine_check": {**ENGINE_CHECK, "ok": False}}, "engine input check did not run"),
        ({"engine_check": {k: v for k, v in ENGINE_CHECK.items() if k != "ok"}}, "engine input check did not run"),
        ({"build_host": None}, "there is no build_host"),
        ({"build_host": {}}, "there is no build_host"),
        ({"build_host": {**HOST, "filevault": "FileVault is Off."}}, "build host does not pass"),
    ],
)
def test_a_record_that_is_not_that_of_a_release_build_is_refused_even_when_the_hashes_fit(built, tmp_path, change, message) -> None:
    record = {**built["record"], **change}
    with pytest.raises(SystemExit, match="not that of a release build.*" + message):
        _check(built, record=record)


def test_a_record_without_the_clean_flag_or_the_engine_check_or_the_host_is_refused(built) -> None:
    for key in ("clean", "engine_check", "build_host"):
        record = {k: v for k, v in built["record"].items() if k != key}
        with pytest.raises(SystemExit, match="not that of a release build"):
            _check(built, record=record)


def test_the_tar_is_refused_when_the_record_names_another_sha256(built) -> None:
    with pytest.raises(SystemExit, match="release record says " + "9" * 64):
        _check(built, record={**built["record"], "tar_sha256": "9" * 64})


def test_the_digests_file_is_refused_when_it_is_not_the_content_the_record_holds(built) -> None:
    other = {**built["digests"], "size_bytes": 1}
    with pytest.raises(SystemExit, match="not the content the release record holds"):
        _check(built, digests=other)


def test_native_swaps_json_must_be_the_file_the_record_names(built, tmp_path) -> None:
    other = tmp_path / "native-swaps.json"
    other.write_text("[]")
    with pytest.raises(SystemExit, match="native-swaps.json is not the file the release record names"):
        _check(built, native_swaps=other)
    with pytest.raises(SystemExit, match="native-swaps.json is not the file"):
        _check(built, native_swaps=tmp_path / "none.json")


def test_the_image_name_must_be_the_one_the_workflow_pushes(built) -> None:
    with pytest.raises(SystemExit, match="names 'ghcr.io/example/mac-runtime-arm64:tag-1', not 'ghcr.io/example/other:tag-1'"):
        _check(built, image="ghcr.io/example/other:tag-1")


def _retarget(built, tmp_path: Path, change) -> tuple[Path, dict, dict]:
    """A copy of the tar whose OCI layout *change* altered (a dict of name -> bytes), with the typed SHA-256 and the record made to fit it,
    so that only the digest check can notice."""
    tar = tmp_path / "other.tar"
    with tarfile.open(built["tar"]) as source, tarfile.open(tar, "w") as target:
        for member in source.getmembers():
            data = source.extractfile(member).read()
            data = change.get(member.name, data)
            member.size = len(data)
            target.addfile(member, io.BytesIO(data))
    sha = hashlib.sha256(tar.read_bytes()).hexdigest()
    return tar, sha, {**built["record"], "tar_sha256": sha}


def test_the_manifest_digest_recomputed_from_the_layout_must_equal_digests_json(built, tmp_path) -> None:
    other = {**built["digests"], "manifest_digest": "sha256:" + "5" * 64}
    tar, sha, record = _retarget(built, tmp_path, {})
    with pytest.raises(SystemExit, match="digests.json says sha256:" + "5" * 64):
        records.check_prebuilt(tar, sha, {**record, "digests": other}, other, IMAGE, built["out"] / "native-swaps.json")


def test_a_manifest_blob_that_does_not_hash_to_the_digest_in_the_index_is_refused(built, tmp_path) -> None:
    name = "blobs/sha256/" + built["digests"]["manifest_digest"][7:]
    with tarfile.open(built["tar"]) as source:
        blob = source.extractfile(name).read()
    tar, sha, record = _retarget(built, tmp_path, {name: blob.replace(b"schemaVersion", b"schemaVersiom")})
    with pytest.raises(SystemExit, match="the manifest blob hashes to"):
        records.check_prebuilt(tar, sha, record, built["digests"], IMAGE, built["out"] / "native-swaps.json")


def test_an_oci_layout_without_one_manifest_is_refused(built, tmp_path) -> None:
    tar, sha, record = _retarget(built, tmp_path, {"index.json": b'{"manifests": []}'})
    with pytest.raises(SystemExit, match="exactly one manifest"):
        records.check_prebuilt(tar, sha, record, built["digests"], IMAGE, built["out"] / "native-swaps.json")


def test_the_check_command_exits_1_with_one_line_on_a_mismatch(built, tmp_path, capsys) -> None:
    (tmp_path / "r.json").write_text(json.dumps(built["record"]))
    (tmp_path / "d.json").write_text(json.dumps(built["digests"]))
    arguments = ["check-prebuilt", "--tar", str(built["tar"]), "--record", str(tmp_path / "r.json"),
                 "--digests", str(tmp_path / "d.json"), "--image", IMAGE, "--native-swaps", str(built["out"] / "native-swaps.json")]
    assert records.main([*arguments, "--sha256", built["tar_sha"]]) == 0
    assert records.main([*arguments, "--sha256", "0" * 64]) == 1
    assert capsys.readouterr().err.startswith("release_record check-prebuilt: the tar's SHA-256 is " + built["tar_sha"])


def test_the_unpacked_runtime_has_the_files_of_the_list_and_the_manifest_of_the_record(built, tmp_path) -> None:
    out = tmp_path / "unpacked"
    records.unpack(built["tar"], built["record"], built["digests"], out)
    assert (out / "runtime" / "a.txt").read_text() == "abc"
    assert (out / "runtime" / "l").readlink().as_posix() == "a.txt"
    assert records.file_list(out / "runtime") == LIST_TEXT
    assert not list(tmp_path.glob("*.layer.tar.gz"))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"file_list_sha256": "8" * 64}, "the unpacked files hash to a list of SHA-256"),
        ({"runtime_manifest_sha256": "8" * 64}, "is not the file the release record names"),
    ],
)
def test_an_unpacked_runtime_that_differs_from_the_record_is_refused(built, tmp_path, change, message) -> None:
    with pytest.raises(SystemExit, match=message):
        records.unpack(built["tar"], {**built["record"], **change}, built["digests"], tmp_path / "unpacked")


def test_a_layer_that_is_not_the_one_digests_json_names_is_refused(built, tmp_path) -> None:
    other = {**built["digests"], "compressed_layer_digest": "sha256:" + "6" * 64}
    with pytest.raises(SystemExit, match="does not hold the one layer digests.json names"):
        records.unpack(built["tar"], built["record"], other, tmp_path / "unpacked")


def test_a_layer_member_that_would_leave_the_folder_is_not_unpacked(built, tmp_path) -> None:
    """A layer with a link to a file outside the folder: the unpacker refuses it (tarfile's data filter)."""
    name = "blobs/sha256/" + built["digests"]["manifest_digest"][7:]
    with tarfile.open(built["tar"]) as source:
        manifest = json.loads(source.extractfile(name).read())
    layer_digest = manifest["layers"][0]["digest"]
    evil = io.BytesIO()
    with tarfile.open(fileobj=evil, mode="w:gz") as layer:
        link = tarfile.TarInfo("runtime/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../outside"
        layer.addfile(link)
    data = evil.getvalue()
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    manifest["layers"][0]["digest"] = digest
    new_manifest = json.dumps(manifest).encode()
    manifest_digest = "sha256:" + hashlib.sha256(new_manifest).hexdigest()
    tar = tmp_path / "evil.tar"
    with tarfile.open(built["tar"]) as source, tarfile.open(tar, "w") as target:
        for member in source.getmembers():
            if member.name.endswith(layer_digest[7:]) or member.name == name:
                continue
            member.size = len(source.extractfile(member).read()) if member.isfile() else 0
            target.addfile(member, source.extractfile(member) if member.isfile() else None)
        for blob_name, blob in ((f"blobs/sha256/{digest[7:]}", data), (f"blobs/sha256/{manifest_digest[7:]}", new_manifest)):
            info = tarfile.TarInfo(blob_name)
            info.size = len(blob)
            target.addfile(info, io.BytesIO(blob))
    digests = {**built["digests"], "manifest_digest": manifest_digest, "compressed_layer_digest": digest}
    with pytest.raises(tarfile.FilterError):
        records.unpack(tar, built["record"], digests, tmp_path / "unpacked")
    assert not (tmp_path / "outside").exists()


# -- the build script and the texts ----------------------------------------------------------------

def _commands() -> str:
    script = (MAC / "build_mac_runtime.sh").read_text()
    return "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))


def test_the_release_flag_runs_the_preflight_before_anything_is_created_and_stops_with_exit_2() -> None:
    commands = _commands()
    assert "    --release) RELEASE=1; shift ;;" in commands
    preflight = commands.index('release_record.py" preflight')
    for later in ('mkdir -p "$RT"', 'rm -rf "$STAGE"', "fetch_deps.py", "uv venv"):
        assert preflight < commands.index(later), later
    block = commands[commands.index('if [ "$RELEASE" = 1 ]; then'):]
    block = block[: block.index("\nfi\n")]
    assert block.count("release_record.py") == 2  # the early manual-check validation and the preflight
    assert block.count('release_record.py" preflight') == 1 and block.count('release_record.py" check-manual') == 1
    assert '--repo "$HERE/../.." --out "$OUT"' in " ".join(block.split())
    assert '--script "$HERE/build_mac_runtime.sh" --mac-dir "$HERE" || exit 2' in " ".join(block.split())


def test_the_release_build_writes_the_file_list_before_the_manifest_and_the_record_after_the_pack() -> None:
    commands = _commands()
    steps = [
        'FILE_LIST_SHA="$("$PY" -I -B "$HERE/release_record.py" file-list "$RT" "$OUT/runtime-files.sha256")"',
        'runtime_manifest.py" "$RT/RUNTIME-MANIFEST.json"',
        "oci_pack.py",
        'mint_manifest.py" "$OUT" "$OUT"',
        'release_record.py" record "$OUT"',
    ]
    positions = [commands.index(step) for step in steps]
    assert positions == sorted(positions)
    manifest_call = commands[positions[1]:positions[2]]
    assert '${FILE_LIST_SHA:+--build-host "$OUT/build-host.json" --file-list-sha256 "$FILE_LIST_SHA"}' in manifest_call
    for step in (steps[0], steps[4]):
        before = commands[: commands.index(step)]
        guarded = before[before.rindex('if [ "$RELEASE" = 1 ]; then'):]
        assert "\nfi\n" not in guarded, step


def test_a_build_without_the_release_flag_runs_no_release_command() -> None:
    commands = _commands()
    guarded = commands.count('if [ "$RELEASE" = 1 ]; then')
    assert guarded == 4
    assert commands.count("release_record.py") == 4  # check-manual, preflight, file-list, record: all in release blocks


def test_the_readme_has_a_release_section_with_the_two_exact_phrases() -> None:
    text = (MAC / "README.md").read_text()
    section = text[text.index("## A release built on a workstation"):]
    section = " ".join(section.split("\n## ", 1)[0].split())  # line breaks are not part of the wording
    assert "built on a workstation, not on CI" in section
    assert "no build provenance" in section
    assert "checked and published by our workflow" in section
    assert '"built by CI" is not used' in section
    for word in ("--release", "release-record.json", "prebuilt_tag", "prebuilt_sha256", "mac-runtime-release", "reproduced"):
        assert word in section, word
    for forbidden in ("signed", "attest", "SLSA", "always", "never", "reproducible"):
        assert forbidden not in section, forbidden


def test_the_release_build_needs_a_local_model_and_runs_the_engine_check_after_the_smoke_and_before_the_manifest() -> None:
    commands = _commands()
    assert "    --inputs-model) INPUTS_MODEL=\"$2\"; shift 2 ;;" in commands
    need = commands.index('[ -d "$INPUTS_MODEL" ] || {')
    assert 'exit 2' in commands[need:].splitlines()[0]
    assert need < commands.index('release_record.py" preflight') < commands.index('rm -rf "$STAGE"')
    check = ('engine_check_inputs.py" --runtime-python "$RT/venv/bin/python" --inputs-model "$INPUTS_MODEL" '
             '--out "$OUT/engine-check.json"')
    positions = [commands.index(step) for step in (
        "smoke_inputs.py", 'SMOKE="$(', check, 'echo "== relocation check"', 'runtime_manifest.py" "$RT/RUNTIME-MANIFEST.json"', 'release_record.py" record "$OUT"')]
    assert positions == sorted(positions)
    before = commands[: commands.index(check)]
    assert "\nfi\n" not in before[before.rindex('if [ "$RELEASE" = 1 ]; then'):]


def test_the_texts_never_say_the_loading_switch_turns_on_audio_or_video() -> None:
    import re

    texts = {name: (MAC / name).read_text() for name in ("README.md", "build_mac_runtime.sh", "engine_check_inputs.py", "smoke_inputs.py", "release_record.py")}
    texts["README.md"] = texts["README.md"][texts["README.md"].index("## A release built on a workstation"):]
    for name, text in texts.items():
        assert not re.search(r"(enable|turn|switch|open|activat)\w*\s+(on\s+)?(audio|video)", text, re.I), name
    readme = texts["README.md"]
    assert "VLLM_METAL_MULTIMODAL_MODE" in readme
    sentence = next(line for line in readme.splitlines() if "selects how a model is loaded" in line)
    assert "audio and video limits stay 0" in sentence
    for name in ("engine_check_inputs.py", "smoke_inputs.py"):
        for line in texts[name].splitlines():
            if "VLLM_METAL_MULTIMODAL_MODE" in line:
                assert "selects how a model is loaded" in texts[name]


# -- the workflow ---------------------------------------------------------------------------------------

PREBUILT = "${{ inputs.prebuilt_tag != '' }}"
BUILDING = "${{ inputs.prebuilt_tag == '' }}"
TAG_PATTERN = "^mac-runtime-v[0-9][0-9A-Za-z.-]*$"
SHA_PATTERN = "^[0-9a-f]{64}$"
ASSETS = ["mac-runtime.oci.tar", "digests.json", "release-record.json", "native-swaps.json"]


@pytest.fixture(scope="module")
def workflow() -> dict:
    import yaml

    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps(workflow: dict, job: str = "build") -> dict:
    return {step.get("name") or step.get("uses", "").split("@")[0]: step for step in workflow["jobs"][job]["steps"]}


def test_the_prebuilt_inputs_are_optional_strings_and_the_run_scripts_never_read_an_input_inline(workflow) -> None:
    inputs = workflow[True]["workflow_dispatch"]["inputs"]  # YAML reads the key "on" as True
    assert "prebuilt_url" not in inputs
    for name in ("prebuilt_tag", "prebuilt_sha256"):
        assert inputs[name]["type"] == "string" and inputs[name]["required"] is False and inputs[name]["default"] == ""
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", "").replace("${{ runner.temp }}", ""), step.get("name")


def test_the_prebuilt_path_has_no_build_or_smoke_step_and_every_build_step_is_off_when_a_prebuilt_image_is_given(workflow) -> None:
    steps = workflow["jobs"]["build"]["steps"]
    prebuilt = [s for s in steps if s.get("if") == PREBUILT]
    assert [s["name"] for s in prebuilt] == ["Get the prebuilt image from the fetch job", "Check and unpack the prebuilt image"]
    for step in prebuilt:
        text = json.dumps(step)
        for word in ("build_mac_runtime", "smoke", "setup-uv", "uv ", "engine_check", "curl"):
            assert word not in text, (step["name"], word)
    building = [s for s in steps if s.get("if") == BUILDING]
    assert {s.get("name") or s["uses"].split("@")[0] for s in building} == {
        "astral-sh/setup-uv", "Check the runner is the bundle's platform", "Build, patch, smoke-test and pack"}
    for step in steps:
        if "build_mac_runtime.sh" in json.dumps(step) or "setup-uv" in step.get("uses", ""):
            assert step["if"] == BUILDING, step.get("name")


def test_the_checks_come_before_the_unpack_and_both_before_the_first_scan_step(workflow) -> None:
    names = [s.get("name") or s.get("uses", "") for s in workflow["jobs"]["build"]["steps"]]
    get = names.index("Get the prebuilt image from the fetch job")
    check = names.index("Check and unpack the prebuilt image")
    first_scan = names.index("SBOM of the runtime tree")
    assert get < check < first_scan < names.index("Scan and gate the release")
    download = _steps(workflow)["Get the prebuilt image from the fetch job"]
    assert download["uses"].startswith("actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093")
    assert download["with"] == {"name": "mac-runtime-prebuilt", "path": "${{ runner.temp }}/build"}
    script = _steps(workflow)["Check and unpack the prebuilt image"]["run"]
    assert script.index("check-prebuilt") < script.index("unpack")
    assert script.index(SHA_PATTERN) < script.index("check-prebuilt")
    flat = " ".join(script.replace("\\\n", " ").split())
    assert ('check-prebuilt --tar "$build/mac-runtime.oci.tar" --sha256 "$TYPED_SHA256" --record "$build/release-record.json" '
            '--digests "$build/digests.json" --image "$IMAGE:$TAG" --native-swaps "$build/native-swaps.json"') in flat
    assert 'unpack --tar "$build/mac-runtime.oci.tar" --record "$build/release-record.json" --digests "$build/digests.json" --out "$build/stage"' in flat
    assert script.startswith("set -euo pipefail")
    env = _steps(workflow)["Check and unpack the prebuilt image"]["env"]
    assert env["TYPED_SHA256"] == "${{ inputs.prebuilt_sha256 }}"


def test_every_curl_in_the_workflow_limits_the_protocol_of_the_first_request_and_of_redirects() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    calls = [line for line in text.splitlines() if "curl " in line and not line.lstrip().startswith("#")]
    assert calls
    for line in calls:
        assert "--proto '=https' --proto-redir '=https'" in line, line


def test_the_fetch_job_is_the_only_one_that_reads_the_draft_release_and_holds_no_more_than_that(workflow) -> None:
    job = workflow["jobs"]["fetch"]
    assert job["if"] == PREBUILT
    assert job["permissions"] == {"contents": "write"}
    assert job["environment"] == "mac-runtime-release"
    assert job["runs-on"] == "ubuntu-latest"
    uses = [step["uses"] for step in job["steps"] if "uses" in step]
    assert uses == ["actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"]  # no checkout, no other action
    text = json.dumps(job["steps"])
    for word in ("checkout", "curl", "unpack", "tar -x", "python", "bash "):
        assert word not in text, word
    names = [step["name"] for step in job["steps"] if "name" in step]
    assert names == ["Check the inputs", "Check the draft release holds the four files and no other", "Download the four files",
                     "Check the typed SHA-256 of the tar"]
    assert "gh release download" not in json.dumps(job["steps"][0])  # the inputs are checked before any download
    for step in job["steps"]:
        assert "${{" not in step.get("run", ""), step.get("name")
    inputs = job["steps"][0]
    assert inputs["env"] == {"PREBUILT_TAG": "${{ inputs.prebuilt_tag }}", "PREBUILT_SHA256": "${{ inputs.prebuilt_sha256 }}"}
    assert TAG_PATTERN in inputs["run"] and SHA_PATTERN in inputs["run"] and "*..*" in inputs["run"]
    download = job["steps"][2]["run"]
    assert 'gh release download "$PREBUILT_TAG" --repo "$GITHUB_REPOSITORY"' in download
    for name in ASSETS:
        assert f"--pattern {name}" in " ".join(download.split())
    assert download.count("--pattern") == 4 and "*" not in download
    view = job["steps"][1]["run"]
    assert 'gh release view "$PREBUILT_TAG" --repo "$GITHUB_REPOSITORY" --json isDraft,assets' in " ".join(view.replace("\\\n", " ").split())
    assert "[true,[\"digests.json\",\"mac-runtime.oci.tar\",\"native-swaps.json\",\"release-record.json\"]]" in view
    upload = job["steps"][-1]
    assert upload["with"]["name"] == "mac-runtime-prebuilt" and upload["with"]["if-no-files-found"] == "error"
    assert [line.strip().rsplit("/", 1)[1] for line in upload["with"]["path"].splitlines()] == ASSETS
    top = WORKFLOW.read_text(encoding="utf-8")
    assert "draft releases" in top and "push access" in top and "ASVS" in top


def test_build_runs_after_a_successful_fetch_or_when_fetch_was_skipped_for_want_of_a_tag_and_never_after_a_failed_or_cancelled_fetch(workflow) -> None:
    job = workflow["jobs"]["build"]
    assert job["needs"] == "fetch"
    condition = job["if"]
    assert condition == ("${{ !cancelled() && (needs.fetch.result == 'success' || "
                         "(needs.fetch.result == 'skipped' && inputs.prebuilt_tag == '')) }}")
    # Evaluate it for every result of fetch and both kinds of input.
    def runs(result: str, tag: str, cancelled: bool = False) -> bool:
        return (not cancelled) and (result == "success" or (result == "skipped" and tag == ""))
    assert runs("skipped", "") is True          # no tag: the build path as before
    assert runs("success", "mac-runtime-v1") is True
    assert runs("failure", "mac-runtime-v1") is False
    assert runs("cancelled", "mac-runtime-v1") is False
    assert runs("skipped", "mac-runtime-v1") is False  # a tag was given but fetch did not run
    assert runs("success", "mac-runtime-v1", cancelled=True) is False


def test_only_fetch_and_push_have_the_environment_or_any_write_permission_and_only_push_can_write_packages(workflow) -> None:
    jobs = workflow["jobs"]
    assert [name for name, job in jobs.items() if "packages" in job.get("permissions", {})] == ["push"]
    assert jobs["push"]["permissions"] == {"contents": "read", "packages": "write"}
    assert sorted(name for name, job in jobs.items() if "environment" in job) == ["fetch", "push"]
    assert all(jobs[name]["environment"] == "mac-runtime-release" for name in ("fetch", "push"))
    writers = [name for name, job in jobs.items() if "write" in job.get("permissions", {}).values()]
    assert sorted(writers) == ["fetch", "push"]
    assert workflow["permissions"] == {"contents": "read"}
    assert jobs["build"]["permissions"] == {"contents": "read"}
    assert "secrets." not in json.dumps(jobs["build"]) and "secrets." not in json.dumps(jobs["fetch"])
    assert jobs["push"]["needs"] == "build" and jobs["push"]["if"] == "${{ inputs.push }}"


def test_the_push_job_runs_on_a_hosted_linux_runner_and_checks_the_typed_sha256_again(workflow) -> None:
    # crane needs no Mac, and the Mac that builds never holds a token that can write packages.
    assert workflow["jobs"]["push"]["runs-on"] == "ubuntu-latest"
    names = [s.get("name") or s.get("uses", "") for s in workflow["jobs"]["push"]["steps"]]
    assert names.index("Check the downloaded image is the typed one") < names.index("Push to GHCR")
    step = _steps(workflow, "push")["Check the downloaded image is the typed one"]
    assert step["if"] == PREBUILT
    assert SHA_PATTERN in step["run"]
    assert step["run"].index(SHA_PATTERN) < step["run"].index("sha256sum")
    assert 'echo "${TYPED_SHA256}  $RUNNER_TEMP/image/mac-runtime.oci.tar" | sha256sum -c -' in step["run"]


def test_the_workflow_says_built_on_a_workstation_and_no_build_provenance_and_nothing_stronger(workflow) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    summary = _steps(workflow)["Check and unpack the prebuilt image"]["run"]
    assert "built on a workstation, not on CI" in summary and "no build provenance" in summary.lower()
    assert "built on a workstation, not on CI" in text.replace("\n# ", " ") and "no build provenance" in text.replace("\n# ", " ")
    for claim in ("built by CI", "signed", "attest", "SLSA"):
        assert claim.lower() not in text.lower().replace("no artifact signature or provenance attestation", ""), claim


# -- the shell checks of the fetch job, run for real with a stand-in for gh ---------------------------------

def _fetch_script(index: int) -> str:
    import yaml

    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["fetch"]["steps"][index]["run"]


def _bash(script: str, env: dict, tmp_path: Path, gh: str | None = None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if gh is not None:
        (bin_dir / "gh").write_text("#!/bin/bash\n" + gh)
        (bin_dir / "gh").chmod(0o755)
    base = {"PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_REPOSITORY": "example/example", "RUNNER_TEMP": str(tmp_path)}
    return subprocess.run(["bash", "-c", script], env={**base, **env}, capture_output=True, text=True)


GOOD_SHA = "ab" * 32


@pytest.mark.parametrize("tag", ["mac-runtime-v1", "mac-runtime-v0.35.0-1", "mac-runtime-v1a.B-c"])
def test_the_input_check_accepts_a_tag_and_a_sha256_of_the_right_shape(tmp_path, tag) -> None:
    assert _bash(_fetch_script(0), {"PREBUILT_TAG": tag, "PREBUILT_SHA256": GOOD_SHA}, tmp_path).returncode == 0


@pytest.mark.parametrize(
    "tag",
    ["", "mac-runtime-v1 2", "mac-runtime-v1;ls", "mac-runtime-v1..2", "v1.0", "vmac-runtime-v1", "mac-runtime-1", "mac-runtime-v",
     "mac-runtime-vx", "xmac-runtime-v1", "mac-runtime-v1\nx", "mac-runtime-v1$(id)", "../mac-runtime-v1", "mac-runtime-v1/x"],
)
def test_the_input_check_refuses_a_tag_of_another_shape(tmp_path, tag) -> None:
    result = _bash(_fetch_script(0), {"PREBUILT_TAG": tag, "PREBUILT_SHA256": GOOD_SHA}, tmp_path)
    assert result.returncode == 1 and "prebuilt_tag must look like" in result.stdout


@pytest.mark.parametrize("sha", ["", GOOD_SHA.upper(), "ab" * 31, "ab" * 33, "g" * 64, GOOD_SHA + "\n", " " + GOOD_SHA, "AB" + GOOD_SHA[2:]])
def test_the_input_check_refuses_a_sha256_in_capitals_or_of_the_wrong_length(tmp_path, sha) -> None:
    result = _bash(_fetch_script(0), {"PREBUILT_TAG": "mac-runtime-v1", "PREBUILT_SHA256": sha}, tmp_path)
    assert result.returncode == 1 and "prebuilt_sha256 must be 64 lowercase hex characters" in result.stdout


def _gh_view(draft: bool, names: list[str]) -> str:
    """A stand-in for ``gh release view --json isDraft,assets --jq EXPR``: it applies the real jq expression of the step (gh prints a string result raw, as jq -r does)."""
    data = json.dumps({"isDraft": draft, "assets": [{"name": name, "size": 1} for name in names]})
    return (
        'if [ "$1 $2" = "release view" ]; then\n  while [ $# -gt 0 ]; do [ "$1" = "--jq" ] && expr="$2"; shift; done\n'
        f"  echo '{data}' | jq -r \"$expr\"\n  exit 0\nfi\nexit 9\n"
    )


FOUR = ["digests.json", "mac-runtime.oci.tar", "native-swaps.json", "release-record.json"]
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")


def _view(tmp_path, draft: bool, names: list[str]):
    return _bash(_fetch_script(1), {"GH_TOKEN": "t", "PREBUILT_TAG": "mac-runtime-v1"}, tmp_path, _gh_view(draft, names))


@needs_jq
def test_a_draft_release_with_exactly_the_four_assets_passes_the_shape_check(tmp_path) -> None:
    assert _view(tmp_path, True, FOUR).returncode == 0
    assert _view(tmp_path, True, list(reversed(FOUR))).returncode == 0


@needs_jq
@pytest.mark.parametrize(
    ("draft", "names"),
    [
        (False, FOUR),
        (True, [*FOUR, "extra.txt"]),
        (True, [*FOUR, "release-record.json"]),
        (True, FOUR[:3]),
        (True, [*FOUR[:3], "release-record.jsonx"]),
        (True, []),
    ],
)
def test_a_published_release_an_extra_or_missing_or_renamed_asset_fails_the_shape_check(tmp_path, draft, names) -> None:
    result = _view(tmp_path, draft, names)
    assert result.returncode == 1 and "must be a draft with exactly the assets" in result.stdout


def test_the_shape_check_asks_for_the_draft_flag_and_every_asset_name_without_a_limit(workflow) -> None:
    view = " ".join(workflow["jobs"]["fetch"]["steps"][1]["run"].split())
    assert "--jq '[.isDraft, ([.assets[].name] | sort)] | @json'" in view


def test_the_download_asks_for_the_four_names_one_by_one_and_for_this_repository_only(tmp_path) -> None:
    log = tmp_path / "gh.log"
    gh = f'echo "$@" >> {log}\n'
    result = _bash(_fetch_script(2), {"GH_TOKEN": "t", "PREBUILT_TAG": "mac-runtime-v1"}, tmp_path, gh)
    assert result.returncode == 0
    assert log.read_text().split() == [
        "release", "download", "mac-runtime-v1", "--repo", "example/example", "--dir", f"{tmp_path}/prebuilt",
        "--pattern", "mac-runtime.oci.tar", "--pattern", "digests.json", "--pattern", "release-record.json", "--pattern", "native-swaps.json",
    ]


def test_the_typed_sha256_is_checked_against_the_downloaded_tar_at_once(tmp_path) -> None:
    (tmp_path / "prebuilt").mkdir()
    (tmp_path / "prebuilt" / "mac-runtime.oci.tar").write_bytes(b"abc")
    script = _fetch_script(3)
    ok = _bash(script.replace("sha256sum", "shasum -a 256"), {"PREBUILT_SHA256": SHA_ABC}, tmp_path)
    assert ok.returncode == 0, ok.stderr
    bad = _bash(script.replace("sha256sum", "shasum -a 256"), {"PREBUILT_SHA256": "0" * 64}, tmp_path)
    assert bad.returncode != 0


# -- the staging draft stays a draft, and the push target is fixed -------------------------------------------

def test_the_workflow_only_views_and_downloads_a_release_and_never_creates_edits_publishes_uploads_to_or_deletes_one(workflow) -> None:
    import re

    commands = "\n".join(step.get("run", "") for job in workflow["jobs"].values() for step in job["steps"])
    uses = [step["uses"] for job in workflow["jobs"].values() for step in job["steps"] if "uses" in step]
    assert not [u for u in uses if "action-gh-release" in u or "release" in u.split("@")[0]]
    releases = re.findall(r"gh\s+release\s+(\S+)", commands)
    assert sorted(releases) == ["download", "view"]
    for word in ("repos/", "gh release create", "gh release edit", "gh release upload", "gh release delete"):
        assert word not in commands, word
    # The only API calls read the package's visibility, before and after the push: no method, no fields.
    calls = re.findall(r"gh\s+api\b[^)\n]*", commands)
    assert calls == ['gh api "orgs/$owner/packages/container/$name" --jq .visibility'] * 2
    assert "action-gh-release" not in WORKFLOW.read_text(encoding="utf-8")


def test_the_push_target_is_the_fixed_image_and_only_the_tag_comes_from_an_input(workflow) -> None:
    assert workflow["env"]["IMAGE"] == "ghcr.io/fadenstack/mac-runtime-arm64"
    push = _steps(workflow, "push")["Push to GHCR"]
    assert push["env"]["TAG"] == "${{ inputs.tag }}"
    assert '"$crane" push "$RUNNER_TEMP/oci" "$IMAGE:$TAG"' in push["run"]
    text = WORKFLOW.read_text(encoding="utf-8")
    # The visibility checks read the package's name from the fixed image; that is the only other ghcr.io/.
    strip = '${IMAGE#ghcr.io/"$owner"/}'
    assert text.count(strip) == 2
    assert text.count("ghcr.io/") == text.count("ghcr.io/fadenstack/mac-runtime-arm64") + text.count(strip)
    assert "vars.IMAGE" not in text and "inputs.image" not in text and "inputs.repo" not in text


def test_the_readme_says_the_draft_is_only_a_staging_place() -> None:
    section = " ".join((MAC / "README.md").read_text().split("## A release built on a workstation")[1].split())
    assert "only a staging place for the four files" in section
    assert "is not published" in section and "deletes it after the push" in section


def _pin_inventory(built, path: Path) -> None:
    """The source record of the build names *path* as its native-libraries.json."""
    source = json.loads((built["out"] / "release-source.json").read_text())
    source["pin_files"]["native-libraries.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (built["out"] / "release-source.json").write_text(json.dumps(source))


def _unscanned(inventory: dict, tmp_path: Path, built) -> list[dict]:
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory), encoding="utf-8")
    _pin_inventory(built, path)
    assert records.main(["record", str(built["out"]), "--runtime", str(built["out"] / "stage" / "runtime"), "--inventory", str(path)]) == 0
    return json.loads((built["out"] / "release-record.json").read_text())["unscanned_native"]


def test_the_record_lists_every_native_copy_without_osv_data_sorted(built, tmp_path: Path) -> None:
    inventory = {"libraries": [
        {"name": "zstd", "version": "not determined", "files": [], "static_in": ["venv/z.so"], "osv": {"none": "no version"}},
        {"name": "OpenSSL", "version": "4.1.1", "files": ["venv/ssl.dylib"], "osv": {"ecosystem": "GIT", "repo": "https://x"}},
        {"name": "BoringSSL", "version": "0.1", "static_in": ["venv/g.so"], "osv": {"none": "OSV has no records"}},
        {"name": "BoringSSL", "version": "0.1", "files": ["venv/a.so", "venv/b.so"], "osv": {"none": "other copy"}},
        {"name": "lame", "version": "1", "files": ["venv/f.so"], "static_in": ["venv/s.so"], "osv": {"none": "both lists"}},
    ]}

    assert _unscanned(inventory, tmp_path, built) == [
        {"name": "BoringSSL", "version": "0.1", "file": "venv/a.so", "reason": "other copy"},
        {"name": "BoringSSL", "version": "0.1", "file": "venv/g.so", "reason": "OSV has no records"},
        {"name": "lame", "version": "1", "file": "venv/f.so", "reason": "both lists"},
        {"name": "zstd", "version": "not determined", "file": "venv/z.so", "reason": "no version"},
    ]


def test_the_record_of_the_reviewed_inventory_names_boringssl_and_zstd_as_unscanned(built) -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text())["libraries"]

    unscanned = built["record"]["unscanned_native"]

    assert {(i["name"], i["version"]) for i in unscanned} >= {("BoringSSL", "0.20260929.0"), ("zstd", "not determined")}
    assert len(unscanned) == len([i for i in inventory if "none" in i["osv"]])
    assert all(item["reason"].strip() and item["file"] for item in unscanned)


def test_the_record_refuses_an_unscanned_entry_without_a_location(built, tmp_path: Path) -> None:
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps({"libraries": [{"name": "a", "version": "1", "osv": {"none": "x"}}]}), encoding="utf-8")
    _pin_inventory(built, path)

    (built["out"] / "release-record.json").unlink()

    assert records.main(["record", str(built["out"]), "--runtime", str(built["out"] / "stage" / "runtime"), "--inventory", str(path)]) != 0
    assert not (built["out"] / "release-record.json").exists()


def test_the_record_refuses_an_inventory_that_is_not_the_one_the_source_record_hashed(built, tmp_path: Path, capsys) -> None:
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"libraries": []}), encoding="utf-8")
    (built["out"] / "release-record.json").unlink()

    assert records.main(["record", str(built["out"]), "--runtime", str(built["out"] / "stage" / "runtime"), "--inventory", str(other)]) != 0

    assert "native inventory is not the file" in capsys.readouterr().err
    assert sorted(path.name for path in built["out"].glob("release-record*")) == []


def test_the_record_with_the_default_inventory_names_the_hashed_file(built) -> None:
    assert built["record"]["pin_files"]["native-libraries.json"] == hashlib.sha256(
        (MAC / "native-libraries.json").read_bytes()).hexdigest()
    assert records.main(["record", str(built["out"]), "--runtime", str(built["out"] / "stage" / "runtime")]) == 0


def test_the_record_states_the_scope_of_the_native_inventory_from_the_label_lists_of_the_sweep(built, monkeypatch) -> None:
    import supply_chain

    scope = built["record"]["inventory_scope"]

    assert scope.startswith("Native inventory: dynamic libraries, plus static copies found by the labels ")
    assert scope.endswith(
        ", and by vcpkg, CMake _deps and Bazel external build paths; "
        "Rust crates found by cargo registry paths in the bytes, by the wheels' own SBOMs and by the Cargo.lock files of the "
        "sdists (crate_sources names the source of each module; a module with registry paths only is a lower bound); "
        "the Rust standard library per toolchain, found by rustc paths in the bytes; other compiled-in code may be missing.")
    for label in [*supply_chain.STATIC_VERSION_PATTERNS, *supply_chain.STATIC_SYMBOL_PATTERNS]:
        assert label in scope, label
    assert "gRPC" in scope and "aws-c-io" in scope and "BoringSSL" in scope

    monkeypatch.setattr(supply_chain, "STATIC_VERSION_PATTERNS", {"alpha": b"a", "beta": b"b"})
    monkeypatch.setattr(supply_chain, "STATIC_SYMBOL_PATTERNS", {"gamma": b"c", "delta": b"d"})
    assert records.inventory_scope() == (
        "Native inventory: dynamic libraries, plus static copies found by the labels alpha, beta, "
        "by defined symbols of gamma, delta, and by vcpkg, CMake _deps and Bazel external build paths; "
        "Rust crates found by cargo registry paths in the bytes, by the wheels' own SBOMs and by the Cargo.lock files of the "
        "sdists (crate_sources names the source of each module; a module with registry paths only is a lower bound); "
        "the Rust standard library per toolchain, found by rustc paths in the bytes; "
        "other compiled-in code may be missing."
    )


def test_the_record_is_written_with_the_scope_text_of_the_code(built) -> None:
    assert built["record"]["inventory_scope"] == records.inventory_scope()
    assert records.main(["record", str(built["out"]), "--runtime", str(built["out"] / "stage" / "runtime")]) == 0
    assert json.loads((built["out"] / "release-record.json").read_text())["inventory_scope"] == records.inventory_scope()


# -- the Rust standard library: one unscanned line per copy, and the manual check ------------------

RUSTC_A = "ded5c06cf21d2b93bffd5d884aa6e96934ee4234"
RUSTC_B = "0ef1bc386059596dada8fb65b50425aab2ea637a"
REASON = "OSV holds no records for the Rust standard library; check the Rust security advisories by hand at the release build."
STD_INVENTORY = {"libraries": [], "rust_toolchains": {RUSTC_A: "1.92.0", RUSTC_B: "1.100.0"}}
CHECK = {
    "subject": "rust-std", "versions": ["1.92.0", "1.100.0"], "date": "2026-12-16", "by": "Mac release session",
    "sources": [
        "https://blog.rust-lang.org/", "https://github.com/rust-lang/rust/security/advisories", "https://rustsec.org/",
    ],
    "result": "No advisory names a Rust standard library release of 1.92.0 to 1.100.0 that is not fixed in these versions.",
}
MACHO_MAGIC = b"\xcf\xfa\xed\xfe"
MOD_A = "venv/lib/python3.12/site-packages/alpha/_alpha.abi3.so"
MOD_B = "venv/lib/python3.12/site-packages/beta/_beta.abi3.so"


def _std_text(*commits: str) -> bytes:
    return b"\0".join(b"/rustc/" + commit.encode() + b"/library/core/src/fmt/mod.rs" for commit in commits)


def _std_tree(tmp_path: Path, files: dict[str, bytes]) -> Path:
    root = tmp_path / "rust-runtime"
    root.mkdir(exist_ok=True)
    for relative, content in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(MACHO_MAGIC + content)
    return root


ONE_TOOLCHAIN_EACH = {MOD_A: _std_text(RUSTC_A), MOD_B: _std_text(RUSTC_B)}


def _record_with(built, tmp_path: Path, inventory: dict, *, files: dict[str, bytes] | None = None,
                 checks: tuple[object, ...] = (), runtime: Path | None = None, rust_crates: Path | None = None) -> int:
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory), encoding="utf-8")
    _pin_inventory(built, path)
    (built["out"] / "release-record.json").unlink(missing_ok=True)
    runtime = runtime or _std_tree(tmp_path, ONE_TOOLCHAIN_EACH if files is None else files)
    if runtime.is_dir() and not (runtime / "licenses" / "index.json").exists():   # the licence folder of the image
        (runtime / "licenses").mkdir(exist_ok=True)
        (runtime / "licenses" / "index.json").write_text(LICENCES_INDEX)
    options = []
    for number, check in enumerate(checks):
        file = tmp_path / f"check{number}.json"
        file.write_text(check if isinstance(check, str) else json.dumps(check), encoding="utf-8")
        options += ["--manual-check", str(file)]
    if rust_crates is not None:
        options += ["--rust-crates", str(rust_crates)]
    return records.main(["record", str(built["out"]), "--inventory", str(path), "--runtime", str(runtime), *options])


def _written(built) -> dict:
    return json.loads((built["out"] / "release-record.json").read_text())


def _std_lines(built) -> list[dict]:
    return [item for item in _written(built)["unscanned_native"] if item["name"] == "rust-std"]


def test_a_record_without_a_manual_check_fails_and_names_the_first_rust_std_version_without_one(
    built, tmp_path: Path, capsys,
) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY) == 1

    assert "rust-std 1.100.0 has no manual check" in capsys.readouterr().err
    assert not (built["out"] / "release-record.json").exists()


def test_a_record_with_a_check_that_misses_a_version_fails_and_names_it(built, tmp_path: Path, capsys) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, checks=({**CHECK, "versions": ["1.92.0"]},)) == 1

    err = capsys.readouterr().err
    assert "rust-std 1.100.0 has no manual check" in err and "1.92.0 has no" not in err
    assert not (built["out"] / "release-record.json").exists()


def test_a_record_with_a_check_for_every_version_stores_the_check(built, tmp_path: Path) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, checks=(CHECK,)) == 0

    assert _written(built)["manual_checks"] == [CHECK]


def test_two_manual_checks_can_together_name_every_version(built, tmp_path: Path) -> None:
    first, second = {**CHECK, "versions": ["1.92.0"]}, {**CHECK, "versions": ["1.100.0"], "by": "Compliance review"}

    assert _record_with(built, tmp_path, STD_INVENTORY, checks=(first, second)) == 0

    assert _written(built)["manual_checks"] == [first, second]


def test_a_check_for_a_version_that_no_copy_has_is_stored_and_not_needed(built, tmp_path: Path) -> None:
    only_a = {MOD_A: _std_text(RUSTC_A)}

    assert _record_with(built, tmp_path, STD_INVENTORY, files=only_a, checks=({**CHECK, "versions": ["1.92.0"]},)) == 0
    assert _record_with(built, tmp_path, STD_INVENTORY, files=only_a) == 1


def test_a_record_of_a_tree_without_rust_std_needs_no_manual_check(built, tmp_path: Path) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, files={MOD_A: b"nothing"}) == 0

    assert "manual_checks" not in _written(built) and _std_lines(built) == []


def test_a_table_entry_that_no_file_uses_gives_no_line(built, tmp_path: Path) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, files={MOD_A: _std_text(RUSTC_A)}, checks=(CHECK,)) == 0

    assert [item["version"] for item in _std_lines(built)] == ["1.92.0"]


RELEASE_FAILURES = [
    (({**CHECK, "subject": "other"},), "rust-std 1.92.0 has no manual check"),
    (({k: v for k, v in CHECK.items() if k != "date"},), "manual check: date is missing"),
    (({**CHECK, "date": ""},), "manual check: date is missing"),
    (({**CHECK, "date": "16 Dec 2026"},), "manual check: date 16 Dec 2026 is not YYYY-MM-DD"),
    (({**CHECK, "date": "2999-01-01"},), "manual check: date 2999-01-01 is in the future"),
    (({**CHECK, "sources": []},), "manual check: sources must be a non-empty list of URLs"),
    (({k: v for k, v in CHECK.items() if k != "sources"},), "manual check: sources must be a non-empty list of URLs"),
    (({**CHECK, "sources": ["rustsec"]},), "manual check: sources must be a non-empty list of URLs"),
    (({k: v for k, v in CHECK.items() if k != "by"},), "manual check: by must be a role"),
    (({**CHECK, "by": "someone@example.invalid"},), "manual check: by must be a role"),
    (({**CHECK, "result": " "},), "manual check: result must be a text"),
    (({**CHECK, "versions": "1.92.0"},), "manual check: versions must be a list of versions"),
    (("not json",), "manual check: cannot read"),
    ((["a list"],), "manual check: expected an object"),
]


@pytest.mark.parametrize(("checks", "message"), RELEASE_FAILURES)
def test_a_record_fails_for_an_incomplete_manual_check(built, tmp_path: Path, capsys, checks: tuple, message: str) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, checks=checks) == 1

    assert message in capsys.readouterr().err
    assert not (built["out"] / "release-record.json").exists()


def test_a_broken_check_is_refused_even_when_no_version_needs_one(built, tmp_path: Path, capsys) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, files={MOD_A: b"x"}, checks=({**CHECK, "sources": []},)) == 1

    assert "sources must be a non-empty list of URLs" in capsys.readouterr().err


def test_the_hand_check_date_may_be_today_and_not_tomorrow(built, tmp_path: Path, capsys) -> None:
    import datetime

    today = datetime.date.today()
    tomorrow = today + datetime.timedelta(days=1)

    assert _record_with(built, tmp_path, STD_INVENTORY, checks=({**CHECK, "date": today.isoformat()},)) == 0
    capsys.readouterr()
    assert _record_with(built, tmp_path, STD_INVENTORY, checks=({**CHECK, "date": tomorrow.isoformat()},)) == 1
    assert f"manual check: date {tomorrow.isoformat()} is in the future" in capsys.readouterr().err
    assert not (built["out"] / "release-record.json").exists()


def test_the_hand_check_date_of_yesterday_is_accepted(built, tmp_path: Path) -> None:
    import datetime

    yesterday = datetime.date.today() - datetime.timedelta(days=1)

    assert _record_with(built, tmp_path, STD_INVENTORY, checks=({**CHECK, "date": yesterday.isoformat()},)) == 0


# one line for each (module file, toolchain)

def _std_triples(lines: list[dict]) -> list[tuple[str, str, str]]:
    return [(item["file"], item["version"], item["version_source"]) for item in lines]


def test_two_files_with_one_toolchain_give_two_lines(built, tmp_path: Path) -> None:
    files = {MOD_A: _std_text(RUSTC_A), MOD_B: _std_text(RUSTC_A)}

    assert _record_with(built, tmp_path, STD_INVENTORY, files=files, checks=(CHECK,)) == 0

    assert _std_triples(_std_lines(built)) == [
        (MOD_A, "1.92.0", f"rustc commit {RUSTC_A}"), (MOD_B, "1.92.0", f"rustc commit {RUSTC_A}"),
    ]


def test_two_toolchains_in_one_file_give_two_lines(built, tmp_path: Path) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, files={MOD_A: _std_text(RUSTC_A, RUSTC_B)}, checks=(CHECK,)) == 0

    assert _std_triples(_std_lines(built)) == [
        (MOD_A, "1.100.0", f"rustc commit {RUSTC_B}"), (MOD_A, "1.92.0", f"rustc commit {RUSTC_A}"),
    ]


def test_a_line_names_the_module_path_and_the_commit_only_in_its_version_source(built, tmp_path: Path) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, checks=(CHECK,)) == 0

    lines = _std_lines(built)
    assert lines[0] == {
        "name": "rust-std", "version": "1.100.0", "file": MOD_B, "version_source": f"rustc commit {RUSTC_B}",
        "reason": f"rust-std 1.100.0: {REASON}",
    }
    for line in lines:
        assert "rustc commit" not in line["file"] and not (set(line) - {"name", "version", "file", "version_source", "reason"})
        assert RUSTC_A not in json.dumps({k: v for k, v in line.items() if k != "version_source"})
        assert RUSTC_B not in json.dumps({k: v for k, v in line.items() if k != "version_source"})


def test_an_unknown_rustc_commit_fails_the_record_and_is_named(built, tmp_path: Path, capsys) -> None:
    unknown = "1" * 40

    assert _record_with(built, tmp_path, STD_INVENTORY, files={MOD_A: _std_text(unknown)}, checks=(CHECK,)) == 1

    err = capsys.readouterr().err
    assert unknown in err and MOD_A in err
    assert not (built["out"] / "release-record.json").exists()


def test_a_record_needs_the_runtime_tree(built, tmp_path: Path, capsys) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, runtime=tmp_path / "missing", checks=(CHECK,)) == 1

    assert "missing" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        records.main(["record", str(built["out"])])


def test_the_lines_equal_the_rust_std_components_of_sbom_native_on_the_same_tree(built, tmp_path: Path) -> None:
    import supply_chain

    files = {MOD_A: _std_text(RUSTC_A, RUSTC_B), MOD_B: _std_text(RUSTC_A)}
    runtime = _std_tree(tmp_path, files)
    assert _record_with(built, tmp_path, STD_INVENTORY, runtime=runtime, checks=(CHECK,)) == 0
    inventory = tmp_path / "inventory.json"
    sbom = tmp_path / "sbom.json"
    sbom.write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.6", "components": []}), encoding="utf-8")
    digests = tmp_path / "digests.json"
    digests.write_text(json.dumps({"manifest_digest": "sha256:" + "ab" * 32}), encoding="utf-8")
    assert supply_chain.main(["sbom-native", "--list", str(inventory), "--sbom", str(sbom), "--digests", str(digests),
                              "--runtime", str(runtime)]) == 0

    components = json.loads(sbom.read_text(encoding="utf-8"))["components"]
    from_sbom = [(c["evidence"]["occurrences"][0]["location"], c["version"]) for c in components if c["name"] == "rust-std"]
    from_record = [(line["file"], line["version"]) for line in _std_lines(built)]
    assert sorted(from_sbom) == sorted(from_record) and len(from_record) == 3
    assert from_record == sorted(from_record, key=lambda item: (item[1], item[0]))


def test_the_other_unscanned_copies_keep_their_lines_and_sort_with_the_rust_std_lines(built, tmp_path: Path) -> None:
    inventory = {**STD_INVENTORY, "libraries": [
        {"name": "zstd", "version": "not determined", "static_in": ["venv/z.so"], "osv": {"none": "no version"}},
        {"name": "BoringSSL", "version": "0.1", "static_in": ["venv/g.so"], "osv": {"none": "x"}},
    ]}

    assert _record_with(built, tmp_path, inventory, checks=(CHECK,)) == 0

    assert [(i["name"], i["version"]) for i in _written(built)["unscanned_native"]] == [
        ("BoringSSL", "0.1"), ("rust-std", "1.100.0"), ("rust-std", "1.92.0"), ("zstd", "not determined"),
    ]
    assert "version_source" not in _written(built)["unscanned_native"][0]


def test_the_record_refuses_a_malformed_toolchain_table(built, tmp_path: Path, capsys) -> None:
    assert _record_with(built, tmp_path, {"libraries": [], "rust_toolchains": {"short": "1.0.0"}}) == 1

    assert "rust_toolchains must map 40-character rustc commits to versions" in capsys.readouterr().err
    assert not (built["out"] / "release-record.json").exists()


# check-manual: the early check of the build script, the same rules as record

def _check_manual(tmp_path: Path, inventory: dict, *checks: object) -> int:
    path = tmp_path / "table.json"
    path.write_text(json.dumps(inventory), encoding="utf-8")
    options = []
    for number, check in enumerate(checks):
        file = tmp_path / f"early{number}.json"
        file.write_text(check if isinstance(check, str) else json.dumps(check), encoding="utf-8")
        options += ["--manual-check", str(file)]
    return records.main(["check-manual", "--inventory", str(path), *options])


def test_check_manual_passes_when_the_checks_name_every_version_of_the_table(tmp_path: Path) -> None:
    assert _check_manual(tmp_path, STD_INVENTORY, CHECK) == 0


def test_check_manual_names_a_table_version_that_no_check_names(tmp_path: Path, capsys) -> None:
    assert _check_manual(tmp_path, STD_INVENTORY, {**CHECK, "versions": ["1.92.0"]}) == 1
    assert "rust-std 1.100.0 has no manual check" in capsys.readouterr().err
    assert _check_manual(tmp_path, STD_INVENTORY) == 1


_REVIEWED_VERSIONS = sorted(set(json.loads((MAC / "native-libraries.json").read_text())["rust_toolchains"].values()))


def test_check_manual_with_the_reviewed_table_passes_when_every_version_is_named(tmp_path: Path) -> None:
    table = json.loads((MAC / "native-libraries.json").read_text())["rust_toolchains"]

    assert _check_manual(tmp_path, {"libraries": [], "rust_toolchains": table}, {**CHECK, "versions": _REVIEWED_VERSIONS}) == 0


@pytest.mark.parametrize("left_out", _REVIEWED_VERSIONS)
def test_check_manual_with_the_reviewed_table_refuses_each_version_that_is_left_out_and_names_only_it(
    tmp_path: Path, capsys, left_out: str,
) -> None:
    import re

    table = json.loads((MAC / "native-libraries.json").read_text())["rust_toolchains"]
    given = [version for version in _REVIEWED_VERSIONS if version != left_out]

    assert _check_manual(tmp_path, {"libraries": [], "rust_toolchains": table}, {**CHECK, "versions": given}) == 1

    assert re.findall(r"rust-std (\S+) has no manual check", capsys.readouterr().err) == [left_out]


@pytest.mark.parametrize(("checks", "message"), RELEASE_FAILURES[1:])
def test_check_manual_applies_the_same_rules_as_record(tmp_path: Path, capsys, checks: tuple, message: str) -> None:
    assert _check_manual(tmp_path, STD_INVENTORY, *checks) == 1

    assert message in capsys.readouterr().err


def test_check_manual_refuses_a_malformed_table(tmp_path: Path, capsys) -> None:
    assert _check_manual(tmp_path, {"libraries": [], "rust_toolchains": {"short": "1.0.0"}}, CHECK) == 1

    assert "rust_toolchains must map 40-character rustc commits to versions" in capsys.readouterr().err


# the build script: the option, the early refusal and the record call

def _script(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess, Path]:
    out = tmp_path / "out"
    model = tmp_path / "model"
    model.mkdir(exist_ok=True)
    result = subprocess.run(
        ["bash", str(MAC / "build_mac_runtime.sh"), "--out", str(out), "--inputs-model", str(model), *args],
        capture_output=True, text=True, check=False, cwd=tmp_path,
    )
    return result, out


def _table_check(tmp_path: Path, **change) -> Path:
    table = json.loads((MAC / "native-libraries.json").read_text())["rust_toolchains"]
    check = {**CHECK, "versions": sorted(set(table.values())), **change}
    path = tmp_path / "hand-check.json"
    path.write_text(json.dumps(check), encoding="utf-8")
    return path


def test_a_release_build_without_a_manual_check_exits_2_before_it_creates_anything(tmp_path: Path) -> None:
    result, out = _script(tmp_path, "--release")

    assert result.returncode == 2
    assert len(result.stderr.strip().splitlines()) == 1 and "--manual-check" in result.stderr
    assert not out.exists() and result.stdout == ""


def test_a_manual_check_without_release_is_refused(tmp_path: Path) -> None:
    result, out = _script(tmp_path, "--manual-check", str(_table_check(tmp_path)))

    assert result.returncode == 2
    assert "--manual-check needs --release" in result.stderr
    assert not out.exists()


@pytest.mark.parametrize(("change", "message"), [
    ({"date": "2999-01-01"}, "date 2999-01-01 is in the future"),
    ({"sources": []}, "sources must be a non-empty list of URLs"),
    ({"by": "someone@example.invalid"}, "by must be a role"),
])
def test_a_release_build_with_a_broken_manual_check_stops_before_any_build_step(
    tmp_path: Path, change: dict, message: str,
) -> None:
    result, out = _script(tmp_path, "--release", "--manual-check", str(_table_check(tmp_path, **change)))

    assert result.returncode == 2
    assert message in result.stderr
    assert not out.exists() and result.stdout == ""


def test_a_release_build_with_a_check_that_misses_a_table_version_stops_and_names_it(tmp_path: Path) -> None:
    table = json.loads((MAC / "native-libraries.json").read_text())["rust_toolchains"]
    versions = sorted(set(table.values()))
    check = tmp_path / "short.json"
    check.write_text(json.dumps({**CHECK, "versions": versions[1:]}), encoding="utf-8")

    result, out = _script(tmp_path, "--release", "--manual-check", str(check))

    assert result.returncode == 2
    assert f"rust-std {versions[0]} has no manual check" in result.stderr
    assert not out.exists()


def test_the_script_checks_every_given_manual_check_early_and_passes_each_one_to_record() -> None:
    commands = _commands()
    assert '    --manual-check) CHECK_ARGS+=(--manual-check "$2"); shift 2 ;;' in commands
    early = commands.index('release_record.py" check-manual')
    assert commands.index('[ -d "$INPUTS_MODEL" ] || {') < early < commands.index('release_record.py" preflight')
    assert early < commands.index('rm -rf "$STAGE"')
    assert 'check-manual "${CHECK_ARGS[@]}" || exit 2' in commands
    record = next(line for line in commands.splitlines() if 'release_record.py" record' in line)
    assert '--runtime "$RT"' in record and '"${CHECK_ARGS[@]}"' in record


# -- crate_sources: where the crate list of each Rust module file comes from ---------------------------------

SITE = "venv/lib/python3.12/site-packages"
INDEX_PATH = b"/work/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/"
PATHS_ONLY = "crate list from registry paths in the binary; no lock file upstream; a lower bound"


def _crate_dist(root: Path, dist: str, version: str, so: str, content: bytes = b"", sbom: dict | None = None) -> None:
    site = root / SITE
    info = site / f"{dist}-{version}.dist-info"
    (info / "sboms").mkdir(parents=True, exist_ok=True)
    (site / so).parent.mkdir(parents=True, exist_ok=True)
    (site / so).write_bytes(MACHO_MAGIC + content)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n\n", encoding="utf-8")
    rows = [f"{so},sha256=x,1"]
    if sbom is not None:
        (info / "sboms" / "x.cdx.json").write_text(json.dumps(sbom), encoding="utf-8")
        rows.append(f"{info.name}/sboms/x.cdx.json,,")
    (info / "RECORD").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _cargo_sbom(*crates: tuple[str, str]) -> dict:
    return {"bomFormat": "CycloneDX", "specVersion": "1.5", "metadata": {"tools": [{"name": "cargo-cyclonedx"}]}, "components": [
        {"type": "library", "name": name, "version": version, "scope": "required", "purl": f"pkg:cargo/{name}@{version}",
         "bom-ref": f"registry+https://github.com/rust-lang/crates.io-index#{name}@{version}"} for name, version in crates]}


def _entries(tmp_path: Path, *entries: dict) -> Path:
    path = tmp_path / "rust-crates.json"
    path.write_text(json.dumps(list(entries)), encoding="utf-8")
    return path


LOCK_ENTRY = {
    "dist": "beta", "version": "2.0",
    "source": {"sdist": "beta-2.0.tar.gz", "sha256": "ab" * 32, "lock": "beta-2.0/Cargo.lock"},
    "crates": [["serde", "1.0.200"]], "first_party": [],
}
PATHS_ONLY_ENTRY = {
    "dist": "gamma", "version": "3.0",
    "source": {"registry_paths_only": PATHS_ONLY, "sdist": "gamma-3.0.tar.gz", "sha256": "cd" * 32, "cargo_toml": "gamma-3.0/Cargo.toml"},
    "dependencies": [["pyo3", "0.29.2"]],
}


def _three_modules(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "crate-runtime"
    _crate_dist(root, "alpha", "1.0", "alpha/_alpha.abi3.so", INDEX_PATH + b"serde-1.0.200/src/lib.rs", _cargo_sbom(("serde", "1.0.200")))
    _crate_dist(root, "beta", "2.0", "beta/_beta.abi3.so", INDEX_PATH + b"serde-1.0.200/src/lib.rs")
    _crate_dist(root, "gamma", "3.0", "gamma/_gamma.abi3.so", INDEX_PATH + b"regex-1.13.1/src/lib.rs")
    return root, _entries(tmp_path, LOCK_ENTRY, PATHS_ONLY_ENTRY)


def test_the_record_names_the_source_of_the_crate_list_of_every_rust_module_file(built, tmp_path: Path) -> None:
    root, rust_crates = _three_modules(tmp_path)
    sbom_sha = hashlib.sha256((root / SITE / "alpha-1.0.dist-info" / "sboms" / "x.cdx.json").read_bytes()).hexdigest()

    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=rust_crates) == 0

    assert _written(built)["crate_sources"] == [
        {"file": f"{SITE}/alpha/_alpha.abi3.so", "dist": "alpha", "version": "1.0", "kind": "wheel-sbom",
         "source": f"wheel SBOM {SITE}/alpha-1.0.dist-info/sboms/x.cdx.json sha256 {sbom_sha}"},
        {"file": f"{SITE}/beta/_beta.abi3.so", "dist": "beta", "version": "2.0", "kind": "cargo-lock",
         "source": f"Cargo.lock beta-2.0/Cargo.lock in beta-2.0.tar.gz sha256 {'ab' * 32}",
         "sdist": "beta-2.0.tar.gz", "sha256": "ab" * 32},
        {"file": f"{SITE}/gamma/_gamma.abi3.so", "dist": "gamma", "version": "3.0", "kind": "registry-paths-only",
         "source": PATHS_ONLY, "sdist": "gamma-3.0.tar.gz", "sha256": "cd" * 32},
    ]


def test_a_runtime_without_rust_module_files_gives_an_empty_crate_sources_list(built, tmp_path: Path) -> None:
    assert _record_with(built, tmp_path, STD_INVENTORY, checks=(CHECK,)) == 0

    assert _written(built)["crate_sources"] == []


def test_the_crate_sources_of_a_built_record_are_what_the_tool_gives_for_the_same_tree(built, tmp_path: Path) -> None:
    import supply_chain

    root, rust_crates = _three_modules(tmp_path)
    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=rust_crates) == 0

    assert _written(built)["crate_sources"] == supply_chain.crate_sources(root, rust_crates)


def test_a_module_file_without_a_source_fails_the_record(built, tmp_path: Path, capsys) -> None:
    root, rust_crates = _three_modules(tmp_path)
    _crate_dist(root, "delta", "4.0", "delta/_delta.abi3.so", INDEX_PATH + b"serde-1.0.200/src/lib.rs")

    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=rust_crates) == 1

    assert f"{SITE}/delta/_delta.abi3.so" in capsys.readouterr().err
    assert not (built["out"] / "release-record.json").exists()


def test_a_module_file_of_a_listed_dist_has_a_line_also_when_its_bytes_show_no_crate(built, tmp_path: Path) -> None:
    root = tmp_path / "crate-runtime"
    _crate_dist(root, "beta", "2.0", "beta/_beta.abi3.so", b"no registry path in these bytes")
    rust_crates = _entries(tmp_path, {**LOCK_ENTRY, "crates": []})

    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=rust_crates) == 0

    assert [(item["file"], item["kind"]) for item in _written(built)["crate_sources"]] == [(f"{SITE}/beta/_beta.abi3.so", "cargo-lock")]


def test_a_registry_paths_only_module_whose_bytes_show_no_registry_path_fails_the_record(built, tmp_path: Path, capsys) -> None:
    root = tmp_path / "crate-runtime"
    _crate_dist(root, "gamma", "3.0", "gamma/_gamma.abi3.so", b"the registry paths are gone")

    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=_entries(tmp_path, PATHS_ONLY_ENTRY)) == 1

    err = capsys.readouterr().err
    assert f"{SITE}/gamma/_gamma.abi3.so" in err and "lower bound" in err
    assert not (built["out"] / "release-record.json").exists()


def test_a_module_file_that_no_dist_info_lists_fails_the_record(built, tmp_path: Path, capsys) -> None:
    root, rust_crates = _three_modules(tmp_path)
    (root / SITE / "stray").mkdir()
    (root / SITE / "stray" / "_stray.so").write_bytes(MACHO_MAGIC + INDEX_PATH + b"serde-1.0.200/src/lib.rs")

    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=rust_crates) == 1

    err = capsys.readouterr().err
    assert f"{SITE}/stray/_stray.so" in err and "no crate list source" in err


def test_the_record_fails_for_a_crate_that_the_bytes_show_and_the_list_lacks(built, tmp_path: Path, capsys) -> None:
    root, rust_crates = _three_modules(tmp_path)
    (root / SITE / "beta" / "_beta.abi3.so").write_bytes(MACHO_MAGIC + INDEX_PATH + b"other-9.9.9/src/lib.rs")

    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=rust_crates) == 1

    assert "other 9.9.9" in capsys.readouterr().err


def test_the_record_fails_for_an_entry_whose_version_is_not_the_installed_one(built, tmp_path: Path, capsys) -> None:
    root, _ = _three_modules(tmp_path)
    rust_crates = _entries(tmp_path, {**LOCK_ENTRY, "version": "2.1"}, PATHS_ONLY_ENTRY)

    assert _record_with(built, tmp_path, {"libraries": []}, runtime=root, rust_crates=rust_crates) == 1

    assert "2.1" in capsys.readouterr().err


def test_a_changed_licence_index_changes_the_record_and_a_missing_one_stops_it(built, capsys) -> None:
    out = built["out"]
    runtime = out / "stage" / "runtime"
    first = built["record"]["licences_index_sha256"]
    (runtime / "licenses" / "index.json").write_text(LICENCES_INDEX + " ")
    assert records.main(["record", str(out), "--runtime", str(runtime)]) == 0
    assert json.loads((out / "release-record.json").read_text())["licences_index_sha256"] != first
    (runtime / "licenses" / "index.json").unlink()
    (out / "release-record.json").unlink()
    assert records.main(["record", str(out), "--runtime", str(runtime)]) == 1
    assert "licenses/index.json" in capsys.readouterr().err
    assert not (out / "release-record.json").exists()


def test_a_changed_rust_crates_json_changes_the_source_record(tmp_path) -> None:
    mac = tmp_path / "mac"
    mac.mkdir()
    for name in records.PIN_FILES:
        (mac / name).write_text(name)
    (mac / "build.sh").write_text("script")

    def run(argv):
        return (0, "") if "status" in argv else (0, "a" * 40 if "HEAD" in argv else str(tmp_path))

    before = records.source_record(tmp_path, mac / "build.sh", mac, run)
    assert "rust-crates.json" in before["pin_files"]
    (mac / "rust-crates.json").write_text("another crate list")
    after = records.source_record(tmp_path, mac / "build.sh", mac, run)
    assert after["pin_files"]["rust-crates.json"] != before["pin_files"]["rust-crates.json"]
    assert after != before

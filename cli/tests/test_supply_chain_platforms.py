"""release-supply-chain.yml: one SBOM, scan and VEX per platform of a multi-platform image.

The plan job splits an image index with more than one platform into its platform images. Its step runs here in bash
against a stubbed docker, with the real tools/release/image_platforms.py and jq.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release-supply-chain.yml"
TOOL = ROOT / "tools" / "release" / "image_platforms.py"


def _jobs() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _step(job: str, name: str) -> dict:
    return next(step for step in _jobs()[job]["steps"] if step.get("name") == name)


def _git_bash() -> str | None:
    bash = shutil.which("bash")
    # On Windows, System32's bash.exe starts a WSL distribution: never that one.
    if bash is None or (sys.platform == "win32" and "\\git\\" not in bash.lower()):
        return None
    return bash


def _image(arch: str) -> dict:
    digest = "sha256:" + {"amd64": "a", "arm64": "b"}[arch] * 64
    return {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": digest, "size": 1,
            "platform": {"os": "linux", "architecture": arch}}


ATTESTATION = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": "sha256:" + "f" * 64, "size": 1,
               "platform": {"os": "unknown", "architecture": "unknown"},
               "annotations": {"vnd.docker.reference.type": "attestation-manifest"}}


def _index(*entries: dict) -> bytes:
    return json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                       "manifests": list(entries)}).encode()


def _run(tmp_path: Path, manifests: dict[str, bytes], digests: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run the plan job's subject step for the images in ``manifests`` (reference -> raw index bytes)."""
    bash = _git_bash()
    if bash is None or shutil.which("jq") is None:
        pytest.skip("no Git bash or jq here")
    work = tmp_path / "work"
    (work / ".release-tools" / "tools" / "release").mkdir(parents=True)
    shutil.copy(TOOL, work / ".release-tools" / "tools" / "release" / TOOL.name)
    bin_dir = tmp_path / "bin"
    store = tmp_path / "store"
    bin_dir.mkdir()
    store.mkdir()
    resolved = {}
    for ref, raw in manifests.items():
        digest = (digests or {}).get(ref) or "sha256:" + hashlib.sha256(raw).hexdigest()
        resolved[ref] = digest
        (store / digest.removeprefix("sha256:")).write_bytes(raw)
    (tmp_path / "resolve.json").write_text(json.dumps(resolved), encoding="utf-8")
    # `docker buildx imagetools inspect REF --format '{{json .Manifest}}'` and `... inspect --raw REPO@DIGEST` only.
    (bin_dir / "docker").write_text(
        "#!/usr/bin/env bash\n"
        '[ "$1 $2 $3" = "buildx imagetools inspect" ] || exit 9\n'
        'if [ "$4" = "--raw" ]; then cat "$STORE/${5##*@sha256:}"; exit; fi\n'
        '[ "$5 $6" = "--format {{json .Manifest}}" ] || exit 9\n'
        'jq -c --arg r "$4" \'{digest: .[$r]}\' "$RESOLVE"\n',
        encoding="utf-8", newline="\n",
    )
    (bin_dir / "python3").write_text(f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n',
                                     encoding="utf-8", newline="\n")
    for stub in bin_dir.iterdir():
        # Linux bash skips a file without the execute bit and runs the real docker and python3 instead.
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STORE": str(store), "RESOLVE": str(tmp_path / "resolve.json"), "PATTERNS": "", "DRY_RUN": "true",
        "IMAGES": "\n".join(manifests), "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    return subprocess.run([bash, "-c", _step("plan", "Select the files and resolve the images")["run"]], cwd=work,
                          env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)


def _output(tmp_path: Path, key: str):
    lines = (tmp_path / "out").read_text(encoding="utf-8").splitlines()
    return json.loads(next(line for line in lines if line.startswith(f"{key}="))[len(key) + 1:])


def _matrix(tmp_path: Path) -> list[dict]:
    return _output(tmp_path, "matrix")["include"]


def test_a_multi_platform_index_becomes_one_subject_per_platform(tmp_path: Path) -> None:
    gateway = _index(_image("amd64"), _image("arm64"), ATTESTATION, ATTESTATION)
    base = _index(_image("amd64"), ATTESTATION)
    result = _run(tmp_path, {"ghcr.io/fadenstack/gateway:0.7.5": gateway, "ghcr.io/fadenstack/base:0.7.5": base})
    assert result.returncode == 0, result.stdout + result.stderr
    index = "sha256:" + hashlib.sha256(gateway).hexdigest()
    assert _matrix(tmp_path) == [
        {"id": "i0", "kind": "image", "name": "ghcr.io/fadenstack/gateway:0.7.5 (linux/amd64)", "path": "",
         "repo": "ghcr.io/fadenstack/gateway", "digest": "sha256:" + "a" * 64, "index": index,
         "platform": "linux/amd64"},
        {"id": "i1", "kind": "image", "name": "ghcr.io/fadenstack/gateway:0.7.5 (linux/arm64)", "path": "",
         "repo": "ghcr.io/fadenstack/gateway", "digest": "sha256:" + "b" * 64, "index": index,
         "platform": "linux/arm64"},
        # One platform and its attestation: as before, the index is the subject; syft gets the platform.
        {"id": "i2", "kind": "image", "name": "ghcr.io/fadenstack/base:0.7.5", "path": "",
         "repo": "ghcr.io/fadenstack/base", "digest": "sha256:" + hashlib.sha256(base).hexdigest(), "index": "",
         "platform": "linux/amd64"},
    ]
    assert _output(tmp_path, "indexes") == [
        {"id": "x0", "name": "ghcr.io/fadenstack/gateway:0.7.5", "repo": "ghcr.io/fadenstack/gateway", "index": index},
    ]


def test_an_image_manifest_stays_one_subject_without_a_platform(tmp_path: Path) -> None:
    image = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "config": {}, "layers": []}).encode()
    result = _run(tmp_path, {"ghcr.io/fadenstack/mcp:0.7.5": image})
    assert result.returncode == 0, result.stdout + result.stderr
    assert [(s["digest"], s["index"], s["platform"]) for s in _matrix(tmp_path)] == [
        ("sha256:" + hashlib.sha256(image).hexdigest(), "", ""),
    ]
    assert _output(tmp_path, "indexes") == []


def test_an_index_that_does_not_hash_to_its_digest_stops_the_plan(tmp_path: Path) -> None:
    gateway = _index(_image("amd64"), _image("arm64"))
    result = _run(tmp_path, {"ghcr.io/fadenstack/gateway:0.7.5": gateway},
                  digests={"ghcr.io/fadenstack/gateway:0.7.5": "sha256:" + "0" * 64})
    assert result.returncode != 0
    assert "do not hash" in result.stderr
    assert "matrix=" not in ((tmp_path / "out").read_text(encoding="utf-8") if (tmp_path / "out").exists() else "")


def test_syft_gets_the_platform_and_only_a_split_image_names_it() -> None:
    run = _step("analyze", "Make and check the SBOM")
    assert run["env"]["PLATFORM"] == "${{ matrix.platform }}"
    assert run["env"]["INDEX"] == "${{ matrix.index }}"
    assert '"$SYFT" "registry:$REPO@$DIGEST" "${platform[@]}"' in run["run"]
    assert 'if [ -n "$INDEX" ]; then arch=(--platform "$PLATFORM"); fi' in run["run"]
    assert '--licence "$LICENCE" "${arch[@]}"' in run["run"]


def test_a_platform_image_is_signed_and_its_index_only_after_every_platform() -> None:
    publish = _jobs()["publish"]["steps"]
    provenance = next(s for s in publish if "attest-build-provenance" in s.get("uses", ""))
    assert "matrix.index == ''" in provenance["if"]
    assert provenance["with"]["subject-digest"] == "${{ matrix.kind == 'image' && matrix.digest || '' }}"
    sbom = next(s for s in publish if "attest-sbom" in s.get("uses", ""))
    assert "matrix.index" not in sbom["if"]
    sign = _step("publish", "Sign, attest and write the SLSA provenance")
    assert '[ "$ATTEST_GITHUB" != true ] && [ -z "$INDEX" ]' in sign["run"]
    assert "$REPO@$INDEX" not in sign["run"]

    job = _jobs()["publish-index"]
    assert job["needs"] == ["plan", "publish"]
    assert "needs.plan.outputs.indexes != '[]'" in job["if"]
    assert "always()" not in job["if"] and "failure()" not in job["if"]
    assert job["strategy"]["matrix"]["include"] == "${{ fromJSON(needs.plan.outputs.indexes) }}"
    attest = next(s for s in job["steps"] if "attest-build-provenance" in s.get("uses", ""))
    assert attest["with"]["subject-digest"] == "${{ matrix.index }}"
    run = next(s for s in job["steps"] if s.get("name") == "Sign the index and write the SLSA provenance")["run"]
    assert 'cosign sign "${args[@]}" "$REPO@$INDEX"' in run
    assert '--subject-digest "$REPO=$INDEX"' in run
    cleanup = next(s for s in job["steps"] if s.get("name") == "Remove the signing key")
    assert cleanup["if"].startswith("${{ always()")
    # The signature first, the provenance a check of the tag finds last.
    names = [s.get("name") for s in job["steps"]]
    assert names.index("Sign the index and write the SLSA provenance") < names.index("GitHub attestations (build provenance)")


def test_the_plan_reads_the_platforms_with_the_pinned_tools() -> None:
    checkout = _step("plan", "Check out the release tools")
    assert checkout["with"]["ref"] == "${{ inputs.tools_ref }}"
    assert checkout["with"]["persist-credentials"] is False
    names = [step.get("name") for step in _jobs()["plan"]["steps"]]
    assert names.index("Check out the release tools") < names.index("Select the files and resolve the images")

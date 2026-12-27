"""The base that other releases pin by digest is signed and attested where it is built, and only there."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

if not (WORKFLOWS / "docker-publish.yml").exists():  # the CLI's own sdist has no workflows
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)

GOOD_DIGEST = "sha256:" + "0" * 64
IDENTITY_PREFIX = r"^https://github\.com/fadenstack/fadenstack/\.github/workflows/docker-publish\.yml@"


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _sign_job() -> dict:
    return _load("docker-publish.yml")["jobs"]["sign-base"]


def _step(job: dict, name: str) -> dict:
    (step,) = [s for s in job["steps"] if s.get("name") == name]
    return step


def _uses(job: dict, action: str) -> str:
    (ref,) = [s["uses"] for s in job["steps"] if s.get("uses", "").startswith(action + "@")]
    return ref


def test_only_the_sign_job_holds_the_signing_grants() -> None:
    jobs = _load("docker-publish.yml")["jobs"]
    for grant in ("id-token", "attestations"):
        holders = [name for name, job in jobs.items() if (job.get("permissions") or {}).get(grant) == "write"]
        assert holders == ["sign-base"], grant
    assert _sign_job()["permissions"] == {"id-token": "write", "attestations": "write", "packages": "write"}
    assert _load("docker-publish.yml")["permissions"] == {"contents": "read"}


def test_only_a_push_or_a_manual_run_starts_the_workflow() -> None:
    """No trigger that runs with main's ref for someone else's change (pull_request_target, workflow_run)."""
    triggers = _load("docker-publish.yml")[True]
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"], "tags": ["v*", "core-v*"]}


def test_no_run_block_reads_a_dispatch_input_directly() -> None:
    """A manual run's inputs reach scripts through env only, so they cannot become code in a run on main."""
    for name, job in _load("docker-publish.yml")["jobs"].items():
        for step in job.get("steps", []):
            assert "github.event.inputs" not in step.get("run", ""), (name, step.get("name"))


def test_the_sign_job_checks_out_nothing() -> None:
    assert not [s for s in _sign_job()["steps"] if s.get("uses", "").startswith("actions/checkout@")]


def _index_step() -> dict:
    (step,) = [s for s in _load("docker-build-reusable.yml")["jobs"]["merge"]["steps"] if s.get("id") == "index"]
    return step


def test_the_reusable_build_hands_on_the_digest_of_the_index_it_pushed() -> None:
    # Each platform's image is pushed by digest only; the merge job joins them into one index and tags it. A release
    # pins the index's digest, so the index is what gets signed, not one platform's image.
    reusable = _load("docker-build-reusable.yml")
    call = reusable[True]["workflow_call"]  # PyYAML reads the key `on` as true
    assert call["outputs"]["digest"]["value"] == "${{ jobs.merge.outputs.digest }}"
    assert "build-and-push" not in reusable["jobs"]
    job = reusable["jobs"]["merge"]
    assert job["needs"] == ["prepare", "build"]
    assert job["outputs"] == {"digest": "${{ steps.index.outputs.digest }}"}
    names = [s.get("name") for s in job["steps"]]
    assert names.index("Create the image index and push its tags") < names.index("Inspect the index")
    assert _index_step()["name"] == "Inspect the index"
    assert _index_step()["env"]["VERSION"] == "${{ needs.prepare.outputs.version }}"


def _fake_docker(tmp_path: Path, manifest: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    # Only `docker buildx imagetools inspect IMAGE:VERSION [--format '{{json .Manifest}}']` is expected.
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$CALLS"\n'
        '[ "$1 $2 $3" = "buildx imagetools inspect" ] || exit 9\n'
        'if [ "${5:-} ${6:-}" = "--format {{json .Manifest}}" ]; then printf \'%s\\n\' "$MANIFEST"; else echo "Name: $4"; fi\n',
        encoding="utf-8",
        newline="\n",
    )
    docker.chmod(0o755)
    return {
        **os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "MANIFEST": manifest,
        "CALLS": str(tmp_path / "calls"), "GITHUB_OUTPUT": str(tmp_path / "out"),
        "IMAGE": "ghcr.io/fadenstack/base", "VERSION": "0.7.5",
    }


INDEX_CASES = [
    ('{"mediaType":"application/vnd.oci.image.index.v1+json","digest":"' + GOOD_DIGEST + '","size":1609}', 0),
    ('{"mediaType":"application/vnd.oci.image.index.v1+json","size":1609}', 1),
    ('{"digest":"sha256:' + "0" * 63 + '"}', 1),
    ('{"digest":"sha256:' + "0" * 64 + 'x"}', 1),
    ('{"digest":"' + GOOD_DIGEST + '\\nsha256:' + "1" * 64 + '"}', 1),
    ("not json", 1),
]


@pytest.mark.parametrize(("manifest", "code"), INDEX_CASES)
def test_the_index_step_writes_the_digest_of_the_tag_it_pushed(tmp_path: Path, manifest: str, code: int) -> None:
    bash = _git_bash()
    if bash is None or shutil.which("jq") is None:
        pytest.skip("no bash or jq here")
    env = _fake_docker(tmp_path, manifest)
    result = subprocess.run(
        [bash, "-c", _index_step()["run"]], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        check=False,
    )
    assert (result.returncode == 0) == (code == 0), result.stdout + result.stderr
    out = tmp_path / "out"
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert all(c.startswith("buildx imagetools inspect ghcr.io/fadenstack/base:0.7.5") for c in calls)
    if code == 0:
        assert out.read_text(encoding="utf-8") == f"digest={GOOD_DIGEST}\n"
    else:
        assert not out.exists() or out.read_text(encoding="utf-8") == ""


def test_the_sign_job_signs_the_base_by_the_digest_the_base_job_pushed() -> None:
    job = _sign_job()
    assert job["needs"] == "base"
    assert job["env"]["IMAGE"] == "ghcr.io/fadenstack/base"
    assert job["env"]["DIGEST"] == "${{ needs.base.outputs.digest }}"
    sign = _step(job, "Sign the base by its digest (keyless)")["run"]
    assert sign.strip() == 'cosign sign "$IMAGE@$DIGEST"'
    attest = _step(job, "GitHub attestation (build provenance)")["with"]
    assert attest["subject-name"] == "${{ env.IMAGE }}"
    assert attest["subject-digest"] == "${{ env.DIGEST }}"
    assert attest["push-to-registry"] is True
    # Never by tag: a tag can move between the push and the signature.
    text = yaml.safe_dump(job)
    assert "github.sha" not in text and "base:" not in text


def test_the_signing_tools_are_pinned_as_in_the_release_supply_chain() -> None:
    supply = _load("release-supply-chain.yml")
    pinned = {
        step["uses"]
        for job in supply["jobs"].values()
        for step in job.get("steps", [])
        if "uses" in step
    }
    job = _sign_job()
    for action in ("sigstore/cosign-installer", "actions/attest-build-provenance", "docker/login-action"):
        assert _uses(job, action) in pinned, action
    assert job["env"]["COSIGN_VERSION"] == supply["env"]["COSIGN_VERSION"]


def test_the_job_runs_for_the_release_packages_from_main_or_a_release_tag_only() -> None:
    assert _sign_job()["if"] == (
        "(github.event.inputs.registry || 'ghcr.io/fadenstack') == 'ghcr.io/fadenstack' && "
        "(github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v') || "
        "startsWith(github.ref, 'refs/tags/core-v'))"
    )


def test_the_check_asks_what_a_verifier_downstream_asks() -> None:
    """This workflow at main or a release tag (the policy, not this run's own ref), from this commit."""
    run = _step(_sign_job(), "Check the signature and the attestation")["run"]
    assert f'identity="{IDENTITY_PREFIX}${{REF_PATTERN#^}}"' in run
    assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in run
    assert '--certificate-identity-regexp "$identity"' in run
    assert "--certificate-github-workflow-repository fadenstack/fadenstack" in run
    assert '--certificate-github-workflow-sha "$GITHUB_SHA"' in run
    assert '--repo fadenstack/fadenstack --cert-identity-regex "$identity"' in run
    assert '--source-digest "$GITHUB_SHA"' in run and "--deny-self-hosted-runners" in run
    assert "GITHUB_REF\"" not in run  # never this run's own ref


@pytest.mark.parametrize(
    ("ref", "signed"),
    [
        ("refs/heads/main", True), ("refs/tags/v0.7.5", True), ("refs/tags/v0.7.4.1", True),
        ("refs/tags/core-v0.7.5", True), ("refs/tags/v0.8.0rc1", True), ("refs/tags/v9.9.9-x", False),
        ("refs/tags/v0.7.5.1.2", False), ("refs/heads/main-old", False), ("refs/pull/1/merge", False),
    ],
)
def test_the_identity_a_verifier_checks(ref: str, signed: bool) -> None:
    identity = IDENTITY_PREFIX + _sign_job()["env"]["REF_PATTERN"].removeprefix("^")
    san = "https://github.com/fadenstack/fadenstack/.github/workflows/docker-publish.yml@" + ref
    assert (re.search(identity, san) is not None) == signed
    other = "https://github.com/fadenstack/fadenstack/.github/workflows/ci.yml@" + ref
    assert re.search(identity, other) is None


GUARD_CASES = [
    ("ghcr.io/fadenstack", "refs/heads/main", GOOD_DIGEST, 0),
    ("ghcr.io/fadenstack", "refs/tags/v9.9.9-x", GOOD_DIGEST, 1),
    ("ghcr.io/fadenstack", "refs/tags/v0.7.5", GOOD_DIGEST, 0),
    ("ghcr.io/fadenstack", "refs/tags/v0.7.4.1", GOOD_DIGEST, 0),
    ("ghcr.io/fadenstack", "refs/tags/core-v0.7.5", GOOD_DIGEST, 0),
    ("ghcr.io/fadenstack", "refs/tags/v0.8.0rc1", GOOD_DIGEST, 0),
    ("ghcr.io/fadenstack/test", "refs/heads/main", GOOD_DIGEST, 1),
    ("ghcr.io/fadenstack", "refs/heads/ci/arm64-images", GOOD_DIGEST, 1),
    ("ghcr.io/fadenstack", "refs/heads/main-old", GOOD_DIGEST, 1),
    ("ghcr.io/fadenstack", "refs/tags/vtest", GOOD_DIGEST, 1),
    ("ghcr.io/fadenstack", "refs/heads/main", "", 1),
    ("ghcr.io/fadenstack", "refs/heads/main", "sha256:abc", 1),
]


def test_the_guard_comes_first() -> None:
    assert _sign_job()["steps"][0]["name"] == "Only the release packages, from main or a release tag"


@pytest.mark.parametrize(("registry", "ref", "digest", "code"), GUARD_CASES)
def test_the_guards_ref_pattern(registry: str, ref: str, digest: str, code: int) -> None:
    """The same pattern, read by Python: bash's =~ and Python agree on this one."""
    run = _sign_job()["steps"][0]["run"]
    assert '[[ "$GITHUB_REF" =~ $REF_PATTERN ]]' in run
    pattern = _sign_job()["env"]["REF_PATTERN"]
    (digest_pattern,) = re.findall(r'\[\[ "\$DIGEST" =~ (\S+) \]\]', run)
    allowed = (
        registry == "ghcr.io/fadenstack" and re.search(pattern, ref) is not None
        and re.search(digest_pattern, digest) is not None
    )
    assert allowed == (code == 0)


def _git_bash() -> str | None:
    bash = shutil.which("bash")
    # On Windows, System32's bash.exe starts a WSL distribution: never that one.
    if bash is None or (sys.platform == "win32" and "\\git\\" not in bash.lower()):
        return None
    return bash


@pytest.mark.parametrize(("registry", "ref", "digest", "code"), GUARD_CASES)
def test_the_guard_refuses_test_paths_other_refs_and_a_missing_digest(
    registry: str, ref: str, digest: str, code: int
) -> None:
    bash = _git_bash()
    if bash is None:
        pytest.skip("no bash here")
    run = _sign_job()["steps"][0]["run"]
    pattern = _sign_job()["env"]["REF_PATTERN"]
    for event in ("push", "workflow_dispatch", "pull_request_target", "workflow_run"):
        env = {
            **os.environ, "REGISTRY": registry, "GITHUB_REF": ref, "DIGEST": digest,
            "GITHUB_EVENT_NAME": event, "REF_PATTERN": pattern,
        }
        result = subprocess.run(
            [bash, "-c", run], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
        )
        expected = code if event in ("push", "workflow_dispatch") else 1
        assert result.returncode == expected, (event, result.stdout + result.stderr)

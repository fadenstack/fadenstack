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


def test_the_sign_job_checks_out_nothing() -> None:
    assert not [s for s in _sign_job()["steps"] if s.get("uses", "").startswith("actions/checkout@")]


def test_the_reusable_build_hands_on_the_digest_it_pushed() -> None:
    reusable = _load("docker-build-reusable.yml")
    call = reusable[True]["workflow_call"]  # PyYAML reads the key `on` as true
    assert call["outputs"]["digest"]["value"] == "${{ jobs.build-and-push.outputs.digest }}"
    job = reusable["jobs"]["build-and-push"]
    assert job["outputs"] == {"digest": "${{ steps.build.outputs.digest }}"}
    (build,) = [s for s in job["steps"] if s.get("id") == "build"]
    assert build["uses"].startswith("docker/build-push-action@")
    assert build["with"]["push"] is True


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
    condition = _sign_job()["if"]
    assert "(github.event.inputs.registry || 'ghcr.io/fadenstack') == 'ghcr.io/fadenstack'" in condition
    assert "github.ref == 'refs/heads/main'" in condition
    assert "startsWith(github.ref, 'refs/tags/v')" in condition
    assert "startsWith(github.ref, 'refs/tags/core-v')" in condition


def test_the_check_verifies_this_workflows_identity_at_this_ref() -> None:
    run = _step(_sign_job(), "Check the signature and the attestation")["run"]
    assert 'workflow="$GITHUB_REPOSITORY/.github/workflows/docker-publish.yml"' in run
    assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in run
    assert '--certificate-identity "https://github.com/$workflow@$GITHUB_REF"' in run
    assert '--signer-workflow "$workflow"' in run and '--source-ref "$GITHUB_REF"' in run


GUARD_CASES = [
    ("ghcr.io/fadenstack", "refs/heads/main", GOOD_DIGEST, 0),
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
    (pattern,) = re.findall(r'\[\[ "\$GITHUB_REF" =~ (\S+) \]\]', run)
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
    env = {**os.environ, "REGISTRY": registry, "GITHUB_REF": ref, "DIGEST": digest}
    result = subprocess.run(
        [bash, "-c", run], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )
    assert result.returncode == code, result.stdout + result.stderr

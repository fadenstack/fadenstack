"""A fix release (0.7.4.1, tag v0.7.4.1) is a final release to every release workflow, as 0.7.4 is.

The workflows check versions with bash regexes and name images with metadata-action patterns. A pattern that
knows three parts only turns a fix release into a pre-release, leaves `latest` behind, or stops the SBOM job.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

if not WORKFLOWS.is_dir():  # the CLI's own sdist has no workflows
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)
#: `[[ "$VAR" =~ ^...$ ]]` in a workflow's shell steps.
CHECK = re.compile(r'"\$(?P<var>[A-Z_]+)" =~ (?P<pattern>\^\S+\$)')
#: metadata-action's `type=match,pattern=...,group=1`.
MATCH = re.compile(r"type=match,pattern=(?P<pattern>\S+?),group=1")


def _checks(workflow: str) -> list[tuple[str, str]]:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    return [(found["var"], found["pattern"]) for found in CHECK.finditer(text)]


def _as(var: str, version: str) -> str:
    return {"TAG": f"v{version}", "GITHUB_REF": f"refs/tags/v{version}"}.get(var, version)


def test_the_cli_release_takes_a_fix_release_as_final() -> None:
    checks = [(var, pattern) for var, pattern in _checks("cli-release.yml") if "[0-9]" in pattern]
    assert len(checks) == len(("prerelease", "finish", "feed-again", "supply-chain-again"))
    for var, pattern in checks:
        assert re.fullmatch(pattern, _as(var, "0.7.4.1")), (var, pattern)
        assert re.fullmatch(pattern, _as(var, "0.7.4")), (var, pattern)
        assert not re.fullmatch(pattern, _as(var, "0.7.5rc1")), (var, pattern)


def _sbom_version_checks() -> tuple[str, str]:
    """The SBOM job's two version checks: a runtime image built by hand, then every other release."""
    by_hand, released = [pattern for var, pattern in _checks("sbom-release.yml") if var == "VERSION"]
    return by_hand, released


def test_the_sbom_job_takes_a_fix_release() -> None:
    _, pattern = _sbom_version_checks()
    for version in ("0.7.4", "0.7.4.1", "0.7.5rc1", "2.58.0-vllm0.29.0"):
        assert re.fullmatch(pattern, version), version


def test_the_sbom_job_takes_a_runtime_image_built_by_hand() -> None:
    by_hand, released = _sbom_version_checks()
    for version in ("ray2.58-vllm0.31.0", "ray2.58-vllm0.31.0-2"):
        assert re.fullmatch(by_hand, version), version
        assert not re.fullmatch(released, version), version
    for version in ("2.58.0-1", "ray2.58-vllm0.31.0-2;x", "vray2.58-vllm0.31.0", "ray2.58-vllm0.31.0-rc1"):
        assert not re.fullmatch(by_hand, version), version


def test_the_release_tag_of_a_runtime_built_by_hand_starts_no_image_build() -> None:
    text = (WORKFLOWS / "sbom-release.yml").read_text(encoding="utf-8")
    assert '[[ "$TAG" = "runtime-$VERSION" ]]' in text
    images = (WORKFLOWS / "runtime-image-release.yml").read_text(encoding="utf-8")
    trigger = re.search(r'tags:\s*\n\s*- "(?P<glob>[^"]+)"', images)
    assert trigger and trigger["glob"] == "runtime-v*"
    assert not fnmatch.fnmatchcase("runtime-ray2.58-vllm0.31.0-2", trigger["glob"])


def test_the_sbom_job_names_the_platform_of_each_runtime_image() -> None:
    text = (WORKFLOWS / "sbom-release.yml").read_text(encoding="utf-8")
    assert "for image in gb10:linux/arm64 x86_64:linux/amd64; do" in text
    assert '--platform "${image#*:}"' in text


@pytest.mark.parametrize("tag", ["v0.7.4.1", "core-v0.7.4.1"])
def test_images_of_a_fix_release_move_latest_and_the_minor_tag(tag: str) -> None:
    (final,) = [pattern for var, pattern in _checks("docker-build-reusable.yml") if var == "GITHUB_REF"]
    assert re.fullmatch(final, f"refs/tags/{tag}")
    assert not re.fullmatch(final, f"refs/tags/{tag}rc1")
    text = (WORKFLOWS / "docker-build-reusable.yml").read_text(encoding="utf-8")
    names = {found.group(1) for found in (re.match(m["pattern"], tag) for m in MATCH.finditer(text)) if found}
    assert names == {"0.7.4.1", "0.7"}

"""Each published image says what it is: its own title and description, on the image index and in its Dockerfile.

GHCR shows a package's description from the image's OCI annotations; our images are indexes (the image and its SBOM
attestation), and for an index it reads the index's annotations. ``docker-publish.yml`` gives every image its title
and description, and ``docker-build-reusable.yml`` writes them as labels and as annotations on the manifest and the
index. The same keys are LABELs in each Dockerfile's published stage, for images built anywhere else (a test server
building a release itself); this keeps the two equal, so neither drifts.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
PUBLISH = WORKFLOWS / "docker-publish.yml"
REUSABLE = WORKFLOWS / "docker-build-reusable.yml"
SOURCE = "https://github.com/fadenstack/fadenstack"
RELEASE_REGISTRY = "ghcr.io/fadenstack"
TEST_NOTE = "Test build from a branch. Not a release: no support and no security updates. Do not install."

if not PUBLISH.exists():  # the CLI's own sdist has no workflows
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)


def _images() -> list[dict[str, str]]:
    """Every image docker-publish.yml builds, with the reusable workflow's inputs (matrix rows expanded)."""
    jobs = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))["jobs"]
    images = []
    for name, job in jobs.items():
        if job.get("uses") != "./.github/workflows/docker-build-reusable.yml":
            continue
        rows = (job.get("strategy") or {}).get("matrix", {}).get("include") or [{}]
        for row in rows:
            inputs = {}
            for key, value in job["with"].items():
                value = str(value)
                for field, field_value in row.items():
                    value = value.replace("${{ matrix.%s }}" % field, str(field_value))
                inputs[key] = value
            inputs["job"] = name + (f"[{row['variant']}]" if "variant" in row else "")
            images.append(inputs)
    return images


def _stage_labels(dockerfile: Path, target: str | None) -> dict[str, str]:
    """The LABELs set in one stage of a Dockerfile (the last stage when no target is named)."""
    text = re.sub(r"\\\r?\n", " ", dockerfile.read_text(encoding="utf-8"))
    stages: list[tuple[str | None, dict[str, str]]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        word, _, rest = line.partition(" ")
        if word.upper() == "FROM":
            match = re.search(r"\s+AS\s+(\S+)\s*$", rest, re.IGNORECASE)
            stages.append((match.group(1) if match else None, {}))
        elif word.upper() == "LABEL":
            for pair in shlex.split(rest):
                key, _, value = pair.partition("=")
                stages[-1][1][key] = value
    if target is None:
        return stages[-1][1]
    for name, labels in stages:
        if name == target:
            return labels
    raise AssertionError(f"{dockerfile} has no stage {target}")


IMAGES = _images()


def test_every_image_is_built_with_its_own_title_and_description() -> None:
    services = {image["job"] for image in IMAGES}
    assert services == {
        "base", "gateway", "backend", "frontend", "pii", "pii-neural[cpu]", "pii-neural[gpu]", "mcp", "skills"
    }
    descriptions = [image["description"] for image in IMAGES]
    titles = [image["title"] for image in IMAGES]
    assert len(set(descriptions)) == len(IMAGES), "an image reuses another's description"
    assert len(set(titles)) == len(IMAGES), "an image reuses another's title"


@pytest.mark.parametrize("image", IMAGES, ids=[image["job"] for image in IMAGES])
def test_the_description_is_what_ghcr_takes(image: dict[str, str]) -> None:
    # GitHub: plain text, at most 512 characters. A newline would split metadata-action's key=value lists, and
    # metadata-action reads "#" as the start of a comment.
    for text in (image["title"], image["description"]):
        assert text and text == text.strip()
        assert "\n" not in text and "#" not in text and "${{" not in text
    assert len(image["description"]) <= 512


@pytest.mark.parametrize("image", IMAGES, ids=[image["job"] for image in IMAGES])
def test_the_dockerfile_labels_its_published_stage_the_same(image: dict[str, str]) -> None:
    labels = _stage_labels(ROOT / image["context"] / "Dockerfile", image.get("target"))
    assert labels.get("org.opencontainers.image.title") == image["title"]
    assert labels.get("org.opencontainers.image.description") == image["description"]
    assert labels.get("org.opencontainers.image.source") == SOURCE
    assert labels.get("org.opencontainers.image.licenses") == image.get("licenses", "Apache-2.0")


def test_the_reusable_workflow_annotates_the_index() -> None:
    workflow = yaml.safe_load(REUSABLE.read_text(encoding="utf-8"))
    inputs = workflow[True]["workflow_call"]["inputs"]  # PyYAML reads the key "on" as True
    assert inputs["title"]["required"] and inputs["description"]["required"]
    assert inputs["licenses"]["default"] == "Apache-2.0"
    jobs = workflow["jobs"]
    steps = jobs["prepare"]["steps"]  # once, for every platform
    meta = next(step for step in steps if step.get("id") == "meta")
    assert set(meta["env"]["DOCKER_METADATA_ANNOTATIONS_LEVELS"].split(",")) == {"manifest", "index"}
    for field in ("labels", "annotations"):
        lines = meta["with"][field].splitlines()
        assert "org.opencontainers.image.title=${{ steps.text.outputs.title }}" in lines
        assert "org.opencontainers.image.description=${{ steps.text.outputs.description }}" in lines
        assert "org.opencontainers.image.licenses=${{ inputs.licenses }}" in lines
    push = next(step for step in jobs["build"]["steps"] if step.get("name") == "Build and push")
    assert push["with"]["labels"] == "${{ needs.prepare.outputs.labels }}"
    assert push["with"]["annotations"] == "${{ needs.prepare.outputs.annotations }}"
    assert push["with"]["sbom"] is True  # why each platform's push is an index at all
    assert "push-by-digest=true" in push["with"]["outputs"]
    # The merge job writes the index annotations on the image index it tags.
    create = next(step for step in jobs["merge"]["steps"] if "imagetools create" in step.get("run", ""))
    assert create["env"]["ANNOTATIONS"] == "${{ needs.prepare.outputs.annotations }}"
    assert 'index:*) args+=(--annotation "$note")' in create["run"]


def test_each_service_finds_a_base_for_its_platforms() -> None:
    """A service's arm64 build is FROM base:<sha>: the base must be built for every platform a service asks for."""
    default = yaml.safe_load(REUSABLE.read_text(encoding="utf-8"))[True]["workflow_call"]["inputs"]["platforms"]["default"]
    platforms = {image["job"]: set(image.get("platforms", default).split(",")) for image in IMAGES}
    base = platforms.pop("base")
    for job, wanted in platforms.items():
        assert wanted <= base, f"{job} wants {sorted(wanted - base)}, the base is built for {sorted(base)}"
    assert base <= {"linux/amd64", "linux/arm64"}  # the platforms the reusable workflow has a native runner for


def _bash() -> str | None:
    found = shutil.which("bash")
    if found and os.name == "nt" and Path(found).parent.name.lower() in {"system32", "windowsapps"}:
        return None  # the WSL launcher, which would run the script in a Linux distribution instead
    return found


def _image_text(title: str, description: str, registry: str, tmp_path: Path) -> tuple[int, dict[str, str], str]:
    """Run the Python of the reusable workflow's text step, as the runner does, and read what it writes."""
    steps = yaml.safe_load(REUSABLE.read_text(encoding="utf-8"))["jobs"]["prepare"]["steps"]
    (step,) = [step for step in steps if step.get("id") == "text"]
    script = step["run"]
    code = script.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {**os.environ, "TITLE": title, "DESCRIPTION": description, "REGISTRY": registry,
           "GITHUB_OUTPUT": str(output)}
    done = subprocess.run([sys.executable, "-c", code], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          check=False)
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if line)
    return done.returncode, values, done.stdout


@pytest.mark.parametrize("image", IMAGES, ids=[image["job"] for image in IMAGES])
def test_a_release_image_keeps_its_title_and_description(image: dict[str, str], tmp_path: Path) -> None:
    code, values, _ = _image_text(image["title"], image["description"], RELEASE_REGISTRY, tmp_path)
    assert code == 0
    assert values == {"title": image["title"], "description": image["description"]}


@pytest.mark.parametrize("image", IMAGES, ids=[image["job"] for image in IMAGES])
def test_an_image_outside_the_release_packages_says_it_is_a_test_image(image: dict[str, str], tmp_path: Path) -> None:
    code, values, _ = _image_text(image["title"], image["description"], "ghcr.io/fadenstack/test", tmp_path)
    assert code == 0
    assert values["title"] == image["title"] + " (test image)"
    text = values["description"]
    assert text.startswith(TEST_NOTE + " ") and len(text) <= 512
    assert "\n" not in text and "#" not in text
    sentences = re.split(r"(?<=\.) +", image["description"])
    assert text.endswith(sentences[-1])  # the last sentence (for the PII images: their licences) stays
    assert sentences[0] in text  # and so does the first, what the image is


@pytest.mark.parametrize("registry", ["ghcr.io/fadenstack", "GHCR.io/Fadenstack/", " ghcr.io/fadenstack "])
def test_only_the_release_registry_counts_as_the_release_packages(registry: str, tmp_path: Path) -> None:
    code, values, _ = _image_text("Fadenstack PII", "The PII module.", registry, tmp_path)
    assert code == 0 and values["title"] == "Fadenstack PII"


@pytest.mark.parametrize("title, description", [("", "x."), ("A", ""), ("A", "one#two."), ("A\nB", "x.")])
def test_the_text_step_refuses_what_ghcr_cannot_take(title: str, description: str, tmp_path: Path) -> None:
    code, values, stdout = _image_text(title, description, "ghcr.io/fadenstack/test", tmp_path)
    assert code == 1 and values == {} and stdout.startswith("::error::")


GUARD = "A manual run from a branch stays out of the release packages"


def _guard() -> dict:
    steps = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))["jobs"]["changes"]["steps"]
    assert steps[0].get("name") == GUARD  # before anything else in the job every build job needs
    return steps[0]


def test_the_guard_runs_on_every_manual_run_with_the_registry_the_jobs_use() -> None:
    step = _guard()
    assert step["if"] == "github.event_name == 'workflow_dispatch'"
    assert step["env"]["REGISTRY"] == "${{ github.event.inputs.registry || 'ghcr.io/fadenstack' }}"
    workflow = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))
    assert workflow["env"]["REGISTRY"] == step["env"]["REGISTRY"]
    for name, job in workflow["jobs"].items():
        if job.get("uses") == "./.github/workflows/docker-build-reusable.yml":
            assert job["with"]["registry"] == step["env"]["REGISTRY"], name


@pytest.mark.skipif(_bash() is None, reason="needs bash (Git Bash on Windows, not the WSL launcher)")
@pytest.mark.parametrize("ref, registry, allowed", [
    ("refs/heads/main", "ghcr.io/fadenstack", True),
    ("refs/tags/v0.7.4", "ghcr.io/fadenstack", True),
    ("refs/tags/core-v0.7.4", "ghcr.io/fadenstack", True),
    ("refs/heads/ci/arm64-images", "ghcr.io/fadenstack/test", True),
    ("refs/heads/ci/arm64-images", "ghcr.io/fadenstack", False),
    ("refs/heads/ci/arm64-images", "GHCR.io/Fadenstack/", False),
    ("refs/heads/ci/arm64-images", " ghcr.io/fadenstack", False),
    ("refs/tags/test-1", "ghcr.io/fadenstack", False),
    ("refs/tags/vtest", "ghcr.io/fadenstack", False),
    ("refs/tags/core-vtest", "ghcr.io/fadenstack", False),
    ("refs/heads/mainline", "ghcr.io/fadenstack", False),
])
def test_a_manual_run_from_a_branch_cannot_write_to_the_release_packages(ref: str, registry: str, allowed: bool) -> None:
    env = {**os.environ, "GITHUB_REF": ref, "REGISTRY": registry}
    done = subprocess.run([_bash(), "-c", _guard()["run"]], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, check=False)
    assert (done.returncode == 0) is allowed, done.stdout + done.stderr

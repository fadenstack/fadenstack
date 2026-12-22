"""The Mac runtime's push job: on a hosted Linux runner, and only into a package that exists and is private.

A package comes into being with its first push and takes the repository's visibility (public), and a public package
cannot be made private again. The checks run the workflow's own step scripts, with `gh` replaced by a shell function.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "mac-runtime-release.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
PUSH = JOBS["push"]
CHECK = "Check the tag, and that the package exists and is private"
IMAGE = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["env"]["IMAGE"]


def _bash() -> str | None:
    found = shutil.which("bash")
    if found and os.name == "nt" and Path(found).parent.name.lower() in {"system32", "windowsapps"}:
        return None  # the WSL launcher, which would run the script in a Linux distribution instead
    return found


BASH = _bash()


def _step(name: str) -> dict:
    (step,) = [step for step in PUSH["steps"] if step.get("name") == name]
    return step


def _names() -> list[str]:
    return [step.get("name") or step["uses"].split("@", 1)[0] for step in PUSH["steps"]]


def test_the_push_job_runs_on_a_hosted_linux_runner() -> None:
    assert PUSH["runs-on"] == "ubuntu-latest"
    assert PUSH["environment"] == "mac-runtime-release"


def test_only_the_push_job_can_write_packages() -> None:
    writers = [name for name, job in JOBS.items() if (job.get("permissions") or {}).get("packages") == "write"]
    assert writers == ["push"]


def test_the_package_is_checked_just_before_the_push_and_after_it() -> None:
    names = _names()
    order = [
        "actions/setup-go",
        "Unpack the image and build crane",
        CHECK,
        "Push to GHCR",
        "Check the package is still private",
    ]
    assert [name for name in names if name in order] == order
    assert names.index(CHECK) + 1 == names.index("Push to GHCR")
    assert names[-1] == "Check the package is still private"
    assert "if" not in _step(CHECK) and "if" not in _step("Push to GHCR")
    assert "steps.push.outcome != 'skipped'" in _step("Check the package is still private")["if"]


def test_the_push_logs_in_only_after_the_image_is_unpacked_and_moves_no_tag() -> None:
    assert "tar -xf" in _step("Unpack the image and build crane")["run"]
    push = _step("Push to GHCR")["run"]
    assert "tar " not in push and "go run" not in push
    held = push.index('held="$("$crane" digest "$IMAGE:$TAG"')
    assert push.index("auth login") < held < push.index('"$crane" push')
    assert '[ -z "$held" ] || [ "$held" = "$want" ] ||' in push


def _run(
    step: str,
    *,
    visibility: str | None,
    owner: str = "fadenstack",
    image: str = IMAGE,
    tag: str = "vllm0.35.0-metal0.35.0-1",
    tmp_path: Path,
):
    """Runs a step's script; `gh api` answers `visibility`, or fails as for a missing package when it is None."""
    if BASH is None:
        pytest.skip("no bash on this machine")
    calls = tmp_path / "gh-calls.txt"
    stub = (
        'gh() { printf "%s\\n" "$*" >> "$GH_CALLS"; '
        '[ -n "$GH_ANSWER" ] || { echo "gh: Not Found (HTTP 404)" >&2; return 1; }; '
        'printf "%s\\n" "$GH_ANSWER"; }\n'
    )
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_REPOSITORY_OWNER": owner,
        "IMAGE": image,
        "TAG": tag,
        "GH_CALLS": calls.as_posix(),
        "GH_ANSWER": visibility or "",
    }
    result = subprocess.run(
        [BASH, "-c", stub + _step(step)["run"]], capture_output=True, text=True, env=env, check=False
    )
    return result, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


def test_a_private_package_may_be_pushed_into(tmp_path: Path) -> None:
    result, calls = _run(CHECK, visibility="private", tmp_path=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == ["api orgs/fadenstack/packages/container/mac-runtime-arm64 --jq .visibility"]


@pytest.mark.parametrize("visibility", ["public", "internal"])
def test_a_package_that_is_not_private_is_refused(tmp_path: Path, visibility: str) -> None:
    result, _ = _run(CHECK, visibility=visibility, tmp_path=tmp_path)
    assert result.returncode == 1
    assert f"is {visibility}. This job pushes only into a private package." in result.stdout


def test_a_missing_package_is_refused_so_no_first_push_creates_it(tmp_path: Path) -> None:
    result, _ = _run(CHECK, visibility=None, tmp_path=tmp_path)
    assert result.returncode == 1
    assert "does not exist, or this job cannot read it" in result.stdout


def test_the_owner_may_be_written_in_capitals(tmp_path: Path) -> None:
    result, calls = _run(CHECK, visibility="private", owner="Fadenstack", tmp_path=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == ["api orgs/fadenstack/packages/container/mac-runtime-arm64 --jq .visibility"]


@pytest.mark.parametrize("image", ["ghcr.io/someone-else/mac-runtime-arm64", "ghcr.io/fadenstack/a/b"])
def test_an_image_outside_the_owners_packages_is_refused_unasked(tmp_path: Path, image: str) -> None:
    result, calls = _run(CHECK, visibility="private", image=image, tmp_path=tmp_path)
    assert result.returncode == 1
    assert "is not a package of fadenstack" in result.stdout
    assert calls == []


@pytest.mark.parametrize(("visibility", "code"), [("private", 0), ("public", 1)])
def test_after_the_push_the_package_must_still_be_private(tmp_path: Path, visibility: str, code: int) -> None:
    result, _ = _run("Check the package is still private", visibility=visibility, tmp_path=tmp_path)
    assert result.returncode == code, result.stdout + result.stderr


def test_the_sha256_check_uses_the_linux_tool() -> None:
    script = _step("Check the downloaded image is the typed one")["run"]
    assert "sha256sum -c -" in script and "shasum" not in script


@pytest.mark.parametrize("tag", ["", "-x", "a b", "a/b", "x" * 129, "v1;id"])
def test_a_tag_a_registry_would_not_take_is_refused_unasked(tmp_path: Path, tag: str) -> None:
    result, calls = _run(CHECK, visibility="private", tag=tag, tmp_path=tmp_path)
    assert result.returncode == 1
    assert "is not an image tag" in result.stdout
    assert calls == []

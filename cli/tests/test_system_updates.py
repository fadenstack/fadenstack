"""A release's images hold the system updates of its own day, not those of an earlier build."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

if not (ROOT / "shared" / "base" / "Dockerfile").exists():  # the CLI's own sdist has no services
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)


@pytest.mark.parametrize(
    ("dockerfile", "command"),
    [("shared/base/Dockerfile", "apt-get upgrade"), ("frontend/Dockerfile", "apk upgrade")],
)
def test_a_release_installs_the_system_updates_anew(dockerfile: str, command: str) -> None:
    """The image takes a value that a release sets anew, in the step that installs the updates."""
    text = (ROOT / dockerfile).read_text(encoding="utf-8")
    assert text.count(command) == 1
    stage = text[: text.index(command)].rsplit("\nFROM ", 1)[-1]
    assert re.search(r"^ARG SYSTEM_UPDATE=$", stage, re.MULTILINE)
    assert "${SYSTEM_UPDATE" in stage.rsplit("\nRUN ", 1)[-1]


def test_the_release_build_passes_the_time() -> None:
    workflow = (ROOT / ".github" / "workflows" / "docker-build-reusable.yml").read_text(encoding="utf-8")
    assert "SYSTEM_UPDATE=${{ needs.prepare.outputs.stamp }}" in workflow

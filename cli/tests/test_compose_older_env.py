"""This release's compose file starts with an older release's ``.env`` (gate G1 of OpenBao plan 16, the compose part).

Going back runs the older faden on the newer compose file: a restore never unpacks files, it puts back the
backup's ``.env`` and starts the older images with the deployment files the upgrade wrote (C1). So the compose
file must accept the ``.env`` of the release before, as that release's own faden wrote it, and the ``.env`` of
the oldest release an upgrade starts from once this faden has added what it lacks (the upgrade's first compose
call comes after ``fill_required_env``). The ``.env`` files are written by those releases' own code, taken
from their tags; ``docker compose config -q`` with every profile is the check. No container is started.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from faden_cli.core import env_gen

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "shared" / "docker-compose.yaml"
REAL_RUN = subprocess.run  # before conftest's guard wraps it for each test
#: The release before this one and the one before it (going back to either runs its .env on this compose file),
#: and the oldest one with a tag of those an upgrade starts from (upgrade_from is 0.4.0; 0.4.2 is the oldest
#: tagged, and has neither a pepper nor provenance keys).
BEFORE, OLDEST = ("v0.7.4", "v0.7.3"), "v0.4.2"

_WRITE_ENV = r"""
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from faden_cli.core.env_gen import default_env_vars, write_env_file
write_env_file(Path(sys.argv[2]), default_env_vars())
"""


def _release_code(tag: str, into: Path) -> Path | None:
    git = shutil.which("git")
    if git is None:
        return None
    paths = ["cli/src/faden_cli"]
    listed = REAL_RUN([git, "-C", str(REPO), "ls-tree", "-r", "--name-only", tag, "pii/faden_pii/pii-catalog.json"],
                      capture_output=True, text=True, check=False)
    if listed.returncode != 0:
        return None
    paths += listed.stdout.split()
    archive = REAL_RUN([git, "-C", str(REPO), "archive", tag, *paths], capture_output=True, check=False)
    if archive.returncode != 0:
        return None
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(into, filter="data")
    return into / "cli" / "src"


def _env_of(tag: str, tmp_path: Path) -> Path:
    code = _release_code(tag, tmp_path / tag)
    if code is None:
        pytest.skip(f"needs git and the {tag} tag")
    env = tmp_path / f"{tag}.env"
    proc = REAL_RUN([sys.executable, "-c", _WRITE_ENV, str(code), str(env)], capture_output=True, text=True,
                    check=False)
    assert proc.returncode == 0, proc.stderr
    return env


def _config(env: Path, project: Path) -> subprocess.CompletedProcess[str]:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("needs the docker CLI (not its daemon)")
    return REAL_RUN(
        [docker, "compose", "-f", str(COMPOSE), "--env-file", str(env), "--project-directory", str(project),
         "--profile", "*", "config", "-q"],
        capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize("tag", BEFORE)
def test_the_compose_file_takes_the_env_of_the_release_before_as_it_is(tmp_path: Path, tag: str) -> None:
    env = _env_of(tag, tmp_path)
    result = _config(env, tmp_path)
    assert result.returncode == 0, result.stderr


def test_the_compose_file_takes_the_oldest_upgradable_env_once_the_upgrade_filled_it(tmp_path: Path) -> None:
    env = _env_of(OLDEST, tmp_path)
    env_gen.fill_required_env(env)
    result = _config(env, tmp_path)
    assert result.returncode == 0, result.stderr

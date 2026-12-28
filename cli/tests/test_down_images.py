"""``faden down --all`` removes the stack's images, never the ones machines run models in.

On a server that is also a GPU machine (one DGX Spark running everything), the runtime images
(ghcr.io/fadenstack/ray-runtime-*, 10 to 35 GB each) belong to the machine's agent and its clusters.
"""

from __future__ import annotations

from typing import Any

import pytest

from faden_cli.commands import down

LISTING = """ghcr.io/fadenstack/backend:0.7.4
ghcr.io/fadenstack/frontend:0.7.4
ghcr.io/fadenstack/ray-runtime-gb10:ray2.58-vllm0.31.0
ghcr.io/fadenstack/ray-runtime-x86_64:ray2.58-vllm0.31.0
ghcr.io/fadenstack/provenance:0.7.5.dev20261223

"""


def test_the_runtime_images_are_kept() -> None:
    assert down.stack_images(LISTING) == [
        "ghcr.io/fadenstack/backend:0.7.4",
        "ghcr.io/fadenstack/frontend:0.7.4",
        "ghcr.io/fadenstack/provenance:0.7.5.dev20261223",
    ]


def test_other_names_are_never_taken() -> None:
    assert down.stack_images("faden/ray-vllm-gb10:ray2.58\nnginx:1-alpine\nghcr.io/fadenstackx/a:1\n") == []


def test_only_the_stacks_images_reach_docker_rmi(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> Any:
        ran.append(cmd)
        return type("P", (), {"stdout": LISTING, "returncode": 0})()

    monkeypatch.setattr(down.shutil, "which", lambda _n: "docker")
    monkeypatch.setattr(down.subprocess, "run", fake_run)
    assert down._remove_project_images() == 3
    rmi = ran[1]
    assert rmi[:4] == ["docker", "image", "rm", "-f"]
    assert not any("ray-runtime" in arg for arg in rmi)

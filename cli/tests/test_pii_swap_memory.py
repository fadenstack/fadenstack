"""Checking a new PII model beside the running one: only when something changes, and never two copies in too little memory.

Measured on 25 December 2026 (Docker Desktop with 8 GB, every module on): the check's copy of the model made the
kernel end the running PII service, on a ``faden up`` that changed nothing.
"""

import json
import subprocess
from types import SimpleNamespace

import pytest

from faden_cli.core import pii_runtime
from faden_cli.core.env_gen import set_env_values
from faden_cli.core.sysinfo import LOCAL_PII_MB

IMAGE = "ghcr.io/fadenstack/pii:1.2.3-cpu"


class Docker:
    """Answers the CLI's questions and notes, in order, what changes a container."""

    def __init__(self, *, running=True, free_mb=700, settings="new", health="healthy", image_here=True, check=0):
        self.running, self.free_mb, self.settings, self.health = running, free_mb, settings, health
        self.image_here, self.check = image_here, check
        self.refuses: set[str] = set()
        self.did: list[str] = []

    def __call__(self, command, **kwargs):
        words = [w for w in command[1:] if w != "compose"]
        verb = words[0]
        done = lambda out="", code=0: SimpleNamespace(returncode=code, stdout=out, stderr="")  # noqa: E731
        if verb in self.refuses:
            return done(code=1)
        if verb == "ps":
            return done("abc123\n" if self.running else "")
        if verb == "config":
            if "--hash" in words:
                return done("faden-pii new\n")
            return done(json.dumps({"services": {"faden-pii": {"image": IMAGE}}}))
        if verb == "image":
            return done("sha256:one\n") if self.image_here else done(code=1)
        if verb == "inspect":
            return done(f"sha256:one {self.settings} {self.health}\n")
        if verb == "exec":
            return done(f"MemTotal:        8122268 kB\nMemAvailable:     {self.free_mb * 1024} kB\n")
        if verb == "pull":
            self.image_here = True
        self.did.append(verb if verb in ("run", "pull") else f"{verb} {words[-1].split('-validate-')[0]}")
        if verb == "run":
            if isinstance(self.check, BaseException):
                raise self.check
            return done(code=self.check)
        return done()


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Runs the check against a :class:`Docker`; gives back what it did and what it said."""
    env = tmp_path / ".env"
    set_env_values(env, {"FADEN_PII_BACKEND": "gliner-onnx", "FADEN_PII_IMAGE": IMAGE})
    said: list[str] = []
    monkeypatch.setattr(pii_runtime, "warning", said.append)

    def check(docker: Docker):
        monkeypatch.setattr(subprocess, "run", docker)
        pii_runtime.warm_candidate(SimpleNamespace(env_file=env, base_cmd=lambda: ["docker", "compose"]))
        return docker.did, said

    check.said = said
    return check


ALONE = ["run", "rm faden-pii"]
MAKES_ROOM = ["stop abc123", "run", "rm faden-pii", "start abc123"]


def test_a_service_that_runs_with_these_settings_needs_no_second_copy(host):
    did, said = host(Docker(settings="new"))
    assert did == [] and said == []


@pytest.mark.parametrize("differs", [{"settings": "old"}, {"health": "unhealthy"}, {"health": ""}, {"image_here": False}])
def test_anything_that_differs_is_checked(host, differs):
    did, _ = host(Docker(free_mb=LOCAL_PII_MB, **differs))
    assert did == ALONE


def test_with_too_little_memory_the_running_service_makes_room_and_comes_back(host):
    did, said = host(Docker(settings="old", free_mb=LOCAL_PII_MB - 1))
    assert did == MAKES_ROOM
    assert len(said) == 1 and f"{LOCAL_PII_MB - 1} MB free" in said[0] and "by default such messages are refused" in said[0]


@pytest.mark.parametrize("failure", [1, 137, subprocess.TimeoutExpired("docker", 180), OSError("gone"), KeyboardInterrupt()])
def test_it_comes_back_whatever_comes_of_the_check(host, failure):
    docker = Docker(settings="old", check=failure)
    with pytest.raises((ValueError, KeyboardInterrupt)):
        host(docker)
    assert docker.did == MAKES_ROOM


def test_a_missing_image_is_fetched_before_the_pause(host):
    did, _ = host(Docker(settings="old", image_here=False))
    assert did == ["pull", *MAKES_ROOM]


def test_an_image_that_cannot_be_fetched_stops_nothing(host):
    docker = Docker(settings="old", image_here=False, check=1)
    docker.refuses.add("pull")
    with pytest.raises(ValueError, match="PII startup stopped"):
        host(docker)
    assert docker.did == ALONE


def test_a_service_that_does_not_stop_is_not_joined_by_a_second_copy(host):
    docker = Docker(settings="old")
    docker.refuses.add("stop")
    with pytest.raises(ValueError, match="could not be stopped"):
        host(docker)
    assert "run" not in docker.did and docker.did[-1] == "start abc123"


def test_a_service_that_does_not_come_back_is_said(host):
    docker = Docker(settings="old")
    docker.refuses.add("start")
    host(docker)
    assert "did not start again" in host.said[-1]


@pytest.mark.parametrize("silent", ["exec", "ps"])
def test_without_an_answer_the_check_runs_as_before(host, silent):
    docker = Docker(settings="old")
    docker.refuses.add(silent)
    did, said = host(docker)
    assert did == ALONE and said == []


def test_nothing_runs_yet(host):
    did, _ = host(Docker(running=False))
    assert did == ALONE

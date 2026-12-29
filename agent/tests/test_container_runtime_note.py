"""A missing container runtime at start: a warning on Linux, an info line on a Mac.

A Mac serves models natively and has no container runtime by design, so a warning
there sent operators looking for a fault that is not one.
"""

from __future__ import annotations

import logging

import pytest

from faden_agent import service


@pytest.mark.parametrize(("platform", "level"), [("linux", logging.WARNING), ("darwin", logging.INFO)])
def test_a_missing_container_runtime_is_said_at_the_platform_s_level(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, platform: str, level: int,
) -> None:
    monkeypatch.setattr(service.sys, "platform", platform)
    with caplog.at_level(logging.DEBUG, logger=service.log.name):
        service._note_container_runtime({"docker_available": False})
    [record] = [r for r in caplog.records if r.name == service.log.name]
    assert record.levelno == level
    if platform == "darwin":
        assert "natively" in record.getMessage()


def test_a_container_runtime_that_is_there_says_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=service.log.name):
        service._note_container_runtime({"docker_available": True})
    assert [r for r in caplog.records if r.name == service.log.name] == []

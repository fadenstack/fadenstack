"""A model container on the server's own Docker sees the model store the backend sees (A9, .245, 29 Dec).

The backend gave the host's Docker its own path (/srv/faden/models, on the volume faden_models) as a bind
source, and the model container got an empty host folder. services/llm/store_mount.py hands on what holds the
store instead: the volume's name or the host folder.
"""

from __future__ import annotations

from typing import Any

import pytest

from faden_backend.services.llm import store_mount
from faden_backend.services.llm.store_mount import StoreNotShareableError, store_source

pytestmark = pytest.mark.anyio()

OWN = "f" * 64


class _Docker:
    def __init__(self, mounts: list[dict[str, Any]]) -> None:
        self.mounts = mounts
        self.asked: list[str] = []

    async def inspect_container(self, container_id: str) -> dict[str, Any]:
        self.asked.append(container_id)
        return {"Id": container_id, "Mounts": self.mounts}


_VOLUME = {"Type": "volume", "Name": "fadenstack_faden_models", "Source": "/var/lib/docker/volumes/x/_data",
           "Destination": "/srv/faden/models", "RW": True}


async def test_the_compose_volume_is_handed_on_by_its_name() -> None:
    docker = _Docker([{"Type": "bind", "Source": "/etc/x", "Destination": "/etc/x"}, _VOLUME])
    assert await store_source(docker, "/srv/faden/models", own_id=OWN) == "fadenstack_faden_models"
    assert docker.asked == [OWN]


async def test_a_host_folder_is_handed_on_as_the_host_path_with_the_rest_of_the_path() -> None:
    docker = _Docker([{"Type": "bind", "Source": "/data/faden", "Destination": "/srv/faden"}])
    assert await store_source(docker, "/srv/faden/models/", own_id=OWN) == "/data/faden/models"
    docker = _Docker([{"Type": "bind", "Source": "/data/models", "Destination": "/srv/faden/models"}])
    assert await store_source(docker, "/srv/faden/models", own_id=OWN) == "/data/models"


async def test_the_closest_mount_wins() -> None:
    docker = _Docker([{"Type": "bind", "Source": "/data", "Destination": "/srv"}, _VOLUME])
    assert await store_source(docker, "/srv/faden/models", own_id=OWN) == "fadenstack_faden_models"


async def test_a_lookalike_folder_is_no_match() -> None:
    docker = _Docker([{"Type": "bind", "Source": "/data", "Destination": "/srv/faden/model"}])
    with pytest.raises(StoreNotShareableError, match="not on a volume or a host folder"):
        await store_source(docker, "/srv/faden/models", own_id=OWN)


@pytest.mark.parametrize(
    ("mounts", "said"),
    [
        ([], "not on a volume or a host folder"),  # in the container's own filesystem
        ([{**_VOLUME, "Destination": "/srv/faden"}], "only the whole volume"),
        ([{"Type": "tmpfs", "Destination": "/srv/faden/models"}], "tmpfs mount"),
    ],
)
async def test_a_store_no_other_container_can_see_is_refused_never_mounted_empty(
    mounts: list[dict[str, Any]], said: str,
) -> None:
    with pytest.raises(StoreNotShareableError, match=said):
        await store_source(_Docker(mounts), "/srv/faden/models", own_id=OWN)


async def test_outside_a_container_the_path_is_the_hosts_own(monkeypatch: pytest.MonkeyPatch) -> None:
    docker = _Docker([])
    monkeypatch.setattr(store_mount, "own_container_id", lambda: None)
    assert await store_source(docker, "/home/me/.cache/huggingface/hub") == "/home/me/.cache/huggingface/hub"
    assert docker.asked == []


async def test_a_refusal_is_a_value_error_the_api_answers_with_its_message() -> None:
    assert issubclass(StoreNotShareableError, ValueError)

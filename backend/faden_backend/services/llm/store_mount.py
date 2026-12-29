"""Where a model container on the server's own Docker finds the model store.

The backend runs in a container. Its model store (``settings.model_store_root``, ``/srv/faden/models`` in the
compose file) is a path inside that container, held by the volume ``faden_models``. A model container is
started by the host's Docker, which reads a bind source as a path on the host: given the backend's own path it
mounted an empty host folder, and the model was never found (A9, .245, 29 Dec).

:func:`store_source` asks Docker what holds the store in the backend's own container and hands on that: the
volume's name, or the host folder of a bind mount. A store that nothing Docker can share holds is refused with
a message, never mounted empty. Run outside a container (``faden dev``), the path is the host's own.

The model container reads the store; it writes there only when the model's own code may fetch files
(``trust-remote-code``, adapters/vllm.py). ASVS 5.0 V13.2.2: no more access than the engine needs.
"""

from __future__ import annotations

import posixpath
from typing import Any, Protocol

from faden_backend.services.docker.recreate import own_container_id


class _Inspects(Protocol):
    async def inspect_container(self, container_id: str) -> dict[str, Any]: ...


class StoreNotShareableError(ValueError):
    """The model store is in the backend's own container filesystem: no other container can see it."""


async def store_source(docker: _Inspects, root: str, *, own_id: str | None = None) -> str:
    """The bind source that shows the model container *root* as the backend sees it.

    *own_id* is the backend's container (default: :func:`own_container_id`); ``None`` there means the backend
    runs on the host, and *root* is returned as it is.
    """
    own = own_id if own_id is not None else own_container_id()
    if not own:
        return root
    info = await docker.inspect_container(own)
    root = posixpath.normpath(root)
    best: dict[str, Any] | None = None
    for mount in info.get("Mounts") or []:
        dest = posixpath.normpath(str(mount.get("Destination") or ""))
        if (root == dest or root.startswith(dest.rstrip("/") + "/")) and (
            best is None or len(dest) > len(str(best.get("Destination")))
        ):
            best = mount
    if best is None:
        raise StoreNotShareableError(
            f"The model store {root} is not on a volume or a host folder, so a model container cannot see it. "
            "Put it on a volume or a host folder (FADEN_BACKEND_MODEL_STORE_ROOT)."
        )
    rest = posixpath.relpath(root, posixpath.normpath(str(best.get("Destination"))))
    if best.get("Type") == "volume":
        if rest != ".":
            raise StoreNotShareableError(
                f"The model store {root} is a folder inside the volume {best.get('Name')}; "
                "a model container can mount only the whole volume. Point FADEN_BACKEND_MODEL_STORE_ROOT at "
                "the volume's mount point."
            )
        return str(best["Name"])
    source = str(best.get("Source") or "")
    if best.get("Type") != "bind" or not source:
        raise StoreNotShareableError(f"The model store {root} is on a {best.get('Type')} mount, which Docker cannot share.")
    return source if rest == "." else posixpath.join(source, rest)

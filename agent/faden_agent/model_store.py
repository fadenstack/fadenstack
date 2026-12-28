"""Where a Linux agent keeps its models: a folder of its own on a new install, the old place on an existing one.

The default was ``~/.cache/huggingface``. Every Hugging Face tool on the machine shares that folder, and a container
that ran as root had left files there which the agent could not write to: each model copy then ended in
"Permission denied". A new install therefore gets ``~/.cache/faden-agent/models``, written into its settings, so an
older agent reads the same place after a step back. The Hugging Face cache is still read (``config.detect_hf_cache``):
a model that is complete there is not downloaded again.

An install that is in use keeps its place. Another folder would leave the models it holds behind, and a runtime
container that is running has the old folder mounted.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from pathlib import Path

log = logging.getLogger(__name__)


def own_store(home: Path) -> Path:
    """The folder that is the agent's alone."""
    return home / ".cache" / "faden-agent" / "models"


def shared_store(home: Path) -> Path:
    """The earlier default, still ``config._default_model_store_root`` for an install that names no other."""
    return home / ".cache" / "huggingface"


def _has_joined(state_path: Path) -> bool:
    """Whether an agent on this machine was let in before (a file that cannot be read counts as yes)."""
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return True
    # A join still waiting for its answer has written the file too, without either of these.
    return isinstance(raw, dict) and bool(raw.get("credential") or raw.get("node_id"))


def _holds_the_agents_models(store: Path, uid: int) -> bool:
    """Whether *store* holds model folders and they, with the store itself, all belong to the agent's user.

    Hugging Face's tools keep theirs in ``hub/`` below it; model folders directly in it are what the agent wrote.
    By owner, not by a write test: an install through sudo asks as root, which may write everywhere.
    """
    try:
        models = [path for path in store.glob("models--*") if path.is_dir()]
        locks = store / ".locks"
        return bool(models) and all(
            path.stat().st_uid == uid for path in (store, *([locks] if locks.exists() else []), *models)
        )
    except OSError:
        return False


def for_new_install(home: Path, uid: int, state_paths: Iterable[Path]) -> Path | None:
    """The store to write into a new install's settings, or None when this machine keeps the one it has.

    *home* and *uid* are those of the user the service runs as; *state_paths* is where its state may be.
    """
    if any(_has_joined(path) for path in state_paths):
        return None
    # The state is gone (deleted to join anew), the models it had are not.
    if _holds_the_agents_models(shared_store(home), uid):
        return None
    return own_store(home)


def make(root: str) -> None:
    """Make the store before a container mounts it.

    Docker makes a missing folder it is told to mount, and makes it root's; the agent could then never write to it.
    """
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("Cannot make the model store %s: %s", root, exc)

"""Every write of ``.env`` is atomic: the old file or the new one, never half of either (OpenBao plan 16, C15).

``_put_env``, ``set_module_env``, ``restore_env`` and ``put_back`` truncated ``.env`` in place, and deploy
appended to it: a crash or a full disk in between left an ``.env`` without its keys. Now each goes through one
helper that writes the new content next to ``.env`` and moves it over (``env_gen.write_env_bytes``): none
writes it in place any more.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from env_keys import DATA_KEY_LINES

from faden_cli.core import backup, env_gen, key_record, private_files

# With the keys that seal stored data: a writer stops on an .env that lacks one (env_gen.DataKeysLost).
ENV = "POSTGRES_PASSWORD=pw\n" + DATA_KEY_LINES + "FADEN_LOG_MAX_SIZE=50m\n"


@pytest.fixture
def env_path(tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_text(ENV, encoding="utf-8")
    return path


@pytest.fixture
def replaced(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every ``Path.replace`` as ``(source name, target name)``."""
    calls: list[tuple[str, str]] = []
    real = Path.replace

    def spy(self: Path, target: Path) -> Path:
        calls.append((self.name, Path(target).name))
        return real(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    return calls


@pytest.mark.parametrize(
    "write",
    [
        lambda p: env_gen.write_env_file(p, {**env_gen.read_env_file(p), "A": "1"}),
        lambda p: env_gen.set_env_values(p, {"A": "1"}),
        lambda p: env_gen.fill_required_env(p),
        lambda p: env_gen.set_module_env(p, enable=["mcp"]),
        lambda p: env_gen.rewrite_env(p, set_values={"A": "1"}, remove=("FADEN_LOG_MAX_SIZE",)),
        lambda p: env_gen.ensure_bootstrap_token(p),
        lambda p: env_gen.fill_dev_env(p),
    ],
    ids=["write_env_file", "set_env_values", "fill_required_env", "set_module_env", "rewrite_env",
         "ensure_bootstrap_token", "fill_dev_env"],
)
def test_every_env_gen_writer_stages_and_moves(env_path: Path, replaced: list[tuple[str, str]], write) -> None:  # noqa: ANN001
    write(env_path)
    assert (".env.writing", ".env") in replaced
    assert not (env_path.parent / ".env.writing").exists()


def test_a_restore_and_its_go_back_write_env_and_the_record_atomically(
    tmp_path: Path, env_path: Path, replaced: list[tuple[str, str]],
) -> None:
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / ".env.bak").write_text("POSTGRES_PASSWORD=backup\n", encoding="utf-8")
    (folder / key_record.FILE).write_text('{"format": 1}\n', encoding="utf-8")

    assert backup.restore_env(folder, env_path, key_record_file=key_record.FILE)
    assert (".env.writing", ".env") in replaced and (f"{key_record.FILE}.writing", key_record.FILE) in replaced

    replaced.clear()
    kept = backup.Kept(work_dir=tmp_path / "kept", env_path=env_path, env=ENV.encode(), key_record=None)
    assert backup.put_back(kept, ctx=None) == []  # type: ignore[arg-type]
    assert (".env.writing", ".env") in replaced
    assert env_path.read_text(encoding="utf-8") == ENV
    assert not key_record.path_for(env_path).exists(), "the install had no record before: none after"


def test_a_failed_write_leaves_the_old_env_whole(env_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = private_files.open_private

    class HalfThenFull:
        """The staged file gets half the content, then the disk is full."""

        def __init__(self, handle: Any) -> None:
            self.handle = handle

        def __enter__(self) -> HalfThenFull:
            return self

        def __exit__(self, *_: object) -> None:
            self.handle.close()

        def write(self, data: bytes) -> None:
            self.handle.write(data[: len(data) // 2])
            raise OSError("No space left on device")

    monkeypatch.setattr(private_files, "open_private", lambda path, **kw: HalfThenFull(real(path, **kw)))
    with pytest.raises(OSError, match="No space"):
        env_gen.set_env_values(env_path, {"FADEN_LOG_MAX_SIZE": "100m"})
    assert env_path.read_text(encoding="utf-8") == ENV
    assert not (env_path.parent / ".env.writing").exists()


def test_deploy_appends_nothing_to_env_by_hand() -> None:
    """The HuggingFace cache line went in with ``open("a")``; now with set_env_values, like the rest."""
    source = Path(__import__("faden_cli.commands.deploy", fromlist=["x"]).__file__).read_text(encoding="utf-8")
    assert 'env_path.open("a"' not in source

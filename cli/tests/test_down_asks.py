"""`faden down --volumes` and `--all` say what they delete and ask before anything changes.

Plain `faden down` keeps the data and does not ask. `-y` accepts and says so. No answer, as without a
terminal, is no: nothing is stopped, deleted or removed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from faden_cli.commands import down
from faden_cli.core import local_node


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[str, object]]:
    seen: list[tuple[str, object]] = []
    monkeypatch.setattr(down, "load_config", lambda: SimpleNamespace(install_path=tmp_path / "shared"))
    monkeypatch.setattr(down, "build_context_from_config", lambda cfg: "ctx")

    def compose_down(ctx: object, *, volumes: bool, remove_orphans: bool) -> int:
        seen.append(("compose down", volumes))
        return 0

    def remove_images() -> int:
        seen.append(("images", None))
        return 2

    def remove_agent(*, workspace: Path) -> bool:
        seen.append(("agent", workspace))
        return True

    monkeypatch.setattr(down, "compose_down", compose_down)
    monkeypatch.setattr(down, "_remove_project_images", remove_images)
    monkeypatch.setattr(local_node, "remove_local_node_agent", remove_agent)
    return seen


def _folded(text: str) -> str:
    return " ".join(text.split())


def test_plain_down_keeps_the_data_and_does_not_ask(calls: list[tuple[str, object]]) -> None:
    result = CliRunner().invoke(down.down_cmd, [])

    assert result.exit_code == 0, result.output
    assert calls == [("compose down", False)]
    assert "cannot be undone" not in _folded(result.output)


@pytest.mark.parametrize("args", [["--volumes"], ["--all"]])
@pytest.mark.parametrize("answer", ["n\n", "\n", ""])
def test_no_or_no_answer_changes_nothing(
    calls: list[tuple[str, object]], args: list[str], answer: str,
) -> None:
    result = CliRunner().invoke(down.down_cmd, args, input=answer)

    out = _folded(result.output)
    assert result.exit_code == 1, result.output
    assert calls == []
    assert "among them the database, every chat, the logs and the model store. It cannot be undone." in out
    assert "Nothing was changed." in out


def test_volumes_says_what_it_deletes_and_deletes_on_yes(
    calls: list[tuple[str, object]], tmp_path: Path,
) -> None:
    result = CliRunner().invoke(down.down_cmd, ["--volumes"], input="y\n")

    out = _folded(result.output)
    assert result.exit_code == 0, result.output
    assert calls == [("compose down", True)]
    assert "".join(str(tmp_path / "shared").split()) in "".join(result.output.split())
    assert "Take a backup first (`faden backup --include-volumes`; models are not in it)" in out
    assert "Folders set with FADEN_DATA_DIR stay." in out
    assert "--all also removes" not in out


def test_all_names_the_images_and_the_agent_and_removes_them_on_yes(calls: list[tuple[str, object]]) -> None:
    result = CliRunner().invoke(down.down_cmd, ["--all"], input="y\n")

    out = _folded(result.output)
    assert result.exit_code == 0, result.output
    assert [name for name, _ in calls] == ["compose down", "images", "agent"]
    assert calls[0] == ("compose down", True)
    assert "--all also removes the stack's ghcr.io/fadenstack/ images on this machine" in out
    assert "The machines' runtime images (ghcr.io/fadenstack/ray-runtime-*) stay." in out
    # The agent sentence says what remove_local_node_agent does: the Linux system service, nothing more.
    assert "On Linux it stops the node agent's system service (faden-agent)" in out
    assert "An agent started another way can keep running" in out
    assert "It stops the local node agent" not in out


@pytest.mark.parametrize(
    ("args", "steps"),
    [(["--volumes", "-y"], ["compose down"]), (["--all", "--yes"], ["compose down", "images", "agent"])],
)
def test_yes_accepts_and_says_so(calls: list[tuple[str, object]], args: list[str], steps: list[str]) -> None:
    result = CliRunner().invoke(down.down_cmd, args)

    out = _folded(result.output)
    assert result.exit_code == 0, result.output
    assert [name for name, _ in calls] == steps
    assert calls[0] == ("compose down", True)
    assert "It cannot be undone." in out
    assert "Accepted with -y." in out
    assert "Delete the data for good?" not in out


def test_all_asks_even_with_no_volumes(calls: list[tuple[str, object]]) -> None:
    result = CliRunner().invoke(down.down_cmd, ["--all", "--no-volumes"], input="n\n")

    assert result.exit_code == 1, result.output
    assert calls == []
    assert "Nothing was changed." in _folded(result.output)

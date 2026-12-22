"""``faden secrets clear-unreadable``: accepting, for good and on the record, data no kept ``.env`` opens.

An install whose older release replaced a key holds values nobody can open; when no backup holds the ``.env``
they were sealed with, the key check stops ``faden upgrade``, ``faden up`` and ``faden deploy`` with no way
on. The command lists what does not open (service, key, column, count, what clearing does), asks for the exact
count typed (no ``-y``), keeps an encrypted backup no rotation removes, has each service's tool clear exactly
those values (the tool compares the counts and clears row by row; its own tests check the rows), restarts the
services, checks the keys again, writes the key record, and records a high-severity audit event in the
backend's audit trail and in its log.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import secrets as secrets_command
from faden_cli.core import backend_tool, backup, backup_key, compose, key_check, key_record, one_off, unreadable
from faden_cli.core.compose import ComposeContext

COUNTS = {"FADEN_GATEWAY_ENCRYPTION_KEY": {"chat_message.content": 12, "llm_provider_instance.api_key_encrypted": 2}}


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    root = tmp_path / "fadenstack"
    root.mkdir()
    env = root / ".env"
    env.write_text("FADEN_GATEWAY_ENCRYPTION_KEY=k\nFADEN_BACKEND_SETTINGS_MASTER_KEY=m\n", encoding="utf-8")
    backup_key.create(root, unattended=True)
    ctx = ComposeContext(env_file=env, project_dir=root)
    state = SimpleNamespace(root=root, env=env, order=[], events=[], logged=[], backups=[], cleared=[])
    cfg = SimpleNamespace(install_dir=str(root), install_path=root, env_path=env, profiles=[])
    monkeypatch.setattr(secrets_command, "_config", lambda: cfg)
    # A person at a terminal (CliRunner's streams are not one); the test of the pipe sets it back.
    monkeypatch.setattr(secrets_command, "_interactive", lambda: True)
    monkeypatch.setattr(compose, "build_context_from_config", lambda c: ctx)
    monkeypatch.setattr(compose, "up", lambda *a, **k: state.order.append(("up", tuple(k.get("services") or ()))) or 0)
    monkeypatch.setattr(compose, "service_names", lambda c: ["postgres", "faden-backend", "faden-gateway", "nginx"])
    found = key_check.Unreadable(
        service="faden-gateway", counts=COUNTS,
        how={"chat_message.content": "sealed empty with the current key",
             "llm_provider_instance.api_key_encrypted": "set NULL"},
    )
    state.plan = unreadable.Plan(specs={"faden-gateway": None}, services=list(key_check.SERVICES[:2]),  # type: ignore[dict-item]
                                 found=[found])
    monkeypatch.setattr(unreadable, "plan", lambda *a, **k: state.plan)

    def create_backup(ctx: object, *, output_dir: Path, kind: str, retain: int, **_: Any) -> Any:
        state.order.append("backup")
        state.backups.append((kind, retain))
        folder = output_dir / "20261201T120000Z"
        folder.mkdir(parents=True)
        return backup.BackupResult(backup_dir=folder, encrypted_to="abcd1234")

    monkeypatch.setattr(backup, "create_backup", create_backup)

    def clear_all(found_plan: unreadable.Plan, *, into: dict[str, Any], **_: Any) -> dict[str, Any]:
        state.order.append("clear")
        state.cleared.append(found_plan.found[0].counts)
        into["faden-gateway"] = found_plan.found[0].counts
        return into

    monkeypatch.setattr(unreadable, "clear_all", clear_all)
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: state.events.append((a, k)) or True)
    monkeypatch.setattr(backend_tool, "log_to_service", lambda line, *a: state.logged.append(line) or True)
    return state


def _run(answer: str) -> Any:
    return CliRunner().invoke(secrets_command.secrets_group, ["clear-unreadable"], input=answer + "\n")


def test_it_lists_what_does_not_open_with_counts_and_never_a_value(install: SimpleNamespace) -> None:
    result = _run("no")
    text = " ".join(result.output.split())
    assert "faden-gateway: FADEN_GATEWAY_ENCRYPTION_KEY does not open 12 value(s) of chat_message.content" in text
    assert "does not open 2 value(s) of llm_provider_instance.api_key_encrypted -> set NULL" in text
    assert 'Type "clear 14" to clear them' in text


@pytest.mark.parametrize("answer", ["", "no", "clear", "clear 13", "CLEAR 14 please"])
def test_without_the_exact_confirmation_nothing_happens(install: SimpleNamespace, answer: str) -> None:
    result = _run(answer)

    assert result.exit_code == 1 and "Not confirmed: nothing was changed." in result.output
    assert "backup" not in install.order and "clear" not in install.order and not install.events


def test_there_is_no_yes_option() -> None:
    names = {p.name for p in secrets_command.clear_unreadable_cmd.params}
    assert not names & {"yes", "y", "force"}


def test_confirmed_a_kept_backup_then_exactly_the_listed_values_then_the_check_and_the_record(
    install: SimpleNamespace,
) -> None:
    result = _run("clear 14")

    assert result.exit_code == 0, result.output
    order = [step for step in install.order if step != ("up", ("postgres",))]
    assert order[:2] == ["backup", "clear"], "the backup before anything is cleared"
    assert ("up", ("faden-backend", "faden-gateway")) in order[2:], "the services restart to read what is left"
    assert install.backups == [(unreadable.KEPT_KIND, 0)], "a kind no rotation removes"
    assert install.cleared == [COUNTS], "exactly what was listed"
    assert key_record.state(install.env) == "fresh", "the keys open everything now: the record is written"


def test_the_audit_event_is_high_severity_names_who_what_and_the_backup(install: SimpleNamespace) -> None:
    assert _run("clear 14").exit_code == 0

    (args, kwargs), = install.events
    assert args[:3] == (unreadable.EVENT, "install", "20261201T120000Z")
    assert kwargs["severity"] == "high"
    meta = kwargs["metadata"]
    assert meta["cleared"] == {"faden-gateway": COUNTS} and meta["values"] == 14
    assert meta["backup"] == "20261201T120000Z" and meta["by"]
    line = json.loads(install.logged[0])
    assert line["event"] == unreadable.EVENT and line["severity"] == "high" and line["values"] == 14


def test_without_a_backup_key_it_refuses(install: SimpleNamespace) -> None:
    (install.root / backup_key.PUBLIC_FILE).unlink()
    result = _run("clear 14")
    assert result.exit_code == 1 and "faden backup key create" in result.output
    assert "backup" not in install.order


def test_a_failed_backup_clears_nothing(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "create_backup", lambda *a, **k: backup.BackupResult(
        backup_dir=install.root / "x", ok=False, errors=["pg_dump failed for faden_gateway: disk full"]))
    result = _run("clear 14")
    assert result.exit_code == 1 and "nothing was cleared" in result.output
    assert "clear" not in install.order


def test_values_no_tool_may_clear_refuse_the_whole_run(install: SimpleNamespace) -> None:
    install.plan.found[0].cannot_clear = {"machine_ca.key_sealed": "machines would lose their certificates"}
    result = _run("clear 14")
    assert result.exit_code == 1 and "machine_ca.key_sealed" in result.output
    assert "backup" not in install.order


def test_nothing_to_clear_changes_nothing(install: SimpleNamespace) -> None:
    install.plan.found = []
    result = _run("")
    assert result.exit_code == 0 and "Nothing to clear" in result.output
    assert install.order == [("up", ("postgres",))]


@pytest.mark.parametrize(
    "after",
    [
        key_check.Result(failed=["faden-gateway: K does not open what it sealed"]),
        key_check.Result(passed=["faden-backend"], failed=["faden-gateway: its image has no key check"]),
        key_check.Result(passed=["faden-backend"]),
    ],
    ids=["a-key-fails", "a-service-could-not-check", "a-service-left-out"],
)
def test_anything_but_a_full_pass_afterwards_fails_and_writes_no_record(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, after: key_check.Result,
) -> None:
    strict: list[bool] = []
    monkeypatch.setattr(key_check, "precheck", lambda *a, **k: strict.append(k.get("strict", False)) or (after, {}))
    result = _run("clear 14")
    text = " ".join(result.output.split())
    assert result.exit_code == 1 and "the key record was not written" in text
    assert strict == [True], "the check after clearing is strict"
    assert key_record.state(install.env) == "missing"


def test_without_a_terminal_it_stops_before_anything(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """`echo "clear 14" | faden secrets clear-unreadable` must not pass: the confirmation is a person's."""
    monkeypatch.setattr(secrets_command, "_interactive", lambda: False)
    result = _run("clear 14")
    assert result.exit_code == 1 and "needs a terminal" in result.output and "nothing was changed" in result.output
    assert install.order == [] and not install.events


def test_the_real_terminal_test_refuses_a_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    import io  # noqa: PLC0415

    monkeypatch.setattr(secrets_command.sys, "stdin", io.StringIO("clear 14\n"))
    assert secrets_command._interactive() is False  # noqa: SLF001


def test_a_clear_that_stops_part_way_records_what_was_cleared(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def part_way(found_plan: unreadable.Plan, *, into: dict[str, Any], **_: Any) -> dict[str, Any]:
        into["faden-backend"] = {"FADEN_BACKEND_SETTINGS_MASTER_KEY": {"llm_providers.api_key_encrypted": 3}}
        raise key_check.ClearError("faden-gateway: The unreadable values changed since it was listed")

    monkeypatch.setattr(unreadable, "clear_all", part_way)

    result = _run("clear 14")

    assert result.exit_code == 1 and "changed since it was listed" in result.output
    (args, kwargs), = install.events
    meta = kwargs["metadata"]
    assert kwargs["severity"] == "high" and meta["outcome"] == "partial"
    assert meta["cleared"] == {"faden-backend": {"FADEN_BACKEND_SETTINGS_MASTER_KEY": {"llm_providers.api_key_encrypted": 3}}}
    assert meta["values"] == 3 and "changed since it was listed" in meta["failure"]
    assert json.loads(install.logged[0])["outcome"] == "partial", "the same line in the backend's log"


def test_an_interrupted_clear_records_what_was_cleared(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(found_plan: unreadable.Plan, *, into: dict[str, Any], **_: Any) -> dict[str, Any]:
        into["faden-backend"] = {"FADEN_BACKEND_SETTINGS_MASTER_KEY": {"system_setting_secret.ciphertext": 1}}
        raise KeyboardInterrupt

    monkeypatch.setattr(unreadable, "clear_all", interrupted)

    result = _run("clear 14")

    assert result.exit_code != 0
    (args, kwargs), = install.events
    assert kwargs["metadata"]["failure"] == "interrupted (KeyboardInterrupt)" and kwargs["metadata"]["values"] == 1


# ── The pieces the command runs ───────────────────────────────────


def test_clear_hands_the_tool_exactly_the_listed_counts() -> None:
    seen: list[list[str]] = []

    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "cleared": COUNTS}), "")

    spec = one_off.Spec("faden-gateway", "gw", None, {}, ())
    found = key_check.Unreadable(service="faden-gateway", counts=COUNTS)
    assert key_check.clear(spec, key_check.SERVICES[1], found, runner=run) == COUNTS
    args = seen[0][seen[0].index("-m"):]
    assert args[:4] == ["-m", "faden_gateway.tools.clear_unreadable", "--clear", "--expect"]
    assert json.loads(args[4]) == COUNTS


def test_a_tool_that_refuses_the_counts_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, json.dumps({"ok": False, "error": "changed since it was listed"}), "")

    spec = one_off.Spec("faden-gateway", "gw", None, {}, ())
    with pytest.raises(key_check.ClearError, match="changed since it was listed"):
        key_check.clear(spec, key_check.SERVICES[1], key_check.Unreadable("faden-gateway", COUNTS), runner=run)


def test_a_kept_backup_is_never_rotated(tmp_path: Path) -> None:
    for name, kind in [("20261101T000000Z", unreadable.KEPT_KIND), *((f"2026112{i}T000000Z", "manual") for i in range(4))]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "manifest.json").write_text(json.dumps({"kind": kind}), encoding="utf-8")

    backup.rotate_backups(tmp_path, retain=1, kind="manual")
    backup.rotate_backups(tmp_path, retain=0, kind=unreadable.KEPT_KIND)

    assert (tmp_path / "20261101T000000Z").is_dir()


def test_an_unencrypted_backup_clears_nothing_and_is_removed(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = install.root / "backups" / "20261201T130000Z"

    def plain(*a: Any, **k: Any) -> backup.BackupResult:
        (folder / "faden_gateway.dump").parent.mkdir(parents=True)
        (folder / "faden_gateway.dump").write_bytes(b"PGDMP")
        return backup.BackupResult(backup_dir=folder)

    monkeypatch.setattr(backup, "create_backup", plain)
    result = _run("clear 14")
    text = " ".join(result.output.split())
    assert result.exit_code == 1 and "was not encrypted, so it was removed" in text and "nothing was cleared" in text
    assert not folder.exists(), "a backup in plain form is not left behind"
    assert "clear" not in install.order


def test_services_that_do_not_come_back_fail_the_command_with_the_clearing_recorded(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6, finding 3: the restart after clearing failed, and the command said so but exited 0."""
    def up(*a: Any, **k: Any) -> int:
        services = tuple(k.get("services") or ())
        install.order.append(("up", services))
        return 0 if services == ("postgres",) else 1  # PostgreSQL runs; the restarted services do not come back

    monkeypatch.setattr(compose, "up", up)

    result = _run("clear 14")

    text = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "14 value(s) were cleared, the clearing is in the audit trail (secrets.clear_unreadable)" in text
    assert "the key record is written; but the services did not all come back" in text
    assert "`faden status`" in text and "`faden up`" in text
    (args, kwargs), = install.events
    assert kwargs["metadata"]["outcome"] == "complete", "the event as before"
    assert key_record.state(install.env) == "fresh", "the record as before: the keys open the data"

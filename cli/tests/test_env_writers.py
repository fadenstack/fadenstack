"""Only the CLI's own writer writes an install's ``.env`` and its ``secrets/`` folder.

Every write of ``.env`` goes through ``core/env_gen.py`` (``write_env_bytes``: atomic, on disk before it returns,
checked against the key record; ``replace_file`` for a restore, which puts ``.env`` and its record back as a pair).
Every write of ``secrets/`` goes through ``core/secret_files.py``. Both write with ``core/private_files.py``. A
module that writes either file itself (``Path.write_text``, ``open(..., "w")``, ``os.replace``, ``shutil.copy``,
or ``private_files`` directly) skips the key record's guard and the atomic write: a key line lost to an
interrupted write, or replaced with a new value, leaves the data it sealed unreadable (ASVS 5.0 V13.3.1).

This test reads the CLI's source and fails on such a write anywhere else, naming the file and line. The writes
it allows outside those modules are listed below, each with what it writes.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import faden_cli

SOURCE = Path(faden_cli.__file__).parent

#: The writer: these modules write .env, secrets/ and the key record beside .env.
WRITERS = frozenset({"core/env_gen.py", "core/private_files.py", "core/secret_files.py", "core/key_record.py"})

#: Writes elsewhere that touch a file named like .env or secrets/, but not an install's: (module, function).
ALLOWED: dict[tuple[str, str], str] = {
    ("core/backup.py", "restore_env"): "removes the key record when the backup has none (.env goes through env_gen)",
    ("core/backup.py", "put_back"): "removes .env and its record when the install had none before the restore",
    ("core/one_off.py", "run"): "a temporary --env-file for a one-off container, removed after it",
    ("core/local_node.py", "_start_agent_foreground"): "the local node agent's own environment file",
    ("commands/dev/dev_up.py", "_ensure_backend_env"): "the development stack's .env in a source checkout",
    ("commands/dev/dev_up.py", "_ensure_gateway_env"): "the development stack's .env in a source checkout",
    ("commands/dev/dev_up.py", "_apply_env"): "the development stack's .env in a source checkout",
    ("commands/dev/dev_down.py", "dev_down"): "removes the development stack's .env files",
}

#: A path that names .env or secrets/: the file names themselves, or the names the CLI gives such a path.
_NAMES = re.compile(r"""["']\.env["']|["']secrets["']|\bFOLDER\b|\benv_(?:path|file)\b|\.env_(?:path|file)\b""")
_PATH_METHODS = frozenset({"write_text", "write_bytes", "touch", "unlink", "rename", "symlink_to", "hardlink_to"})
_MODULE_FUNCS = {
    "os": {"replace": 1, "rename": 1, "remove": 0, "unlink": 0, "open": 0},
    "shutil": {"copy": 1, "copy2": 1, "copyfile": 1, "move": 1},
}
_PRIVATE_WRITES = frozenset({"write_private", "write_durable"})


def _writes_mode(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(set(node.value) & set("wax+"))


def _targets(call: ast.Call) -> list[ast.expr]:
    """The path(s) *call* writes, if it writes a file."""
    fn = call.func
    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id in _MODULE_FUNCS:
        index = _MODULE_FUNCS[fn.value.id].get(fn.attr)
        if index is None or len(call.args) <= index:
            return []
        if fn.value.id == "os" and fn.attr == "open":
            flags = ast.unparse(call.args[1]) if len(call.args) > 1 else ""
            return call.args[:1] if re.search(r"O_(?:WRONLY|RDWR|CREAT|TRUNC|APPEND)", flags) else []
        return [call.args[index]]
    if isinstance(fn, ast.Attribute) and fn.attr in _PATH_METHODS:
        return [fn.value]
    if isinstance(fn, ast.Attribute) and fn.attr == "replace" and len(call.args) == 1:  # Path.replace, not str's
        return [fn.value]
    if isinstance(fn, ast.Attribute) and fn.attr == "open":
        mode = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "mode"), None)
        return [fn.value] if _writes_mode(mode) else []
    if isinstance(fn, ast.Name) and fn.id == "open" and call.args:
        mode = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "mode"), None)
        return call.args[:1] if _writes_mode(mode) else []
    name = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
    return call.args[:1] if name in _PRIVATE_WRITES and call.args else []


def _own_nodes(scope: ast.AST) -> list[ast.AST]:
    """The nodes of *scope*, without those of the functions defined inside it (each is a scope of its own)."""
    found: list[ast.AST] = []
    todo = list(ast.iter_child_nodes(scope))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        found.append(node)
        todo.extend(ast.iter_child_nodes(node))
    return found


def _named_paths(nodes: list[ast.AST]) -> set[str]:
    """The local names a scope binds to a path that names .env or secrets/ (``env = install / ".env"``)."""
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            if _NAMES.search(ast.unparse(node.value)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names |= {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}
        elif isinstance(node, ast.For) and _NAMES.search(ast.unparse(node.iter)):
            names |= {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
    return names


def _writes(path: Path) -> list[tuple[str, int, str]]:
    """(function, line, call) of every write in *path* whose target names .env or secrets/."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    scopes: list[tuple[str, ast.AST]] = [("<module>", tree)]
    scopes += [(n.name, n) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    found: list[tuple[str, int, str]] = []
    for name, scope in scopes:
        nodes = _own_nodes(scope)
        named = _named_paths(nodes)
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            for target in _targets(node):
                used = {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
                if _NAMES.search(ast.unparse(target)) or used & named:
                    found.append((name, node.lineno, ast.unparse(node)[:100]))
    return found


def _all_writes() -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], list[str]] = {}
    for path in sorted(SOURCE.rglob("*.py")):
        module = path.relative_to(SOURCE).as_posix()
        if module in WRITERS:
            continue
        for function, line, call in _writes(path):
            found.setdefault((module, function), []).append(f"{module}:{line}: {call}")
    return found


def test_only_the_writer_writes_env_and_the_key_files() -> None:
    stray = [line for key, lines in _all_writes().items() if key not in ALLOWED for line in lines]
    assert not stray, (
        "These write .env or secrets/ themselves. Use env_gen.write_env_bytes (or rewrite_env) for .env and "
        "secret_files.write for secrets/:\n" + "\n".join(stray)
    )


def test_every_allowed_write_is_still_there() -> None:
    found = _all_writes()
    gone = sorted(f"{module} {function}" for module, function in ALLOWED if (module, function) not in found)
    assert not gone, "Remove these from ALLOWED, they write nothing any more: " + ", ".join(gone)


def test_the_check_finds_a_direct_write(tmp_path: Path) -> None:
    """The check itself: each way of writing .env or secrets/ by hand is found, in a function and at module level."""
    module = tmp_path / "stray.py"
    module.write_text(
        "import os, shutil\n"
        "from pathlib import Path\n"
        "from faden_cli.core.private_files import write_private\n"
        "def one(install: Path, env_path: Path, data: bytes) -> None:\n"
        "    env_path.write_text('A=1')\n"
        "    (install / '.env').write_bytes(data)\n"
        "    target = install / 'secrets' / 'KEY'\n"
        "    target.write_bytes(data)\n"
        "    os.replace(install / 'tmp', env_path)\n"
        "    shutil.copy2(install / 'old', install / '.env')\n"
        "    write_private(install / '.env', data)\n"
        "    with open(env_path, 'a') as handle:\n"
        "        handle.write('B=2')\n"
        "    'a,b'.replace(',', ';')\n"
        "    env_path.read_text()\n"
        "Path('.env').touch()\n",
        encoding="utf-8",
    )
    found = sorted((function, line) for function, line, _ in _writes(module))
    assert found == [
        ("<module>", 16), ("one", 5), ("one", 6), ("one", 8), ("one", 9), ("one", 10), ("one", 11), ("one", 12),
    ]

"""Scan the model packages that a model file can name for calls they make when imported.

mlx_lm and mlx_vlm build a module name from a value in a model's config files and import it (the agent refuses a value
that is not a plain name, worker.py ``refuse_model_code``). A plain name can still only reach a module in one of the
folders below, so this build step reads every ``.py`` file there (with ``ast``, never importing one) and fails when a
module runs a call at import time whose name suggests loading, opening, fetching or executing something.

An import-time call is a call inside a module-level statement, except inside a ``def`` body, a lambda, an ``import``
or the body of the exact guard ``if __name__ == "__main__":`` (either operand order; its ``elif``/``else`` runs at
import and is scanned; any other test that mentions ``__name__`` is an ordinary ``if``). A class body runs at import
time and is scanned, with its decorators, bases and keywords, recursively for nested classes. Decorators and default
values of a ``def`` run at import time and are scanned.

Import aliases are resolved before the match. Every ``import``/``from ... import`` anywhere in the file (any depth: ``if``,
``try``, class bodies, functions: conservative) gives a name a meaning: ``import X as Y`` -> Y is X; ``from X import Y
[as Z]`` -> Z (or Y) is X.Y; a relative import keeps its dots (``.m.f``). A module-level ``f = torch.load`` or ``f = g``
(a Name or Attribute on the right) makes ``f`` mean what that text resolves to, one pass, one level. The leftmost name of
a call's function is replaced by each meaning it has anywhere in the file, and the source text and every resolved text
are matched. A hit keeps the source text in ``call`` and adds ``resolved``. ``from X import *`` is its own hit
(``star import from X``) when X matches the risky names; otherwise it is ignored.

Usage: python -I import_scan.py <site-packages> <record.json>
Exit 0: no hit, no parse error, no missing folder, no compiled file. The record is written in every case.
Standard library only.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

#: The folders (relative to site-packages) whose modules a model file's type name can import. One list; add a folder
#: here when a library version starts importing a module named from a model file somewhere else.
FOLDERS = (
    "mlx_lm/models",  # mlx_lm/utils.py: model_type
    "mlx_lm/chat_templates",  # mlx_lm/tokenizer_utils.py: chat_template_type
    "mlx_lm/tool_parsers",  # mlx_lm/tokenizer_utils.py: tool_parser_type
    "mlx_vlm/models",  # mlx_vlm/utils.py, generate/image.py, edit_image.py, video_generation.py: model_type
    "mlx_vlm/speculative/drafters",  # mlx_vlm/utils.py: model_type, speculators_model_type
    "mlx_vlm/tools/parsers",  # mlx_vlm/tools/registry.py: tool_parser_type
)
RISKY = re.compile(
    r"load|open|pickle|unpickl|urlopen|request|download|subprocess|system|exec|eval|hf_hub|snapshot|import_module|__import__",
    re.IGNORECASE,
)
#: Files that run code when imported but that ``ast`` cannot read.
COMPILED = (".so", ".pyd", ".dylib", ".pyc")
_SKIP_BODY = (ast.Import, ast.ImportFrom, ast.Lambda)


def _is_main_guard(test: ast.AST) -> bool:
    """Exactly ``__name__ == "__main__"`` or ``"__main__" == __name__``: one Eq compare of the name and the constant."""
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)):
        return False
    operands = [test.left, test.comparators[0]]
    names = [o for o in operands if isinstance(o, ast.Name) and o.id == "__name__"]
    consts = [o for o in operands if isinstance(o, ast.Constant) and o.value == "__main__"]
    return len(names) == 1 and len(consts) == 1


def _calls(node: ast.AST):
    """Calls that run when the statement ``node`` runs at module level (no recursion: a work list)."""
    todo = [node]
    while todo:
        cur = todo.pop()
        if isinstance(cur, ast.If) and _is_main_guard(cur.test):
            todo.extend(cur.orelse)  # the body runs only as a script; else/elif runs on import
            continue
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # The body runs later; decorators and defaults run now.
            todo.extend(cur.decorator_list)
            todo.extend(cur.args.defaults)
            todo.extend(d for d in cur.args.kw_defaults if d is not None)
            continue
        if isinstance(cur, _SKIP_BODY):
            continue
        if isinstance(cur, ast.Call):
            yield cur
        todo.extend(ast.iter_child_nodes(cur))


def _import_meanings(tree: ast.AST) -> tuple[dict[str, set[str]], list[tuple[int, str]]]:
    """name -> every full dotted name it can mean (all import statements in the file), and the ``import *`` modules."""
    meanings: dict[str, set[str]] = {}
    stars: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    meanings.setdefault(a.asname, set()).add(a.name)
        elif isinstance(node, ast.ImportFrom):
            mod = "." * node.level + (node.module or "")
            for a in node.names:
                if a.name == "*":
                    stars.append((node.lineno, mod))
                else:
                    full = mod + a.name if mod.endswith(".") or not mod else f"{mod}.{a.name}"
                    meanings.setdefault(a.asname or a.name, set()).add(full)
    return meanings, stars


_LEFT = re.compile(r"[A-Za-z_]\w*")


def _resolve(text: str, meanings: dict[str, set[str]]) -> list[str]:
    """``text`` with its leftmost name replaced by each meaning that name has (empty when it has none)."""
    m = _LEFT.match(text)
    if not m or m.group() not in meanings:
        return []
    return sorted(t + text[m.end():] for t in meanings[m.group()])


def _add_assignment_aliases(tree: ast.Module, meanings: dict[str, set[str]]) -> None:
    """Module-level ``Name = Name|Attribute``: the target means what the value resolves to (one pass, in file order)."""
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, (ast.Name, ast.Attribute)):
            text = ast.unparse(stmt.value)
            values = _resolve(text, meanings) or [text]
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    meanings.setdefault(tgt.id, set()).update(values)


def scan_source(source: bytes, name: str) -> list[dict]:
    tree = ast.parse(source, filename=name)
    meanings, stars = _import_meanings(tree)
    _add_assignment_aliases(tree, meanings)
    hits = [
        {"at": f"{name}:{line}", "call": f"from {mod} import *", "kind": f"star import from {mod}"}
        for line, mod in stars
        if RISKY.search(mod)
    ]
    for stmt in tree.body:
        for call in _calls(stmt):
            func = ast.unparse(call.func)
            resolved = _resolve(func, meanings)
            if RISKY.search(func) or any(RISKY.search(r) for r in resolved):
                hit = {"at": f"{name}:{call.lineno}", "call": ast.unparse(call)[:200]}
                if resolved:
                    hit["resolved"] = next((r for r in resolved if RISKY.search(r)), resolved[0])
                hits.append(hit)
    return sorted(hits, key=lambda h: (int(h["at"].rsplit(":", 1)[1]), h["call"]))


def scan(site: Path) -> dict:
    record: dict = {"folders": list(FOLDERS), "files": 0, "files_by_folder": {}, "hits": [], "errors": [], "missing": [], "compiled": []}
    for folder in FOLDERS:
        root = site / folder
        if not root.is_dir():
            record["missing"].append(folder)
            continue
        count = 0
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(site).as_posix()
            if "__pycache__" in path.parts or not path.is_file() and not path.is_symlink():
                continue
            if path.suffix in COMPILED and "__pycache__" not in path.parts:
                record["compiled"].append(rel)
            if path.suffix != ".py":
                continue
            count += 1
            try:
                record["hits"].extend(scan_source(path.read_bytes(), rel))
            except (SyntaxError, ValueError, RecursionError, OSError) as exc:
                record["errors"].append({"file": rel, "error": f"{type(exc).__name__}: {exc}"[:200]})
        record["files_by_folder"][folder] = count
        record["files"] += count
        if count == 0:
            record["missing"].append(f"{folder} (no .py file)")
    record["ok"] = not (record["hits"] or record["errors"] or record["missing"] or record["compiled"])
    return record


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.split("Usage:")[1].splitlines()[0].strip(), file=sys.stderr)
        return 2
    site, out = Path(argv[1]), Path(argv[2])
    record = {"site": str(site), **scan(site)}
    out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"import scan: {record['files']} files in {len(FOLDERS)} folders, {len(record['hits'])} hits, "
          f"{len(record['errors'])} parse errors, {len(record['missing'])} missing folders, "
          f"{len(record['compiled'])} compiled files")
    for hit in record["hits"]:
        print(f"  HIT {hit['at']}: {hit['call']}", file=sys.stderr)
    for err in record["errors"]:
        print(f"  ERROR {err['file']}: {err['error']}", file=sys.stderr)
    for name in record["missing"] + record["compiled"]:
        print(f"  PROBLEM {name}", file=sys.stderr)
    return 0 if record["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

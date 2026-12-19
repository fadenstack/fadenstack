"""Scan the model packages that a model file can name for calls they make when imported.

mlx_lm and mlx_vlm build a module name from a value in a model's config files and import it (the agent refuses a value
that is not a plain name, worker.py ``refuse_model_code``). A plain name can still only reach a module in one of the
folders below, so this build step reads every ``.py`` file there (with ``ast``, never importing one) and fails when a
module runs a call at import time whose name suggests loading, opening, fetching or executing something.

An import-time call is a call inside a module-level statement, except inside a ``def`` (its body and lambdas), a
``class`` (body), an ``import`` or an ``if`` whose test mentions ``__name__``. Decorators and default values of a
``def`` run at import time and are scanned.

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
_SKIP_BODY = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom, ast.Lambda)


def _mentions_name(test: ast.AST) -> bool:
    return any(isinstance(n, ast.Name) and n.id == "__name__" for n in ast.walk(test))


def _calls(node: ast.AST):
    """Calls that run when the statement ``node`` runs at module level (no recursion: a work list)."""
    todo = [node]
    while todo:
        cur = todo.pop()
        if isinstance(cur, ast.If) and _mentions_name(cur.test):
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


def scan_source(source: bytes, name: str) -> list[dict]:
    tree = ast.parse(source, filename=name)
    hits = []
    for stmt in tree.body:
        for call in _calls(stmt):
            func = ast.unparse(call.func)
            if RISKY.search(func):
                hits.append({"at": f"{name}:{call.lineno}", "call": ast.unparse(call)[:200]})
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

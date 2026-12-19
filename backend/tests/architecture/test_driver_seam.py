"""F1 architecture guard: shared backend code must not branch on driver keys or import drivers.

Inspects Python syntax trees (``ast``), never raw text. Driver keys are read from
``registry.keys()`` at test time.

Scope:
    ``backend/faden_backend/**/*.py`` excluding ``db/migrations/**``,
    ``services/inference/drivers/**`` and ``services/inference/registry.py``.

Hits (one per AST node):
    - ``key-compare``: an ``ast.Compare`` with a registered driver key as a string constant
      among its operands (``left`` or ``comparators``), also inside a tuple, list or set
      (``driver in ("ray", ...)``).
    - ``driver-import``: an ``ast.Import`` or ``ast.ImportFrom`` (absolute, relative, inside a
      function, or under ``TYPE_CHECKING``) targeting ``faden_backend.services.inference.drivers.<driver>``.

Exception list (``driver_seam_exceptions.json``):
    Fails when hits per ``(file, kind)`` differ from ``count`` (fewer hits: lower the count, so
    the list only shrinks), an entry has no hits left, or a hit has no entry.
"""

from __future__ import annotations

import ast
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from faden_backend.services.inference.registry import registry

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = BACKEND_ROOT / "faden_backend"
EXCEPTIONS_PATH = Path(__file__).resolve().parent / "driver_seam_exceptions.json"
DRIVERS_PREFIX = "faden_backend.services.inference.drivers"
VALID_KINDS = frozenset({"key-compare", "driver-import"})


@dataclass(frozen=True)
class SeamHit:
    file: str
    kind: str
    lineno: int


def _is_excluded(rel_from_package: str) -> bool:
    return (
        rel_from_package.startswith("db/migrations/")
        or rel_from_package.startswith("services/inference/drivers/")
        or rel_from_package == "services/inference/registry.py"
    )


def _is_driver_module(module: str) -> bool:
    if not module.startswith(DRIVERS_PREFIX + "."):
        return False
    sub = module[len(DRIVERS_PREFIX) + 1 :].split(".", 1)[0]
    return bool(sub)


def _resolve_import_from(node: ast.ImportFrom, package_parts: list[str]) -> str:
    if node.level == 0:
        return node.module or ""
    up = node.level - 1
    if up > len(package_parts):
        return node.module or ""
    base = package_parts[: len(package_parts) - up] if up > 0 else list(package_parts)
    if node.module:
        return ".".join([*base, node.module])
    return ".".join(base)


def _holds_driver_key(operand: ast.expr, driver_keys: set[str]) -> bool:
    if isinstance(operand, (ast.Tuple, ast.List, ast.Set)):
        return any(_holds_driver_key(item, driver_keys) for item in operand.elts)
    return isinstance(operand, ast.Constant) and isinstance(operand.value, str) and operand.value in driver_keys


def scan_source(
    source: str,
    *,
    rel_file: str,
    driver_keys: set[str],
    package_parts: list[str],
) -> list[SeamHit]:
    """Return every F1 seam hit in a single Python module's AST."""
    tree = ast.parse(source, filename=rel_file)
    hits: list[SeamHit] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            if any(_holds_driver_key(op, driver_keys) for op in (node.left, *node.comparators)):
                hits.append(SeamHit(file=rel_file, kind="key-compare", lineno=node.lineno))
        elif isinstance(node, ast.Import):
            if any(_is_driver_module(alias.name) for alias in node.names):
                hits.append(SeamHit(file=rel_file, kind="driver-import", lineno=node.lineno))
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import_from(node, package_parts)
            is_hit = _is_driver_module(resolved) or (
                resolved == DRIVERS_PREFIX
                and any(alias.name != "*" for alias in node.names)
            )
            if is_hit:
                hits.append(SeamHit(file=rel_file, kind="driver-import", lineno=node.lineno))
    hits.sort(key=lambda h: (h.file, h.kind, h.lineno))
    return hits


def scan_backend(*, driver_keys: set[str] | None = None) -> list[SeamHit]:
    """Scan all in-scope backend modules and return their seam hits."""
    keys = set(registry.keys()) if driver_keys is None else set(driver_keys)
    hits: list[SeamHit] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        rel_from_pkg = path.relative_to(PACKAGE_ROOT).as_posix()
        if _is_excluded(rel_from_pkg):
            continue
        rel_from_backend = path.relative_to(BACKEND_ROOT).as_posix()
        parts = list(path.relative_to(BACKEND_ROOT).with_suffix("").parts)
        package_parts = parts[:-1]
        hits.extend(
            scan_source(
                path.read_text(encoding="utf-8"),
                rel_file=rel_from_backend,
                driver_keys=keys,
                package_parts=package_parts,
            )
        )
    return hits


def check_against_exceptions(
    hits: list[SeamHit],
    entries: list[dict[str, Any]],
) -> list[str]:
    """Compare *hits* against exception *entries* and return human-readable failures."""
    errors: list[str] = []
    allowed: dict[tuple[str, str], int] = {}
    for entry in entries:
        file_path = entry["file"]
        kind = entry["kind"]
        count = int(entry["count"])
        if kind not in VALID_KINDS:
            errors.append(f"invalid kind {kind!r} in exception for {file_path}")
            continue
        if count <= 0:
            errors.append(f"non-positive count {count} in exception for {file_path} [{kind}]")
            continue
        key = (file_path, kind)
        if key in allowed:
            errors.append(f"duplicate exception entry for {file_path} [{kind}]")
            continue
        allowed[key] = count

    actual_by_key: dict[tuple[str, str], list[int]] = defaultdict(list)
    for hit in hits:
        actual_by_key[(hit.file, hit.kind)].append(hit.lineno)

    for (file_path, kind), lines in sorted(actual_by_key.items()):
        limit = allowed.get((file_path, kind))
        if limit is None:
            errors.append(
                f"unapproved {kind} in {file_path} (lines {lines}): add no new driver branching in shared code"
            )
        elif len(lines) > limit:
            errors.append(
                f"{file_path} [{kind}] has {len(lines)} hits (lines {lines}), exceeding allowed {limit}"
            )
        elif len(lines) < limit:
            errors.append(
                f"{file_path} [{kind}] has {len(lines)} hits left (lines {lines}); lower its count from {limit}"
            )

    for (file_path, kind), limit in sorted(allowed.items()):
        if not actual_by_key.get((file_path, kind)):
            errors.append(
                f"stale exception entry {file_path} [{kind}] (allowed {limit}) has 0 hits left; remove it"
            )

    return errors


# ── Self-tests on snippets (every hit form and every non-hit form) ────────


@pytest.mark.parametrize(
    ("label", "snippet", "expected_kind"),
    [
        ("eq_right", 'x = (driver == "ray")\n', "key-compare"),
        ("neq_right", 'x = (driver != "standalone")\n', "key-compare"),
        ("eq_left", 'x = ("ray" == driver)\n', "key-compare"),
        ("chained_compare", 'x = (a == driver == "standalone")\n', "key-compare"),
        ("in_tuple", 'x = driver in ("ray", "other")\n', "key-compare"),
        ("not_in_set", 'x = driver not in {"standalone"}\n', "key-compare"),
        ("in_list", 'x = driver in ["ray"]\n', "key-compare"),
        (
            "abs_import_module",
            "import faden_backend.services.inference.drivers.ray.schemas\n",
            "driver-import",
        ),
        (
            "abs_from_import",
            "from faden_backend.services.inference.drivers.standalone import metal_policy\n",
            "driver-import",
        ),
        (
            "abs_from_drivers_pkg",
            "from faden_backend.services.inference.drivers import ray\n",
            "driver-import",
        ),
        (
            "relative_import_same_pkg",
            "from .drivers.ray.client import RayClusterClient\n",
            "driver-import",
        ),
        (
            "relative_import_parent",
            "from ..inference.drivers.standalone.admission import node_refusal\n",
            "driver-import",
        ),
        (
            "import_in_function",
            "def f():\n    from faden_backend.services.inference.drivers.ray.secrets import seal_token\n",
            "driver-import",
        ),
        (
            "import_under_type_checking",
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from faden_backend.services.inference.drivers.ray.driver import RayDriver\n",
            "driver-import",
        ),
    ],
)
def test_self_hit_forms(label: str, snippet: str, expected_kind: str) -> None:
    hits = scan_source(
        snippet,
        rel_file="faden_backend/services/inference/sample.py",
        driver_keys={"ray", "standalone"},
        package_parts=["faden_backend", "services", "inference"],
    )
    assert len(hits) == 1, f"{label}: expected 1 hit, got {hits}"
    assert hits[0].kind == expected_kind


@pytest.mark.parametrize(
    ("label", "snippet"),
    [
        ("named_constant_compare", 'RAY = "ray"\nx = (driver == RAY)\n'),
        ("help_string", 'HELP = "Use ray or standalone drivers."\n'),
        ("log_line", 'log.info("driver is ray, not standalone")\n'),
        ("param_default", 'def resolve(node, *, driver: str = "ray"):\n    return driver\n'),
        ("dict_literal", 'd = {"ray": 1, "standalone": 2}\n'),
        ("non_driver_import", "from faden_backend.services.inference.registry import registry\n"),
    ],
)
def test_self_non_hit_forms(label: str, snippet: str) -> None:
    hits = scan_source(
        snippet,
        rel_file="faden_backend/services/inference/sample.py",
        driver_keys={"ray", "standalone"},
        package_parts=["faden_backend", "services", "inference"],
    )
    assert hits == [], f"{label}: expected no hits, got {hits}"


def test_self_exception_list_rules() -> None:
    hit = SeamHit(file="faden_backend/a.py", kind="key-compare", lineno=10)
    second = SeamHit(file="faden_backend/a.py", kind="key-compare", lineno=20)
    entry = {"file": "faden_backend/a.py", "kind": "key-compare", "count": 1}

    assert check_against_exceptions([hit], [entry]) == []
    # Exceeding count fails.
    assert check_against_exceptions([hit, second], [entry]) != []
    # Fewer hits than count fails until the count is lowered.
    assert check_against_exceptions([hit], [{**entry, "count": 2}]) != []
    # Entry with 0 hits left fails.
    assert check_against_exceptions([], [entry]) != []
    # Hit with no entry fails.
    assert check_against_exceptions([hit], []) != []


# ── Live codebase check ───────────────────────────────────────────────────


def test_backend_driver_seam() -> None:
    doc = json.loads(EXCEPTIONS_PATH.read_text(encoding="utf-8"))
    entries = doc["entries"]
    hits = scan_backend()
    errors = check_against_exceptions(hits, entries)
    assert errors == [], "F1 driver-seam violations:\n" + "\n".join(f"  - {e}" for e in errors)


def test_console_driver_keys_match_registry() -> None:
    console_exceptions = (
        BACKEND_ROOT.parent / "frontend" / "app" / "lib" / "driverSeamExceptions.json"
    )
    doc = json.loads(console_exceptions.read_text(encoding="utf-8"))
    assert sorted(doc["driver_keys"]) == registry.keys()

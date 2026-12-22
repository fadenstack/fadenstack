"""An install's databases, counted, for the restore and upgrade test (restore-upgrade.sh).

    python3 snapshot.py probe add|more         rows of the test's own in every database of the install
    python3 snapshot.py take <file.json>       every database: migration heads, tables and their row counts
    python3 snapshot.py diff <expected> <actual> (--equal | --kept) [--plus <db>.<schema>.<table>=<n> ...]
                                               [--allow <db>.<schema>.<table> ...]

``--equal``: a restore must give back exactly what the backup held, so every difference counts, both ways.
``--kept``: an upgrade may add tables, rows and migrations but must lose none: every table of the expected
snapshot is there with at least its rows, and the probe rows are the same. ``--allow`` names a table the
services write to on their own (an audit log, a heartbeat); its count is reported, not judged. ``--plus``
names a table that must have exactly n rows more: the restore records itself in the audit log after it.

Reads the install's PostgreSQL through ``docker exec`` as its superuser, over the container's socket. The
server's own database ``postgres`` is left out: a backup leaves it out too. Prints names and counts only, no
values.
Standard library only: it runs on a bare test machine.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

CONTAINER = "faden-postgres"
PROBE = "faden_e2e_probe"


def psql(sql: str, db: str = "postgres") -> str:
    """*sql* run in *db*; its rows, ``-tA``. Stops the test on an error."""
    proc = subprocess.run(  # noqa: S603
        ["docker", "exec", "-i", CONTAINER, "psql", "-U", "postgres", "-X", "-q", "-t", "-A",  # noqa: S607
         "-v", "ON_ERROR_STOP=1", "-d", db],
        input=sql.encode(), capture_output=True, check=False,
    )
    if proc.returncode != 0:
        sys.exit(f"psql in {db} failed: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout.decode(errors="replace")


def databases() -> list[str]:
    """The install's databases, without templates and without ``postgres``."""
    query = "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres' ORDER BY 1"
    rows = psql(query)
    return [line.strip() for line in rows.splitlines() if line.strip()]


def probe(how: str) -> None:
    """``add``: a probe table with three rows in each database. ``more``: two rows more, the oldest gone."""
    for db in databases():
        if how == "add":
            psql(
                f"CREATE TABLE IF NOT EXISTS {PROBE} (id int PRIMARY KEY, note text NOT NULL);"
                f"INSERT INTO {PROBE} VALUES (1, 'one {db}'), (2, 'two {db}'), (3, 'three {db}');",
                db,
            )
        else:
            psql(
                f"INSERT INTO {PROBE} SELECT max(id) + 1, 'more' FROM {PROBE};"
                f"INSERT INTO {PROBE} SELECT max(id) + 1, 'more' FROM {PROBE};"
                f"DELETE FROM {PROBE} WHERE id = (SELECT min(id) FROM {PROBE});",
                db,
            )
    print(f"probe {how}: {len(databases())} databases")


def take(out: Path) -> dict[str, object]:
    """The snapshot, written to *out* as JSON."""
    snap: dict[str, object] = {"taken": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "databases": {}}
    for db in databases():
        has_alembic = psql("SELECT to_regclass('public.alembic_version') IS NOT NULL;", db).strip() == "t"
        found = psql("SELECT version_num FROM alembic_version;", db) if has_alembic else ""
        heads = sorted(line.strip() for line in found.splitlines() if line.strip())
        counting = psql(
            "SELECT format('SELECT %L || '' '' || count(*) FROM %I.%I;', table_schema || '.' || table_name, "
            "table_schema, table_name) FROM information_schema.tables WHERE table_schema NOT IN "
            "('pg_catalog', 'information_schema') AND table_type = 'BASE TABLE' ORDER BY 1;",
            db,
        )
        tables: dict[str, int] = {}
        if counting.strip():
            for line in psql(counting, db).splitlines():
                name, _, count = line.strip().rpartition(" ")
                if name:
                    tables[name] = int(count)
        rows = None
        if psql(f"SELECT to_regclass('public.{PROBE}') IS NOT NULL;", db).strip() == "t":
            listed = "coalesce(string_agg(id || ':' || note, ',' ORDER BY id), '')"
            rows = psql(f"SELECT md5({listed}) FROM {PROBE};", db)
        snap["databases"][db] = {  # type: ignore[index]
            "heads": heads, "tables": tables, "probe": rows.strip() if rows is not None else None,
        }
    out.write_text(json.dumps(snap, indent=1, sort_keys=True), encoding="utf-8")
    dbs: dict[str, dict] = snap["databases"]  # type: ignore[assignment]
    print(f"snapshot {out}: {len(dbs)} databases, {sum(len(d['tables']) for d in dbs.values())} tables")
    return snap


def diff(
    expected_path: Path, actual_path: Path, *, equal: bool, allowed: set[str], plus: dict[str, int] | None = None,
) -> int:
    """The differences, printed; 0 when none counts."""
    expected = json.loads(expected_path.read_text(encoding="utf-8"))["databases"]
    actual = json.loads(actual_path.read_text(encoding="utf-8"))["databases"]
    problems: list[str] = []
    notes: list[str] = []
    for db in sorted(set(expected) - set(actual)):
        problems.append(f"database missing: {db}")
    if equal:
        problems += [f"database not expected: {db}" for db in sorted(set(actual) - set(expected))]
    for db in sorted(set(expected) & set(actual)):
        exp, act = expected[db], actual[db]
        if equal and exp["heads"] != act["heads"]:
            problems.append(f"migrations {db}: expected {exp['heads']}, found {act['heads']}")
        if exp["probe"] != act["probe"]:
            problems.append(f"probe rows {db}: not the same")
        for table in sorted(set(exp["tables"]) - set(act["tables"])):
            problems.append(f"table missing: {db}.{table} ({exp['tables'][table]} rows)")
        if equal:
            added = sorted(set(act["tables"]) - set(exp["tables"]))
            problems += [f"table not expected: {db}.{table}" for table in added]
        for table in sorted(set(exp["tables"]) & set(act["tables"])):
            want, got = exp["tables"][table], act["tables"][table]
            want += (plus or {}).get(f"{db}.{table}", 0)
            if want == got or (not equal and got >= want):
                continue
            text = f"rows {db}.{table}: expected {want}{'' if equal else ' or more'}, found {got}"
            (notes if f"{db}.{table}" in allowed else problems).append(text)
    mode = "equal" if equal else "nothing lost"
    print(f"{expected_path.name} -> {actual_path.name} ({mode})")
    for line in problems:
        print(f"  DIFF  {line}")
    for line in notes:
        print(f"  ALLOW {line}")
    print("  PASS" if not problems else f"  FAIL ({len(problems)})")
    return 0 if not problems else 1


def main(argv: list[str]) -> int:
    """The command line (see the module's text)."""
    if argv[:1] == ["probe"] and argv[1:] in (["add"], ["more"]):
        probe(argv[1])
        return 0
    if argv[:1] == ["take"] and len(argv) == 2:  # noqa: PLR2004
        take(Path(argv[1]))
        return 0
    if argv[:1] == ["diff"] and len(argv) >= 4 and argv[3] in ("--equal", "--kept"):  # noqa: PLR2004
        allowed: set[str] = set()
        plus: dict[str, int] = {}
        flag = ""
        for arg in argv[4:]:
            if arg in ("--allow", "--plus"):
                flag = arg
            elif flag == "--allow":
                allowed.add(arg)
            elif flag == "--plus" and arg.rpartition("=")[2].isdigit():
                name, _, count = arg.rpartition("=")
                plus[name] = int(count)
            else:
                print(__doc__)
                return 2
        return diff(Path(argv[1]), Path(argv[2]), equal=argv[3] == "--equal", allowed=allowed, plus=plus)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

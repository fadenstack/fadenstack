#!/usr/bin/env python3
"""Check release artifacts for the Mac runtime."""

import argparse
import csv
import hashlib
import json
import mmap
import re
import stat
import struct
import subprocess
import sys
import tarfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen

MAC_PRODUCT = "pkg:oci/mac-runtime-arm64?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
DIGEST_FORM = re.compile(r"sha256:[0-9a-f]{64}")
SYFT_VERSION = "1.57.2"
OSV_SCANNER_VERSION = "2.7.1"
PACKAGE_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
PACKAGE_VERSION = r"[A-Za-z0-9][A-Za-z0-9.!+_-]*"
WHEEL_VERSION = r"[A-Za-z0-9][A-Za-z0-9.!+_]*"
WHEEL_TAG = r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*"
LOCK_PIN = re.compile(rf"({PACKAGE_NAME})==({PACKAGE_VERSION})")
# The mirror reference uses the lock format checked by fetch_deps.py.
LOCK_WHEEL_PIN = re.compile(
    rf"({PACKAGE_NAME}) @ file://@WHEELS@/"
    rf"([A-Za-z0-9](?:[A-Za-z0-9._]*[A-Za-z0-9])?)-({WHEEL_VERSION})"
    rf"(?:-[0-9][A-Za-z0-9_]*)?(?:-{WHEEL_TAG}){{3}}\.whl"
)
LOCK_HASH = re.compile(r"--hash=[A-Za-z0-9_]+:[A-Fa-f0-9]+")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _product_id(digest: str) -> str:
    return f"pkg:oci/mac-runtime-arm64@{digest}?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"


def _read_digest(digests: Path) -> str:
    digest = _read_json(digests).get("manifest_digest")
    if not isinstance(digest, str) or not DIGEST_FORM.fullmatch(digest):
        raise ValueError(f"{digests.name}: manifest_digest must be sha256: and 64 lowercase hexadecimal characters")
    return digest


def _covers(statement: dict, finding_ids: set[str], purls: set[str], product_id: str) -> bool:
    if statement["status"] not in {"not_affected", "fixed"}:
        return False
    vulnerability = statement["vulnerability"]
    statement_ids = {vulnerability["name"], *vulnerability.get("aliases", [])}
    if statement_ids.isdisjoint(finding_ids):
        return False
    for product in statement["products"]:
        if product["@id"] != product_id:
            continue
        if "subcomponents" not in product or any(
            subcomponent["@id"] in purls for subcomponent in product["subcomponents"]
        ):
            return True
    return False


def _severity(group: dict, records: list[dict]) -> str:
    labels = [
        str(record["database_specific"]["severity"])
        for record in records
        if "severity" in (record.get("database_specific") or {})
    ]
    limits = {"negligible": 0.0, "low": 0.1, "medium": 4.0, "high": 7.0, "critical": 9.0}
    if "max_severity" in group:
        try:
            score = float(group["max_severity"])
        except (TypeError, ValueError):
            return "Unknown"
        if 0 <= score <= 10:
            return next(label.title() for label in reversed(limits) if score >= limits[label])
        return "Unknown"
    return max(labels, key=lambda label: limits.get(label.casefold(), 11), default="Unknown")



def _known_fix(known: Path, entry: dict) -> tuple[bool, str | None]:
    """Whether the entry names a fix, and the re-check line of an entry that names none."""
    name = f"{known.name}: entry {entry.get('id')}"
    if "fixed" not in entry:
        raise ValueError(f"{name} needs fixed (the fixed version or commit, or null)")
    fixed = entry["fixed"]
    if isinstance(fixed, str):
        if not fixed.strip():
            raise ValueError(f"{name} needs fixed to be a version or commit, or null; it is empty")
        return True, None
    if fixed is not None:
        raise ValueError(f"{name} needs fixed to be a string or null")
    checked = entry.get("fixed_checked")
    values = [checked.get(key) for key in ("date", "source")] if isinstance(checked, dict) else []
    if len(values) != 2 or not all(isinstance(value, str) and value.strip() for value in values):
        raise ValueError(f"{name} has fixed null and needs fixed_checked with a date and a source")
    date, source = values
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError(date)
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{name} needs fixed_checked.date as YYYY-MM-DD") from None
    return False, f"{entry['id']} no fix known as of {date} ({source}): re-check at the release build"


def _known_findings(known: Path) -> list[dict]:
    entries = _read_json(known)
    if not isinstance(entries, list):
        raise ValueError(f"{known.name}: expected a list of known issues")
    fields = ("id", "library", "version", "purl", "severity", "source", "reason")
    for entry in entries:
        missing = [field for field in fields if not isinstance(entry.get(field), str) or not entry[field].strip()]
        if missing or not isinstance(entry.get("aliases"), list):
            raise ValueError(f"{known.name}: entry {entry.get('id')} needs {', '.join(missing or ['aliases'])}")
    fixes = [_known_fix(known, entry) for entry in entries]
    return [
        {
            "source": "known",
            "name": entry["library"],
            "version": entry["version"],
            "purls": {entry["purl"]},
            "ids": [entry["id"]],
            "finding_ids": {entry["id"], *entry["aliases"]},
            "severity": entry["severity"],
            "fix_known": fix_known,
            "recheck": recheck,
        }
        for entry, (fix_known, recheck) in zip(entries, fixes)
    ]


def _has_fix(record: dict, report: str) -> bool:
    """A ``fixed`` event in any range of any affected entry: a version or a commit, any range type.
    ``last_affected`` and ``limit`` are not a fix. A malformed affected entry, range or event is refused with the
    report's name and the record's id."""
    def malformed(what: str) -> ValueError:
        return ValueError(f"{report}: record {record.get('id')}: {what}")

    affected_list = record.get("affected")
    if affected_list is not None and not isinstance(affected_list, list):
        raise malformed("affected must be a list")
    found = False
    for affected in affected_list or []:
        if not isinstance(affected, dict):
            raise malformed("every affected entry must be an object")
        ranges = affected.get("ranges")
        if ranges is not None and not isinstance(ranges, list):
            raise malformed("ranges must be a list")
        for range_ in ranges or []:
            if not isinstance(range_, dict):
                raise malformed("every range must be an object")
            events = range_.get("events")
            if events is not None and not isinstance(events, list):
                raise malformed("events must be a list")
            for event in events or []:
                if not isinstance(event, dict):
                    raise malformed("every event must be an object")
                found = found or "fixed" in event
    return found


def _carries_severity(record: dict) -> bool:
    if bool(record.get("severity")) or "severity" in (record.get("database_specific") or {}):
        return True
    affected = record.get("affected")
    return isinstance(affected, list) and any(
        isinstance(entry, dict) and (
            bool(entry.get("severity"))
            or "severity" in (entry["database_specific"] if isinstance(entry.get("database_specific"), dict) else {})
        )
        for entry in affected
    )


def _is_unmaintained_notice(
    group: dict, ids: list[str], finding_ids: set[str], entry_records: dict[str, dict], all_records: dict[str, list[dict]],
    package: str,
) -> bool:
    """A RUSTSEC notice that the crate is unmaintained: every member id starts with RUSTSEC-, each member's affected entry
    of this package says database_specific.informational == "unmaintained", and no member, alias record or group score
    carries a severity (the records of every report given count). Anything else (unsound, another value, no affected entry) is a finding."""
    # Every id of the group and every alias of the finding needs a record that is examined here; a record that the
    # reports do not hold cannot be shown to be free of a severity, so the finding is not exempt.
    if not ids or group.get("max_severity") not in (None, ""):
        return False
    if any(vid not in entry_records for vid in ids) or any(vid not in all_records for vid in finding_ids):
        return False
    members = [entry_records[vid] for vid in ids]
    if any(_carries_severity(record) for vid in finding_ids for record in all_records[vid]):
        return False
    for record in members:
        affected = record.get("affected")
        if not str(record.get("id", "")).startswith("RUSTSEC-") or not isinstance(affected, list):
            return False
        mine = [
            entry for entry in affected
            if isinstance(entry, dict) and isinstance(entry.get("package"), dict) and entry["package"].get("name") == package
        ]
        if not mine or not all(
            isinstance(entry.get("database_specific"), dict) and entry["database_specific"].get("informational") == "unmaintained"
            for entry in mine
        ):
            return False
    return True


def _scan_findings(reports: list[Path]) -> list[dict]:
    findings = []
    documents = [(report, _read_json(report)) for report in reports]
    # A fix named in any report counts for the same finding in every report the gate is given.
    all_records: dict[str, list[dict]] = {}
    for _, document in documents:
        for result in document["results"]:
            for entry in result["packages"]:
                for record in entry.get("vulnerabilities") or []:
                    all_records.setdefault(record["id"], []).append(record)
    fixed_ids = {
        record["id"]
        for report, document in documents
        for result in document["results"]
        for entry in result["packages"]
        for record in entry.get("vulnerabilities") or []
        if _has_fix(record, report.name)
    }
    for report, document in documents:
        for result in document["results"]:
            source = "native-scan" if (result.get("source") or {}).get("type") == "native" else "osv-scanner"
            for entry in result["packages"]:
                package = entry["package"]
                purls = {package.get("purl", ""), *package.get("sbom_purls", [])} - {""}
                records = {record["id"]: record for record in entry.get("vulnerabilities") or []}
                groups = entry.get("groups") or []
                grouped_ids = {vid for group in groups for vid in group["ids"]}
                for group in [*groups, *({"ids": [vid]} for vid in records if vid not in grouped_ids)]:
                    ids = group["ids"]
                    members = [records[vid] for vid in ids if vid in records]
                    finding_ids = set(ids) | set(group.get("aliases") or [])
                    finding_ids.update(alias for record in members for alias in record.get("aliases") or [])
                    findings.append({
                        "source": source,
                        "unmaintained": finding_ids.isdisjoint(fixed_ids)
                        and _is_unmaintained_notice(group, ids, finding_ids, records, all_records, package["name"]),
                        "name": package["name"],
                        "version": package["version"],
                        "purls": purls,
                        "ids": ids,
                        "finding_ids": finding_ids,
                        "severity": _severity(group, members),
                        "fix_known": not finding_ids.isdisjoint(fixed_ids),
                        "recheck": None,
                    })
    return findings


def _purl_file_name(purls: set[str]) -> str | None:
    for purl in sorted(purls):
        query = purl.split("?", 1)[1] if "?" in purl else ""
        for item in query.split("&"):
            key, _, value = item.partition("=")
            if key == "file_name":
                return unquote(value)
    return None


def _gate(reports: list[Path], vex: Path, digests: Path, known: Path | None, unmaintained_list: Path | None = None) -> int:
    if unmaintained_list is not None and (unmaintained_list.exists() or unmaintained_list.is_symlink()):
        print(f"{unmaintained_list.name} exists; it is not overwritten", file=sys.stderr)
        return 1
    product_id = _product_id(_read_digest(digests))
    paths = sorted(vex.glob("*.json")) if vex.is_dir() else [vex]
    statements = [statement for path in paths for statement in _read_json(path)["statements"]]
    findings = _scan_findings(reports) + (_known_findings(known) if known is not None else [])
    blocked = False
    exempt = []
    for finding in findings:
        covered = any(
            _covers(statement, finding["finding_ids"], finding["purls"], product_id) for statement in statements
        )
        if finding.get("unmaintained") and not covered:
            print(
                f"{finding['ids'][0]} unmaintained {finding['name']} {finding['version']} not covered, "
                "RUSTSEC unmaintained notice: no statement needed, list it in the release record"
            )
            exempt.append({
                "id": finding["ids"][0], "crate": finding["name"], "version": finding["version"],
                "file": _purl_file_name(finding["purls"]),
            })
            continue
        coverage = "covered" if covered else "not covered, fix known" if finding["fix_known"] else "not covered"
        severity = finding["severity"]
        print(f"{finding['ids'][0]} {severity} {finding['name']} {finding['version']} {coverage} ({finding['source']})")
        if finding["recheck"]:
            print(finding["recheck"])
        if not covered and (finding["fix_known"] or severity.casefold() not in {"negligible", "low", "medium"}):
            blocked = True
    if unmaintained_list is not None:
        try:
            with unmaintained_list.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(exempt, indent=2, ensure_ascii=False) + "\n")
        except FileExistsError:
            print(f"{unmaintained_list.name} exists; it is not overwritten", file=sys.stderr)
            return 1
    return int(blocked)


def _list_problem(library: dict) -> str | None:
    for field in ("files", "static_in"):
        if field in library and not isinstance(library[field], list):
            return f"{_describe(library)}: {field} must be a list"
    return None


def _native_location(library: dict) -> str:
    problem = _list_problem(library)
    if problem:
        raise ValueError(problem)
    locations = [*library.get("files", []), *library.get("static_in", [])]
    if not locations:
        raise ValueError(f"{_describe(library)}: lists no location in files or static_in")
    return locations[0]


def _describe(library: dict) -> str:
    return f"{library['name']} {library['version']} ({library.get('shipped_by', 'unknown')})"


def _native_purl(library: dict) -> str:
    purl = f"pkg:generic/{quote(library['name'], safe='')}@{quote(library['version'], safe='')}"
    qualifiers = [f"file_name={quote(_native_location(library), safe='')}"]
    repo = library["osv"].get("repo")
    if repo:
        qualifiers.append(f"vcs_url={quote(repo, safe='')}")
    return f"{purl}?{'&'.join(qualifiers)}"


def _write_json_file(path: Path, document: dict) -> None:
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _crate_purl(file: str, crate: str, version: str) -> str:
    return f"pkg:cargo/{quote(crate, safe='')}@{quote(version, safe='')}?file_name={quote(file, safe='')}"


def _crate_component(file: str, crate: str, version: str, sources: list[dict] | None = None) -> dict:
    """The crate's component for one file. Its identity names every source that gave it (the bytes' registry path, the
    wheel's SBOM, the sdist's Cargo.lock); without a list of sources it is the registry path in the bytes."""
    purl = _crate_purl(file, crate, version)
    methods, seen = [], set()
    for source in sources or [{"kind": "bytes", "text": BYTES_METHOD}]:
        if source["text"] not in seen:
            seen.add(source["text"])
            technique = "binary-analysis" if source["kind"] == "bytes" else "manifest-analysis"
            methods.append({"technique": technique, "confidence": 1.0, "value": source["text"]})
    return {
        "type": "library", "name": crate, "version": version, "purl": purl, "bom-ref": purl,
        "evidence": {
            "occurrences": [{"location": file}],
            "identity": [{"field": "version", "concludedValue": version, "confidence": 1.0, "methods": methods}],
        },
    }


def _rust_std_component(file: str, commit: str, version: str) -> dict:
    source = quote(f"git+https://github.com/rust-lang/rust@{commit}", safe="")
    purl = f"pkg:generic/rust-std@{quote(version, safe='')}?file_name={quote(file, safe='')}&vcs_url={source}"
    return {
        "type": "library", "name": "rust-std", "version": version, "purl": purl, "bom-ref": purl,
        "evidence": {
            "occurrences": [{"location": file}],
            "identity": [_binary_identity(version, "rustc commit in the bytes, equal to the release tag's commit")],
        },
    }


def _binary_identity(version: str, value: str) -> dict:
    return {
        "field": "version", "concludedValue": version, "confidence": 1.0,
        "methods": [{"technique": "binary-analysis", "confidence": 1.0, "value": value}],
    }


def _sbom_native(inventory: Path, sbom: Path, digests: Path, runtime: Path | None = None, rust_crates: Path | None = None) -> int:
    digest = _read_digest(digests)
    document = _read_json(sbom)
    product_id = _product_id(digest)
    document.setdefault("metadata", {})["component"] = {
        "type": "container", "name": "mac-runtime-arm64", "version": digest, "purl": product_id, "bom-ref": product_id,
    }
    native: dict[str, dict] = {}
    described: dict[str, str] = {}
    listed = _read_json(inventory)
    rust = []
    if runtime is not None:
        rust = [
            *(
                _crate_component(file, crate, version, sources)
                for (file, crate, version), sources in sorted(collect_crate_sources(runtime, rust_crates).items())
            ),
            *(_rust_std_component(*item) for item in _rust_std(runtime, _rust_toolchains(listed))),
        ]
    for library in listed["libraries"]:
        purl = _native_purl(library)
        if purl in native:
            raise ValueError(f"{described[purl]} and {_describe(library)} give the same purl {purl}")
        described[purl] = _describe(library)
        locations = [*library.get("files", []), *library.get("static_in", [])]
        occurrences = []
        occurrences.extend({"location": item} for item in locations if {"location": item} not in occurrences)
        native[purl] = {
            "type": "library", "name": library["name"], "version": library["version"], "purl": purl,
            "bom-ref": purl, "evidence": {"occurrences": occurrences, "identity": [_version_identity(library)]},
        }
        if "vendored" in library:
            names = library["vendored"]
            if not isinstance(names, list) or not names or not all(isinstance(name, str) and name.strip() for name in names):
                raise ValueError(f"{_describe(library)}: vendored must be a list of names")
            native[purl]["properties"] = [{"name": "vendored", "value": name} for name in names]
    for component in rust:
        if component["purl"] in native:
            raise ValueError(f"{described[component['purl']]} and {component['name']} {component['version']} give the same purl {component['purl']}")
        native[component["purl"]] = component
        described[component["purl"]] = f"{component['name']} {component['version']}"
    components = [item for item in document.get("components", []) if item.get("purl") not in native]
    document["components"] = [*components, *native.values()]
    _write_json_file(sbom, document)
    return 0


def _version_identity(library: dict) -> dict:
    """How the version of a native copy was found: read from its bytes, tied to the shipping project's source, or
    taken from a note."""
    if "version_check" in library:
        technique, confidence, value = "binary-analysis", 1.0, library["version_source"]
    elif "version_pin" in library:
        technique, confidence, value = "source-code-analysis", 0.7, library["version_pin"]["source"]
    else:
        technique, confidence, value = "other", 0.5, library["version_source"]
    return {
        "field": "version", "concludedValue": library["version"], "confidence": confidence,
        "methods": [{"technique": technique, "confidence": confidence, "value": value}],
    }


def _sbom_purls(components: list[dict]) -> list[str]:
    purls = []
    for component in components:
        if component.get("purl"):
            purls.append(component["purl"])
        purls.extend(_sbom_purls(component.get("components") or []))
    return purls


def _purl_base(purl: str) -> str:
    return purl.split("?", 1)[0]


def _has_file_name(purl: str) -> bool:
    query = purl.split("?", 1)[1] if "?" in purl else ""
    return any(item.split("=", 1)[0] == "file_name" for item in query.split("&"))


COMMIT_FORM = re.compile(r"[0-9a-f]{40}")
# "source commit <hex>" in any form: any case, any whitespace or one hyphen between the words, an optional colon, any
# whitespace (newlines too) before the token. The token is every hexadecimal run of 7 or more characters that ends at a
# character that is not a letter or a digit, so a shortened or a lengthened commit is found and refused.
SOURCE_COMMIT = re.compile(
    r"(?<![0-9A-Za-z])source(?:\s+|-)commit(?:\s+(?:sha|id))?\s+([0-9a-f]{7,})(?![0-9A-Za-z])", re.IGNORECASE
)
# Markup around the phrase becomes a space before SOURCE_COMMIT is matched: **source commit** <hex>, `<hex>`, (<hex>),
# [<hex>], "<hex>", @<hex>, "commit: : <hex>". The optional words sha and id may stand between commit and the token.
MARKUP = re.compile(r"[*_`()\[\]\"'@:]")
STATEMENT_TEXTS = ("impact_statement", "status_notes", "action_statement")


def _commit_argument(value: str) -> str:
    if not COMMIT_FORM.fullmatch(value):
        raise argparse.ArgumentTypeError("must be the build's commit: 40 lowercase hexadecimal characters")
    return value


def _wrong_commits(statement: dict, commit: str) -> list[str]:
    """The hexadecimal token after ``source commit`` in the statement's texts that is not exactly the build's commit."""
    found = (
        match.group(1)
        for key in STATEMENT_TEXTS
        if isinstance(statement.get(key), str)
        for match in SOURCE_COMMIT.finditer(MARKUP.sub(" ", statement[key]))
    )
    return [named for named in found if named != commit]


# A citation binds one path to one commit: "<path>[:N[-M]] at core <40 hex>" or "<path>::<name> at core <40 hex>".
# Only the characters ` and * are removed before matching. Nothing is bound by position.
# A token is a maximal run of letters, digits and _ . / -. Leading "/" and "./", repeated "/" and "/./" parts are dropped
# before a path is checked, so "./agent/x.py" and "/agent/x.py" are the path "agent/x.py"; a ".." part is refused.
# A token with a "/" whose first part is a top-level entry of the build commit, and a token without a "/" that is exactly
# the name of a top-level file of the build commit, are core paths and must be bound. A bare directory name is prose.
CITE_MARKUP = re.compile(r"[`*]")
AT_CORE = re.compile(r"(?<![0-9A-Za-z])at core(?![0-9A-Za-z])", re.IGNORECASE)
AFTER_AT_CORE = re.compile(r" ([0-9a-f]{40})(?![0-9A-Za-z])")
PATH_TEXT = r"[0-9A-Za-z_.-]+(?:/[0-9A-Za-z_.-]+)*"
BOUND_PATH = re.compile(
    rf"(?<![0-9A-Za-z_./:-])({PATH_TEXT})(?::(\d+)(?:-(\d+))?|::([0-9A-Za-z_.\[\]-]+(?:::[0-9A-Za-z_.\[\]-]+)*))? $"
)
# A separator is "/", "\\", U+2215 (division slash) or "%2F" / "%2f"; a separator with spaces on both sides counts too.
# Top-level names are compared without case, and a top-level folder written with a slash after it ("agent/") is a core path.
SEPARATOR = r"(?:/|\\|\u2215|%2[Ff])"
# Possessive, and a token starts with a word or a separator, so a long run of spaces is read in linear time.
PATH_TOKEN = re.compile(rf"(?:[0-9A-Za-z_.-]++|{SEPARATOR})(?:[0-9A-Za-z_.-]++|{SEPARATOR}|[ \t]++{SEPARATOR}[ \t]++)*+")
MAX_STATEMENT_TEXT = 64 * 1024
SEPARATOR_RUN = re.compile(rf"[ \t]*{SEPARATOR}[ \t]*")
LEADING_DOT_SLASH = re.compile(r"^(?:\./)+")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)


class _Core:
    """Reads the repository that holds the build commit and the commits that statements cite."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self._tops: dict[str, set[str]] = {}
        self._top_files: dict[str, set[str]] = {}
        self._objects: dict[tuple[str, str], tuple[str, str] | None] = {}

    def has_commit(self, commit: str) -> bool:
        return _git(self.repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").returncode == 0

    def is_ancestor(self, commit: str, build: str) -> bool:
        return _git(self.repo, "merge-base", "--is-ancestor", commit, build).returncode == 0

    def top_level(self, commit: str) -> set[str]:
        if commit not in self._tops:
            result = _git(self.repo, "ls-tree", "--name-only", "-z", commit)
            names = result.stdout.decode("utf-8", "replace").split("\0") if result.returncode == 0 else []
            self._tops[commit] = set(names) - {""}
        return self._tops[commit]

    def top_files(self, commit: str) -> set[str]:
        """The names of the top-level files (blobs) of the commit."""
        if commit not in self._top_files:
            result = _git(self.repo, "ls-tree", "-z", commit)
            names: set[str] = set()
            for entry in (result.stdout.decode("utf-8", "replace").split("\0") if result.returncode == 0 else []):
                info, _, name = entry.partition("\t")
                if name and info.split(" ")[1:2] == ["blob"]:
                    names.add(name)
            self._top_files[commit] = names
        return self._top_files[commit]

    def obj(self, commit: str, path: str) -> tuple[str, str] | None:
        """The (type, object id) of the path at the commit, or None when it is not there."""
        key = (commit, path)
        if key not in self._objects:
            found = _git(self.repo, "rev-parse", "--verify", "--quiet", f"{commit}:{path}")
            kind = _git(self.repo, "cat-file", "-t", f"{commit}:{path}") if found.returncode == 0 else None
            ok = kind is not None and kind.returncode == 0
            self._objects[key] = (kind.stdout.decode().strip(), found.stdout.decode().strip()) if ok else None
        return self._objects[key]

    def lines(self, commit: str, path: str) -> list[bytes] | None:
        found = self.obj(commit, path)
        if found is None or found[0] != "blob":
            return None
        parts = _git(self.repo, "cat-file", "blob", found[1]).stdout.split(b"\n")
        return parts[:-1] if parts and parts[-1] == b"" else parts


def _written(text: str) -> str:
    """The text a problem is about as it stands in the statement, up to 80 characters, in double quotes."""
    one = text.replace("\r", " ").replace("\n", " ")
    return f'"{one[:80]}{chr(8230) if len(one) > 80 else ""}"'


def _citation_problems(statement: dict, core: _Core, build: str, notes: list[str]) -> list[str]:
    """Every refusal of the statement's texts: an ``at core`` that is not followed by 40 lowercase hexadecimal characters,
    a commit without a path directly before it, a core path without a commit, and each citation that fails at its own commit."""
    problems: list[str] = []
    tops = {name.lower() for name in core.top_level(build)}
    files = {name.lower() for name in core.top_files(build)}
    seen: set[tuple[str, tuple[int, int] | None, str | None, str]] = set()
    for key in STATEMENT_TEXTS:
        if not isinstance(statement.get(key), str):
            continue
        if len(statement[key].encode("utf-8")) > MAX_STATEMENT_TEXT:
            problems.append(f"{key}: the text is longer than 64 KiB")
            continue
        text = CITE_MARKUP.sub("", statement[key])
        bound_starts: set[int] = set()
        for occurrence in AT_CORE.finditer(text):
            after = AFTER_AT_CORE.match(text, occurrence.end())
            if after is None:
                problems.append(f"{key}: 'at core' is not followed by one space and 40 lowercase hexadecimal characters "
                                f"(text: {_written(text[occurrence.start():])})")
                continue
            commit = after.group(1)
            path_match = BOUND_PATH.search(text[:occurrence.start()])
            if path_match is None:
                problems.append(f"{key}: commit {commit} is cited without a path directly before 'at core' "
                                f"(text: {_written(text[occurrence.start():after.end()])})")
                continue
            bound_starts.add(path_match.start(1))
            path, first, last, name = path_match.group(1), path_match.group(2), path_match.group(3), path_match.group(4)
            path = LEADING_DOT_SLASH.sub("", path)
            lines = (int(first), int(last or first)) if first is not None else None
            if (path, lines, name, commit) in seen:
                continue
            seen.add((path, lines, name, commit))
            where = path + (f":{first}" + (f"-{last}" if last else "") if first is not None else f"::{name}" if name else "")
            head = f"{MAC_PRODUCT}: {where}: commit {commit}"
            shown = f" (text: {_written(text[path_match.start(1):after.end()])})"
            if not core.has_commit(commit):
                problems.append(f"{head}: the commit is not in the repository{shown}")
                continue
            if not core.is_ancestor(commit, build):
                problems.append(f"{head}: the commit is neither the build commit nor an ancestor of it{shown}")
                continue
            here, there = core.obj(commit, path), core.obj(build, path)
            if here is None:
                problems.append(f"{head}: the path is missing at the cited commit{shown}")
            if there is None:
                problems.append(f"{head}: the path is missing at the build commit{shown}")
            if here is None or there is None:
                continue
            if lines is None:
                if here != there:
                    problems.append(f"{head}: the file differs between the cited commit and the build commit{shown}")
                    continue
                if name:
                    # The cited name (every part of Class::name) must be defined in the file at both commits.
                    missing = False
                    for part in name.split("::"):
                        bare = re.escape(part.split("[", 1)[0])
                        defined = re.compile(rf"^\s*(?:(?:async\s+)?def\s+{bare}\(|class\s+{bare}(?![0-9A-Za-z_]))")
                        for where_commit, label in ((commit, "cited commit"), (build, "build commit")):
                            body = core.lines(where_commit, path) or []
                            if not any(defined.match(line.decode("utf-8", "replace")) for line in body):
                                problems.append(f"{head}: the file defines no def, async def or class {part} at the {label}{shown}")
                                missing = True
                    if not missing:
                        notes.append(f"checked {path}::{name} at core {commit}")
                continue
            old, new = core.lines(commit, path), core.lines(build, path)
            if old is None or new is None or lines[0] < 1 or lines[1] < lines[0]:
                problems.append(f"{head}: these lines cannot be read (not a file, or an inverted range){shown}")
            elif lines[1] > len(old) or lines[1] > len(new):
                problems.append(f"{head}: the lines do not exist at the cited commit or at the build commit{shown}")
            elif old[lines[0] - 1:lines[1]] != new[lines[0] - 1:lines[1]]:
                problems.append(f"{head}: the lines differ between the cited commit and the build commit{shown}")
        for token in PATH_TOKEN.finditer(text):
            if token.start() in bound_starts:
                continue
            # Every separator becomes "/". Leading "/" and "./", repeated "/" and "/./" parts are dropped, so every
            # spelling of a path is the same path; a "/" after the last part ("agent/") is kept.
            written = SEPARATOR_RUN.sub("/", token.group(0))
            parts = [part for part in written.split("/") if part not in ("", ".")]
            if parts:
                parts[-1] = parts[-1].rstrip(".") or parts[-1]
            word = "/".join(parts) + ("/" if parts and written.endswith("/") else "")
            if not parts:
                continue
            trailing = written.endswith("/")
            # Every suffix that starts at a separator boundary is looked at: one that starts with a top-level name and
            # has a "/" after it, or is exactly the name of a top-level file, is a core path.
            core_word = None
            for index in range(len(parts)):
                rest = parts[index:]
                candidate = "/".join(rest) + ("/" if trailing else "")
                if len(rest) > 1 or trailing:
                    if rest[0].lower() in tops:
                        core_word = candidate
                        break
                elif rest[0].lower() in files:
                    core_word = candidate
                    break
            if core_word is None:
                continue
            if ".." in parts:
                problems.append(f"{key}: the core path {word} must not contain .. (text: {_written(token.group(0))})")
            else:
                problems.append(f"{key}: the core path {core_word} is not bound to a commit (<path> at core <40 hex>) "
                                f"(text: {_written(token.group(0))})")
    return problems


def _vex_stamp(digests: Path, sbom: Path, vex: Path, out: Path, commit: str, repo: Path) -> int:
    out.unlink(missing_ok=True)
    core = _Core(repo)
    if _git(repo, "rev-parse", "--git-dir").returncode != 0:
        print(f"{repo} is not a git work tree or repository", file=sys.stderr)
        return 1
    build_known = core.has_commit(commit)
    digest = _read_digest(digests)
    product_id = _product_id(digest)
    document = _read_json(sbom)
    named = ((document.get("metadata") or {}).get("component") or {}).get("purl")
    if named is not None and named != product_id:
        print(f"The SBOM names {named}, expected {product_id}", file=sys.stderr)
        return 1
    purls = _sbom_purls(document.get("components") or [])
    paths = sorted(vex.glob("*.json")) if vex.is_dir() else [vex]
    stamped, problems, notes = [], [], []
    if not build_known:
        problems.append(f"--commit {commit} is not in the repository {repo}")
    for statement in (item for path in paths for item in _read_json(path)["statements"]):
        products = [item for item in statement["products"] if item["@id"] == MAC_PRODUCT]
        if not products:
            continue
        name = statement["vulnerability"]["name"]
        problems += [f"{name}: the text names source commit {named}, this build is {commit}" for named in _wrong_commits(statement, commit)]
        if build_known:
            problems += [f"{name}: {item}" for item in _citation_problems(statement, core, commit, notes)]
        for product in products:
            subcomponents = product.get("subcomponents") or []
            if not subcomponents:
                problems.append(f"{name}: names no subcomponent")
            for subcomponent in subcomponents:
                purl = subcomponent["@id"]
                if "@" not in purl.split("?", 1)[0]:
                    problems.append(f"{name}: {purl} has no version")
                elif purls.count(purl) == 0:
                    problems.append(f"{name}: {purl} is not in the SBOM")
                elif purls.count(purl) > 1:
                    problems.append(f"{name}: {purl} matches more than one component")
                elif not _has_file_name(purl) and sum(_purl_base(item) == _purl_base(purl) for item in purls) > 1:
                    base = _purl_base(purl).removeprefix("pkg:").split("/", 1)[-1].replace("@", " ")
                    problems.append(f"{name}: {purl} has no file_name, and several components share {base}")
        stamped.append({**statement, "products": [{**item, "@id": product_id} for item in products]})
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    if notes:
        print("\n".join(dict.fromkeys(notes)), file=sys.stderr)
    _write_json_file(out, {
        "@context": "https://openvex.dev/ns/v0.2.0",
        "@id": f"https://github.com/fadenstack/core/vex/mac-runtime-arm64/{digest.removeprefix('sha256:')}",
        "author": "Emagin8 UG (haftungsbeschränkt)",
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "version": 1,
        "statements": stamped,
    })
    print(hashlib.sha256(out.read_bytes()).hexdigest())
    return 0


STAMPED_PRODUCT = re.compile(
    r"pkg:oci/mac-runtime-arm64@(sha256:[0-9a-f]{64})\?repository_url=ghcr\.io/fadenstack/mac-runtime-arm64"
)


def _vex_record(shipped: Path, vex: Path, check: bool) -> int:
    document = _read_json(shipped)
    statements = document["statements"]
    digests = {
        match[1]
        for statement in statements
        for product in statement["products"]
        if (match := STAMPED_PRODUCT.fullmatch(product["@id"]))
    }
    every_product = {product["@id"] for statement in statements for product in statement["products"]}
    if len(digests) != 1 or len(every_product) != 1 or not statements:
        print(f"{shipped.name}: expected statements for exactly one image digest", file=sys.stderr)
        return 1
    digest, = digests
    if not str(document.get("@id", "")).endswith("/" + digest.removeprefix("sha256:")):
        print(f"{shipped.name}: the document id does not end with {digest}", file=sys.stderr)
        return 1
    product_id = _product_id(digest)
    repository = _read_json(vex)
    recorded = [
        statement for statement in repository["statements"]
        if any(product["@id"] == product_id for product in statement["products"])
    ]
    if check:
        if recorded != statements:
            print(f"{vex.name} does not hold exactly the shipped statements for {digest}", file=sys.stderr)
            return 1
    elif recorded and recorded != statements:
        print(f"{vex.name} already holds different statements for {digest}", file=sys.stderr)
        return 1
    elif not recorded:
        repository["statements"] = [*repository["statements"], *statements]
        _write_json_file(vex, repository)
    print(hashlib.sha256(shipped.read_bytes()).hexdigest())
    return 0


def _package_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock_pin(line: str) -> tuple[str, str] | None:
    pin = LOCK_PIN.fullmatch(line)
    if pin:
        return pin[1], pin[2]
    wheel = LOCK_WHEEL_PIN.fullmatch(line)
    if wheel:
        name, distribution, version = wheel.groups()
        if _package_name(name) == _package_name(distribution):
            return name, version
    return None


_OWN_METADATA = re.compile(r"([^/]+)-([^/-]+)\.dist-info/METADATA")
_DIST_INFO_PATH = re.compile(r"([^/*]+)-\*\.dist-info")


def _fixed_removals() -> tuple[set[str], dict[str, str]]:
    """From ``native_swaps.REMOVALS`` (the list the build's remove step uses): the libraries it may remove, and for
    each package it removes with its own dist-info (a ``<name>-*.dist-info`` path) the package's top-level name."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import native_swaps
    finally:
        sys.path.pop(0)
    libraries = {_package_name(entry["library"]) for entry in native_swaps.REMOVALS}
    packages = {}
    for entry in native_swaps.REMOVALS:
        for path in entry["paths"]:
            if _DIST_INFO_PATH.fullmatch(path):
                packages[_package_name(entry["library"])] = entry["paths"][0]
    return libraries, packages


def _removed_packages(record: Path) -> set[tuple[str, str]] | None:
    """The (name, version) of every package the build's removal record (native-swaps.json) removed with its own
    dist-info, or None (after a message) when the record is missing or malformed or names a library that is not
    on the fixed removal list. An entry without the package's own METADATA (a binary inside another package)
    removes no pin."""
    try:
        entries = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"{record.name}: cannot be read as the removal record: {error}")
        return None
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        print(f"{record.name}: expected a list of removal entries")
        return None
    libraries, packages = _fixed_removals()
    removed = set()
    for entry in entries:
        if entry.get("action") != "removed":
            continue
        files = entry.get("files")
        library = entry.get("library")
        if not isinstance(files, dict) or not isinstance(library, str):
            print(f"{record.name}: a removal entry has no library name or no file list")
            return None
        if _package_name(library) not in libraries:
            print(f"{record.name}: {library} is not on the fixed removal list")
            return None
        for name in files:
            match = _OWN_METADATA.fullmatch(name)
            if match:
                if _package_name(match[1]) != _package_name(library) or _package_name(library) not in packages:
                    print(f"{record.name}: {library} lists the dist-info of {match[1]}, which the removal list does not remove")
                    return None
                removed.add((_package_name(match[1]), match[2]))
    return removed


def _still_in_tree(runtime: Path, names: set[str]) -> list[str] | None:
    """What of the removed packages is still in the runtime tree: their dist-info and their top-level folder or module.
    None (after a message) when the tree has no site-packages folder."""
    sites = sorted(runtime.glob("venv/lib/python*/site-packages"))
    if len(sites) != 1 or not sites[0].is_dir():
        print(f"{runtime.name}: expected exactly one venv/lib/python*/site-packages folder")
        return None
    site = sites[0]
    _, packages = _fixed_removals()
    found = []
    for name in sorted(names):
        for info in site.glob("*.dist-info"):
            if _package_name(info.name.removesuffix(".dist-info").rsplit("-", 1)[0]) == name:
                found.append(f"{info.name}")
        top = packages[name]
        for path in [site / top, *site.glob(f"{top}.*")]:
            if path.exists() or path.is_symlink():
                found.append(path.name)
    return found


def _check_sbom(sbom: Path, lock: Path, removed_record: Path | None = None, runtime: Path | None = None) -> int:
    removed: set[tuple[str, str]] = set()
    if removed_record is not None:
        if runtime is None:
            print("--removed needs --runtime, the unpacked runtime tree")
            return 1
        found = _removed_packages(removed_record)
        if found is None:
            return 1
        removed = found
        left = _still_in_tree(runtime, {name for name, _ in removed})
        if left is None:
            return 1
        for name in left:
            print(f"Removed but in the runtime tree: {name}")
        if left:
            return 1
    document = _read_json(sbom)
    if document.get("bomFormat") != "CycloneDX" or document.get("specVersion") != "1.6":
        print("Expected CycloneDX 1.6")
        return 1
    components = set()
    for item in document.get("components", []):
        if "version" not in item:
            # syft also lists plain files (type "file") with neither version nor purl; they name no package.
            if item.get("type") == "file" and "purl" not in item:
                continue
            print(f"No version: {item.get('name')}")
            return 1
        components.add((_package_name(item["name"]), item["version"]))
    required = set()
    for line_number, raw_line in enumerate(lock.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removesuffix(" \\").rstrip()
        if LOCK_HASH.fullmatch(line):
            continue
        pin = _lock_pin(line)
        if pin is None:
            print(f"{lock.name}:{line_number}: expected a name==version pin, a matching mirrored wheel pin or a hash")
            return 1
        required.add(pin)
    if not required:
        print(f"{lock.name}:1: expected at least one package pin")
        return 1
    pinned = {(_package_name(name), version) for name, version in required}
    unknown = sorted(removed - pinned)
    for name, version in unknown:
        pins = sorted(v for n, v in pinned if n == name)
        print(f"Removal record names {name}=={version}, which {lock.name} does not pin" + (f" (it pins {pins[0]})" if pins else ""))
    present = sorted(removed & components)
    for name, version in present:
        print(f"Removed but in the SBOM: {name}=={version}")
    missing = {(name, version) for name, version in required if (_package_name(name), version) not in components | removed}
    for name, version in sorted(missing):
        print(f"Missing: {name}=={version}")
    return int(bool(missing or unknown or present))


def _check_version(name: str, executable: str, pin: str) -> int:
    if not pin:
        constant = name.upper().replace("-", "_") + "_VERSION"
        print(f"{constant} is empty", file=sys.stderr)
        return 1
    version_args = ["version", "-o", "json"] if name == "syft" else ["--version"]
    version = subprocess.run([executable, *version_args], capture_output=True, text=True, check=False)
    if version.returncode:
        print(version.stderr, end="", file=sys.stderr)
        return version.returncode
    if name == "syft":
        reported = json.loads(version.stdout)["version"]
    else:
        match = re.search(r"^osv-scanner version: v?(\S+)\s*$", version.stdout, re.MULTILINE)
        reported = match[1] if match else "unrecognised version"
    if reported != pin:
        print(f"Expected {name} {pin}, found {reported}", file=sys.stderr)
        return 1
    return 0


def _sbom(executable: str, runtime_dir: str, output: Path) -> int:
    output.unlink(missing_ok=True)
    status = _check_version("syft", executable, SYFT_VERSION)
    if status:
        return status
    arguments = ["scan", f"dir:{runtime_dir}", "-o", "cyclonedx-json@1.6"]
    result = subprocess.run([executable, *arguments], stdout=subprocess.PIPE, check=False)
    if result.returncode == 0:
        try:
            output.write_bytes(result.stdout)
        except OSError:
            output.unlink(missing_ok=True)
            raise
    return result.returncode


def _osv_scan(executable: str, sbom: str, output: Path) -> int:
    output.unlink(missing_ok=True)
    status = _check_version("osv-scanner", executable, OSV_SCANNER_VERSION)
    if status:
        return status
    result = subprocess.run(
        [executable, "scan", "source", "-L", sbom, "--format", "json", "--output-file", str(output)],
        check=False,
    )
    # osv-scanner exits 1 when it reports findings. finish checks the marker results.
    if result.returncode not in {0, 1} or not output.is_file():
        output.unlink(missing_ok=True)
        return result.returncode or 1
    return 0


def _osv_request(opener, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    # ASVS 5.0 V12: use the fixed HTTPS endpoint with urllib's certificate verification.
    request = Request(f"https://api.osv.dev/v1/{path}", data=data, headers=headers)
    limit = 10 * 1024 * 1024
    with opener(request, timeout=15) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("OSV response exceeds the size limit")
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise ValueError("expected an OSV response object")
    return document


def _query_ids(opener, payload: dict) -> set[str]:
    document = _osv_request(opener, "query", payload)
    if document.get("next_page_token"):
        version = payload.get("version") or payload["commit"]
        raise ValueError(f"OSV returned a partial result for {version}")
    vulnerabilities = document.get("vulns", [])
    if not isinstance(vulnerabilities, list):
        raise ValueError("expected an OSV vulnerability list")
    return {entry["id"] for entry in vulnerabilities}


def _cvss3_base_score(vector: str) -> float | None:
    version, *parts = vector.split("/")
    if version not in {"CVSS:3.0", "CVSS:3.1"}:
        return None
    try:
        metrics = dict(part.split(":", 1) for part in parts)
        scope = {"U": False, "C": True}[metrics["S"]]
        av = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2}[metrics["AV"]]
        ac = {"L": 0.77, "H": 0.44}[metrics["AC"]]
        pr = {"N": 0.85, "L": 0.68 if scope else 0.62, "H": 0.5 if scope else 0.27}[metrics["PR"]]
        ui = {"N": 0.85, "R": 0.62}[metrics["UI"]]
        weights = {"H": 0.56, "L": 0.22, "N": 0.0}
        confidentiality, integrity, availability = (weights[metrics[key]] for key in ("C", "I", "A"))
    except (ValueError, KeyError):
        return None
    if len(metrics) != len(parts):
        return None
    impact_base = 1 - (1 - confidentiality) * (1 - integrity) * (1 - availability)
    if scope:
        impact = 7.52 * (impact_base - 0.029) - 3.25 * (impact_base - 0.02) ** 15
    else:
        impact = 6.42 * impact_base
    if impact <= 0:
        return 0.0
    exploitability = 8.22 * av * ac * pr * ui
    base = min((1.08 if scope else 1) * (impact + exploitability), 10)
    # FIRST CVSS 3.1 Roundup uses five decimal places before rounding up to a tenth.
    return ((round(base * 100_000) + 9_999) // 10_000) / 10


def _native_score(record: dict) -> float | None:
    scores = (
        _cvss3_base_score(vector["score"])
        for vector in record.get("severity", [])
        if vector.get("type") == "CVSS_V3" and isinstance(vector.get("score"), str)
    )
    return max((score for score in scores if score is not None), default=None)


def _check_marker(opener, package: dict, version: str, marker_id: str) -> None:
    """The marker proves that OSV answers for this kind of query: it must return the one known record."""
    if marker_id not in _query_ids(opener, {"package": package, "version": version}):
        raise ValueError(f"OSV marker {version} did not return {marker_id}")


def _full_commit(osv: dict, field: str) -> str:
    commit = osv.get(field)
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"{field} must be 40 lowercase hexadecimal characters")
    return commit


def _library_ids(osv: dict, opener) -> tuple[str, dict[str, set[str]]]:
    """The ecosystem of the entry's query and the OSV ids that each query returned. Three forms:
    GIT by tag (the tag, and its commit), GIT by commit alone, and crates.io by package and version."""
    if osv.get("ecosystem") == "crates.io":
        if osv.get("unconfirmed"):
            raise ValueError(osv["unconfirmed"])
        package = {"name": osv["name"], "ecosystem": "crates.io"}
        marker_version, marker_id = osv["marker_version"], osv["marker_id"]
        ids = _query_ids(opener, {"package": package, "version": osv["version"]})
        _check_marker(opener, package, marker_version, marker_id)
        return "crates.io", {"version": ids}
    if "commit" in osv:
        if "tag" in osv or "tag_commit" in osv:
            raise ValueError("osv names a commit and a tag; use one")
        commit = _full_commit(osv, "commit")
        if osv.get("unconfirmed"):
            raise ValueError(osv["unconfirmed"])
        package = {"name": osv["repo"], "ecosystem": "GIT"}
        _check_marker(opener, package, osv["marker_tag"], osv["marker_id"])
        return "GIT", {"commit": _query_ids(opener, {"commit": commit})}
    tag_commit = _full_commit(osv, "tag_commit")
    if osv.get("unconfirmed"):
        raise ValueError(osv["unconfirmed"])
    package = {"name": osv["repo"], "ecosystem": "GIT"}
    tag_ids = _query_ids(opener, {"package": package, "version": osv["tag"]})
    _check_marker(opener, package, osv["marker_tag"], osv["marker_id"])
    return "GIT", {"tag": tag_ids, "commit": _query_ids(opener, {"commit": tag_commit})}


def _osv_records(opener, ids_by_query: dict[str, set[str]]) -> list[dict]:
    """The OSV record of every id, once, each with the queries that returned it."""
    records = []
    for vid in sorted(set().union(*ids_by_query.values())):
        record = _osv_request(opener, f"vulns/{quote(vid, safe='')}")
        if record.get("id") != vid:
            raise ValueError(f"OSV returned the wrong record for {vid}")
        records.append({**record, "found_by": [query for query, ids in ids_by_query.items() if vid in ids]})
    return records


OSV_BATCH_SIZE = 1000  # the most queries that one querybatch request takes


def _crate_ids(opener, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], set[str]]:
    """The OSV ids of each (crate, version), asked in querybatch requests. Any answer that is not one complete
    result per query fails."""
    found = {}
    for start in range(0, len(pairs), OSV_BATCH_SIZE):
        chunk = pairs[start:start + OSV_BATCH_SIZE]
        queries = [{"package": {"ecosystem": "crates.io", "name": crate}, "version": version} for crate, version in chunk]
        results = _osv_request(opener, "querybatch", {"queries": queries}).get("results")
        if not isinstance(results, list) or len(results) != len(chunk) or not all(isinstance(item, dict) for item in results):
            raise ValueError("expected one OSV result for each crate query")
        for (crate, version), result in zip(chunk, results):
            if result.get("next_page_token"):
                raise ValueError(f"OSV returned a partial result for {crate} {version}")
            vulnerabilities = result.get("vulns", [])
            if not isinstance(vulnerabilities, list):
                raise ValueError("expected an OSV vulnerability list")
            found[(crate, version)] = {entry["id"] for entry in vulnerabilities}
    return found


def _crate_origin(sources: list[dict]) -> str:
    """registry when any source says so (the bytes always do), else the wheel SBOM's own kind (path or git)."""
    origins = {source["origin"] for source in sources}
    return "registry" if "registry" in origins else sorted(origins)[0]


def _unscanned_crate(file: str, crate: str, version: str, sources: list[dict]) -> dict:
    ref = next(source["ref"] for source in sources if source["ref"])
    kind = _crate_origin(sources)
    reason = (
        "path crate: the wheel's own code, not a crates.io crate" if kind == "path"
        else "git dependency: not a crates.io crate, no OSV query by version"
    )
    return {"name": crate, "version": version, "file": file, "source": ref, "reason": reason}


def _scan_crates(runtime: Path, opener, rust_crates: Path | None = None) -> tuple[list[dict], list[dict]]:
    """One OSV query for each distinct registry (crate, version) of the runtime tree; a finding is reported once for
    each copy (file), under that copy's purl. Path and git crates are not queried; they are returned as unscanned."""
    found = collect_crate_sources(runtime, rust_crates)
    copies = sorted(key for key, sources in found.items() if _crate_origin(sources) == "registry")
    unscanned = [_unscanned_crate(*key, found[key]) for key in sorted(found) if _crate_origin(found[key]) != "registry"]
    pairs = sorted({(crate, version) for _, crate, version in copies})
    ids = _crate_ids(opener, pairs)
    records = {
        vid: _osv_records(opener, {"version": {vid}})[0] for vid in sorted(set().union(*ids.values()))
    }
    by_source = {
        label: sum(any(source["kind"] == kind for source in sources) for sources in found.values())
        for kind, label in (("bytes", "registry paths in the bytes"), ("sbom", "wheel SBOMs"), ("lock", "Cargo.lock files"))
    }
    print(
        f"Rust crates: {len(copies)} copies of {len(pairs)} crate versions queried, {len(records)} advisories; "
        f"copies by source: {', '.join(f'{label} {count}' for label, count in by_source.items())}; "
        f"not queried (path or git): {len(unscanned)}"
    )
    return [
        _native_result(
            {"name": crate, "version": version, "ecosystem": "crates.io", "purl": _crate_purl(file, crate, version)},
            [records[vid] for vid in sorted(ids[(crate, version)])],
        )
        for file, crate, version in copies if ids[(crate, version)]
    ], unscanned


def _native_scan(inventory: Path, output: Path, opener, runtime: Path | None = None, rust_crates: Path | None = None) -> int:
    output.unlink(missing_ok=True)
    results, assumptions, unscanned = [], [], []
    for library in _read_json(inventory)["libraries"]:
        name, version = library["name"], library["version"]
        identity = {key: library[key] for key in ("name", "version", "shipped_by", "version_source")}
        if library["version_source"].casefold().startswith("assumed"):
            assumptions.append(identity)
            print(f"{name} {version} ({library['shipped_by']}): {library['version_source']}")
        osv = library["osv"]
        if "none" in osv:
            unscanned.append({**identity, "reason": osv["none"]})
            print(f"{name} {version} ({library['shipped_by']}): not scanned, {osv['none']}")
            continue
        try:
            ecosystem, ids_by_query = _library_ids(osv, opener)
            vulnerabilities = _osv_records(opener, ids_by_query)
            if vulnerabilities:
                results.append(_native_result(
                    {"name": name, "version": version, "ecosystem": ecosystem, "purl": _native_purl(library)},
                    vulnerabilities,
                ))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f"{name} {version} ({library['shipped_by']}): {exc}", file=sys.stderr)
            return 1
    if runtime is not None:
        try:
            crate_results, crate_unscanned = _scan_crates(runtime, opener, rust_crates)
            results.extend(crate_results)
            unscanned.extend(crate_unscanned)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f"Rust crates: {exc}", file=sys.stderr)
            return 1
    document = {
        "results": [{"source": {"path": inventory.name, "type": "native"}, "packages": results}] if results else [],
        "assumed_versions": assumptions,
        "unscanned": unscanned,
    }
    output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return 0


def _native_result(package: dict, vulnerabilities: list[dict]) -> dict:
    return {
        "package": package,
        "vulnerabilities": vulnerabilities,
        "groups": [{"ids": [record["id"]], "max_severity": _native_score(record)} for record in vulnerabilities],
    }


MACH_O_MAGIC = {
    bytes.fromhex(magic) for magic in (
        "feedface", "cefaedfe", "feedfacf", "cffaedfe", "cafebabe", "bebafeca", "cafebabf", "bfbafeca",
    )
}


def _native_candidate(path: Path, relative: Path) -> bool:
    if ".dylibs" in relative.parts[:-1] or relative.match("lib*.dylib"):
        return True
    in_python_bin = relative.parts[:2] == ("venv", "bin") or (
        len(relative.parts) > 3 and relative.parts[0] == "python"
        and relative.parts[1].startswith("cpython-") and relative.parts[2] == "bin"
    )
    return not in_python_bin and relative.suffix != ".so" and bool(path.stat().st_mode & 0o111)


_SEMVER = rb"[ /_-]v?\d+\.\d+\.\d+"
# Version strings that libraries leave in the files that contain them.
STATIC_VERSION_PATTERNS = {
    "libpng": rb"libpng version \d+\.\d+\.\d+|PNG: +build \(ver \d+\.\d+\.\d+\)",
    "libjpeg-turbo": rb"libjpeg-turbo version \d|D\. R\. Commander|The libjpeg-turbo Project"
                     rb"|JPEG: +build-libjpeg-turbo \(ver \d",
    "LIBTIFF": rb"LIBTIFF, Version \d+\.\d+\.\d+|TIFF: +build \(ver \d+ - \d+\.\d+\.\d+\)"
               rb"|not supported by libtiff",
    "OpenJPEG": rb"(?i:openjpeg|openjp2)" + _SEMVER + rb"|Created by OpenJPEG version|JPEG 2000: +build \(ver \d",
    "zlib": rb" inflate \d+\.\d+(?:\.\d+)* Copyright 1995-\d{4} Mark Adler"
            rb"| deflate \d+\.\d+(?:\.\d+)* Copyright 1995-\d{4} Jean-loup Gailly"
            rb"|ZLib: +build \(ver \d+\.\d+",
    "OpenSSL": rb"OpenSSL \d+\.\d+\.\d+[a-z]? +\d{1,2} [A-Z][a-z]{2} \d{4}",
    "BoringSSL": rb"compatible; BoringSSL|BORINGSSL_[A-Za-z0-9_]{3,}|boringssl-with-bazel",
    "protobuf": rb"of the Protocol Buffer runtime library|\[libprotobuf %s|src/google/protobuf/",
    "libwebp": rb"(?i:libwebp)" + _SEMVER + rb"|WEBP: +build \(ver decoder: 0x",
    "HarfBuzz": rb"(?i:harfbuzz)" + _SEMVER + rb"|HarfBuzz: +build \(\d+\.\d+\.\d+\)",
    "Brotli": rb"(?i:brotli)" + _SEMVER,
    "zstd": rb"(?i:zstd)" + _SEMVER,
    "lz4": rb"(?i:lz4)" + _SEMVER,
    "snappy": rb"(?i:snappy)" + _SEMVER,
    # The next ones are found by a path of their own sources in the build, or by a text of their own code.
    "gRPC": rb"src/core/lib/",
    "abseil": rb"abseil-cpp(?:-src)?/absl/|buildtrees/abseil/src/",
    "re2": rb"third_party/re2/re2/|buildtrees/re2/src/",
    "c-ares": rb"third_party/cares/cares/|buildtrees/c-ares/src/",
    "utf8proc": rb"Memory for processing UTF-8 data could not be allocated\.",
    "curl": rb"buildtrees/curl/src/|libcurl/\d+\.\d+\.\d+",
    "google-cloud-cpp": rb"buildtrees/google-cloud-cpp/src/",
    "opentelemetry-cpp": rb"buildtrees/opentelemetry-cpp/src/",
    # Libraries that Rust crates compile in: AWS-LC prefixes every symbol with its own version, Oniguruma has an
    # error text of its own.
    "AWS-LC": rb"aws_lc_\d+_\d+_\d+_[A-Za-z]",
    "Oniguruma": rb"too big number for repeat range",
}
# Names of symbols that a file defines (not imports). Matched per name, from its start (a name is one line).
STATIC_SYMBOL_PATTERNS = {
    "zstd": rb"^_ZSTD_",
    "lz4": rb"^_LZ4F?_",
    "snappy": rb"^__ZN6snappy",
    "bzip2": rb"^_BZ2_",
    "libxml2": rb"^_xml[A-Z]",
    "uriparser": rb"^_uri[A-Z]",
    "Apache ORC": rb"^__ZN3orc",
    "simdjson": rb"^__ZN8simdjson",
    "RapidJSON": rb"^__ZN5arrow9rapidjson",
    "nlohmann-json": rb"NK?8nlohmann16json_abi_v",
    "crc32c": rb"^__ZN6crc32c|^_crc32c_",
    "mimalloc": rb"^_mi_malloc$",
    # Azure SDK for C++: one namespace per package.
    "azure-core-cpp": rb"^__ZNK?5Azure4Core",
    "azure-identity-cpp": rb"^__ZNK?5Azure8Identity",
    "azure-storage-common-cpp": rb"^__ZNK?5Azure7Storage(?!5Blobs|5Files)",
    "azure-storage-blobs-cpp": rb"^__ZNK?5Azure7Storage5Blobs",
    "azure-storage-files-datalake-cpp": rb"^__ZNK?5Azure7Storage5Files8DataLake",
    "aws-sdk-cpp": rb"^__ZNK?3Aws(?!3Crt)",
    "aws-crt-cpp": rb"^__ZNK?3Aws3Crt",
    # The AWS common runtime libraries: the C prefixes of each library's own functions.
    "aws-c-common": rb"^_aws_(?:array_list_|byte_buf_|byte_cursor_|hash_table_|linked_list_|mem_|priority_queue_|string_"
                    rb"|thread_|task_|logger_|cbor_|json_|uri_|date_time_|common_|raise_error)",
    "aws-c-io": rb"^_aws_(?:io_|tls_|event_loop_|channel_|socket_|host_resolver_|client_bootstrap_|pipe_|pkcs11_"
                rb"|retry_strategy_|input_stream_|future_)",
    "aws-c-http": rb"^_aws_(?:http_|http2_|h1_|h2_|h2err_|hpack_|websocket_)",
    "aws-c-auth": rb"^_aws_(?:auth_|credentials_|signing_|signable_|imds_|sts_|login_)",
    "aws-c-cal": rb"^_aws_(?:cal_|aes_|ecc_|der_|hmac_|md5_|rsa_|sha1_|sha256_|sha512_|symmetric_cipher_)",
    "aws-c-compression": rb"^_aws_(?:compression_|huffman_)",
    "aws-c-event-stream": rb"^_aws_event_stream_",
    "aws-c-mqtt": rb"^_aws_mqtt5?_",
    "aws-c-s3": rb"^_aws_s3_",
    "aws-c-sdkutils": rb"^_aws_(?:sdkutils_|endpoints_|partitions?_|profile_|resource_name_)",
    "aws-checksums": rb"^_aws_checksums_",
    "s2n-tls": rb"^_s2n_",
    "Apache Thrift": rb"^__ZN6apache6thrift",
    "c-ares": rb"^_ares_",
    "utf8proc": rb"^_utf8proc_",
    "AWS-LC": rb"^_aws_lc_\d+_\d+_\d+_",
    "Oniguruma": rb"^_onig_",
    "esaxx": rb"esaxx",
}
# Which inventory names clear which label. Exact names, case-sensitive; an entry named otherwise clears nothing.
STATIC_LABEL_NAMES = {
    "libpng": {"libpng"},
    "libjpeg-turbo": {"libjpeg-turbo"},
    "LIBTIFF": {"libtiff", "LIBTIFF"},
    "OpenJPEG": {"OpenJPEG"},
    "zlib": {"zlib", "zlib-ng"},
    "OpenSSL": {"OpenSSL"},
    "BoringSSL": {"BoringSSL"},
    "protobuf": {"protobuf"},
    "libwebp": {"libwebp"},
    "HarfBuzz": {"HarfBuzz"},
    "Brotli": {"Brotli"},
    "zstd": {"zstd"},
    "bzip2": {"bzip2"},
    "lz4": {"lz4"},
    "snappy": {"snappy"},
    "gRPC": {"gRPC"},
    "abseil": {"abseil"},
    "re2": {"re2"},
    "c-ares": {"c-ares"},
    "utf8proc": {"utf8proc"},
    "curl": {"curl"},
    "google-cloud-cpp": {"google-cloud-cpp"},
    "opentelemetry-cpp": {"opentelemetry-cpp"},
    "libxml2": {"libxml2"},
    "uriparser": {"uriparser"},
    "Apache ORC": {"Apache ORC"},
    "simdjson": {"simdjson"},
    "RapidJSON": {"RapidJSON"},
    "nlohmann-json": {"nlohmann-json"},
    "crc32c": {"crc32c"},
    "mimalloc": {"mimalloc"},
    "azure-core-cpp": {"azure-core-cpp"},
    "azure-identity-cpp": {"azure-identity-cpp"},
    "azure-storage-common-cpp": {"azure-storage-common-cpp"},
    "azure-storage-blobs-cpp": {"azure-storage-blobs-cpp"},
    "azure-storage-files-datalake-cpp": {"azure-storage-files-datalake-cpp"},
    "aws-sdk-cpp": {"aws-sdk-cpp"},
    "aws-crt-cpp": {"aws-crt-cpp"},
    "aws-c-common": {"aws-c-common"},
    "aws-c-io": {"aws-c-io"},
    "aws-c-http": {"aws-c-http"},
    "aws-c-auth": {"aws-c-auth"},
    "aws-c-cal": {"aws-c-cal"},
    "aws-c-compression": {"aws-c-compression"},
    "aws-c-event-stream": {"aws-c-event-stream"},
    "aws-c-mqtt": {"aws-c-mqtt"},
    "aws-c-s3": {"aws-c-s3"},
    "aws-c-sdkutils": {"aws-c-sdkutils"},
    "aws-checksums": {"aws-checksums"},
    "s2n-tls": {"s2n-tls"},
    "Apache Thrift": {"Apache Thrift"},
    "AWS-LC": {"AWS-LC"},
    "Oniguruma": {"Oniguruma"},
    "esaxx": {"esaxx"},
}
# Rust crates that compile a C or C++ library of their own into the file, with the inventory name of that library.
# A file whose cargo registry paths show one of them needs an entry of that library with the file in its static_in.
BUNDLING_CRATES = {
    "zstd-sys": "zstd", "zstd-safe": "zstd", "zstd": "zstd",
    "onig": "Oniguruma", "onig_sys": "Oniguruma",
    "aws-lc-rs": "AWS-LC", "aws-lc-sys": "AWS-LC",
    "esaxx-rs": "esaxx",
    "openssl-sys": "OpenSSL", "openssl-src": "OpenSSL",
    "libz-sys": "zlib",
    "bzip2-sys": "bzip2",
    "lzma-sys": "xz",
    "libsqlite3-sys": "SQLite",
    "lz4-sys": "lz4",
    "libmimalloc-sys": "mimalloc",
    "tikv-jemalloc-sys": "jemalloc", "jemalloc-sys": "jemalloc",
    "libgit2-sys": "libgit2",
    "curl-sys": "curl",
}
_STATIC_VERSION_REGEXES = {label: re.compile(pattern) for label, pattern in STATIC_VERSION_PATTERNS.items()}
# The names are searched as one text, one name per line. A pattern uses ^ and $ only as the start and the end of a
# name; they become the line breaks, which the regex engine finds much faster than a multi-line anchor.
_STATIC_SYMBOL_REGEXES = {
    label: re.compile(pattern.replace(b"^", b"\n").replace(b"$", b"(?=\n)"))
    for label, pattern in STATIC_SYMBOL_PATTERNS.items()
}


# Build paths that a compiler leaves in a file, with the inventory field that names what is built there. Every one
# found in a file must be named by an entry of that file (static_in), so a new port or dependency is caught.
BUILD_PATHS = {
    "vcpkg_port": ("vcpkg port", re.compile(rb"vcpkg/buildtrees/([A-Za-z0-9_.+-]+)/src/")),
    "cmake_dep": ("CMake dependency", re.compile(rb"_deps/([A-Za-z0-9_.+-]+)-src/")),
    "bazel_external": ("Bazel external repository", re.compile(rb"(?<![A-Za-z0-9_.-])external/([A-Za-z0-9_.~+-]+)/")),
}


def _build_paths(path: Path) -> set[tuple[str, str]]:
    """The (field, name) of every build path in the file."""
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return {
            (field, match[1].decode("ascii"))
            for field, (_, pattern) in BUILD_PATHS.items() for match in pattern.finditer(data)
        }


_PRE_RELEASE = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*"
_SEMVER_FULL = (
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    rf"(?:-{_PRE_RELEASE})?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
# A cargo registry path: .../registry/src/<index>/<crate>-<version>/...
CARGO_PATH = re.compile(rb"registry/src/[^/\x00]+/([A-Za-z0-9_.+-]+)/")
_CRATE_DIRECTORY = re.compile(rf"([A-Za-z0-9_][A-Za-z0-9_-]*?)-({_SEMVER_FULL})")
# A rustc source path of the standard library: /rustc/<commit>/library/...
RUSTC_PATH = re.compile(rb"/rustc/([0-9a-f]{40})/library/")


def _mach_o_files(runtime: Path):
    """(path, relative path) of every regular file of the tree that starts with a Mach-O magic, sorted."""
    if not runtime.is_dir():
        raise ValueError(f"Expected a runtime directory: {runtime}")
    for path in sorted(runtime.rglob("*")):
        if not stat.S_ISREG(path.lstat().st_mode):
            continue
        with path.open("rb") as handle:
            if handle.read(4) in MACH_O_MAGIC:
                yield path, path.relative_to(runtime).as_posix()


def _file_crates(path: Path) -> set[tuple[str, str]]:
    """The (crate, version) of every cargo registry path in the file. A directory whose name is not a crate and a
    full semantic version is not a crate."""
    found = set()
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        for match in CARGO_PATH.finditer(data):
            directory = _CRATE_DIRECTORY.fullmatch(match[1].decode("ascii"))
            if directory:
                found.add((directory[1], directory[2]))
    return found


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# -- the crate lists of the Rust modules: bytes, the wheel's own SBOM, the sdist's Cargo.lock ----------------------

RUST_CRATES = Path(__file__).resolve().parent / "rust-crates.json"
REGISTRY_PATHS_ONLY = "crate list from registry paths in the binary; no lock file upstream; a lower bound"
BYTES_METHOD = "cargo registry path in the bytes"
HEX64 = re.compile(r"[0-9a-f]{64}")
SDIST_NAME = re.compile(r"(.+)-([0-9][^-]*)\.tar\.gz")
LOCK_SIZE_LIMIT = 16 * 1024 * 1024
SOURCE_ORDER = {"bytes": 0, "sbom": 1, "lock": 2}


def _pair_list(value: object, what: str) -> list[tuple[str, str]]:
    if not isinstance(value, list) or not all(
        isinstance(item, list) and len(item) == 2 and all(isinstance(part, str) and part for part in item)
        for item in value
    ):
        raise ValueError(f"{what} must be a list of [name, version] pairs")
    return [(item[0], item[1]) for item in value]


def _sdist_member(sdist: Path, sha256: str, member: str) -> bytes:
    """One member of a tarball, read in memory (nothing is extracted), after the tarball's SHA-256 is checked."""
    if not HEX64.fullmatch(sha256):
        raise ValueError("--sha256 must be 64 lowercase hexadecimal characters")
    actual = _file_sha256(sdist)
    if actual != sha256:
        raise ValueError(f"{sdist.name}: the SHA-256 is {actual}, not {sha256}")
    with tarfile.open(sdist, "r:gz") as archive:
        try:
            info = archive.getmember(member)
        except KeyError:
            raise ValueError(f"{sdist.name}: has no member {member}") from None
        handle = archive.extractfile(info) if info.isfile() else None
        if handle is None or info.size > LOCK_SIZE_LIMIT:
            raise ValueError(f"{sdist.name}: {member} is not a plain file of a usable size")
        return handle.read()


def _lock_packages(data: bytes, what: str) -> tuple[list[list[str]], list[list[str]]]:
    """The registry crates of a Cargo.lock as sorted [name, version], and the packages without a source (the
    workspace's own crates) the same way. Any other source is refused."""
    try:
        packages = tomllib.loads(data.decode("utf-8")).get("package")
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"{what}: cannot be read as a Cargo.lock: {error}") from None
    if not isinstance(packages, list) or not packages:
        raise ValueError(f"{what}: has no [[package]] items")
    registry, first_party = set(), set()
    for package in packages:
        name, version, source = (package.get(key) for key in ("name", "version", "source")) if isinstance(package, dict) else (None,) * 3
        if not isinstance(name, str) or not isinstance(version, str) or not name or not version:
            raise ValueError(f"{what}: a package has no name or no version")
        if source is None:
            first_party.add((name, version))
        elif isinstance(source, str) and source.startswith("registry+"):
            registry.add((name, version))
        else:
            raise ValueError(f"{what}: {name} {version} comes from {source!r}, which is neither a registry nor the workspace")
    return [list(item) for item in sorted(registry)], [list(item) for item in sorted(first_party)]


def _cargo_dependencies(data: bytes, what: str) -> list[list[str]]:
    """[name, requirement] of every [dependencies] item of a Cargo.toml, in the file's order."""
    try:
        table = tomllib.loads(data.decode("utf-8")).get("dependencies")
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"{what}: cannot be read as a Cargo.toml: {error}") from None
    if not isinstance(table, dict) or not table:
        raise ValueError(f"{what}: has no [dependencies]")
    found = []
    for name, value in table.items():
        requirement = value if isinstance(value, str) else value.get("version") if isinstance(value, dict) else None
        if not isinstance(requirement, str) or not requirement:
            raise ValueError(f"{what}: dependency {name} names no version requirement")
        found.append([name, requirement])
    return found


def _lock_crates(sdist: Path, sha256: str, lock: str | None, cargo_toml: str | None) -> dict:
    """The rust-crates.json entry of one sdist: the lock's crates, or (no lock upstream) the dependency requirements."""
    named = SDIST_NAME.fullmatch(sdist.name)
    if named is None:
        raise ValueError(f"{sdist.name}: expected <name>-<version>.tar.gz")
    if (lock is None) == (cargo_toml is None):
        raise ValueError("give --lock or --cargo-toml, one of them")
    entry = {"dist": named[1], "version": named[2]}
    if lock is not None:
        registry, first_party = _lock_packages(_sdist_member(sdist, sha256, lock), f"{sdist.name}: {lock}")
        return {**entry, "source": {"sdist": sdist.name, "sha256": sha256, "lock": lock},
                "crates": registry, "first_party": first_party}
    dependencies = _cargo_dependencies(_sdist_member(sdist, sha256, cargo_toml), f"{sdist.name}: {cargo_toml}")
    return {**entry, "source": {"registry_paths_only": REGISTRY_PATHS_ONLY, "sdist": sdist.name, "sha256": sha256,
                                "cargo_toml": cargo_toml},
            "dependencies": dependencies}


def _lock_crates_command(sdist: Path, sha256: str, lock: str | None, cargo_toml: str | None) -> int:
    print(json.dumps(_lock_crates(sdist, sha256, lock, cargo_toml), indent=2))
    return 0


def _read_rust_crates(path: Path) -> dict[str, dict]:
    """rust-crates.json: one entry per dist, by the dist's normalised name. Every field is checked."""
    name = path.name
    entries = _read_json(path)
    if not isinstance(entries, list):
        raise ValueError(f"{name}: expected a list of entries")
    found: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not all(isinstance(entry.get(key), str) and entry[key] for key in ("dist", "version")):
            raise ValueError(f"{name}: every entry needs dist and version")
        label = f"{name}: {entry['dist']}"
        source = entry.get("source")
        if not isinstance(source, dict):
            raise ValueError(f"{label} needs a source")
        if not isinstance(source.get("sdist"), str) or not HEX64.fullmatch(str(source.get("sha256"))):
            raise ValueError(f"{label}: source needs sdist and a sha256 (64 lowercase hexadecimal characters)")
        if "registry_paths_only" in source:
            if source["registry_paths_only"] != REGISTRY_PATHS_ONLY or not isinstance(source.get("cargo_toml"), str):
                raise ValueError(f"{label}: registry_paths_only must carry the reason word for word, and cargo_toml")
            _pair_list(entry.get("dependencies"), f"{label}: dependencies")
        elif isinstance(source.get("lock"), str):
            _pair_list(entry.get("crates"), f"{label}: crates")
            _pair_list(entry.get("first_party"), f"{label}: first_party")
        else:
            raise ValueError(f"{label}: source needs lock or registry_paths_only")
        key = _package_name(entry["dist"])
        if key in found:
            raise ValueError(f"{label} is listed twice")
        found[key] = entry
    return found


def _dist_version(info: Path) -> str:
    try:
        lines = (info / "METADATA").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"{info.name}: cannot read METADATA") from None
    for line in lines:
        if not line.strip():
            break
        if line.lower().startswith("version:") and line[8:].strip():
            return line[8:].strip()
    raise ValueError(f"{info.name}: METADATA has no Version")


def _record_files(info: Path) -> list[str]:
    """The paths of a dist-info's RECORD that stay inside the site-packages folder, relative to it. A RECORD that cannot
    be read fails, naming the dist-info: the files of the dist would be unowned."""
    try:
        rows = list(csv.reader((info / "RECORD").read_text(encoding="utf-8").splitlines()))
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise ValueError(f"{info.name}/RECORD: cannot be read ({error.__class__.__name__}), so the files of the dist have no owner") from None
    found = []
    for row in rows:
        if row and row[0] and not row[0].startswith("/") and ".." not in Path(row[0]).parts:
            found.append(row[0])
    return found


CARGO_PURL = re.compile(r"pkg:cargo/([^/@?#]+)@([^?#]+)(?:[?#].*)?", re.DOTALL)
SOURCE_REFS = ("registry", "path", "git")


def _sbom_components(relative: str, components: object):
    """Every component of a CycloneDX components list and, recursively, of the components inside each of them."""
    if not isinstance(components, list):
        raise ValueError(f"{relative}: components must be a list")
    for component in components:
        if isinstance(component, dict):
            yield component
            yield from _sbom_components(relative, component.get("components") or [])


def _cargo_component(relative: str, component: dict) -> tuple[str, str] | None:
    """The (name, version) of a cargo component, or None for a component that is not one. Fails, naming the file, for a
    purl scheme that is not lower-case ``pkg:``, a component that has a registry+, path+ or git+ bom-ref but no purl, and
    a cargo purl that does not parse."""
    purl, ref = component.get("purl"), component.get("bom-ref")
    if not isinstance(purl, str) or not purl:
        if isinstance(ref, str) and ref.startswith(tuple(kind + "+" for kind in SOURCE_REFS)):
            raise ValueError(f"{relative}: component {component.get('name')} has the bom-ref {ref!r} but no purl")
        return None
    if purl[:4].casefold() == "pkg:" and not purl.startswith("pkg:"):
        raise ValueError(f"{relative}: purl {purl!r} must start with lower-case pkg:")
    if not purl.startswith("pkg:cargo/"):
        return None
    parsed = CARGO_PURL.fullmatch(purl)
    if parsed is None:
        raise ValueError(f"{relative}: cargo purl {purl!r} cannot be parsed (pkg:cargo/<name>@<version>)")
    return unquote(parsed[1]), unquote(parsed[2])


def _wheel_sbom_crates(runtime: Path, info: Path, excluded: dict | None = None) -> list[dict]:
    """The cargo components of every SBOM in the dist-info's sboms folder: one dict per SBOM file that has any. The
    components are read wherever they nest. The wheel's own crate (metadata.component) is taken as a path crate. A file
    that is not JSON or not CycloneDX fails; scope excluded is skipped (and, with ``excluded``, noted there as
    {(name, version): SBOM path}); a component without a name or a version fails; the source kind is read from the
    bom-ref (registry, path or git)."""
    found = []
    for path in sorted((info / "sboms").glob("*.json")):
        relative = path.relative_to(runtime).as_posix()
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"{relative}: cannot be read as JSON: {error}") from None
        if not isinstance(document, dict) or document.get("bomFormat") != "CycloneDX":
            raise ValueError(f"{relative}: is not a CycloneDX SBOM")
        components = document.get("components") or []
        metadata = document.get("metadata") or {}
        tools = metadata.get("tools") or [] if isinstance(metadata, dict) else []
        tools = tools.get("components") or [] if isinstance(tools, dict) else tools
        names = sorted({tool["name"] for tool in tools if isinstance(tool, dict) and isinstance(tool.get("name"), str)})
        crates = []
        for component in _sbom_components(relative, components):
            if _cargo_component(relative, component) is None:
                continue
            if component.get("scope") == "excluded":
                if excluded is not None and isinstance(component.get("name"), str) and isinstance(component.get("version"), str):
                    excluded.setdefault((component["name"], component["version"]), relative)
                continue
            name, version, ref = (component.get(key) for key in ("name", "version", "bom-ref"))
            if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
                raise ValueError(f"{relative}: cargo component {component.get('purl')} has no name or no version")
            origin = next((kind for kind in SOURCE_REFS if isinstance(ref, str) and ref.startswith(kind + "+")), None)
            if origin is None:
                raise ValueError(f"{relative}: {name} {version} has the bom-ref {ref!r}, which is not registry+, path+ or git+")
            crates.append({"name": name, "version": version, "origin": origin, "ref": ref, "scope": component.get("scope")})
        root = metadata.get("component") if isinstance(metadata, dict) else None
        if isinstance(root, dict) and _cargo_component(relative, root) is not None:
            name, version, ref = (root.get(key) for key in ("name", "version", "bom-ref"))
            if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
                raise ValueError(f"{relative}: the wheel's own cargo component {root.get('purl')} has no name or no version")
            if not any((crate["name"], crate["version"]) == (name, version) for crate in crates):
                crates.append({"name": name, "version": version, "origin": "path", "scope": root.get("scope"),
                               "ref": ref if isinstance(ref, str) and ref else root["purl"]})
        if crates:
            found.append({"path": relative, "sha256": _file_sha256(path), "tool": ", ".join(names) or "an unnamed generator",
                          "crates": crates})
    return found


def _sbom_text(sbom: dict, scope: str | None) -> str:
    return f"wheel SBOM {sbom['path']} ({sbom['tool']}, scope {scope or 'not set'})"


def _lock_text(source: dict) -> str:
    return f"Cargo.lock {source['lock']} in {source['sdist']} (sha256 {source['sha256']})"


def _refuse_excluded(file: str, dist: str, crates: list[tuple[str, str]], excluded: dict[tuple[str, str], str]) -> None:
    """Fail, saying so, when a crate that the bytes of the file show is one that a wheel SBOM of the dist marks excluded."""
    for crate, version in crates:
        if (crate, version) in excluded:
            raise ValueError(
                f"{file}: the bytes show {crate} {version}, which the wheel SBOM {excluded[(crate, version)]} marks "
                f"excluded; the crate is in the binary, so it is not left out of the list of {dist}"
            )


def _crate_data(runtime: Path, rust_crates: Path | None = None) -> dict:
    """What the three sources say about the crates of every Rust module of the tree.
    ``sources``: {(file, crate, version): [source, ...]} in the order bytes, wheel SBOM, Cargo.lock; a source is a dict
    with kind, text, origin (registry, path or git) and ref.
    ``modules``: {file: {dist, version, kind, source, ...}} for the files that a dist-info's RECORD lists and whose dist
    has a wheel SBOM with cargo components or an entry of rust-crates.json.
    Fails for a file with registry paths that no dist-info RECORD lists, for a dist-info whose RECORD cannot be read,
    for a file with registry paths whose dist has neither a wheel SBOM nor an entry, for an entry whose version is not
    the installed one, for a dist with a list but no Mach-O file, and for a crate that the bytes show and the list does
    not."""
    entries = _read_rust_crates(rust_crates or RUST_CRATES)
    machos = {relative: path for path, relative in _mach_o_files(runtime)}
    shown = {relative: _file_crates(path) for relative, path in machos.items()}
    sites = sorted(runtime.glob("venv/lib/python*/site-packages"))
    if len(sites) > 1:
        raise ValueError(f"{runtime.name}: expected one venv/lib/python*/site-packages folder")
    site = sites[0] if sites else None
    sources: dict[tuple[str, str, str], list[dict]] = {}
    modules: dict[str, dict] = {}
    owned: set[str] = set()
    infos = sorted(site.glob("*.dist-info")) if site is not None else []
    seen = set()
    for info in infos:
        dist = info.name.removesuffix(".dist-info").rsplit("-", 1)[0]
        key = _package_name(dist)
        seen.add(key)
        files = sorted(
            relative for name in _record_files(info)
            if (relative := (site / name).relative_to(runtime).as_posix()) in machos
        )
        owned.update(files)
        excluded: dict[tuple[str, str], str] = {}
        sboms = _wheel_sbom_crates(runtime, info, excluded)
        entry = entries.get(key)
        if entry is not None and _dist_version(info) != entry["version"]:
            raise ValueError(
                f"{entry['dist']}: rust-crates.json says version {entry['version']}, the installed dist-info is {_dist_version(info)}"
            )
        if not sboms and entry is None:
            bare = [file for file in files if shown[file]]
            for file in bare:
                _refuse_excluded(file, dist, sorted(shown[file]), excluded)
            if bare:
                raise ValueError(
                    f"{bare[0]}: the bytes show cargo registry paths, but {dist} has neither a wheel SBOM with cargo "
                    "components nor an entry in rust-crates.json"
                )
            continue
        if not files:
            raise ValueError(f"{info.name}: has a crate list but its RECORD lists no Mach-O file")
        version = _dist_version(info)
        listed: dict[tuple[str, str], list[dict]] = {}
        names = []
        for sbom in sboms:
            names.append(f"wheel SBOM {sbom['path']}")
            for crate in sbom["crates"]:
                listed.setdefault((crate["name"], crate["version"]), []).append({
                    "kind": "sbom", "text": _sbom_text(sbom, crate["scope"]), "origin": crate["origin"], "ref": crate["ref"],
                })
        lock_paths_only = entry is not None and "registry_paths_only" in entry["source"]
        if entry is not None and not lock_paths_only:
            names.append(f"Cargo.lock {entry['source']['lock']} in {entry['source']['sdist']}")
            for crate in entry["crates"]:
                listed.setdefault(tuple(crate), []).append({
                    "kind": "lock", "text": _lock_text(entry["source"]), "origin": "registry", "ref": None,
                })
        for file in files:
            exempt = lock_paths_only and not sboms
            gaps = [] if exempt else sorted(crate for crate in shown[file] if crate not in listed)
            if gaps:
                _refuse_excluded(file, dist, gaps, excluded)
                crate, crate_version = gaps[0]
                raise ValueError(
                    f"{file}: the bytes show {crate} {crate_version}, which the crate list of {dist} "
                    f"({', '.join(names)}) does not hold"
                )
            for pair in shown[file]:
                sources.setdefault((file, *pair), []).append({"kind": "bytes", "text": BYTES_METHOD, "origin": "registry", "ref": None})
            for pair, found in listed.items():
                sources.setdefault((file, *pair), []).extend(found)
            modules[file] = _module_source(dist, version, sboms, entry)
    for relative, crates in shown.items():
        if crates and relative not in owned:
            raise ValueError(
                f"{relative}: the bytes show cargo registry paths, but no dist-info RECORD lists the file, so no crate "
                "list source applies to it"
            )
    return {"sources": {key: sorted(value, key=lambda item: SOURCE_ORDER[item["kind"]]) for key, value in sources.items()},
            "modules": modules, "shown": {file: bool(crates) for file, crates in shown.items()}}


def _module_source(dist: str, version: str, sboms: list[dict], entry: dict | None) -> dict:
    """How the crate list of a module file is sourced, for the release record."""
    parts = [f"wheel SBOM {sbom['path']} sha256 {sbom['sha256']}" for sbom in sboms]
    source = {"dist": dist, "version": version}
    if entry is not None and "registry_paths_only" in entry["source"]:
        parts.append(entry["source"]["registry_paths_only"])
    elif entry is not None:
        lock = entry["source"]
        parts.append(f"Cargo.lock {lock['lock']} in {lock['sdist']} sha256 {lock['sha256']}")
    kinds = [kind for kind, present in (("wheel-sbom", bool(sboms)),
                                         ("cargo-lock", entry is not None and "lock" in entry["source"]),
                                         ("registry-paths-only", entry is not None and "registry_paths_only" in entry["source"])) if present]
    source.update({"kind": "+".join(kinds), "source": "; ".join(parts)})
    if entry is not None:
        source.update({"sdist": entry["source"]["sdist"], "sha256": entry["source"]["sha256"]})
    return source


def collect_crate_sources(runtime: Path, rust_crates: Path | None = None) -> dict[tuple[str, str, str], list[dict]]:
    """Each (file, crate, version) of the runtime tree with the sources that gave it: the cargo registry paths in the
    file's bytes, the wheel's own SBOM, the Cargo.lock of the sdist (each a dict of kind, text, origin and ref)."""
    return _crate_data(runtime, rust_crates)["sources"]


def collect_crates(runtime: Path, rust_crates: Path | None = None) -> list[tuple[str, str, str]]:
    """The (file, crate, version) of every Rust crate of a Mach-O of the runtime tree, from the union of the cargo
    registry paths in its bytes, the wheel's own SBOM and the Cargo.lock of the sdist (see collect_crate_sources). The
    file is relative to the runtime root. One line per file and crate version, sorted."""
    return sorted(collect_crate_sources(runtime, rust_crates))


def crate_sources(runtime: Path, rust_crates: Path | None = None) -> list[dict]:
    """One entry per Rust module file for the release record: file, dist, version, kind, source. Every Mach-O file of a
    dist that has a wheel SBOM with cargo components or an entry is a module file, whether or not crates were found in
    its bytes; a Mach-O with crates and no source fails, and so does a registry-paths-only module whose bytes show no
    registry path."""
    data = _crate_data(runtime, rust_crates)
    files = sorted({file for file, _, _ in data["sources"]} | set(data["modules"]))
    missing = [file for file in files if file not in data["modules"]]
    if missing:
        raise ValueError(f"{missing[0]}: has crates but no crate list source (no dist-info lists it with a wheel SBOM or a rust-crates.json entry)")
    for file in files:
        if data["modules"][file]["kind"] == "registry-paths-only" and not data["shown"][file]:
            raise ValueError(
                f"{file}: its crate list is the registry paths in the bytes (a lower bound), and the bytes show none; "
                "the list would be empty"
            )
    return [{"file": file, **data["modules"][file]} for file in files]


def _file_rustc_commits(path: Path) -> set[str]:
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return {match[1].decode("ascii") for match in RUSTC_PATH.finditer(data)}


def collect_rust_commits(runtime: Path) -> list[tuple[str, str]]:
    """The (file, rustc commit) of every Rust standard library path (/rustc/<commit>/library/) in a Mach-O of the
    runtime tree, one line per file and commit, sorted."""
    return sorted((relative, commit) for path, relative in _mach_o_files(runtime) for commit in _file_rustc_commits(path))


def _rust_toolchains(document: dict) -> dict[str, str]:
    """The rust_toolchains table of the inventory: rustc commit to the Rust version of the release tag."""
    table = document.get("rust_toolchains", {})
    if not isinstance(table, dict) or not all(
        isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) and isinstance(version, str) and version
        for commit, version in table.items()
    ):
        raise ValueError("rust_toolchains must map 40-character rustc commits to versions")
    return table


def _rust_std(runtime: Path, table: dict[str, str]) -> list[tuple[str, str, str]]:
    """The (file, commit, version) of every rustc commit in the tree. A commit that the table does not know fails."""
    found = []
    for relative, commit in collect_rust_commits(runtime):
        if commit not in table:
            raise ValueError(f"{relative}: the rustc commit {commit} is not in rust_toolchains")
        found.append((relative, commit, table[commit]))
    return found


def _identity(library: dict) -> str:
    return f"{library['name']} {library['version']} ({library['shipped_by']})"


def _version_check_problem(library: dict, runtime: Path) -> str | None:
    check = library["version_check"]
    relative = check["file"]
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        return f"{_identity(library)}: {relative} must be relative to the runtime"
    path = runtime / relative
    if not path.is_file():
        return f"{_identity(library)}: version_check file {relative} does not exist"
    try:
        pattern = re.compile(check["pattern"].encode())
    except re.error as exc:
        return f"{_identity(library)}: version_check pattern is invalid: {exc}"
    if pattern.groups != 1:
        return f"{_identity(library)}: version_check pattern needs exactly one group"
    match = pattern.search(path.read_bytes())
    if match is None:
        return f"{_identity(library)}: version_check pattern not found in {relative}"
    found = match[1].decode("utf-8", "replace")
    if found != library["version"]:
        return f"{_identity(library)}: version_check found {found} in {relative}, expected {library['version']}"
    return None


_DYLIB_COMMANDS = {0x0C, 0x80000018, 0x8000001F, 0x20}  # LOAD, LOAD_WEAK, REEXPORT, LAZY_LOAD
LC_SYMTAB = 0x02
MH_MAGIC_64 = 0xFEEDFACF
NLIST_64 = struct.Struct("<IBBHQ")
N_STAB, N_TYPE = 0xE0, 0x0E  # n_type: debugger entry bits; the type bits (N_UNDF is 0)


def _load_commands(data: bytes, start: int, end: int):
    """(command, position, size) of every load command of the thin 64-bit little-endian Mach-O in data[start:end]."""
    if end - start < 32 or struct.unpack_from("<I", data, start)[0] != MH_MAGIC_64:
        raise ValueError("not a 64-bit little-endian Mach-O")
    count, size = struct.unpack_from("<II", data, start + 16)
    position, limit = start + 32, min(start + 32 + size, end)
    for _ in range(count):
        if position + 8 > limit:
            raise ValueError("load commands run past the end of the file")
        command, command_size = struct.unpack_from("<II", data, position)
        if command_size < 8 or position + command_size > limit:
            raise ValueError("load command with a bad size")
        yield command, position, command_size
        position += command_size


def _thin_dylibs(data: bytes, start: int, end: int) -> list[str]:
    names = []
    for command, position, command_size in _load_commands(data, start, end):
        if command in _DYLIB_COMMANDS:
            offset = struct.unpack_from("<I", data, position + 8)[0]
            if not 8 <= offset < command_size:
                raise ValueError("dylib command with a bad name offset")
            raw = data[position + offset:position + command_size]
            names.append(raw.split(b"\0", 1)[0].decode("utf-8", "replace"))
    return names


def _slices(data: bytes):
    """(start, end) of every slice of a fat Mach-O, or None when data is not a fat file."""
    if len(data) >= 8 and struct.unpack_from(">I", data, 0)[0] in (0xCAFEBABE, 0xCAFEBABF):
        wide = struct.unpack_from(">I", data, 0)[0] == 0xCAFEBABF
        count = struct.unpack_from(">I", data, 4)[0]
        found = []
        for index in range(count):
            at = 8 + index * (32 if wide else 20)
            if at + (32 if wide else 20) > len(data):
                raise ValueError("fat header runs past the end of the file")
            if wide:
                offset, size = struct.unpack_from(">QQ", data, at + 8)
            else:
                offset, size = struct.unpack_from(">II", data, at + 8)
            if offset + size > len(data):
                raise ValueError("fat slice runs past the end of the file")
            found.append((offset, offset + size))
        return found
    return None


def macho_linked_dylibs(data: bytes) -> list[str]:
    """The dylib names that a thin 64-bit or a fat Mach-O links, read from its load commands."""
    found = _slices(data)
    if found is None:
        return _thin_dylibs(data, 0, len(data))
    return [name for start, end in found for name in _thin_dylibs(data, start, end)]


def _thin_symbols(data: bytes, start: int, end: int) -> list[bytes]:
    names: list[bytes] = []
    for command, position, command_size in _load_commands(data, start, end):
        if command != LC_SYMTAB:
            continue
        if command_size < 24:
            raise ValueError("symbol table command with a bad size")
        symbols, count, strings, size = struct.unpack_from("<IIII", data, position + 8)
        if start + symbols + count * NLIST_64.size > end or start + strings + size > end:
            raise ValueError("symbol table runs past the end of the file")
        table = data[start + strings:start + strings + size]
        entries = data[start + symbols:start + symbols + count * NLIST_64.size]
        for name_at, kind, _section, _description, _value in NLIST_64.iter_unpack(entries):
            if kind & N_STAB or not kind & N_TYPE:
                continue
            stop = table.find(b"\0", name_at)
            if name_at >= size or stop < 0:
                raise ValueError("symbol name outside the string table")
            names.append(table[name_at:stop])
    return names


def macho_defined_symbols(data: bytes) -> list[bytes]:
    """The names of the symbols that a thin 64-bit or a fat Mach-O defines: the entries of its symbol table whose
    type is not undefined (external and private ones), without debugger entries. A file without a symbol table, or
    shorter than a header, defines none."""
    found = _slices(data)
    if found is None:
        return _thin_symbols(data, 0, len(data)) if len(data) >= 32 else []
    return [name for start, end in found for name in _thin_symbols(data, start, end)]


def _static_labels(path: Path) -> tuple[list[str], str | None]:
    """The labels of the libraries that are compiled into the file, by their texts and by the symbols it defines, and
    a message when its symbol table cannot be read (the text labels are still given)."""
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        labels = {label for label, pattern in _STATIC_VERSION_REGEXES.items() if pattern.search(data)}
        try:
            blob = b"\n" + b"\n".join(macho_defined_symbols(data)) + b"\n"
        except (ValueError, struct.error) as exc:
            return sorted(labels), str(exc)
        labels.update(label for label, pattern in _STATIC_SYMBOL_REGEXES.items() if pattern.search(blob))
    return sorted(labels), None


def _static_files(library: dict, runtime: Path) -> set[Path]:
    """The files that the entry's static_in patterns match in the runtime."""
    found: set[Path] = set()
    for pattern in library.get("static_in") or []:
        if isinstance(pattern, str) and not Path(pattern).is_absolute() and ".." not in Path(pattern).parts:
            found.update(path for path in runtime.glob(pattern) if path.is_file())
    return found


def _read_file(
    library: dict, runtime: Path, field: str, relative: object, *, in_static: bool = False,
) -> tuple[Path | None, str | None]:
    if not isinstance(relative, str) or not relative:
        return None, f"{_identity(library)}: {field} needs a file"
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        return None, f"{_identity(library)}: {relative} must be relative to the runtime"
    path = runtime / relative
    if not path.is_file():
        return None, f"{_identity(library)}: {field} file {relative} does not exist"
    if in_static and path not in _static_files(library, runtime):
        return None, f"{_identity(library)}: {field} file {relative} is not one of the files that static_in matches"
    return path, None


def _compile(library: dict, field: str, pattern: object, groups: int | None) -> tuple[re.Pattern | None, str | None]:
    if not isinstance(pattern, str) or not pattern:
        return None, f"{_identity(library)}: {field} needs a pattern"
    try:
        compiled = re.compile(pattern.encode())
    except re.error as exc:
        return None, f"{_identity(library)}: {field} pattern is invalid: {exc}"
    if groups is not None and compiled.groups != groups:
        return None, f"{_identity(library)}: {field} pattern needs exactly one group"
    return compiled, None


def _pin_problems(library: dict, runtime: Path) -> list[str]:
    pin = library["version_pin"]
    if not isinstance(pin, dict):
        return [f"{_identity(library)}: version_pin must be an object"]
    problems = []
    if not isinstance(pin.get("source"), str) or not pin["source"].strip():
        problems.append(f"{_identity(library)}: version_pin needs a source text")
    checks = pin.get("checks")
    if not isinstance(checks, list) or not checks or not all(isinstance(item, dict) for item in checks):
        return [*problems, f"{_identity(library)}: version_pin needs a list of checks"]
    for check in checks:
        path, problem = _read_file(library, runtime, "version_pin", check.get("file"))
        pattern, pattern_problem = _compile(library, "version_pin", check.get("pattern"), 1)
        if problem or pattern_problem:
            problems.append(problem or pattern_problem)
            continue
        if not isinstance(check.get("expected"), str) or not check["expected"]:
            problems.append(f"{_identity(library)}: version_pin check of {check['file']} needs an expected value")
            continue
        values = sorted({match[1].decode("utf-8", "replace") for match in pattern.finditer(path.read_bytes())})
        if not values:
            problems.append(f"{_identity(library)}: version_pin pattern not found in {check['file']}")
        elif values != [check["expected"]]:
            problems.append(
                f"{_identity(library)}: version_pin found {' and '.join(values)} in {check['file']}, "
                f"expected {check['expected']}"
            )
    return problems


def _has_symbol_table(data: bytes) -> bool:
    """Whether any slice of the thin or fat Mach-O carries an LC_SYMTAB load command."""
    found = _slices(data)
    spans = [(0, len(data))] if found is None else found
    return any(command == LC_SYMTAB for start, end in spans for command, _at, _size in _load_commands(data, start, end))


def _presence_problems(library: dict, runtime: Path) -> list[str]:
    check = library.get("presence_check")
    if not isinstance(check, dict):
        return [f"{_identity(library)}: a version_pin entry needs a presence_check"]
    path, problem = _read_file(library, runtime, "presence_check", check.get("file"), in_static=True)
    if ("pattern" in check) == ("defined_symbol" in check):
        return [problem or f"{_identity(library)}: presence_check needs exactly one of pattern and defined_symbol"]
    by_symbol = "defined_symbol" in check
    pattern, pattern_problem = _compile(library, "presence_check", check["defined_symbol" if by_symbol else "pattern"], None)
    if problem or pattern_problem:
        return [problem or pattern_problem]
    data = path.read_bytes()
    if not by_symbol:
        if pattern.search(data) is None:
            return [f"{_identity(library)}: presence_check pattern not found in {check['file']}"]
        return []
    try:
        if not _has_symbol_table(data):
            return [f"{_identity(library)}: presence_check file {check['file']} has no symbol table"]
        names = macho_defined_symbols(data)
    except (ValueError, struct.error) as exc:
        return [f"{_identity(library)}: presence_check cannot read the symbols of {check['file']}: {exc}"]
    if not any(pattern.search(name) for name in names):
        return [f"{_identity(library)}: presence_check defined symbol not found in {check['file']}"]
    return []


def _bundled_problems(library: dict, runtime: Path) -> list[str]:
    check = library.get("bundled_check")
    if not isinstance(check, dict):
        return [f"{_identity(library)}: a version_pin entry needs a bundled_check"]
    path, problem = _read_file(library, runtime, "bundled_check", check.get("file"), in_static=True)
    if problem:
        return [problem]
    problems = []
    data = path.read_bytes()
    must_match = check.get("must_match", [])
    if not isinstance(must_match, list):
        return [f"{_identity(library)}: bundled_check must_match must be a list"]
    for text in must_match:
        pattern, pattern_problem = _compile(library, "bundled_check", text, None)
        if pattern_problem:
            problems.append(pattern_problem)
        elif pattern.search(data) is None:
            problems.append(f"{_identity(library)}: bundled_check must_match {text} not found in {check['file']}")
    forbidden, pattern_problem = _compile(library, "bundled_check", check.get("must_not_link"), None)
    if pattern_problem:
        return [*problems, pattern_problem.replace("pattern", "must_not_link")]
    try:
        linked = macho_linked_dylibs(data)
    except (ValueError, struct.error) as exc:
        return [*problems, f"{_identity(library)}: bundled_check cannot read the load commands of {check['file']}: {exc}"]
    problems.extend(
        f"{_identity(library)}: bundled_check {check['file']} links {name}, which matches {check['must_not_link']}"
        for name in linked if forbidden.search(name.encode())
    )
    return problems


def _evidence_problems(library: dict, runtime: Path) -> list[str]:
    problems = []
    if "version_check" in library:
        problem = _version_check_problem(library, runtime)
        if problem:
            problems.append(problem)
    if "version_pin" in library:
        problems.extend(_pin_problems(library, runtime))
        problems.extend(_presence_problems(library, runtime))
        problems.extend(_bundled_problems(library, runtime))
    if library.get("static_in") and library["version"] != "not determined" and not (
        "version_check" in library or "version_pin" in library
    ):
        problems.append(f"{_identity(library)}: has a version but neither a version_check nor a version_pin")
    return problems


def _native_cover(inventory: Path, runtime: Path) -> int:
    if not runtime.is_dir():
        print(f"Expected a runtime directory: {runtime}", file=sys.stderr)
        return 1
    listed = set()
    cleared: dict[Path, set[str]] = {}
    named: dict[Path, set[tuple[str, str]]] = {}
    compiled: dict[Path, set[str]] = {}
    stale = False
    document = _read_json(inventory)
    try:
        toolchains = _rust_toolchains(document)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    for library in document["libraries"]:
        problem = _list_problem(library)
        if problem:
            print(problem, file=sys.stderr)
            stale = True
            continue
        # The labels this entry clears: a library clears its own labels in the files it is compiled into
        # (static_in) and in the files that are the library itself (files).
        labels = {label for label, names in STATIC_LABEL_NAMES.items() if library["name"] in names}
        paths = set()
        for field in BUILD_PATHS:
            if field in library and (not isinstance(library[field], str) or not library[field]):
                print(f"{_identity(library)}: {field} must be a text", file=sys.stderr)
                stale = True
            elif field in library:
                paths.add((field, library[field]))
        for field in ("files", "static_in"):
            for pattern in library.get(field, []):
                if field == "static_in" and (Path(pattern).is_absolute() or ".." in Path(pattern).parts):
                    print(f"{_identity(library)}: {pattern} must be relative to the runtime", file=sys.stderr)
                    stale = True
                    continue
                matches = {path for path in runtime.glob(pattern) if path.is_file()}
                if not matches:
                    print(f"{_identity(library)}: no runtime file matches {pattern}", file=sys.stderr)
                    stale = True
                if field == "files":
                    listed.update(matches)
                for match in matches:
                    cleared.setdefault(match, set()).update(labels)
                    if field == "static_in":
                        named.setdefault(match, set()).update(paths)
                        compiled.setdefault(match, set()).add(library["name"])
        for problem in _evidence_problems(library, runtime):
            print(problem, file=sys.stderr)
            stale = True
    missing = []
    unreadable = []
    unreviewed = []
    unnamed = []
    bundled: dict[tuple[str, str], list[str]] = {}
    unknown_rustc = []
    for path in runtime.rglob("*"):
        relative = path.relative_to(runtime)
        if not stat.S_ISREG(path.lstat().st_mode):
            continue
        with path.open("rb") as handle:
            is_macho = handle.read(4) in MACH_O_MAGIC
        if not is_macho:
            continue
        if path not in listed and _native_candidate(path, relative):
            missing.append(relative.as_posix())
        labels, problem = _static_labels(path)
        if problem:
            unreadable.append(f"Cannot read the symbols of {relative.as_posix()}: {problem}")
        unreviewed.extend((relative.as_posix(), label) for label in labels if label not in cleared.get(path, set()))
        unnamed.extend(
            (relative.as_posix(), BUILD_PATHS[field][0], name)
            for field, name in _build_paths(path) if (field, name) not in named.get(path, set())
        )
        for crate, crate_version in sorted(_file_crates(path)):
            bundles = BUNDLING_CRATES.get(crate)
            if bundles is not None and bundles not in compiled.get(path, set()):
                bundled.setdefault((relative.as_posix(), bundles), []).append(f"{crate} {crate_version}")
        unknown_rustc.extend(
            (relative.as_posix(), commit) for commit in sorted(_file_rustc_commits(path)) if commit not in toolchains
        )
    for name in sorted(missing):
        print(f"Unlisted Mach-O: {name}", file=sys.stderr)
    for line in sorted(unreadable):
        print(line, file=sys.stderr)
    for name, label in sorted(unreviewed):
        print(f"Static copy not covered by any static_in: {name} ({label})", file=sys.stderr)
    for name, kind, what in sorted(unnamed):
        print(f"Build path not covered by any entry: {name} ({kind} {what})", file=sys.stderr)
    for (name, library), crates in sorted(bundled.items()):
        print(f"Bundled library not covered by any static_in: {name} ({library}: {', '.join(crates)})", file=sys.stderr)
    for name, commit in sorted(unknown_rustc):
        print(f"Unknown rustc commit {commit} in {name}: add it to rust_toolchains", file=sys.stderr)
    return int(stale or bool(missing) or bool(unreadable) or bool(unreviewed) or bool(unnamed) or bool(bundled) or bool(unknown_rustc))


def main(argv: list[str] | None = None, *, opener=urlopen) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gate = commands.add_parser("gate", help="check the OSV findings against OpenVEX")
    gate.add_argument("reports", type=Path, nargs="+")
    gate.add_argument("--vex", type=Path, required=True)
    gate.add_argument("--digests", type=Path, required=True, help="digests.json with the image's manifest_digest")
    gate.add_argument("--known", type=Path, help="known issues that the scan does not report")
    gate.add_argument("--unmaintained-list", type=Path, default=None, help="write the RUSTSEC unmaintained notices that need no statement as a JSON list (refuses an existing file)")
    check_sbom = commands.add_parser("check-sbom", help="check the SBOM against the runtime lock")
    check_sbom.add_argument("sbom", type=Path)
    check_sbom.add_argument("lock", type=Path)
    check_sbom.add_argument("--removed", type=Path, default=None, help="the build's removal record (native-swaps.json): its removed packages need not be in the SBOM")
    check_sbom.add_argument("--runtime", type=Path, default=None, help="the unpacked runtime tree; needed with --removed, which it checks")
    sbom = commands.add_parser("sbom", help="generate a CycloneDX 1.6 SBOM with Syft")
    sbom.add_argument("runtime_dir")
    sbom.add_argument("output", type=Path)
    sbom.add_argument("--syft", default="syft")
    scan = commands.add_parser("osv-scan", help="scan the prepared SBOM with osv-scanner")
    scan.add_argument("sbom")
    scan.add_argument("output", type=Path)
    scan.add_argument("--osv-scanner", default="osv-scanner")
    native_scan = commands.add_parser("native-scan", help="query OSV for the native libraries and their markers")
    native_scan.add_argument("inventory", type=Path)
    native_scan.add_argument("output", type=Path)
    native_scan.add_argument("--runtime", type=Path, default=None, help="the unpacked runtime tree: its Rust crates are queried too")
    native_scan.add_argument("--rust-crates", type=Path, default=None, help="the crate lists of the dists without a wheel SBOM (default: rust-crates.json next to this tool)")
    native_cover = commands.add_parser("native-cover", help="check the runtime against the native library inventory")
    native_cover.add_argument("inventory", type=Path)
    native_cover.add_argument("runtime_dir", type=Path)
    sbom_native = commands.add_parser("sbom-native", help="add the native libraries and the image digest to the SBOM")
    sbom_native.add_argument("--list", type=Path, required=True, dest="inventory")
    sbom_native.add_argument("--sbom", type=Path, required=True)
    sbom_native.add_argument("--digests", type=Path, required=True)
    sbom_native.add_argument("--runtime", type=Path, default=None, help="the unpacked runtime tree: its Rust crates and toolchains join the SBOM")
    sbom_native.add_argument("--rust-crates", type=Path, default=None, help="the crate lists of the dists without a wheel SBOM (default: rust-crates.json next to this tool)")
    lock_crates = commands.add_parser("lock-crates", help="print the rust-crates.json entry of an sdist, read from its tarball")
    lock_crates.add_argument("sdist", type=Path)
    lock_crates.add_argument("--sha256", required=True, help="the sdist's SHA-256 (64 lowercase hexadecimal characters)")
    lock_crates.add_argument("--lock", default=None, help="the Cargo.lock's path inside the tarball")
    lock_crates.add_argument("--cargo-toml", default=None, help="for an sdist without a Cargo.lock: the Cargo.toml's path inside the tarball")
    stamp = commands.add_parser("vex-stamp", help="write the OpenVEX statements for this image's digest")
    stamp.add_argument("--digests", type=Path, required=True)
    stamp.add_argument("--sbom", type=Path, required=True)
    stamp.add_argument("--vex", type=Path, required=True)
    stamp.add_argument("--out", type=Path, required=True)
    stamp.add_argument("--repo", type=Path, required=True, help="a git work tree or repository that holds the build commit and every commit the statements cite")
    stamp.add_argument("--commit", type=_commit_argument, required=True, help="the build's commit (40 lowercase hexadecimal characters), from the release record")
    record = commands.add_parser("vex-record", help="record the shipped statements in the repository's OpenVEX file")
    record.add_argument("--shipped", type=Path, required=True)
    record.add_argument("--vex", type=Path, required=True)
    record.add_argument("--check", action="store_true", help="only prove that the file holds the shipped statements")
    args = parser.parse_args(argv)
    if args.command == "check-sbom":
        if (args.removed is None) != (args.runtime is None):
            parser.error("--removed and --runtime come together")
        return _check_sbom(args.sbom, args.lock, args.removed, args.runtime)
    if args.command == "sbom":
        return _sbom(args.syft, args.runtime_dir, args.output)
    if args.command == "osv-scan":
        return _osv_scan(args.osv_scanner, args.sbom, args.output)
    if args.command == "native-scan":
        return _native_scan(args.inventory, args.output, opener, args.runtime, args.rust_crates)
    if args.command == "native-cover":
        return _native_cover(args.inventory, args.runtime_dir)
    if args.command in {"sbom-native", "vex-stamp", "vex-record", "lock-crates"}:
        try:
            if args.command == "sbom-native":
                return _sbom_native(args.inventory, args.sbom, args.digests, args.runtime, args.rust_crates)
            if args.command == "lock-crates":
                return _lock_crates_command(args.sdist, args.sha256, args.lock, args.cargo_toml)
            if args.command == "vex-record":
                return _vex_record(args.shipped, args.vex, args.check)
            return _vex_stamp(args.digests, args.sbom, args.vex, args.out, args.commit, args.repo)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
    try:
        return _gate(args.reports, args.vex, args.digests, args.known, args.unmaintained_list)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

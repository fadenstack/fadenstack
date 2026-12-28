#!/usr/bin/env python3
"""Match OSV findings against the repository's OpenVEX statements.

Input is the JSON osv-scanner writes for one release SBOM (passed through
``osv_scan.py finish``) and the repository's OpenVEX file
(``.vex/openvex.json``; a missing file means no statements).

A Linux system publishes flaws under ids of its own (DEBIAN-CVE-2026-1,
USN-8414-1) and names the CVEs they are about as ``upstream``. Each CVE is one
finding, and a statement for the CVE covers it. An advisory for several CVEs is
split, so a statement for one of them does not cover the others.

Output, in ``--out-dir``:

* ``<product>-<version>.openvex.json``: an OpenVEX document for this release.
  Every finding gets one statement. A finding the repository's file addresses
  copies that statement's status, justification and texts; any other finding
  becomes ``under_investigation``.
* ``<tracking id>.csaf.json``: one CSAF 2.0 document (profile ``csaf_vex``) for
  every statement whose status is ``affected``.

The fail rule is :func:`stops_release`. The exit status is 1 for a finding

* that a statement calls ``fixed`` although the scan still finds it;
* for which a version with a fix exists, whatever its severity;
* with CVSS >= 7.0, an OSV severity of HIGH or CRITICAL, or no severity at all,
  when OSV does not say which versions are affected, so a fix may exist.

Only ``not_affected`` with a reason passes them, and only where it is true. A
flaw we are affected by, whose fix exists only on another line of the package,
needs a backport, a move to the fixed line, or an owner's exception.

An owner's exception is an entry in the exceptions file (``--exceptions``,
``.vex/exceptions.json``; a missing file means none)::

    {"exceptions": [{"vulnerability": "CVE-2026-1", "package": "pkg:npm/tar@7.5.22",
                     "line": "7", "fixed_in": ["8.0.1"], "reason": "...",
                     "decided": "2026-12-22", "until": "2027-01-14"}]}

``line`` is the upstream's maintained release line that the installed version
is on: the major version for semver packages (the minor for 0.x), checked for
npm, cargo and Go; the minor line for Python and torch ("7" for tar 7.5.22,
"3.13" for CPython 3.13.18). The fixes the entry names are versions, none of
them on that line (a leading "v" does not count). ``until`` is at most 90 days
(EXCEPTION_DAYS) after ``decided``, and at most 30 (EXCEPTION_DAYS_HIGH) for a
high, critical or unrated flaw; dates are YYYY-MM-DD. The reason and the
statement's action_statement are published, so they are written for the
public. An entry that breaks this, or lacks a field, fails the run or does not
count. An exception lets
the release through only while all of this holds: a statement says
``affected`` for that package version, with an ``action_statement``; OSV lists
exactly the fixes the entry names, so a new fix, on our line for example,
stops the release again; ``decided`` is not after the day of the run, in UTC;
and that day is not after ``until``. The summary, the OpenVEX statement and
the CSAF document name it with its end date (ASVS 5.0 V15.1.1, V15.2.1:
remediation time frames).

A flaw without a fix passes, with or without a statement, and the summary names
it. With ``--dry-run`` everything is reported only and the status stays 0.

A statement that names a version covers that version only. One that names none
covers every version, which is accepted for ``not_affected`` alone; the summary
gives the date of each statement.

Python 3.12, standard library only, no network.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

SEVERITY_THRESHOLD = 7.0
HIGH_LABELS = {"HIGH", "CRITICAL"}
OPENVEX_CONTEXT = "https://openvex.dev/ns/v0.2.0"
STATUSES = {"not_affected", "affected", "fixed", "under_investigation"}
EXCEPTION_KEYS = ("vulnerability", "package", "line", "fixed_in", "reason", "decided", "until")
# The longest an owner's exception may run, from the day it was decided.
EXCEPTION_DAYS = 90
# The same for a flaw with CVSS >= 7.0, HIGH or CRITICAL, or no severity at all.
EXCEPTION_DAYS_HIGH = 30
# Package types whose line is the major version (the minor for 0.x).
SEMVER_TYPES = ("pkg:npm/", "pkg:cargo/", "pkg:golang/")
DAY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# A version as an exception names a fix: not "after <version>" or "commit <hash>", which say nothing about a line.
VERSION_RE = re.compile(r"^v?[0-9][0-9A-Za-z.+~:_-]*$")
CVE_RE = re.compile(r"^CVE-[0-9]{4}-[0-9]{4,}$")
# A Linux system's own id for one CVE, for a record that does not say so itself.
SYSTEM_CVE_RE = re.compile(r"^[A-Z]+-(CVE-[0-9]{4}-[0-9]{4,})$")
PURL_ECOSYSTEM = {
    "pypi": "pypi", "npm": "npm", "go": "golang", "maven": "maven", "nuget": "nuget",
    "crates.io": "cargo", "rubygems": "gem", "packagist": "composer", "pub": "pub",
    "debian": "deb/debian", "ubuntu": "deb/ubuntu", "alpine": "apk/alpine",
    "wolfi": "apk/wolfi", "chainguard": "apk/chainguard", "bitnami": "bitnami",
}


@dataclass
class Finding:
    """One vulnerability group on one package, as osv-scanner reports it."""

    ids: set[str]
    primary: str
    package: str
    version: str
    purl: str
    score: float | None
    label: str
    summary: str = ""
    # The package URLs the release SBOM has for it, when they differ from ``purl`` (a Linux
    # system's flaws are listed for the source package, an SBOM lists the installed ones).
    sbom_purls: list[str] = field(default_factory=list)
    # The versions with a fix, and the Linux system's own rating (Debian's "unimportant").
    fixed_in: list[str] = field(default_factory=list)
    rating: str = ""
    # False when OSV does not say which versions are affected: then nobody knows whether a fix exists.
    fix_known: bool = True
    ecosystem: str = ""
    statement: dict[str, Any] | None = field(default=None)
    # The statement names no version, so it covers this one too.
    any_version: bool = False
    # Why the repository's newest statement about it is not accepted.
    refused: str = ""
    # The owner's exception that names it, and why it does not let the release through ("" when it does).
    exception: dict[str, Any] | None = field(default=None)
    exception_refused: str = ""

    @property
    def high(self) -> bool:
        """True when CVSS >= 7.0 or the OSV severity label is HIGH or CRITICAL."""
        return (self.score is not None and self.score >= SEVERITY_THRESHOLD) or self.label in HIGH_LABELS

    @property
    def rated(self) -> bool:
        """True when OSV gives a CVSS score or a severity."""
        return self.score is not None or self.label not in ("", "UNKNOWN")

    @property
    def status(self) -> str:
        """Status of the statement that covers this finding."""
        return str(self.statement["status"]) if self.statement else "under_investigation"

    @property
    def addressed(self) -> bool:
        """True when a statement other than under_investigation covers it."""
        return self.status != "under_investigation"


def _primary(ids: set[str]) -> str:
    """Prefer a CVE id, then GHSA, then the first id alphabetically."""
    for prefix in ("CVE-", "GHSA-"):
        hits = sorted(i for i in ids if i.startswith(prefix))
        if hits:
            return hits[0]
    return sorted(ids)[0]


def _purl(package: dict[str, Any]) -> str:
    if package.get("purl"):
        return str(package["purl"]).split("?")[0]
    eco = PURL_ECOSYSTEM.get(str(package.get("ecosystem", "")).lower().split(":")[0])
    if not eco:
        return ""
    return f"pkg:{eco}/{package.get('name', '')}@{package.get('version', '')}"


def _system_cves(vuln: dict[str, Any]) -> set[str]:
    """The CVEs a Linux system's record is about; empty for any other record."""
    named = {str(i) for i in vuln.get("upstream") or [] if CVE_RE.match(str(i))}
    own = SYSTEM_CVE_RE.match(str(vuln.get("id", "")))
    return named or ({own.group(1)} if own else set())


def _split(ids: set[str], vulns: list[dict[str, Any]]) -> list[tuple[set[str], list[dict[str, Any]]]]:
    """Each flaw in one group of osv-scanner's: its ids, and the records about it."""
    about = [(v, _system_cves(v)) for v in vulns]
    cves = set().union(*(found for _, found in about)) if about else set()
    if len(cves) < 2:
        upstream = {str(i) for v in vulns for i in v.get("upstream") or []}
        return [(ids | cves | upstream, vulns)]
    flaws = []
    for cve in sorted(cves):
        names = {cve}
        for v, found in about:
            if found == {cve}:  # an advisory for several CVEs is no name of any of them
                names |= {str(v["id"]), *map(str, v.get("upstream") or []), *map(str, v.get("aliases") or [])}
        flaws.append((names, [v for v, found in about if cve in found]))
    return flaws


def _fixes(vulns: list[dict[str, Any]], package: dict[str, Any]) -> tuple[list[str], str, bool]:
    """The versions with a fix, the system's own rating, and whether OSV says which versions are affected.

    When no record names the package as the scan does, what they say of every package counts: a fix that
    is not seen would let a flaw pass.
    """
    entries = [a for v in vulns for a in v.get("affected") or []]
    own = (package.get("name"), package.get("ecosystem"))
    named = [a for a in entries if tuple((a.get("package") or {}).get(k) for k in ("name", "ecosystem")) == own]
    fixed: set[str] = set()
    ratings: set[str] = set()
    known = False
    for affected in named or entries:
        ratings.add(str((affected.get("ecosystem_specific") or {}).get("urgency") or ""))
        for span in affected.get("ranges") or []:
            known = True
            for event in span.get("events") or []:
                if event.get("fixed"):
                    git = span.get("type") == "GIT"
                    fixed.add(f"commit {str(event['fixed'])[:12]}" if git else str(event["fixed"]))
                elif event.get("last_affected"):
                    fixed.add(f"after {event['last_affected']}")
    return sorted(fixed), ", ".join(sorted(ratings - {"", "not yet assigned"})), known


def parse_osv(data: dict[str, Any]) -> list[Finding]:
    """Turn osv-scanner's JSON into findings (one per flaw per package)."""
    found: dict[tuple[str, str], Finding] = {}
    for result in data.get("results") or []:
        for entry in result.get("packages") or []:
            package = entry.get("package", {})
            vulns = {v.get("id"): v for v in entry.get("vulnerabilities") or []}
            groups = entry.get("groups") or [
                {"ids": [i], "aliases": vulns[i].get("aliases", [])} for i in vulns
            ]
            for group in groups:
                ids = set(group.get("ids") or []) | set(group.get("aliases") or [])
                ids.discard("")
                if not ids:
                    continue
                label = ""
                summary = ""
                for vid in group.get("ids") or []:
                    vuln = vulns.get(vid) or {}
                    sev = str((vuln.get("database_specific") or {}).get("severity", "")).upper()
                    if sev in HIGH_LABELS:
                        label = sev
                    elif sev and not label:
                        label = sev
                    summary = summary or str(vuln.get("summary", ""))
                try:
                    score: float | None = float(group["max_severity"])
                except (KeyError, TypeError, ValueError):
                    score = None
                purl = _purl(package)
                members = [vulns[i] for i in group.get("ids") or [] if i in vulns]
                for names, records in _split(ids, members):
                    fixed_in, rating, fix_known = _fixes(records, package)
                    finding = Finding(
                        ids=names, primary=_primary(names), package=str(package.get("name", "")),
                        version=str(package.get("version", "")), purl=purl, score=score,
                        label=label, summary=summary,
                        sbom_purls=[str(p).split("?")[0] for p in package.get("sbom_purls") or []],
                        fixed_in=fixed_in, rating=rating, fix_known=fix_known, ecosystem=str(package.get("ecosystem", "")),
                    )
                    key = (purl or finding.package, finding.primary)
                    if key in found:
                        _merge(found[key], finding)
                    else:
                        found[key] = finding
    return sorted(found.values(), key=lambda f: (f.package, f.primary))


def _merge(into: Finding, other: Finding) -> None:
    """Add a second record of the same flaw; the higher rating counts.

    Debian's advisory (DSA) has no score, its record of the CVE has one.
    """
    into.ids |= other.ids
    into.score = max((s for s in (into.score, other.score) if s is not None), default=None)
    if other.label in HIGH_LABELS or not into.label:
        into.label = other.label or into.label
    into.summary = into.summary or other.summary
    into.fixed_in = sorted({*into.fixed_in, *other.fixed_in})
    into.rating = into.rating or other.rating
    into.fix_known = into.fix_known or other.fix_known


def load_statements(path: Path | None) -> list[dict[str, Any]]:
    """Read the repository's OpenVEX statements; a missing file means none."""
    if path is None or not path.is_file():
        return []
    document = json.loads(path.read_text(encoding="utf-8"))
    statements = document.get("statements") or []
    for stmt in statements:
        if stmt.get("status") not in STATUSES:
            raise ValueError(f"statement for {stmt.get('vulnerability')} has an unknown status {stmt.get('status')!r}")
        if not stmt.get("timestamp") and document.get("timestamp"):
            stmt["timestamp"] = document["timestamp"]  # OpenVEX: the document's date counts
    return list(statements)


def _parts(version: str) -> list[str]:
    """A version's dot-separated components, without a leading "v" (Go writes v1.8.0, OSV 1.8.0)."""
    return version.removeprefix("v").split(".")


def _on_line(version: str, line: list[str]) -> bool:
    """True when a version starts with the components of a line ("7.5.23" is on "7" and on "7.5")."""
    return _parts(version)[: len(line)] == line


def _day(entry: dict[str, Any], key: str, name: object) -> date:
    value = entry[key]
    if not isinstance(value, str) or not DAY_RE.match(value):
        raise ValueError(f"the exception for {name}: {key} must be a date as YYYY-MM-DD")
    return date.fromisoformat(value)


def load_exceptions(path: Path | None) -> list[dict[str, Any]]:
    """Read the owner's recorded exceptions; a missing file means none. An entry that is not complete is an error."""
    if path is None or not path.is_file():
        return []
    document = json.loads(path.read_text(encoding="utf-8"))
    entries = document.get("exceptions") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f'{path.name}: expected an object with a list "exceptions"')
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"{path.name}: each exception must be an object")
        name = entry.get("vulnerability")
        missing = [key for key in EXCEPTION_KEYS if key not in entry]
        if missing:
            raise ValueError(f"the exception for {name} lacks {', '.join(missing)}")
        for key in ("vulnerability", "package", "line", "reason"):
            if not isinstance(entry[key], str) or not entry[key].strip():
                raise ValueError(f"the exception for {name}: {key} must be text")
        fixed = entry["fixed_in"]
        if not isinstance(fixed, list) or not fixed or not all(isinstance(v, str) and VERSION_RE.match(v) for v in fixed):
            raise ValueError(f"the exception for {name}: fixed_in must be a list of versions")
        version = _purl_parts(entry["package"])[1]
        if not version:
            raise ValueError(f"the exception for {name} must name the package's version")
        line = _parts(entry["line"])
        if len(line) >= len(_parts(version)) or not _on_line(version, line):
            raise ValueError(f"the exception for {name}: line must be the start of {version}, shorter than it")
        if entry["package"].startswith(SEMVER_TYPES):
            want = _parts(version)[: 2 if _parts(version)[0] == "0" else 1]
            if line != want:
                raise ValueError(
                    f"the exception for {name}: the line of {version} is {'.'.join(want)} (the major version; for 0.x the minor)"
                )
        ours = [v for v in fixed if _on_line(v, line)]
        if ours:
            raise ValueError(f"the exception for {name}: {', '.join(ours)} is on our line {entry['line']}; take that fix")
        decided, until = _day(entry, "decided", name), _day(entry, "until", name)
        if until < decided:
            raise ValueError(f"the exception for {name} ends before it was decided")
        if (until - decided).days > EXCEPTION_DAYS:
            raise ValueError(f"the exception for {name} runs longer than {EXCEPTION_DAYS} days")
    return list(entries)


def _stmt_ids(stmt: dict[str, Any]) -> set[str]:
    vuln = stmt.get("vulnerability") or {}
    ids = {str(vuln["name"])} if vuln.get("name") else set()
    ids |= {str(a) for a in vuln.get("aliases") or []}
    return ids


def _purl_parts(purl: str) -> tuple[str, str, str]:
    """A package URL's name, its version and its repository_url, decoded; "" for what it lacks."""
    path, _, qualifiers = purl.partition("?")
    name, at, version = path.rpartition("@")
    if not at or "/" in version:  # no version; the @ of an npm scope stands before a slash
        name, version = path, ""
    repository = next((q.partition("=")[2] for q in qualifiers.split("&") if q.startswith("repository_url=")), "")
    return unquote(name), unquote(version), unquote(repository)


def _qualifier(purl: str, key: str) -> str:
    """One qualifier of a package URL, decoded; "" when it has none."""
    qualifiers = purl.partition("?")[2]
    return unquote(next((q.partition("=")[2] for q in qualifiers.split("&") if q.startswith(f"{key}=")), ""))


def _names(candidate: str, purl: str, *, parent: bool = False) -> str:
    """How *candidate* names *purl*: "exact" with its version, "any" without one, "" when it does not.

    With *parent*, ``pkg:generic/<product>`` names every file of that product too. A deliverable (*parent*) that
    names an architecture (the ``arch`` qualifier of one platform image of a multi-platform image) names only an image
    of that architecture, not one whose package URL names none. Packages are compared by architecture only where both
    name one.
    """
    if not candidate or not purl:
        return ""
    name, version, repository = _purl_parts(candidate)
    own_name, own_version, own_repository = _purl_parts(purl)
    if name != own_name and not (parent and not version and own_name.startswith(f"{name}/")):
        return ""
    if repository and own_repository and repository != own_repository:
        return ""
    arch, own_arch = _qualifier(candidate, "arch"), _qualifier(purl, "arch")
    if arch and arch != own_arch and (parent or own_arch):
        return ""
    if not version:
        return "any"
    return "exact" if version == own_version else ""


def _best(levels: list[str]) -> str:
    return "exact" if "exact" in levels else "any" if "any" in levels else ""


def _covers(stmt: dict[str, Any], finding: Finding, subject_purl: str) -> str:
    """Whether a statement is about this finding: "exact", "any" (it names no version) or ""."""
    products = stmt.get("products") or []
    if not products:
        return "any"
    packages = [finding.purl, *finding.sbom_purls]
    levels = []
    for product in products:
        names = [str(product.get("@id", "")), *map(str, (product.get("identifiers") or {}).values())]
        subject = _best([_names(n, subject_purl, parent=True) for n in names])
        parts = [str(sub.get("@id", "")) for sub in product.get("subcomponents") or []]
        if parts:  # a package inside one deliverable: what it says need not be true for another
            levels.append(_best([_names(p, own) for p in parts for own in packages]) if subject else "")
        else:
            levels += [subject, *(_names(n, own) for n in names for own in packages)]
    return _best(levels)


def _refusal(stmt: dict[str, Any], level: str) -> str:
    """Why a statement about a finding is not accepted; "" when it is."""
    status = stmt["status"]
    if status == "fixed":
        return "the statement says fixed, but the scan still finds it"
    if status == "affected" and level != "exact":
        return "the statement says affected without naming this version"
    if status == "not_affected" and not (stmt.get("justification") or stmt.get("impact_statement")):
        return "the statement says not_affected without a reason"
    return ""


def match(findings: list[Finding], statements: list[dict[str, Any]], subject_purl: str) -> None:
    """Attach the newest repository statement about each finding, or say why it is not accepted.

    An older statement does not step in for a newest one that is refused.
    """
    for finding in findings:
        about = [(_covers(s, finding, subject_purl), s) for s in statements if _stmt_ids(s) & finding.ids]
        about = [(level, s) for level, s in about if level]
        if not about:
            continue
        level, stmt = max(about, key=lambda a: (str(a[1].get("timestamp", "")), a[0] == "exact"))
        finding.refused = _refusal(stmt, level)
        if not finding.refused:
            finding.statement = stmt
            finding.any_version = level == "any"


def apply_exceptions(findings: list[Finding], exceptions: list[dict[str, Any]], today: date) -> None:
    """Attach the newest owner's exception about each finding, or say why it does not let the release through."""
    for finding in findings:
        finding.exception, finding.exception_refused = None, ""
        packages = [finding.purl, *finding.sbom_purls]
        about = [
            e for e in exceptions
            if str(e["vulnerability"]) in finding.ids
            and any(_names(str(e["package"]), own) == "exact" for own in packages)
        ]
        if not about:
            continue
        # The newest decision counts; of two on the same day, the one that ends first.
        entry = max(about, key=lambda e: (date.fromisoformat(e["decided"]), -date.fromisoformat(e["until"]).toordinal()))
        finding.exception = entry
        others = sorted(set(finding.fixed_in) - set(entry["fixed_in"]))
        gone = sorted(set(entry["fixed_in"]) - set(finding.fixed_in))
        if finding.status != "affected":
            finding.exception_refused = "an owner's exception needs a statement that says affected for this version"
        elif not str((finding.statement or {}).get("action_statement") or "").strip():
            finding.exception_refused = "an owner's exception needs an action_statement in the affected statement"
        elif date.fromisoformat(entry["decided"]) > today:
            finding.exception_refused = f"the owner's exception is dated {entry['decided']}, after today"
        elif others:
            finding.exception_refused = f"the owner's exception does not name the fix {', '.join(others)}"
        elif gone:
            finding.exception_refused = f"the owner's exception names fixes OSV does not list: {', '.join(gone)}"
        elif (finding.high or not finding.rated) and (
            date.fromisoformat(entry["until"]) - date.fromisoformat(entry["decided"])
        ).days > EXCEPTION_DAYS_HIGH:
            finding.exception_refused = (
                f"an owner's exception for a high, critical or unrated flaw runs at most {EXCEPTION_DAYS_HIGH} days"
            )
        elif today > date.fromisoformat(entry["until"]):
            finding.exception_refused = f"the owner's exception ended on {entry['until']}"


def exception_note(finding: Finding) -> str:
    """What the release's documents say of a flaw that an owner's exception lets through; "" for any other."""
    entry = finding.exception
    if not entry or finding.exception_refused or not finding.fixed_in:
        return ""
    return (
        f"This release ships with it under an owner's exception, decided {entry['decided']}, until {entry['until']}. "
        f"Upstream versions with a fix: {', '.join(finding.fixed_in)}. Reason: {entry['reason']}"
    )


def open_note(finding: Finding) -> str:
    """What the release's document says of a flaw that we have not assessed."""
    own = "Our own assessment is open."
    system, _, release = finding.ecosystem.partition(":")
    if system == "Debian" and release and finding.rating == "unimportant" and not finding.fixed_in:
        return f"Debian rates this flaw as unimportant and has no fix for Debian {release}. {own}"
    return own


def build_openvex(
    findings: list[Finding], *, product: str, version: str, subject_purl: str,
    author: str, id_base: str, now: datetime,
) -> dict[str, Any]:
    """The OpenVEX document for this release: one statement per finding."""
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    statements: list[dict[str, Any]] = []
    for f in findings:
        vuln: dict[str, Any] = {"name": f.primary}
        aliases = sorted(f.ids - {f.primary})
        if aliases:
            vuln["aliases"] = aliases
        stmt: dict[str, Any] = {"vulnerability": vuln}
        stmt["timestamp"] = str((f.statement or {}).get("timestamp") or stamp)
        stmt["products"] = [{"@id": subject_purl, "subcomponents": [{"@id": i} for i in f.sbom_purls or [f.purl or f.package]]}]
        stmt["status"] = f.status
        for key in ("justification", "impact_statement", "action_statement"):
            if f.statement and f.statement.get(key):
                stmt[key] = f.statement[key]
        if f.status == "under_investigation":
            stmt["status_notes"] = str((f.statement or {}).get("status_notes") or open_note(f))
        elif exception_note(f):
            stmt["status_notes"] = exception_note(f)
        statements.append(stmt)
    body = json.dumps(statements, sort_keys=True).encode()
    doc_id = f"{id_base.rstrip('/')}/{product}/{version}/{hashlib.sha256(body).hexdigest()[:16]}"
    return {
        "@context": OPENVEX_CONTEXT, "@id": doc_id, "author": author, "role": "Document Creator",
        "timestamp": stamp, "version": 1, "statements": statements,
    }


def tracking_id(stem: str, vuln: str) -> str:
    """A CSAF tracking id that is also a valid file name stem."""
    return re.sub(r"[^+\-a-z0-9_]", "_", f"{stem}-{vuln}".lower())


def build_csaf(
    finding: Finding, *, product: str, version: str, subject_purl: str,
    publisher_name: str, publisher_url: str, now: datetime, stem: str = "",
) -> dict[str, Any]:
    """A CSAF 2.0 csaf_vex document for one affected finding."""
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    pid = "CSAFPID-0001"
    stmt = finding.statement or {}
    details = stmt.get("action_statement") or (
        "This release does not include a fix." if finding.fixed_in else "No remediation is available at the time of this release."
    )
    if finding.fixed_in:
        details += f" Upstream versions with a fix: {', '.join(finding.fixed_in)}."
    notes = [{"category": "details", "text": f"{finding.package} {finding.version}: {finding.summary or finding.primary}"}]
    if exception_note(finding):
        notes.append({"category": "other", "title": "Owner's exception", "text": exception_note(finding)})
    vuln: dict[str, Any] = {
        "product_status": {"known_affected": [pid]},
        "notes": notes,
        "remediations": [{
            "category": "vendor_fix" if stmt.get("action_statement") and not exception_note(finding) else "none_available",
            "details": details,
            "product_ids": [pid],
        }],
    }
    cves = sorted(i for i in finding.ids if CVE_RE.match(i))
    if cves:
        vuln["cve"] = cves[0]
    others = sorted(finding.ids - set(cves[:1]))
    vuln["ids"] = [{"system_name": "OSV", "text": i} for i in others] or [{"system_name": "OSV", "text": finding.primary}]
    if stmt.get("impact_statement"):
        vuln["threats"] = [{"category": "impact", "details": stmt["impact_statement"], "product_ids": [pid]}]
    tid = tracking_id(stem or f"{product}-{version}", finding.primary)
    return {
        "document": {
            "category": "csaf_vex", "csaf_version": "2.0", "lang": "en",
            "title": f"{product} {version}: {finding.primary} in {finding.package}",
            "publisher": {"category": "vendor", "name": publisher_name, "namespace": publisher_url},
            "tracking": {
                "id": tid, "status": "final", "version": "1",
                "initial_release_date": stamp, "current_release_date": stamp,
                "revision_history": [{"date": stamp, "number": "1", "summary": "Initial version"}],
            },
        },
        "product_tree": {"branches": [{
            "category": "vendor", "name": publisher_name,
            "branches": [{
                "category": "product_version", "name": f"{product} {version}",
                "product": {
                    "name": f"{product} {version}", "product_id": pid,
                    "product_identification_helper": {"purl": subject_purl},
                },
            }],
        }]},
        "vulnerabilities": [vuln],
    }


def stops_release(finding: Finding) -> str:
    """Why this finding stops a release; "" when it does not. The whole fail rule is here.

    A fix stops the release whatever the flaw's severity: take the fix, or say with ``not_affected`` and a reason
    why it does not matter here, where that is true. ``fixed_in`` holds the fix of every line of a package, so a
    fix for another line than ours counts too. Where we are affected and the fix is only on another line, the
    ways out are a backport, a move to that line, or an owner's exception (:func:`apply_exceptions`). Where OSV
    does not say which versions are affected, a fix may exist; that stops a high or unrated flaw only.
    """
    if "says fixed" in finding.refused:
        return finding.refused
    if finding.status == "not_affected":
        return ""
    if finding.fixed_in:
        if finding.exception and not finding.exception_refused:
            return ""
        why = f"a fix exists: {', '.join(finding.fixed_in)}"
        return f"{why}; {finding.exception_refused}" if finding.exception_refused else why
    if finding.fix_known or (finding.rated and not finding.high):
        return ""
    return "OSV does not say which versions are affected, so a fix may exist"


def evaluate(findings: list[Finding]) -> list[Finding]:
    """The findings that stop a release."""
    return [f for f in findings if stops_release(f)]


def summary_markdown(label: str, findings: list[Finding], blocking: list[Finding], dry_run: bool) -> str:
    """Render what was found and what it means as Markdown."""
    lines = [f"#### OSV findings and VEX: {label}", ""]
    if not findings:
        lines += ["No findings.", ""]
        return "\n".join(lines)
    lines += ["| Finding | Package | Severity | Fixed in | VEX status |", "| --- | --- | --- | --- | --- |"]
    stopping = {id(f) for f in blocking}
    for f in findings:
        sev = f"{f.score}" if f.score is not None else (f.label or "unknown")
        mark = (" (high)" if f.high else "") + (f", rated {f.rating} by the system" if f.rating else "")
        fix = ", ".join(f.fixed_in) or "-"
        lines.append(f"| {f.primary} | {f.package} {f.version} | {sev}{mark} | {fix} | {f.status}{_statement_note(f)} |")
    lines.append("")
    passing = [f for f in findings if not f.fixed_in and id(f) not in stopping]
    for what, group in (
        ("High, without a fix", [f for f in passing if f.high]),
        ("Without a severity and without a fix", [f for f in passing if not f.rated and not f.high]),
    ):
        if group:
            lines += [f"{what}: {len(group)}. They do not stop the release:", ""]
            lines += [f"- {f.primary} ({f.package} {f.version}): {f.status}" for f in group] + [""]
    excepted = [f for f in findings if f.fixed_in and f.exception and id(f) not in stopping]
    if excepted:
        lines += [f"Let through by an owner's exception: {len(excepted)}. Each ends on its date:", ""]
        lines += [
            _md(f"- {f.primary} ({f.package} {f.version}): until {f.exception['until']}, "
                f"decided {f.exception['decided']}: {f.exception['reason']}")
            for f in excepted if f.exception
        ] + [""]
    if blocking:
        verb = "reported only (dry run)" if dry_run else "FAIL"
        lines += [f"Findings that stop the release: {len(blocking)}, {verb}:", ""]
        lines += [f"- {f.primary} ({f.package} {f.version}): {stops_release(f)}" for f in blocking]
    else:
        lines.append("No finding stops the release.")
    lines.append("")
    return "\n".join(lines)


def _md(text: str) -> str:
    """Text from the exceptions file as one Markdown line: no line breaks, no table cells, no HTML."""
    return " ".join(text.split()).replace("|", "\\|").replace("<", "&lt;")


def _statement_note(finding: Finding) -> str:
    """The date of the statement behind a status, or why one is not accepted."""
    if finding.refused:
        return f" ({finding.refused})"
    if not finding.statement:
        return ""
    day = str(finding.statement.get("timestamp") or "")[:10] or "no date"
    return f" (statement of {day}{', names no version' if finding.any_version else ''})"


def build_parser() -> argparse.ArgumentParser:
    """The command line."""
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--osv", required=True, help="osv-scanner JSON for one SBOM")
    p.add_argument("--vex", default=".vex/openvex.json", help="the repository's OpenVEX file (may be missing)")
    p.add_argument("--exceptions", default="", help="the owner's exceptions file (may be missing); default none")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--product", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--subject-purl", required=True, help="package URL of the deliverable")
    p.add_argument("--author", required=True, help="author of the VEX document and CSAF publisher name")
    p.add_argument("--author-url", required=True, help="CSAF publisher namespace")
    p.add_argument("--id-base", default="", help="URL prefix for the OpenVEX @id; default author-url/vex")
    p.add_argument("--stem", default="", help="file name stem for the outputs; default <product>-<version>")
    p.add_argument("--label", default="")
    p.add_argument("--dry-run", action="store_true", help="report what would stop the release, without failing")
    p.add_argument("--summary-file", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    return p


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = build_parser().parse_args(argv)
    now = datetime.now(UTC)
    try:
        findings = parse_osv(json.loads(Path(args.osv).read_text(encoding="utf-8")))
        statements = load_statements(Path(args.vex))
        exceptions = load_exceptions(Path(args.exceptions) if args.exceptions else None)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    match(findings, statements, args.subject_purl)
    apply_exceptions(findings, exceptions, now.date())
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    vex = build_openvex(
        findings, product=args.product, version=args.version, subject_purl=args.subject_purl,
        author=args.author, id_base=args.id_base or f"{args.author_url.rstrip('/')}/vex", now=now,
    )
    stem = args.stem or f"{args.product}-{args.version}"
    vex_path = out / f"{stem}.openvex.json"
    vex_path.write_text(json.dumps(vex, indent=2) + "\n", encoding="utf-8", newline="\n")
    csaf_paths: list[Path] = []
    for f in findings:
        if f.status == "affected":
            doc = build_csaf(
                f, product=args.product, version=args.version, subject_purl=args.subject_purl,
                publisher_name=args.author, publisher_url=args.author_url, now=now, stem=stem,
            )
            path = out / f"{doc['document']['tracking']['id']}.csaf.json"
            path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
            csaf_paths.append(path)
    blocking = evaluate(findings)
    text = summary_markdown(args.label or args.product, findings, blocking, args.dry_run)
    text += f"Wrote {vex_path.name}" + "".join(f", {p.name}" for p in csaf_paths) + "\n"
    print(text)
    if args.summary_file:
        with open(args.summary_file, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text + "\n")
    return 1 if blocking and not args.dry_run else 0


if __name__ == "__main__":
    sys.exit(main())

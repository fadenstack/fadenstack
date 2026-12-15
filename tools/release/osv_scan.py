#!/usr/bin/env python3
"""Ask OSV about an SBOM's packages under the names OSV knows, and prove that it answered.

osv-scanner reads package URLs. For the packages of a Linux system it then asks OSV with the
installed package's name and the exact release (``libssl3`` on ``Debian:12.15``). OSV lists these
flaws under the source package and the main release (``openssl`` on ``Debian:12``). The question
gets no answer, the scan reports nothing, and nothing says that it looked up the wrong name.

Two sub-commands around one run of osv-scanner:

``prepare``  reads the release SBOM and writes the copy that is scanned. The SBOM itself is not
             changed.

             * A Debian, Ubuntu, Alpine, Wolfi or Chainguard package goes in under its source
               package's name and version (the ``upstream`` qualifier syft writes). Debian's
               release loses its minor part. Wolfi and Chainguard publish flaws under the
               installed name too, so both names go in.
             * Python and Node.js themselves (``pkg:generic/python``) go in under the name OSV has
               for them (``pkg:bitnami/python``).
             * Go's standard library loses the ``go`` in front of its version.
             * One marker per system and per language ecosystem in the SBOM goes in as well: an old
               package with flaws that OSV is known to list.

``finish``   reads what osv-scanner found. It fails (exit status 1) when a marker has no finding:
             then OSV did not answer for that system, and an empty result would prove nothing. It
             takes the markers out and gives every renamed package the package URLs the SBOM has
             for it (``sbom_purls``), for vex_csaf.py.

Both print what was not scanned: components without a package URL, and kinds OSV has no list for.

Python 3.12, standard library only, no network.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, quote, unquote

# Packages of a Linux system. The marker is the source package openssl in a version older than any:
# each system's list has flaws for it, and no image can hold that version.
SYSTEM_TYPES = {"deb": "0", "apk": "0-r0", "rpm": "0-1"}
MARKER_NAME = "openssl"
# These two list a flaw once per installed package, with the installed name.
BOTH_NAMES = {"wolfi", "chainguard"}

# One old package with published flaws per language ecosystem.
LANGUAGE_MARKERS = {
    "pypi": "pkg:pypi/jinja2@2.4.1",
    "npm": "pkg:npm/lodash@4.17.0",
    "golang": "pkg:golang/stdlib@1.21.0",
    "cargo": "pkg:cargo/tokio@1.0.0",
    "nuget": "pkg:nuget/Newtonsoft.Json@12.0.1",
    "maven": "pkg:maven/org.apache.logging.log4j/log4j-core@2.14.1",
    "gem": "pkg:gem/rack@1.6.0",
    "composer": "pkg:composer/guzzlehttp/guzzle@6.5.0",
    "bitnami": "pkg:bitnami/python@3.10.0",
}

# Programs syft finds by their files, under the names OSV has for them. What is missing here has no
# list at OSV (checked 12 Dec 2026: erlang, openssl and zlib have none) and is reported.
GENERIC_NAMES = {"python": "python", "node": "node", "redis": "redis", "sqlite": "sqlite"}

# Entries of an SBOM that are no package: syft's file list and the system itself.
NOT_PACKAGES = {"file", "operating-system"}


class ScanError(Exception):
    """Raised for unusable input; the CLI prints it and exits with status 2."""


class Purl(NamedTuple):
    """A package URL, decoded."""

    type: str
    namespace: str
    name: str
    version: str
    qualifiers: tuple[tuple[str, str], ...] = ()

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        """What identifies a package in a result, whatever way its package URL is encoded."""
        return (self.type, self.namespace, self.name, self.version, dict(self.qualifiers).get("distro", ""))

    def __str__(self) -> str:
        path = "/".join(quote(p, safe="") for p in (*self.namespace.split("/"), self.name) if p)
        text = f"pkg:{self.type}/{path}"
        if self.version:
            text += f"@{quote(self.version, safe='')}"
        if self.qualifiers:
            text += "?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in self.qualifiers)
        return text


def parse_purl(text: str) -> Purl | None:
    """Read a package URL; None when it is not one."""
    if not text.startswith("pkg:"):
        return None
    body = text[4:].split("#", 1)[0]
    body, _, query = body.partition("?")
    path, at, version = body.rpartition("@")
    if not at:
        path, version = body, ""
    parts = [unquote(p) for p in path.strip("/").split("/") if p]
    if len(parts) < 2:
        return None
    # parse_qsl reads "+" as a space, and Debian's versions have one (1.5.4+dfsg2-5).
    pairs = tuple(sorted(parse_qsl(query.replace("+", "%2B"))))
    kind, name = parts[0].lower(), parts[-1]
    if kind == "pypi":  # PEP 503, as osv-scanner writes it back
        name = re.sub(r"[-_.]+", "-", name).lower()
    return Purl(kind, "/".join(parts[1:-1]), name, unquote(version), pairs)


def _distro(purl: Purl) -> str:
    distro = dict(purl.qualifiers).get("distro", "")
    # OSV has Debian:12, not Debian:12.15. Ubuntu and Alpine keep theirs (24.04, 3.24).
    match = re.fullmatch(r"(debian-\d+)\.\d+(\.\d+)*", distro)
    return match.group(1) if match else distro


def _system_purl(purl: Purl, name: str, version: str) -> Purl:
    distro = _distro(purl)
    return Purl(purl.type, purl.namespace, name, version, (("distro", distro),) if distro else ())


def names_for_osv(purl: Purl) -> list[Purl]:
    """The package URLs to ask OSV for; empty when OSV has no list for this kind."""
    if purl.type in SYSTEM_TYPES:
        source, _, version = dict(purl.qualifiers).get("upstream", "").partition("@")
        found = [_system_purl(purl, source or purl.name, version or purl.version)]
        if purl.namespace in BOTH_NAMES and source and source != purl.name:
            found.append(_system_purl(purl, purl.name, purl.version))
        return found
    if purl.type == "generic":
        name = GENERIC_NAMES.get(purl.name.lower())
        return [Purl("bitnami", "", name, purl.version)] if name and purl.version else []
    if purl.type == "golang" and not purl.namespace and purl.name == "stdlib":
        return [purl._replace(version=re.sub(r"^go(?=\d)", "", purl.version))]
    return [purl] if purl.type in LANGUAGE_MARKERS else []


def marker_for(purl: Purl) -> tuple[str, Purl]:
    """The marker of a package's system or ecosystem, and a name for it in messages."""
    if purl.type in SYSTEM_TYPES:
        marker = Purl(purl.type, purl.namespace, MARKER_NAME, SYSTEM_TYPES[purl.type], purl.qualifiers)
        return dict(purl.qualifiers).get("distro", "") or f"{purl.type}/{purl.namespace}", marker
    marker = parse_purl(LANGUAGE_MARKERS[purl.type])
    assert marker is not None
    return purl.type, marker


def _walk(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = []
    for component in components:
        found.append(component)
        found += _walk(component.get("components") or [])
    return found


def prepare(bom: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (the copy to scan, the index ``finish`` needs)."""
    if bom.get("bomFormat") != "CycloneDX":
        raise ScanError("input is not a CycloneDX document")
    asked: dict[tuple[str, ...], tuple[Purl, set[str]]] = {}
    markers: dict[str, Purl] = {}
    per_marker: Counter[str] = Counter()
    unknown: Counter[str] = Counter()
    unnamed = 0
    for component in _walk(bom.get("components") or []):
        text = str(component.get("purl") or "")
        purl = parse_purl(text)
        if purl is None:
            unnamed += component.get("type") not in NOT_PACKAGES
            continue
        targets = names_for_osv(purl)
        if not targets:
            unknown[f"{purl.type}/{purl.name}" if purl.type == "generic" else purl.type] += 1
            continue
        label, marker = marker_for(targets[0])
        markers[label] = marker
        per_marker[label] += 1
        for target in targets:
            asked.setdefault(target.key, (target, set()))[1].add(text)

    index = {
        "packages": [
            {"key": list(key), "purls": sorted(purls)} for key, (_, purls) in sorted(asked.items())
        ],
        "markers": [
            # A release that really holds the marker's package keeps its finding.
            {"label": label, "key": list(m.key), "packages": per_marker[label], "real": m.key in asked}
            for label, m in sorted(markers.items())
        ],
        "unknown": dict(sorted(unknown.items())),
        "unnamed": unnamed,
    }
    scanned = {key: purl for key, (purl, _) in asked.items()} | {m.key: m for m in markers.values()}
    copy = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        # osv-scanner takes the name from the package URL and the version from the component.
        "components": [
            {"type": "library", "bom-ref": str(p), "name": p.name, "version": p.version, "purl": str(p)}
            for _, p in sorted(scanned.items())
        ],
    }
    return copy, index


def finish(osv: dict[str, Any], index: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return (the results without the markers, the markers OSV did not answer for)."""
    purls = {tuple(entry["key"]): entry["purls"] for entry in index["packages"]}
    markers = {tuple(entry["key"]): entry for entry in index["markers"]}
    answered: set[tuple[str, ...]] = set()
    results = []
    for result in osv.get("results") or []:
        packages = []
        for entry in result.get("packages") or []:
            package = entry.get("package") or {}
            purl = parse_purl(str(package.get("purl") or ""))
            key = purl._replace(version=str(package.get("version") or purl.version)).key if purl else None
            marker = markers.get(key) if key else None
            if marker and entry.get("vulnerabilities"):
                answered.add(key)
            if marker and not marker["real"]:
                continue
            if key in purls:
                entry = {**entry, "package": {**package, "sbom_purls": purls[key]}}
            packages.append(entry)
        if packages:
            results.append({**result, "packages": packages})
    silent = [entry["label"] for key, entry in markers.items() if key not in answered]
    return {**osv, "results": results}, silent


def summary_markdown(label: str, index: dict[str, Any], silent: list[str]) -> str:
    """What was scanned, what was not, and whether OSV answered."""
    lines = [f"#### OSV scan: {label}", ""]
    if index["markers"]:
        lines += ["| Packages | Count | OSV answered |", "| --- | ---: | --- |"]
        lines += [
            f"| {m['label']} | {m['packages']} | {'NO' if m['label'] in silent else 'yes'} |"
            for m in index["markers"]
        ]
    else:
        lines.append("No package OSV has a list for: this scan says nothing about the deliverable.")
    if index["unknown"]:
        listed = ", ".join(f"{kind} ({count})" for kind, count in index["unknown"].items())
        lines += ["", f"Not scanned, OSV has no list: {listed}."]
    if index["unnamed"]:
        lines += ["", f"Not scanned, no package URL in the SBOM: {index['unnamed']} component(s)."]
    return "\n".join([*lines, ""])


def _load(path: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScanError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ScanError(f"{path} is not a JSON object")
    return data


def _write(path: str, data: dict[str, Any]) -> None:
    Path(path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def build_parser() -> argparse.ArgumentParser:
    """The command line."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="write the copy of the SBOM that osv-scanner reads")
    p.add_argument("--input", required=True, help="the release SBOM (CycloneDX JSON)")
    p.add_argument("--output", required=True, help="the copy to scan")
    p.add_argument("--index", required=True, help="where to write what finish needs")
    f = sub.add_parser("finish", help="check that OSV answered and take the markers out")
    f.add_argument("--osv", default="", help="osv-scanner's JSON; leave out when nothing was scanned")
    f.add_argument("--index", required=True)
    f.add_argument("--output", required=True, help="the results for vex_csaf.py")
    f.add_argument("--label", default="")
    f.add_argument("--summary-file", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = build_parser().parse_args(argv)
    try:
        if args.command == "prepare":
            if not args.output.endswith(".cdx.json"):  # osv-scanner chooses its reader by the name
                raise ScanError("--output must end in .cdx.json, or osv-scanner does not read it")
            copy, index = prepare(_load(args.input))
            _write(args.output, copy)
            _write(args.index, index)
            print(f"wrote {args.output}: {len(index['packages'])} packages, {len(index['markers'])} markers")
            return 0
        index = _load(args.index)
        results, silent = finish(_load(args.osv) if args.osv else {"results": []}, index)
        _write(args.output, results)
    except ScanError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = summary_markdown(args.label or args.output, index, silent)
    print(text)
    if args.summary_file:
        with open(args.summary_file, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text + "\n")
    if not index["markers"]:
        print(f"::warning::{args.label or args.output}: no package to scan, so the scan says nothing about it")
    for label in silent:
        print(
            f"::error::OSV has no answer for {label}: an old openssl or library with known flaws was not"
            " found. The scan would report nothing for these packages, whatever their flaws."
        )
    return 1 if silent else 0


if __name__ == "__main__":
    sys.exit(main())

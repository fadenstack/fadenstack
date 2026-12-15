"""Tests for osv_scan.py, and for vex_csaf.py on the flaws of Linux systems.

``fixtures/systems_sbom.cdx.json`` is an SBOM as syft writes it: installed package names, the exact
release, the source package as ``upstream``. ``fixtures/osv_systems.json`` is what osv-scanner 2.7.1
found for the prepared copy on 12 Dec 2026, cut down to one or two flaws per package.
"""

import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import osv_scan as scan  # noqa: E402
import vex_csaf as vc  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
SUBJECT = "pkg:oci/example@sha256:0"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def bom(*purls: str, **component: str) -> dict:
    parts = [{"type": "library", "name": "x", "version": "0", "purl": p} for p in purls]
    if component:
        parts.append(component)
    return {"bomFormat": "CycloneDX", "components": parts}


def asked(*purls: str) -> list[str]:
    """What goes to the scanner for these packages, without the markers."""
    _, index = scan.prepare(bom(*purls))
    return [str(scan.Purl(k[0], k[1], k[2], k[3], (("distro", k[4]),) if k[4] else ())) for k in (p["key"] for p in index["packages"])]


def findings(statements: list[dict] | None = None) -> dict[tuple[str, str], vc.Finding]:
    _, index = scan.prepare(load("systems_sbom.cdx.json"))
    results, silent = scan.finish(load("osv_systems.json"), index)
    assert silent == []
    items = vc.parse_osv(results)
    vc.match(items, statements or [], SUBJECT)
    return {(f.purl.split("@")[0], f.primary): f for f in items}


# prepare: the names OSV knows


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        (  # Debian: the source package, and the release without its minor part
            "pkg:deb/debian/libssl3@3.0.17-1~deb12u2?arch=amd64&distro=debian-12.15&upstream=openssl",
            ["pkg:deb/debian/openssl@3.0.17-1~deb12u2?distro=debian-12"],
        ),
        (  # a source package with a version of its own, and an epoch
            "pkg:deb/debian/libattr1@1%3A2.5.1-4%2Bb1?arch=amd64&distro=debian-12.15&upstream=attr%401%3A2.5.1-4",
            ["pkg:deb/debian/attr@1%3A2.5.1-4?distro=debian-12"],
        ),
        (  # a plus sign is not a space
            "pkg:deb/debian/libzstd1@1.5.4%2Bdfsg2-5?distro=debian-13&upstream=libzstd%401.5.4+dfsg2-5",
            ["pkg:deb/debian/libzstd@1.5.4%2Bdfsg2-5?distro=debian-13"],
        ),
        (  # Ubuntu's release is year and month
            "pkg:deb/ubuntu/libssl3t64@3.0.13-0ubuntu3.5?arch=amd64&distro=ubuntu-24.04&upstream=openssl",
            ["pkg:deb/ubuntu/openssl@3.0.13-0ubuntu3.5?distro=ubuntu-24.04"],
        ),
        (
            "pkg:apk/alpine/libcrypto3@3.5.4-r0?arch=x86_64&distro=alpine-3.23.0&upstream=openssl",
            ["pkg:apk/alpine/openssl@3.5.4-r0?distro=alpine-3.23.0"],
        ),
        (  # Wolfi lists flaws under both names
            "pkg:apk/wolfi/libgcc@16.2.0-r1?arch=x86_64&distro=wolfi-20230201&upstream=gcc",
            ["pkg:apk/wolfi/gcc@16.2.0-r1?distro=wolfi-20230201", "pkg:apk/wolfi/libgcc@16.2.0-r1?distro=wolfi-20230201"],
        ),
        ("pkg:deb/debian/openssl@3.0.17?distro=debian-12.15", ["pkg:deb/debian/openssl@3.0.17?distro=debian-12"]),
        ("pkg:golang/stdlib@go1.26.7", ["pkg:golang/stdlib@1.26.7"]),
        ("pkg:golang/stdlib@1.26.7", ["pkg:golang/stdlib@1.26.7"]),
        ("pkg:golang/example.com/stdlib@v1.0.0", ["pkg:golang/example.com/stdlib@v1.0.0"]),
        ("pkg:generic/python@3.13.18", ["pkg:bitnami/python@3.13.18"]),
        ("pkg:npm/%40babel/core@7.29.7", ["pkg:npm/%40babel/core@7.29.7"]),
        ("pkg:pypi/Jinja2@3.1.6", ["pkg:pypi/jinja2@3.1.6"]),
        ("pkg:generic/erlang@27.3.4.6", []),
        ("pkg:github/actions/checkout@v4", []),
    ],
)
def test_the_scanner_is_asked_with_the_names_osv_knows(installed: str, expected: list[str]) -> None:
    assert asked(installed) == expected


def test_packages_of_one_source_are_asked_once_and_remembered() -> None:
    tail = "@3.0.17-1~deb12u2?arch=amd64&distro=debian-12.15&upstream=openssl"
    purls = [f"pkg:deb/debian/{name}{tail}" for name in ("libssl3", "libcrypto3-udeb")]
    _, index = scan.prepare(bom(*purls))
    assert [p["purls"] for p in index["packages"]] == [sorted(purls)]


def test_the_copy_gives_the_version_decoded() -> None:
    """osv-scanner takes the version from the component: 1%3A1.2 would be compared as it stands."""
    copied, _ = scan.prepare(bom("pkg:deb/debian/zlib1g@1%3A1.2.13.dfsg-1?distro=debian-12.15&upstream=zlib"))
    zlib = next(c for c in copied["components"] if c["name"] == "zlib")
    assert zlib["version"] == "1:1.2.13.dfsg-1"


def test_the_sbom_is_not_changed() -> None:
    original = load("systems_sbom.cdx.json")
    before = copy.deepcopy(original)
    scan.prepare(original)
    assert original == before


def test_what_is_not_scanned_is_said() -> None:
    _, index = scan.prepare(load("systems_sbom.cdx.json"))
    assert index["unknown"] == {"generic/erlang": 1}
    assert index["unnamed"] == 1  # launcher.exe; the system itself and a file are no packages
    text = scan.summary_markdown("example", index, [])
    assert "generic/erlang (1)" in text and "1 component(s)" in text


def test_components_inside_components_are_scanned() -> None:
    nested = {"bomFormat": "CycloneDX", "components": [{"type": "library", "name": "outer", "components": [
        {"type": "library", "name": "inner", "purl": "pkg:npm/inner@1.0.0"}]}]}
    _, index = scan.prepare(nested)
    assert [p["key"][2] for p in index["packages"]] == ["inner"]


# finish: proof that OSV answered


def test_every_system_and_ecosystem_gets_a_marker() -> None:
    copied, index = scan.prepare(load("systems_sbom.cdx.json"))
    assert [m["label"] for m in index["markers"]] == [
        "alpine-3.23.0", "bitnami", "debian-12", "golang", "pypi", "ubuntu-24.04", "wolfi-20230201",
    ]
    sent = {c["purl"] for c in copied["components"]}
    assert "pkg:deb/debian/openssl@0?distro=debian-12" in sent
    assert "pkg:apk/alpine/openssl@0-r0?distro=alpine-3.23.0" in sent


def test_the_markers_are_not_in_the_results() -> None:
    _, index = scan.prepare(load("systems_sbom.cdx.json"))
    results, silent = scan.finish(load("osv_systems.json"), index)
    left = {(p["package"]["name"], p["package"]["version"]) for r in results["results"] for p in r["packages"]}
    assert silent == []
    assert left == {
        ("openssl", "3.0.13-0ubuntu3.5"), ("openssl", "3.0.17-1~deb12u2"), ("openssl", "3.5.4-r0"),
        ("openssl-4.0", "4.0.0-r0"), ("openssl-4.0-libcrypto", "4.0.0-r0"), ("pam", "1.5.2-6+deb12u1"),
        ("python", "3.13.10"), ("stdlib", "1.26.7"),
    }


@pytest.mark.parametrize("system", ["Debian:12", "Ubuntu:24.04:LTS", "Alpine:v3.23", "Wolfi", "PyPI", "Go", "Bitnami"])
def test_a_system_without_an_answer_is_named(system: str) -> None:
    raw = load("osv_systems.json")
    for result in raw["results"]:
        result["packages"] = [p for p in result["packages"] if p["package"]["ecosystem"] != system]
    _, index = scan.prepare(load("systems_sbom.cdx.json"))
    _, silent = scan.finish(raw, index)
    assert len(silent) == 1


def run(tmp_path: Path, sbom: dict, raw: dict | None) -> int:
    (tmp_path / "sbom.cdx.json").write_text(json.dumps(sbom), encoding="utf-8")
    code = scan.main(["prepare", "--input", str(tmp_path / "sbom.cdx.json"), "--output", str(tmp_path / "scan.cdx.json"),
                      "--index", str(tmp_path / "index.json")])
    assert code == 0
    args = ["finish", "--index", str(tmp_path / "index.json"), "--output", str(tmp_path / "osv.json"), "--summary-file", ""]
    if raw is not None:
        (tmp_path / "raw.json").write_text(json.dumps(raw), encoding="utf-8")
        args += ["--osv", str(tmp_path / "raw.json")]
    return scan.main(args)


def test_an_empty_answer_fails_the_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The scan this tool replaces: nothing found, because nothing was looked up."""
    assert run(tmp_path, load("systems_sbom.cdx.json"), {"results": []}) == 1
    assert "::error::OSV has no answer for debian-12" in capsys.readouterr().out


def test_a_marker_without_a_flaw_is_no_answer(tmp_path: Path) -> None:
    empty = {"results": [{"packages": [{"package": {"name": "jinja2", "version": "2.4.1", "purl": "pkg:pypi/jinja2@2.4.1"}}]}]}
    assert run(tmp_path, bom("pkg:pypi/jinja2@3.1.6"), empty) == 1


def test_an_unknown_system_fails_the_run(tmp_path: Path) -> None:
    assert run(tmp_path, bom("pkg:rpm/rocky/openssl-libs@3.0.7-1?distro=rocky-9.4"), {"results": []}) == 1


def test_nothing_to_scan_is_a_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(tmp_path, bom(type="application", name="launcher.exe"), None) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "says nothing about the deliverable" in out


def test_a_release_that_holds_the_markers_package_keeps_its_flaw() -> None:
    _, index = scan.prepare(bom("pkg:pypi/Jinja2@2.4.1"))
    results, silent = scan.finish(load("osv_systems.json"), index)
    names = [(p["package"]["name"], p["package"]["version"]) for r in results["results"] for p in r["packages"]]
    assert silent == [] and ("jinja2", "2.4.1") in names


def test_the_copy_needs_the_name_the_scanner_reads(tmp_path: Path) -> None:
    (tmp_path / "sbom.json").write_text(json.dumps(bom()), encoding="utf-8")
    assert scan.main(["prepare", "--input", str(tmp_path / "sbom.json"), "--output", str(tmp_path / "scan.json"),
                      "--index", str(tmp_path / "index.json")]) == 2


# vex_csaf: the flaws of a Linux system


@pytest.mark.parametrize(
    ("package", "cve", "fixed"),
    [
        ("pkg:deb/debian/openssl", "CVE-2025-15467", "3.0.18-1~deb12u2"),
        ("pkg:deb/ubuntu/openssl", "CVE-2025-15467", "3.0.13-0ubuntu3.7"),
        ("pkg:apk/alpine/openssl", "CVE-2025-15467", "3.5.5-r0"),
        ("pkg:apk/wolfi/openssl-4.0", "CVE-2026-107493", "4.0.4-r0"),
        ("pkg:deb/debian/pam", "CVE-2025-6020", "1.5.2-6+deb12u3"),
        ("pkg:deb/debian/pam", "CVE-2026-137898", None),
    ],
)
def test_a_known_flaw_is_found_per_system(package: str, cve: str, fixed: str | None) -> None:
    found = findings()[(package, cve)]
    assert found.high and found.fix_known
    assert found.fixed_in == ([] if fixed is None else [fixed])
    assert bool(vc.stops_release(found)) == (fixed is not None)  # a flaw without a fix does not stop


def test_the_advisory_without_a_score_does_not_hide_the_score() -> None:
    """Debian's DSA names the CVE too, has no score and comes first."""
    assert findings()[("pkg:deb/debian/openssl", "CVE-2025-15467")].score == 8.8


def test_a_statement_for_the_cve_covers_the_systems_own_id() -> None:
    for name in ("CVE-2025-6020", "DEBIAN-CVE-2025-6020"):
        found = findings([{"vulnerability": {"name": name}, "status": "affected",
                           "products": [{"@id": "pkg:deb/debian/pam@1.5.2-6%2Bdeb12u1"}]}])
        assert found[("pkg:deb/debian/pam", "CVE-2025-6020")].status == "affected"


def test_a_statement_for_the_installed_package_covers_its_source() -> None:
    part = {"@id": "pkg:deb/debian/libpam0g@1.5.2-6+deb12u1?arch=amd64"}  # a plus sign may stand as it is
    found = findings([{"vulnerability": {"name": "CVE-2025-6020"}, "status": "affected",
                       "products": [{"@id": "pkg:oci/example", "subcomponents": [part]}]}])
    assert found[("pkg:deb/debian/pam", "CVE-2025-6020")].status == "affected"


def test_a_statement_for_one_cve_of_an_advisory_does_not_cover_the_others() -> None:
    found = findings([{"vulnerability": {"name": "CVE-2025-15467", "aliases": ["UBUNTU-CVE-2025-15467"]},
                       "status": "not_affected", "justification": "component_not_present",
                       "products": [{"@id": "pkg:deb/ubuntu/openssl"}]}])
    assert found[("pkg:deb/ubuntu/openssl", "CVE-2025-15467")].addressed
    assert not found[("pkg:deb/ubuntu/openssl", "CVE-2025-68160")].addressed
    assert not found[("pkg:deb/debian/openssl", "CVE-2025-15467")].addressed


def test_the_vex_document_names_the_packages_the_sbom_has() -> None:
    doc = vc.build_openvex(list(findings().values()), product="p", version="1", subject_purl=SUBJECT, author="T",
                           id_base="https://example.invalid/vex", now=vc.datetime.now(vc.UTC))
    named = {sub["@id"] for s in doc["statements"] for sub in s["products"][0]["subcomponents"]}
    assert "pkg:deb/debian/libssl3@3.0.17-1~deb12u2" in named
    assert "pkg:deb/debian/libpam0g@1.5.2-6%2Bdeb12u1" in named
    assert not any(i.startswith("pkg:deb/debian/pam@") for i in named)


def test_the_summary_shows_the_fix_and_the_systems_rating() -> None:
    items = list(findings().values())
    text = vc.summary_markdown("example", items, vc.evaluate(items), dry_run=True)
    assert "| CVE-2026-137898 | pam 1.5.2-6+deb12u1 | 7.3 (high), rated unimportant by the system | - |" in text
    assert "| CVE-2025-6020 | pam 1.5.2-6+deb12u1 | 7.8 (high) | " in text
    assert "- CVE-2026-137898 (pam 1.5.2-6+deb12u1): under_investigation\n" in text.split("High, without a fix: ")[1]
    assert "- CVE-2025-6020 (pam 1.5.2-6+deb12u1): a fix exists: 1.5.2-6+deb12u3" in text.split("reported only")[1]


def test_the_note_of_an_open_flaw_takes_debians_rating_from_the_scan() -> None:
    doc = vc.build_openvex(list(findings().values()), product="p", version="1", subject_purl=SUBJECT, author="T",
                           id_base="https://example.invalid/vex", now=vc.datetime.now(vc.UTC))
    notes = {(s["vulnerability"]["name"], s["products"][0]["subcomponents"][0]["@id"].split("/")[1]): s["status_notes"]
             for s in doc["statements"]}
    own = "Our own assessment is open."
    assert notes[("CVE-2026-137898", "debian")] == f"Debian rates this flaw as unimportant and has no fix for Debian 12. {own}"
    assert notes[("CVE-2025-6020", "debian")] == own  # it has a fix
    assert notes[("CVE-2026-107493", "wolfi")] == own  # not Debian

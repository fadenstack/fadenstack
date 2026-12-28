"""Tests for vex_csaf.py."""

import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vex_csaf as vc  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
SUBJECT = "pkg:generic/p/p-1.0.0.whl@1.0.0"
NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=UTC)


def findings(vex: str = "openvex_repo.json") -> list[vc.Finding]:
    items = vc.parse_osv(json.loads((FIXTURES / "osv_findings.json").read_text(encoding="utf-8")))
    vc.match(items, vc.load_statements(FIXTURES / vex), SUBJECT)
    return items


def by_id(items: list[vc.Finding], ident: str) -> vc.Finding:
    return next(f for f in items if ident in f.ids)


def test_findings_are_grouped_by_alias() -> None:
    items = findings()
    assert len(items) == 3
    assert by_id(items, "GHSA-8r7q-cvjq-x353").primary == "CVE-2014-1402"
    assert by_id(items, "CVE-2014-1402").high


def test_addressed_by_alias_not_affected() -> None:
    f = by_id(findings(), "PYSEC-2014-8")  # statement names the CVE, finding came as PYSEC/GHSA
    assert f.status == "not_affected" and f.addressed


def test_ghsa_statement_matches_cve_finding() -> None:
    f = by_id(findings(), "CVE-2023-25577")
    assert f.status == "affected"


def test_unaddressed_becomes_under_investigation() -> None:
    f = by_id(findings(), "CVE-2014-0012")
    assert f.status == "under_investigation" and not f.addressed and not f.high


def test_statement_for_another_product_does_not_match() -> None:
    items = vc.parse_osv(json.loads((FIXTURES / "osv_findings.json").read_text(encoding="utf-8")))
    stmts = [{"vulnerability": {"name": "CVE-2014-1402"}, "products": [{"@id": "pkg:pypi/other"}], "status": "not_affected"}]
    vc.match(items, stmts, SUBJECT)
    assert by_id(items, "CVE-2014-1402").status == "under_investigation"


def test_openvex_document_shape() -> None:
    items = findings()
    doc = vc.build_openvex(items, product="p", version="1.0.0", subject_purl=SUBJECT, author="Test", id_base="https://example.invalid/vex", now=NOW)
    assert doc["@context"] == "https://openvex.dev/ns/v0.2.0"
    assert doc["author"] == "Test" and doc["version"] == 1
    assert len(doc["statements"]) == 3
    statuses = {s["vulnerability"]["name"]: s["status"] for s in doc["statements"]}
    assert statuses == {"CVE-2014-1402": "not_affected", "CVE-2014-0012": "under_investigation", "CVE-2023-25577": "affected"}
    first = next(s for s in doc["statements"] if s["vulnerability"]["name"] == "CVE-2014-1402")
    assert first["justification"] == "vulnerable_code_not_in_execute_path"
    assert first["products"][0]["@id"] == SUBJECT
    assert "GHSA-8r7q-cvjq-x353" in first["vulnerability"]["aliases"]


def test_csaf_only_for_affected(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = vc.main([
        "--osv", str(FIXTURES / "osv_findings.json"), "--vex", str(FIXTURES / "openvex_repo.json"),
        "--out-dir", str(out), "--product", "p", "--version", "1.0.0", "--subject-purl", SUBJECT,
        "--author", "Test", "--author-url", "https://example.invalid", "--summary-file", "",
    ])
    # One high finding is not_affected and the other has no fix; CVE-2014-0012 (6.9) has a fix and no statement.
    assert code == 1
    names = sorted(p.name for p in out.iterdir())
    assert names == ["p-1.0.0.openvex.json", "p-1_0_0-cve-2023-25577.csaf.json"]
    csaf = json.loads((out / names[1]).read_text(encoding="utf-8"))
    assert csaf["document"]["category"] == "csaf_vex" and csaf["document"]["csaf_version"] == "2.0"
    vuln = csaf["vulnerabilities"][0]
    assert vuln["cve"] == "CVE-2023-25577"
    assert vuln["product_status"]["known_affected"] == ["CSAFPID-0001"]
    assert vuln["remediations"][0]["details"].startswith("Upgrade werkzeug")


def run(vex: str, tmp_path: Path, *extra: str) -> int:
    return vc.main([
        "--osv", str(FIXTURES / "osv_findings.json"), "--vex", str(FIXTURES / vex), "--out-dir", str(tmp_path / "o"),
        "--product", "p", "--version", "1.0.0", "--subject-purl", SUBJECT, "--author", "Test",
        "--author-url", "https://example.invalid", "--summary-file", "", *extra,
    ])


def test_fail_rule_fails_on_unaddressed_high(tmp_path: Path) -> None:
    assert run("openvex_empty.json", tmp_path) == 1


def test_fail_rule_is_off_in_a_dry_run(tmp_path: Path) -> None:
    assert run("openvex_empty.json", tmp_path, "--dry-run") == 0


def test_missing_vex_file_means_no_statements(tmp_path: Path) -> None:
    assert run("does-not-exist.json", tmp_path) == 1
    doc = json.loads(next((tmp_path / "o").glob("*.openvex.json")).read_text(encoding="utf-8"))
    assert {s["status"] for s in doc["statements"]} == {"under_investigation"}


# The fail rule (stops_release)

TAR = "pkg:npm/tar@7.5.22"
IMAGE = "pkg:oci/mcp@sha256:ab?repository_url=ghcr.io/fadenstack/mcp"


def finding(score: float | None = 7.5, fixed: tuple[str, ...] = ("7.5.23",), **more: object) -> vc.Finding:
    return vc.Finding(ids={"CVE-2026-1"}, primary="CVE-2026-1", package="tar", version="7.5.22", purl=TAR, score=score,
                      label="", fixed_in=list(fixed), **more)


def judged(f: vc.Finding, *statements: dict, subject: str = IMAGE) -> vc.Finding:
    vc.match([f], [{"vulnerability": {"name": "CVE-2026-1"}, **s} for s in statements], subject)
    return f


def said(status: str, part: str = TAR, product: str = "pkg:oci/mcp?repository_url=ghcr.io/fadenstack/mcp", **more: str) -> dict:
    return {"status": status, "products": [{"@id": product, "subcomponents": [{"@id": part}]}], **more}


WHY = {"impact_statement": "Not reached."}


def test_a_fix_that_is_missing_stops_the_release() -> None:
    assert vc.stops_release(finding()) == "a fix exists: 7.5.23"
    for status in ("affected", "under_investigation"):
        assert vc.stops_release(judged(finding(), said(status))) == "a fix exists: 7.5.23"
    assert vc.stops_release(judged(finding(), said("not_affected", **WHY))) == ""
    assert vc.stops_release(judged(finding(), said("not_affected", justification="component_not_present"))) == ""


def test_a_flaw_without_a_severity_is_judged_as_a_high_one() -> None:
    assert vc.stops_release(finding(score=None))
    assert not vc.stops_release(finding(score=None, fixed=()))
    assert "OSV does not say" in vc.stops_release(finding(score=None, fixed=(), fix_known=False))


@pytest.mark.parametrize("score", [0.1, 3.1, 5.0, 6.9])
def test_a_fix_stops_the_release_whatever_the_severity(score: float) -> None:
    assert vc.stops_release(finding(score=score)) == "a fix exists: 7.5.23"
    assert vc.stops_release(judged(finding(score=score), said("affected"))) == "a fix exists: 7.5.23"
    assert vc.stops_release(judged(finding(score=score), said("not_affected", **WHY))) == ""
    assert vc.stops_release(finding(score=score, fixed=())) == ""


def test_a_flaw_without_a_fix_passes_and_is_named() -> None:
    for f in (finding(fixed=()), judged(finding(fixed=()), said("affected")), finding(score=None, fixed=())):
        assert vc.stops_release(f) == ""
        text = vc.summary_markdown("x", [f], vc.evaluate([f]), dry_run=False)
        assert f"- CVE-2026-1 (tar 7.5.22): {f.status}" in text and "No finding stops the release." in text


def test_no_word_about_versions_is_no_word_about_a_fix() -> None:
    assert "OSV does not say" in vc.stops_release(finding(fixed=(), fix_known=False))
    assert not vc.stops_release(finding(score=5.0, fixed=(), fix_known=False))


@pytest.mark.parametrize("f", [finding(), finding(fixed=()), finding(score=3.1, fixed=())])
def test_fixed_never_covers_what_the_scan_still_finds(f: vc.Finding) -> None:
    judged(f, said("fixed"))
    assert vc.stops_release(f) == "the statement says fixed, but the scan still finds it"
    assert f.status == "under_investigation"  # and it is not published as fixed
    judged(f, said("fixed", "pkg:npm/tar"))
    assert "says fixed" in vc.stops_release(f)


def test_fixed_in_another_version_is_no_word_about_this_one() -> None:
    f = judged(finding(score=3.1), said("fixed", "pkg:npm/tar@7.5.23"))
    assert f.refused == "" and not f.addressed and vc.stops_release(f) == "a fix exists: 7.5.23"


def test_not_affected_needs_a_reason() -> None:
    f = judged(finding(), said("not_affected"))
    assert f.refused == "the statement says not_affected without a reason" and vc.stops_release(f)


def test_a_statement_for_a_version_covers_that_version_only() -> None:
    assert not judged(finding(), said("not_affected", "pkg:npm/tar@7.5.21", **WHY)).addressed
    f = judged(finding(), said("not_affected", "pkg:npm/tar", timestamp="2026-11-02T10:00:00Z", **WHY))
    assert f.addressed and f.any_version
    text = vc.summary_markdown("x", [f], vc.evaluate([f]), dry_run=False)
    assert "not_affected (statement of 2026-11-02, names no version)" in text


def test_affected_needs_the_version() -> None:
    f = judged(finding(fixed=()), said("affected", "pkg:npm/tar"))
    assert f.refused == "the statement says affected without naming this version" and f.status == "under_investigation"


def test_the_newest_statement_counts_even_when_it_is_refused() -> None:
    old = said("not_affected", timestamp="2026-11-01T00:00:00Z", **WHY)
    assert not judged(finding(), old, said("affected", "pkg:npm/tar", timestamp="2026-12-01T00:00:00Z")).addressed
    assert judged(finding(), old, said("affected", "pkg:npm/tar", timestamp="2026-10-01T00:00:00Z")).addressed


def test_a_statement_about_one_image_does_not_cover_another() -> None:
    other = "pkg:oci/frontend@sha256:cd?repository_url=ghcr.io/fadenstack/frontend"
    assert not judged(finding(), said("not_affected", **WHY), subject=other).addressed
    mirror = "pkg:oci/mcp@sha256:ab?repository_url=registry.example/mcp"
    assert not judged(finding(), said("not_affected", **WHY), subject=mirror).addressed


def test_a_statement_about_one_platform_covers_only_that_platform() -> None:
    def image(arch: str) -> str:
        return f"pkg:oci/mcp@sha256:ab?arch={arch}&repository_url=ghcr.io/fadenstack/mcp"
    amd64 = "pkg:oci/mcp?arch=amd64&repository_url=ghcr.io/fadenstack/mcp"
    assert judged(finding(), said("not_affected", product=amd64, **WHY), subject=image("amd64")).addressed
    assert not judged(finding(), said("not_affected", product=amd64, **WHY), subject=image("arm64")).addressed
    # A statement that names no architecture is about every platform of the image, and about an image with one.
    assert judged(finding(), said("not_affected", **WHY), subject=image("arm64")).addressed
    assert judged(finding(), said("not_affected", **WHY), subject=IMAGE).addressed
    # One that names an architecture is not about an image whose package URL names none.
    assert not judged(finding(), said("not_affected", product=amd64, **WHY), subject=IMAGE).addressed


def test_a_product_names_each_of_its_files() -> None:
    wheel = "pkg:generic/fadenstack-cli/faden_cli-0.7.3-py3-none-any.whl@0.7.3"
    assert judged(finding(), said("not_affected", product="pkg:generic/fadenstack-cli", **WHY), subject=wheel).addressed
    assert not judged(finding(), said("not_affected", product="pkg:generic/fadenstack", **WHY), subject=wheel).addressed


@pytest.mark.parametrize(("purl", "parts"), [
    ("pkg:npm/%40babel/core@7.29.7", ("pkg:npm/@babel/core", "7.29.7", "")),
    ("pkg:npm/@babel/core", ("pkg:npm/@babel/core", "", "")),
    ("pkg:deb/debian/zlib1g@1%3A1.2.13.dfsg-1?arch=amd64", ("pkg:deb/debian/zlib1g", "1:1.2.13.dfsg-1", "")),
    (IMAGE, ("pkg:oci/mcp", "sha256:ab", "ghcr.io/fadenstack/mcp")),
])
def test_the_parts_of_a_package_url(purl: str, parts: tuple[str, str, str]) -> None:
    assert vc._purl_parts(purl) == parts


def record(name: str, ecosystem: str, *events: dict, kind: str = "SEMVER") -> dict:
    return {"affected": [{"package": {"name": name, "ecosystem": ecosystem}, "ranges": [{"type": kind, "events": list(events)}]}]}


@pytest.mark.parametrize(("records", "fixes", "known"), [
    ([record("tar", "npm", {"introduced": "0"}, {"fixed": "7.5.23"})], ["7.5.23"], True),
    ([record("tar", "npm", {"introduced": "0"}, {"last_affected": "7.5.22"})], ["after 7.5.22"], True),
    ([record("tar", "npm", {"introduced": "0"}, {"fixed": "0123456789abcdef"}, kind="GIT")], ["commit 0123456789ab"], True),
    ([record("tar", "npm", {"introduced": "0"})], [], True),
    ([record("tar", "npm", {"introduced": "0"}), record("node-tar", "npm", {"fixed": "9"})], [], True),
    ([record("Tar", "npm", {"introduced": "0"}, {"fixed": "8"})], ["8"], True),  # another spelling: better one too many
    ([{"affected": []}], [], False),
])
def test_where_a_fix_comes_from(records: list[dict], fixes: list[str], known: bool) -> None:
    assert vc._fixes(records, {"name": "tar", "ecosystem": "npm"}) == (fixes, "", known)


def test_the_date_of_the_document_counts_for_a_statement_without_one() -> None:
    assert {s["timestamp"] for s in vc.load_statements(FIXTURES / "openvex_repo.json")} == {"2026-02-01T00:00:00Z"}


def test_our_own_statements_cover_what_they_name() -> None:
    """Each statement in .vex/openvex.json is accepted for the version and the image it names.

    An under_investigation statement is accepted too: the release's document then carries its text.
    """
    for stmt in vc.load_statements(Path(__file__).parents[3] / ".vex" / "openvex.json"):
        for product in stmt["products"]:
            for part in product["subcomponents"]:
                f = vc.Finding(ids={stmt["vulnerability"]["name"]}, primary="x", package="x", version="x", purl=part["@id"],
                               score=9.8, label="", fixed_in=["9"])
                vc.match([f], [stmt], product["@id"].replace("?", "@sha256:ab?"))
                assert f.statement is stmt and not f.any_version, stmt["vulnerability"]["name"]


def test_label_alone_makes_a_finding_high() -> None:
    f = vc.Finding(ids={"X"}, primary="X", package="p", version="1", purl="", score=None, label="CRITICAL")
    assert f.high
    assert not vc.Finding(ids={"X"}, primary="X", package="p", version="1", purl="", score=6.9, label="MODERATE").high
    assert vc.Finding(ids={"X"}, primary="X", package="p", version="1", purl="", score=7.0, label="").high


def test_empty_osv_result(tmp_path: Path) -> None:
    osv = tmp_path / "osv.json"
    osv.write_text('{"results": []}', encoding="utf-8")
    code = vc.main([
        "--osv", str(osv), "--vex", str(tmp_path / "none.json"), "--out-dir", str(tmp_path / "o"), "--product", "p",
        "--version", "1", "--subject-purl", SUBJECT, "--author", "T", "--author-url", "https://example.invalid", "--summary-file", "",
    ])
    assert code == 0
    doc = json.loads((tmp_path / "o" / "p-1.openvex.json").read_text(encoding="utf-8"))
    assert doc["statements"] == []



# The owner's exception (load_exceptions, apply_exceptions)

LATER = ("8.0.1",)
PLAN = {"action_statement": "Move to tar 8 by the end date."}


def entry(**change: object) -> dict:
    return {"vulnerability": "CVE-2026-1", "package": TAR, "line": "7", "fixed_in": ["8.0.1"],
            "reason": "Only on the 8 line.", "decided": "2026-12-22", "until": "2027-01-14", **change}


def excepted(day: date, f: vc.Finding | None = None, *entries: dict, **change: object) -> vc.Finding:
    f = f or judged(finding(fixed=LATER), said("affected", **PLAN))
    vc.apply_exceptions([f], list(entries) or [entry(**change)], day)
    return f


def test_an_owner_exception_lets_an_affected_flaw_through_until_its_end() -> None:
    assert vc.stops_release(judged(finding(fixed=LATER), said("affected", **PLAN))) == "a fix exists: 8.0.1"
    assert vc.stops_release(excepted(date(2026, 12, 22))) == ""
    assert vc.stops_release(excepted(date(2027, 1, 14))) == ""
    assert vc.stops_release(excepted(date(2027, 1, 15))) == "a fix exists: 8.0.1; the owner's exception ended on 2027-01-14"


def test_an_owner_exception_needs_an_affected_statement_with_an_action() -> None:
    for f in (finding(fixed=LATER), judged(finding(fixed=LATER), said("under_investigation"))):
        assert vc.stops_release(excepted(date(2027, 1, 1), f)).endswith("needs a statement that says affected for this version")
    for bare in (said("affected"), said("affected", action_statement=" ")):
        f = excepted(date(2027, 1, 1), judged(finding(fixed=LATER), bare))
        assert vc.stops_release(f).endswith("needs an action_statement in the affected statement")
    fixed = excepted(date(2027, 1, 1), judged(finding(fixed=LATER), said("fixed")))
    assert vc.stops_release(fixed) == "the statement says fixed, but the scan still finds it"


def test_an_owner_exception_holds_only_for_the_fixes_osv_lists() -> None:
    f = excepted(date(2027, 1, 1), judged(finding(fixed=("7.5.23", "8.0.1")), said("affected", **PLAN)))
    assert vc.stops_release(f) == "a fix exists: 7.5.23, 8.0.1; the owner's exception does not name the fix 7.5.23"
    f = excepted(date(2027, 1, 1), fixed_in=["8.0.1", "9.0.0"])
    assert vc.stops_release(f).endswith("the owner's exception names fixes OSV does not list: 9.0.0")


def test_an_owner_exception_dated_in_the_future_or_older_than_the_newest_does_not_count() -> None:
    assert vc.stops_release(excepted(date(2026, 12, 21))).endswith("is dated 2026-12-22, after today")
    old = entry(decided="2026-12-01", until="2027-02-01")
    new = entry(decided="2026-12-22", until="2026-12-23")
    for order in ((old, new), (new, old)):
        f = excepted(date(2027, 1, 10), None, *order)
        assert f.exception == new and vc.stops_release(f).endswith("ended on 2026-12-23")
    long, short = entry(until="2027-03-01"), entry(until="2026-12-23")
    for order in ((long, short), (short, long)):
        f = excepted(date(2027, 1, 10), None, *order)
        assert f.exception == short and vc.stops_release(f).endswith("ended on 2026-12-23")


def test_an_owner_exception_for_a_high_or_unrated_flaw_runs_at_most_30_days(tmp_path: Path) -> None:
    for score in (7.5, None):
        month = excepted(date(2027, 1, 1), judged(finding(score=score, fixed=LATER), said("affected", **PLAN)),
                         entry(until="2027-01-21"))  # 30 days after 2026-12-22
        assert vc.stops_release(month) == ""
        longer = excepted(date(2027, 1, 1), judged(finding(score=score, fixed=LATER), said("affected", **PLAN)),
                          entry(until="2027-01-22"))
        assert vc.stops_release(longer).endswith("for a high, critical or unrated flaw runs at most 30 days")
    low = judged(finding(score=6.9, fixed=LATER), said("affected", **PLAN))
    assert vc.stops_release(excepted(date(2027, 1, 1), low, entry(until="2027-03-22"))) == ""
    python = entry(package="pkg:pypi/torch@2.9.1", line="2.9", fixed_in=["2.10.0"])
    assert vc.load_exceptions(_write(tmp_path / "python.json", {"exceptions": [python]})) == [python]


def test_an_owner_exception_covers_the_version_it_names_only() -> None:
    f = excepted(date(2027, 1, 1), package="pkg:npm/tar@7.5.21")
    assert f.exception is None and vc.stops_release(f) == "a fix exists: 8.0.1"
    f = excepted(date(2027, 1, 1), vulnerability="CVE-2026-2")
    assert f.exception is None and vc.stops_release(f) == "a fix exists: 8.0.1"


def test_the_summary_names_each_exception_with_its_end_as_plain_text() -> None:
    f = excepted(date(2027, 1, 1), reason="Only on 8 <!-- |x\ny")
    text = vc.summary_markdown("x", [f], vc.evaluate([f]), dry_run=False)
    assert "Let through by an owner's exception: 1. Each ends on its date:" in text
    assert "- CVE-2026-1 (tar 7.5.22): until 2027-01-14, decided 2026-12-22: Only on 8 &lt;!-- \\|x y" in text
    assert "No finding stops the release." in text


DROP = object()


@pytest.mark.parametrize(("change", "error"), [
    ({"reason": ""}, "reason must be text"),
    ({"reason": True}, "reason must be text"),
    ({"until": DROP}, "lacks until"),
    ({"package": "pkg:npm/tar"}, "must name the package's version"),
    ({"fixed_in": "8.0.1"}, "fixed_in must be a list"),
    ({"fixed_in": []}, "fixed_in must be a list"),
    ({"line": "7.5.22"}, "line must be the start of 7.5.22, shorter than it"),
    ({"line": "8"}, "line must be the start of 7.5.22"),
    ({"fixed_in": ["7.6.0", "8.0.1"]}, "7.6.0 is on our line 7; take that fix"),
    ({"line": "7.5", "fixed_in": ["7.6.0"]}, "the line of 7.5.22 is 7 [(]the major version; for 0.x the minor[)]"),
    ({"package": "pkg:npm/x@0.4.2", "line": "0", "fixed_in": ["0.5.0"]}, "the line of 0.4.2 is 0.4"),
    ({"fixed_in": ["after 7.5.22"]}, "fixed_in must be a list of versions"),
    ({"fixed_in": ["commit abcdef123456"]}, "fixed_in must be a list of versions"),
    ({"package": "pkg:golang/example.com/x@v7.5.22", "line": "v7", "fixed_in": ["7.5.23"]}, "7.5.23 is on our line v7"),
    ({"package": "pkg:golang/example.com/x@v7.5.22", "line": "7", "fixed_in": ["v7.5.23"]}, "v7.5.23 is on our line 7"),
    ({"until": "2026-12-21"}, "ends before it was decided"),
    ({"until": "2027-03-23"}, "runs longer than 90 days"),
    ({"until": "14.01.2027"}, "until must be a date as YYYY-MM-DD"),
    ({"decided": "20261222"}, "decided must be a date as YYYY-MM-DD"),
    ({"until": "2027-W02-4"}, "until must be a date as YYYY-MM-DD"),
])
def test_an_exception_that_breaks_the_rules_is_an_error(tmp_path: Path, change: dict, error: str) -> None:
    item = {k: v for k, v in entry(**change).items() if v is not DROP}
    path = tmp_path / "exceptions.json"
    path.write_text(json.dumps({"exceptions": [item]}), encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        vc.load_exceptions(path)
    assert vc.load_exceptions(tmp_path / "none.json") == []
    assert vc.load_exceptions(path.with_name("x.json")) == []
    assert len(vc.load_exceptions(_write(tmp_path / "good.json", {"exceptions": [entry(until="2027-03-22")]}))) == 1


def _write(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("data", [[], {"exceptions": "abc"}, {"exceptions": ["x"]}, {}])
def test_an_exceptions_file_of_another_shape_is_an_error(tmp_path: Path, data: object) -> None:
    path = _write(tmp_path / "exceptions.json", data)
    with pytest.raises(ValueError):
        vc.load_exceptions(path)
    assert run("openvex_repo.json", tmp_path, "--exceptions", str(path)) == 2
    assert run("openvex_repo.json", tmp_path, "--exceptions", str(path), "--dry-run") == 2


def at(moment: datetime) -> type[datetime]:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            assert tz is UTC, "the run's day is taken in UTC"
            return moment
    return Frozen


def test_main_lets_an_excepted_finding_through_until_the_end_of_its_day_in_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jinja = next(f for f in vc.parse_osv(json.loads((FIXTURES / "osv_findings.json").read_text(encoding="utf-8")))
                 if "CVE-2014-0012" in f.ids)
    assert jinja.fixed_in and not any(v.startswith("2.4.") for v in jinja.fixed_in)
    vex = json.loads((FIXTURES / "openvex_repo.json").read_text(encoding="utf-8"))
    vex["statements"].append({
        "vulnerability": {"name": "CVE-2014-0012"}, "timestamp": "2026-12-22T00:00:00Z", "status": "affected",
        "products": [{"@id": "pkg:pypi/jinja2@2.4.1"}], "action_statement": "Move to jinja2 2.7.3.",
    })
    _write(tmp_path / "vex.json", vex)
    exceptions = _write(tmp_path / "exceptions.json", {"exceptions": [{
        "vulnerability": "CVE-2014-0012", "package": "pkg:pypi/jinja2@2.4.1", "line": "2.4",
        "fixed_in": jinja.fixed_in, "reason": "Test.", "decided": "2026-12-22", "until": "2027-01-14",
    }]})
    args = ["--osv", str(FIXTURES / "osv_findings.json"), "--vex", str(tmp_path / "vex.json"), "--exceptions", str(exceptions),
            "--out-dir", str(tmp_path / "o"), "--product", "p", "--version", "1.0.0", "--subject-purl", SUBJECT,
            "--author", "Test", "--author-url", "https://example.invalid", "--summary-file", ""]
    monkeypatch.setattr(vc, "datetime", at(datetime(2026, 12, 21, 23, 59, tzinfo=UTC)))
    assert vc.main(args) == 1  # the day before it was decided
    monkeypatch.setattr(vc, "datetime", at(datetime(2027, 1, 14, 23, 59, tzinfo=UTC)))
    assert vc.main(args) == 0
    doc = json.loads((tmp_path / "o" / "p-1.0.0.openvex.json").read_text(encoding="utf-8"))
    stmt = next(s for s in doc["statements"] if s["vulnerability"]["name"] == "CVE-2014-0012")
    assert stmt["status"] == "affected" and "until 2027-01-14" in stmt["status_notes"]
    csaf = json.loads((tmp_path / "o" / "p-1_0_0-cve-2014-0012.csaf.json").read_text(encoding="utf-8"))
    vuln = csaf["vulnerabilities"][0]
    assert any(n.get("title") == "Owner's exception" for n in vuln["notes"])
    assert vuln["remediations"][0]["category"] == "none_available"
    assert "Upstream versions with a fix:" in vuln["remediations"][0]["details"]
    monkeypatch.setattr(vc, "datetime", at(datetime(2027, 1, 15, 0, 1, tzinfo=UTC)))
    assert vc.main(args) == 1

"""Fixture-based checks of the Mac runtime release commands."""

import hashlib
import importlib.util
import atexit
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import unquote

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
PURL = "pkg:pypi/example@1.2"
MAC_PRODUCT = "pkg:oci/mac-runtime-arm64?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
DIGEST = "sha256:" + "ab" * 32
PRODUCT = f"pkg:oci/mac-runtime-arm64@{DIGEST}?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
OTHER_DIGEST_PRODUCT = "pkg:oci/mac-runtime-arm64@sha256:" + "cd" * 32 + "?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
OTHER_PRODUCT = "pkg:oci/frontend?repository_url=ghcr.io/fadenstack/frontend"


# git reads neither the user's nor the system's configuration in these tests.
def _git_env() -> dict[str, str]:
    return {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def _run(*args: object) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(MAC / "supply_chain.py"), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
        env=_git_env(),
    )


def _run_without_pin(tool: str, *args: object) -> subprocess.CompletedProcess:
    run_without_pin = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("supply_chain", sys.argv.pop(1))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
setattr(module, sys.argv.pop(1), "")
raise SystemExit(module.main())
"""
    constant = tool.upper().replace("-", "_") + "_VERSION"
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", run_without_pin, str(MAC / "supply_chain.py"),
         constant, *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
    )


def _write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _finding(severity: str) -> dict:
    return {
        "package": {"name": "example", "version": "1.2", "purl": PURL},
        "vulnerabilities": [{
            "id": "GHSA-xxxx-xxxx-xxxx", "database_specific": {"severity": severity},
        }],
        "groups": [{"ids": ["GHSA-xxxx-xxxx-xxxx"]}],
    }


def _digests(tmp_path: Path, digest: str = DIGEST) -> Path:
    return _write_json(tmp_path / "digests.json", {"manifest_digest": digest})


def _gate(
    tmp_path: Path, finding: dict, statement: dict | None = None, *, known: list[dict] | None = None,
) -> subprocess.CompletedProcess:
    vex = tmp_path / "vex"
    vex.mkdir()
    if statement is not None:
        _write_json(vex / "openvex.json", {
            "@context": "https://openvex.dev/ns/v0.2.0",
            "@id": "https://example.com/vex",
            "author": "Example",
            "timestamp": "2026-01-01T00:00:00Z",
            "version": 1,
            "statements": [statement],
        })
    report = _write_json(tmp_path / "scan.json", {"results": [{"packages": [finding]}]})
    extra = []
    if known is not None:
        extra = ["--known", _write_json(tmp_path / "known.json", known)]
    return _run("gate", report, "--vex", vex, "--digests", _digests(tmp_path), *extra)


@pytest.mark.parametrize(
    ("severity", "exit_code"),
    [
        ("High", 1), ("high", 1), ("Critical", 1), ("CRITICAL", 1),
        ("Unknown", 1), ("Unexpected", 1), ("", 1),
        ("Negligible", 0), ("LOW", 0), ("Medium", 0),
    ],
)
def test_osv_uncovered_finding_is_listed(tmp_path: Path, severity: str, exit_code: int) -> None:
    result = _gate(tmp_path, _finding(severity))

    assert result.returncode == exit_code
    assert result.stdout.splitlines() == [f"GHSA-xxxx-xxxx-xxxx {severity} example 1.2 not covered (osv-scanner)"]


def test_osv_uncovered_finding_without_severity_is_listed(tmp_path: Path) -> None:
    finding = _finding("Unknown")
    del finding["vulnerabilities"][0]["database_specific"]

    result = _gate(tmp_path, finding)

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["GHSA-xxxx-xxxx-xxxx Unknown example 1.2 not covered (osv-scanner)"]


@pytest.mark.parametrize(
    ("severity", "covered"),
    [("High", False), ("Unknown", False), ("High", True), ("Unknown", True)],
)
def test_osv_gate_checks_records_outside_groups(tmp_path: Path, severity: str, covered: bool) -> None:
    finding = _finding("Low")
    ungrouped = {"id": "OSV-EXAMPLE-1", "aliases": ["CVE-2026-1000"]}
    if severity == "High":
        ungrouped["database_specific"] = {"severity": "High"}
    finding["vulnerabilities"].append(ungrouped)
    statement = {
        "vulnerability": {"name": "CVE-2026-1000"},
        "products": [{"@id": PRODUCT, "subcomponents": [{"@id": PURL}]}],
        "status": "fixed",
    }

    result = _gate(tmp_path, finding, statement if covered else None)

    assert result.returncode == (0 if covered else 1)
    coverage = "covered" if covered else "not covered"
    assert result.stdout.splitlines() == [
        "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered (osv-scanner)",
        f"OSV-EXAMPLE-1 {severity} example 1.2 {coverage} (osv-scanner)",
    ]


@pytest.mark.parametrize(
    ("product", "status", "subcomponent", "exit_code", "coverage"),
    [
        (PRODUCT, "not_affected", PURL, 0, "covered"),
        (PRODUCT, "fixed", None, 0, "covered"),
        (OTHER_PRODUCT, "not_affected", PURL, 1, "not covered"),
        (PRODUCT, "affected", PURL, 1, "not covered"),
        (PRODUCT, "under_investigation", PURL, 1, "not covered"),
        (PRODUCT, "not_affected", "pkg:pypi/other@1.2", 1, "not covered"),
        (MAC_PRODUCT, "not_affected", PURL, 1, "not covered"),
        (OTHER_DIGEST_PRODUCT, "not_affected", PURL, 1, "not covered"),
    ],
)
def test_osv_vex_covers_only_applicable_findings(
    tmp_path: Path, product: str, status: str, subcomponent: str | None, exit_code: int, coverage: str,
) -> None:
    target = {"@id": product}
    if subcomponent is not None:
        target["subcomponents"] = [{"@id": subcomponent}]
    statement = {
        "vulnerability": {"name": "GHSA-xxxx-xxxx-xxxx"},
        "products": [target],
        "status": status,
    }
    if status == "not_affected":
        statement["justification"] = "component_not_present"
    if status == "affected":
        statement["action_statement"] = "Update the affected package."

    result = _gate(tmp_path, _finding("High"), statement)

    assert result.returncode == exit_code
    assert result.stdout.splitlines() == [f"GHSA-xxxx-xxxx-xxxx High example 1.2 {coverage} (osv-scanner)"]


@pytest.mark.parametrize(
    ("name", "aliases", "exit_code", "coverage"),
    [
        ("CVE-2026-1000", [], 0, "covered"),
        ("CVE-2026-1001", ["CVE-2026-1000"], 0, "covered"),
        ("CVE-2026-1001", ["GHSA-xxxx-xxxx-xxxx"], 0, "covered"),
        ("CVE-2026-1001", ["CVE-2026-1002"], 1, "not covered"),
    ],
)
def test_osv_vex_matches_related_ids_and_aliases(
    tmp_path: Path, name: str, aliases: list[str], exit_code: int, coverage: str,
) -> None:
    finding = _finding("Critical")
    finding["vulnerabilities"].append({"id": "CVE-2026-1000"})
    finding["groups"][0]["ids"].append("CVE-2026-1000")
    statement = {
        "vulnerability": {"name": name, "aliases": aliases},
        "products": [{"@id": PRODUCT}],
        "status": "fixed",
    }

    result = _gate(tmp_path, finding, statement)

    assert result.returncode == exit_code
    assert result.stdout.splitlines() == [f"GHSA-xxxx-xxxx-xxxx Critical example 1.2 {coverage} (osv-scanner)"]


def test_check_sbom_lists_missing_lock_package(tmp_path: Path) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text("example==1.2\nother==2.0\n", encoding="utf-8")
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [{"name": "example", "version": "1.2", "purl": PURL}],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["Missing: other==2.0"]


def test_check_sbom_skips_file_components_without_version(tmp_path: Path) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text("example==1.2\n", encoding="utf-8")
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [
            {"name": "example", "version": "1.2", "purl": PURL},
            {"type": "file", "name": "/licenses/proofs/example-1.2/Cargo.lock"},
        ],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("component", [
    {"type": "library", "name": "unversioned", "purl": "pkg:pypi/unversioned"},
    {"type": "library", "name": "unversioned"},
    {"type": "file", "name": "/bin/tool", "purl": "pkg:generic/tool"},
])
def test_check_sbom_fails_on_other_components_without_version(tmp_path: Path, component: dict) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text("example==1.2\n", encoding="utf-8")
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [{"name": "example", "version": "1.2", "purl": PURL}, component],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 1
    assert result.stdout.splitlines() == [f"No version: {component['name']}"]


def test_check_sbom_compares_names_per_pep_503(tmp_path: Path) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text("Example._-Package==1.2\n", encoding="utf-8")
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [{"name": "example-package", "version": "1.2", "purl": "pkg:pypi/example-package@1.2"}],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    ("lock_text", "line_number"),
    [
        pytest.param("# Lock\nname>=2\n", 2, id="range"),
        pytest.param("# Lock\nname @ https://example.com/name.whl\n", 2, id="direct-url"),
        pytest.param("# Lock\n-r file\n", 2, id="include"),
        pytest.param('# Lock\nname==2 ; python_version<"3"\n', 2, id="marker"),
        pytest.param("# Lock\nname[x]==2\n", 2, id="extras"),
        pytest.param("name==2\n-r file\n", 2, id="invalid-line-after-pin"),
        pytest.param("", 1, id="empty"),
        pytest.param("# Lock\n", 1, id="comment-only"),
    ],
)
def test_check_sbom_rejects_invalid_locks(
    tmp_path: Path, lock_text: str, line_number: int,
) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text(lock_text, encoding="utf-8")
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [{"name": "name", "version": "2", "purl": "pkg:pypi/name@2"}],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 1
    assert f"requirements-lock.txt:{line_number}:" in result.stdout


def test_check_sbom_accepts_hash_continued_pins(tmp_path: Path) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text(
        "# Package pins with hashes\n"
        "\n"
        "example==1.2 \\\n"
        "    --hash=sha256:180885b6d7b05a19dc2dd6f722c5ce930f615e81e9e5f79d3ca910ddb9e6859e \\\n"
        "    --hash=sha256:43c446b9affb145220946a63fe32e14e968fcfca645d25b5f1f3fdbc375657ae\n",
        encoding="utf-8",
    )
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [{"name": "example", "version": "1.2", "purl": PURL}],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("include_wheel", [False, True], ids=["missing", "present"])
def test_check_sbom_checks_mirrored_wheel(tmp_path: Path, include_wheel: bool) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text(
        "example==1.2\n"
        "mlx-lm @ file://@WHEELS@/mlx_lm-0.32.3.dev12+g4cfc64784-py3-none-any.whl \\\n"
        "    --hash=sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n",
        encoding="utf-8",
    )
    components = [{"name": "example", "version": "1.2", "purl": PURL}]
    if include_wheel:
        components.append({
            "name": "mlx-lm",
            "version": "0.32.3.dev12+g4cfc64784",
            "purl": "pkg:pypi/mlx-lm@0.32.3.dev12%2Bg4cfc64784",
        })
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": components,
    })

    result = _run("check-sbom", sbom, lock)

    if include_wheel:
        assert result.returncode == 0, result.stdout
        assert result.stdout == ""
    else:
        assert result.returncode == 1
        assert result.stdout.splitlines() == ["Missing: mlx-lm==0.32.3.dev12+g4cfc64784"]


def test_check_sbom_rejects_mirrored_wheel_with_different_package_name(tmp_path: Path) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text(
        "# Mirrored wheels\n"
        "example @ file://@WHEELS@/other-1.2-py3-none-any.whl\n",
        encoding="utf-8",
    )
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [{"name": "example", "version": "1.2", "purl": PURL}],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 1
    assert result.stdout.startswith("requirements-lock.txt:2:")


def test_check_sbom_checks_every_package_in_the_runtime_lock(tmp_path: Path) -> None:
    lock = MAC / "requirements-lock.txt"
    # Read the literal PyPI pins from the lock. The mirrored versions are recorded
    # separately so the expectation does not use the CLI's wheel filename parser.
    lock_lines = lock.read_text(encoding="utf-8").splitlines()
    pypi_pins = [line.split()[0] for line in lock_lines if "==" in line and not line.lstrip().startswith("#")]
    mirrored_pins = [
        "mlx-lm==0.32.3.dev12+g4cfc64784",
        "torch==2.16.0.dev20261130",
        "torchaudio==2.11.0.dev20261130",
        "torchvision==0.30.0.dev20261130",
        "vllm==0.35.0+cpu",
        "vllm-metal==0.35.0",
    ]
    pins = sorted(pypi_pins + mirrored_pins)
    document = {"bomFormat": "CycloneDX", "specVersion": "1.6", "components": []}
    sbom = _write_json(tmp_path / "empty.json", document)

    missing = _run("check-sbom", sbom, lock)

    assert missing.returncode == 1
    assert sorted(missing.stdout.splitlines()) == [f"Missing: {pin}" for pin in pins]

    document["components"] = [
        {"name": name, "version": version} for name, version in (pin.split("==") for pin in pins)
    ]
    sbom = _write_json(tmp_path / "complete.json", document)

    complete = _run("check-sbom", sbom, lock)

    assert complete.returncode == 0, complete.stdout
    assert complete.stdout == ""


@pytest.mark.parametrize(("format_name", "version"), [("SPDX", "1.6"), ("CycloneDX", "1.5")])
def test_check_sbom_requires_cyclonedx_1_6(tmp_path: Path, format_name: str, version: str) -> None:
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text("example==1.2\n", encoding="utf-8")
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": format_name,
        "specVersion": version,
        "components": [{"name": "example", "version": "1.2", "purl": PURL}],
    })

    result = _run("check-sbom", sbom, lock)

    assert result.returncode == 1
    assert "Expected CycloneDX 1.6" in result.stdout


@pytest.mark.parametrize(("command", "tool"), [("sbom", "syft"), ("osv-scan", "osv-scanner")])
def test_syft_and_osv_scanner_refuse_empty_pin(tmp_path: Path, command: str, tool: str) -> None:
    executable = tmp_path / tool
    executable.write_text('#!/bin/sh\n: > "$0.called"\n', encoding="utf-8")
    executable.chmod(0o755)
    output = _write_json(tmp_path / "result.json", {})

    result = _run_without_pin(tool, command, tmp_path / "input", output, f"--{tool}", executable)

    assert result.returncode == 1
    assert tool.upper().replace("-", "_") + "_VERSION is empty" in result.stderr
    assert not executable.with_suffix(".called").exists()
    assert not output.exists()


def test_osv_scan_removes_previous_output_when_tool_is_missing(tmp_path: Path) -> None:
    output = _write_json(tmp_path / "report.json", {"results": []})
    executable = tmp_path / "missing-osv-scanner"

    result = _run("osv-scan", tmp_path / "sbom.cdx.json", output, "--osv-scanner", executable)

    assert result.returncode != 0
    assert not output.exists()


@pytest.mark.parametrize(("command", "tool"), [("sbom", "syft"), ("osv-scan", "osv-scanner")])
@pytest.mark.parametrize("correct_version", [True, False])
def test_syft_and_osv_scanner_check_version_before_collecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, tool: str, correct_version: bool,
) -> None:
    source = tmp_path / "input path"
    output = _write_json(tmp_path / "result.json", {})
    if tool == "syft":
        source.mkdir()
        expected_args = f"scan dir:{source} -o cyclonedx-json@1.6"
        document = {"bomFormat": "CycloneDX", "specVersion": "1.6", "components": []}
        pin = "1.57.2"
        version_args = "version -o json"
        version_output = json.dumps({"version": pin if correct_version else "2.0.0"})
        output_redirect = ""
    else:
        _write_json(source, {"bomFormat": "CycloneDX", "specVersion": "1.6", "components": []})
        expected_args = f"scan source -L {source} --format json --output-file {output}"
        document = {"results": []}
        pin = "2.7.1"
        version_args = "--version"
        version_output = f"osv-scanner version: {pin if correct_version else '2.0.0'}"
        output_redirect = ' > "$8"'

    executable = tmp_path / tool
    executable.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  {shlex.quote(version_args)}) printf '%s\\n' {shlex.quote(version_output)} ;;\n"
        f"  {shlex.quote(expected_args)})\n"
        '    : > "$0.called"\n'
        f"    printf '%s\\n' {shlex.quote(json.dumps(document))}{output_redirect} ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    args = [command, str(source), str(output)]
    if not correct_version:
        args += [f"--{tool}", str(executable)]
    result = _run(*args)

    if correct_version:
        assert result.returncode == 0, result.stderr
        assert executable.with_suffix(".called").exists()
        assert json.loads(output.read_text(encoding="utf-8")) == document
    else:
        assert result.returncode == 1
        assert f"Expected {tool} {pin}, found 2.0.0" in result.stderr
        assert not executable.with_suffix(".called").exists()
        assert not output.exists()


def test_gate_reads_all_reports_and_uses_cvss_thresholds(tmp_path: Path) -> None:
    vex = _write_json(tmp_path / "openvex.json", {"statements": []})
    results = []
    for version, score in (("1.2", 6.9), ("1.3", 7.0)):
        result = _write_json(tmp_path / f"report-{version}.json", {"results": [{"packages": [{
            "package": {"name": "example", "version": version, "purl": f"pkg:pypi/example@{version}"},
            "vulnerabilities": [{"id": "GHSA-xxxx-xxxx-xxxx"}],
            "groups": [{"ids": ["GHSA-xxxx-xxxx-xxxx"], "max_severity": score}],
        }]}]})
        results.append(result)

    result = _run("gate", *results, "--vex", vex, "--digests", _digests(tmp_path))

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "GHSA-xxxx-xxxx-xxxx Medium example 1.2 not covered (osv-scanner)",
        "GHSA-xxxx-xxxx-xxxx High example 1.3 not covered (osv-scanner)",
    ]


def test_osv_scanner_accepts_findings_exit_status(tmp_path: Path) -> None:
    executable = tmp_path / "osv-scanner"
    executable.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        '    printf "%s\\n" "osv-scanner version: 2.7.1" "osv-scalibr version: 0.4.0"\n'
        '    exit 0\n'
        'fi\n'
        'test "$1 $2 $3 $5 $6 $7" = "scan source -L --format json --output-file" || exit 2\n'
        'printf "%s\\n" \'{"results": []}\' > "$8"\n'
        'exit 1\n',
        encoding="utf-8",
    )
    executable.chmod(0o755)
    output = tmp_path / "raw.json"

    result = _run("osv-scan", tmp_path / "input.cdx.json", output, "--osv-scanner", executable)

    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text(encoding="utf-8")) == {"results": []}


@pytest.mark.parametrize("record_alias", [False, True])
def test_osv_gate_matches_aliases_and_the_original_sbom_purl(tmp_path: Path, record_alias: bool) -> None:
    finding = _finding("HIGH")
    finding["package"]["purl"] = "pkg:bitnami/example@1.2"
    finding["package"]["sbom_purls"] = [PURL]
    alias = ["CVE-2026-1000"]
    if record_alias:
        finding["vulnerabilities"][0]["aliases"] = alias
    else:
        finding["groups"][0]["aliases"] = alias
    statement = {
        "vulnerability": {"name": "CVE-2026-1000"},
        "products": [{"@id": PRODUCT, "subcomponents": [{"@id": PURL}]}],
        "status": "fixed",
    }

    result = _gate(tmp_path, finding, statement)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["GHSA-xxxx-xxxx-xxxx HIGH example 1.2 covered (osv-scanner)"]


@pytest.mark.parametrize(("exit_code", "writes_output"), [(2, True), (1, False), (0, False)])
def test_osv_scanner_does_not_keep_failed_output(tmp_path: Path, exit_code: int, writes_output: bool) -> None:
    executable = tmp_path / "osv-scanner"
    script = '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "osv-scanner version: 2.7.1"; exit 0; fi\n'
    if writes_output:
        script += 'printf "%s" "partial output" > "$8"\n'
    executable.write_text(script + f"exit {exit_code}\n", encoding="utf-8")
    executable.chmod(0o755)
    output = _write_json(tmp_path / "result.json", {"results": []})

    result = _run("osv-scan", tmp_path / "sbom.cdx.json", output, "--osv-scanner", executable)

    assert result.returncode == (exit_code or 1)
    assert not output.exists()


def test_gate_refuses_to_run_without_digests(tmp_path: Path) -> None:
    vex = _write_json(tmp_path / "openvex.json", {"statements": []})
    report = _write_json(tmp_path / "scan.json", {"results": []})

    result = _run("gate", report, "--vex", vex)

    assert result.returncode != 0
    assert "--digests" in result.stderr


@pytest.mark.parametrize("digest", ["sha256:abc", "sha256:" + "AB" * 32, "sha512:" + "ab" * 32, "ab" * 32, ""])
def test_gate_refuses_a_malformed_digest(tmp_path: Path, digest: str) -> None:
    vex = _write_json(tmp_path / "openvex.json", {"statements": []})
    report = _write_json(tmp_path / "scan.json", {"results": []})

    result = _run("gate", report, "--vex", vex, "--digests", _digests(tmp_path, digest))

    assert result.returncode == 1
    assert "manifest_digest" in result.stderr


KNOWN = {
    "id": "CVE-2026-2000", "aliases": ["GHSA-known-2000"], "library": "libfoo", "version": "1.0",
    "purl": "pkg:generic/libfoo@1.0", "severity": "High", "source": "upstream advisory",
    "reason": "The OSV range ends at the previous release.",
    "fixed": None, "fixed_checked": {"date": "2026-12-17", "source": "upstream advisory page"},
}
RECHECK = "CVE-2026-2000 no fix known as of 2026-12-17 (upstream advisory page): re-check at the release build"


@pytest.mark.parametrize(
    ("severity", "exit_code"), [("High", 1), ("Critical", 1), ("Unknown", 1), ("Medium", 0), ("Low", 0)],
)
def test_gate_treats_a_known_issue_as_a_finding(tmp_path: Path, severity: str, exit_code: int) -> None:
    result = _gate(tmp_path, _finding("Low"), known=[{**KNOWN, "severity": severity}])

    assert result.returncode == exit_code
    assert result.stdout.splitlines() == [
        "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered (osv-scanner)",
        f"CVE-2026-2000 {severity} libfoo 1.0 not covered (known)",
        RECHECK,
    ]


@pytest.mark.parametrize("name", ["CVE-2026-2000", "GHSA-known-2000"])
def test_gate_covers_a_known_issue_by_id_or_alias_for_its_purl(tmp_path: Path, name: str) -> None:
    statement = {
        "vulnerability": {"name": name},
        "products": [{"@id": PRODUCT, "subcomponents": [{"@id": "pkg:generic/libfoo@1.0"}]}],
        "status": "not_affected",
        "justification": "vulnerable_code_not_present",
    }

    result = _gate(tmp_path, _finding("Low"), statement, known=[KNOWN])

    assert result.returncode == 0
    assert result.stdout.splitlines()[1:] == ["CVE-2026-2000 High libfoo 1.0 covered (known)", RECHECK]


def test_gate_does_not_cover_a_known_issue_for_another_purl(tmp_path: Path) -> None:
    statement = {
        "vulnerability": {"name": "CVE-2026-2000"},
        "products": [{"@id": PRODUCT, "subcomponents": [{"@id": "pkg:generic/libfoo@2.0"}]}],
        "status": "fixed",
    }

    result = _gate(tmp_path, _finding("Low"), statement, known=[KNOWN])

    assert result.returncode == 1
    assert result.stdout.splitlines()[1:] == ["CVE-2026-2000 High libfoo 1.0 not covered (known)", RECHECK]


def _fix_event(*events: dict, range_type: str = "ECOSYSTEM") -> list[dict]:
    return [{"package": {"name": "example", "ecosystem": "PyPI"}, "ranges": [{"type": range_type, "events": list(events)}]}]


def _finding_with_affected(severity: str, affected: list[dict] | None, *, second: dict | None = None) -> dict:
    finding = _finding(severity)
    if affected is not None:
        finding["vulnerabilities"][0]["affected"] = affected
    if second is not None:
        finding["vulnerabilities"].append(second)
        finding["groups"][0]["ids"].append(second["id"])
    return finding


INTRODUCED = {"introduced": "0"}


@pytest.mark.parametrize(
    ("label", "finding", "exit_code", "line"),
    [
        ("low with a fix", _finding_with_affected("Low", _fix_event(INTRODUCED, {"fixed": "1.3"})), 1,
         "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered, fix known (osv-scanner)"),
        ("negligible with a fix", _finding_with_affected("Negligible", _fix_event(INTRODUCED, {"fixed": "1.3"})), 1,
         "GHSA-xxxx-xxxx-xxxx Negligible example 1.2 not covered, fix known (osv-scanner)"),
        ("low without a fix", _finding_with_affected("Low", _fix_event(INTRODUCED)), 0,
         "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered (osv-scanner)"),
        ("low without an affected list", _finding_with_affected("Low", None), 0,
         "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered (osv-scanner)"),
        ("medium with last_affected only", _finding_with_affected("Medium", _fix_event(INTRODUCED, {"last_affected": "1.2"})), 0,
         "GHSA-xxxx-xxxx-xxxx Medium example 1.2 not covered (osv-scanner)"),
        ("medium with a limit only", _finding_with_affected("Medium", _fix_event(INTRODUCED, {"limit": "2.0"})), 0,
         "GHSA-xxxx-xxxx-xxxx Medium example 1.2 not covered (osv-scanner)"),
        ("unknown without a fix", _finding_with_affected("Unknown", _fix_event(INTRODUCED)), 1,
         "GHSA-xxxx-xxxx-xxxx Unknown example 1.2 not covered (osv-scanner)"),
        ("a GIT range with a fixed commit",
         _finding_with_affected("Low", _fix_event(INTRODUCED, {"fixed": "a" * 40}, range_type="GIT")), 1,
         "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered, fix known (osv-scanner)"),
        ("a fix in the second affected entry",
         _finding_with_affected("Low", _fix_event(INTRODUCED) + _fix_event(INTRODUCED, {"fixed": "9"}, range_type="SEMVER")), 1,
         "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered, fix known (osv-scanner)"),
        ("a fix in the second range",
         _finding_with_affected("Low", [{"ranges": [{"type": "SEMVER", "events": [INTRODUCED]},
                                                    {"type": "GIT", "events": [{"fixed": "b" * 40}]}]}]), 1,
         "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered, fix known (osv-scanner)"),
        ("a group whose second record carries the fix",
         _finding_with_affected("Low", _fix_event(INTRODUCED),
                                second={"id": "CVE-2026-1111", "affected": _fix_event(INTRODUCED, {"fixed": "1.3"})}), 1,
         "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered, fix known (osv-scanner)"),
    ],
)
def test_gate_blocks_an_uncovered_finding_that_has_a_fix(
    tmp_path: Path, label: str, finding: dict, exit_code: int, line: str,
) -> None:
    result = _gate(tmp_path, finding)

    assert result.returncode == exit_code, label
    assert result.stdout.splitlines() == [line]


def test_gate_passes_a_covered_high_finding_that_has_a_fix(tmp_path: Path) -> None:
    statement = {
        "vulnerability": {"name": "GHSA-xxxx-xxxx-xxxx"},
        "products": [{"@id": PRODUCT, "subcomponents": [{"@id": PURL}]}],
        "status": "not_affected", "justification": "vulnerable_code_not_present",
    }

    result = _gate(tmp_path, _finding_with_affected("High", _fix_event(INTRODUCED, {"fixed": "1.3"})), statement)

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["GHSA-xxxx-xxxx-xxxx High example 1.2 covered (osv-scanner)"]


def test_gate_finds_the_fix_in_a_record_that_is_an_alias_of_the_finding(tmp_path: Path) -> None:
    finding = _finding_with_affected("Low", _fix_event(INTRODUCED))
    finding["vulnerabilities"][0]["aliases"] = ["CVE-2026-2222"]
    finding["vulnerabilities"].append({"id": "CVE-2026-2222", "affected": _fix_event(INTRODUCED, {"fixed": "1.3"})})

    result = _gate(tmp_path, finding)

    assert result.returncode == 1
    assert result.stdout.splitlines()[0] == "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered, fix known (osv-scanner)"


def test_gate_does_not_take_the_fix_of_an_unrelated_record_for_the_finding(tmp_path: Path) -> None:
    finding = _finding_with_affected("Low", _fix_event(INTRODUCED))
    finding["vulnerabilities"].append({"id": "CVE-2026-9999", "affected": _fix_event(INTRODUCED, {"fixed": "1.3"})})

    result = _gate(tmp_path, finding)

    assert result.stdout.splitlines()[0] == "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered (osv-scanner)"


def test_gate_blocks_a_known_issue_with_a_fixed_version_when_it_is_not_covered(tmp_path: Path) -> None:
    result = _gate(tmp_path, _finding("Low"), known=[{**KNOWN, "severity": "Low", "fixed": "1.1", "fixed_checked": None}])

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered (osv-scanner)",
        "CVE-2026-2000 Low libfoo 1.0 not covered, fix known (known)",
    ]


def test_gate_passes_a_covered_known_issue_with_a_fixed_version(tmp_path: Path) -> None:
    statement = {
        "vulnerability": {"name": "CVE-2026-2000"},
        "products": [{"@id": PRODUCT, "subcomponents": [{"@id": "pkg:generic/libfoo@1.0"}]}],
        "status": "fixed",
    }

    result = _gate(tmp_path, _finding("Low"), statement, known=[{**KNOWN, "fixed": "a" * 40}])

    assert result.returncode == 0
    assert result.stdout.splitlines()[1] == "CVE-2026-2000 High libfoo 1.0 covered (known)"


def test_gate_passes_a_medium_known_issue_with_no_fix_and_says_when_it_was_checked(tmp_path: Path) -> None:
    result = _gate(tmp_path, _finding("Low"), known=[{**KNOWN, "severity": "Medium"}])

    assert result.returncode == 0
    assert result.stdout.splitlines()[1:] == [
        "CVE-2026-2000 Medium libfoo 1.0 not covered (known)",
        "CVE-2026-2000 no fix known as of 2026-12-17 (upstream advisory page): re-check at the release build",
    ]


def _without(entry: dict, key: str) -> dict:
    return {k: v for k, v in entry.items() if k != key}


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (_without(KNOWN, "fixed"), "entry CVE-2026-2000 needs fixed"),
        ({**KNOWN, "fixed": ""}, "entry CVE-2026-2000 needs fixed"),
        ({**KNOWN, "fixed": "  "}, "entry CVE-2026-2000 needs fixed"),
        ({**KNOWN, "fixed": 3}, "entry CVE-2026-2000 needs fixed"),
        (_without(KNOWN, "fixed_checked"), "entry CVE-2026-2000 has fixed null and needs fixed_checked"),
        ({**KNOWN, "fixed_checked": None}, "entry CVE-2026-2000 has fixed null and needs fixed_checked"),
        ({**KNOWN, "fixed_checked": {"date": "2026-12-17"}}, "entry CVE-2026-2000 has fixed null and needs fixed_checked"),
        ({**KNOWN, "fixed_checked": {"date": "2026-12-17", "source": " "}}, "entry CVE-2026-2000 has fixed null and needs fixed_checked"),
        ({**KNOWN, "fixed_checked": {"date": "", "source": "page"}}, "entry CVE-2026-2000 has fixed null and needs fixed_checked"),
        ({**KNOWN, "fixed_checked": {"date": "17 Dec 2026", "source": "page"}}, "needs fixed_checked.date as YYYY-MM-DD"),
        ({**KNOWN, "fixed_checked": {"date": "2026-13-40", "source": "page"}}, "needs fixed_checked.date as YYYY-MM-DD"),
        ({**KNOWN, "fixed_checked": {"date": "2026-2-3", "source": "page"}}, "needs fixed_checked.date as YYYY-MM-DD"),
        ({**KNOWN, "fixed_checked": {"date": "2026-02-3", "source": "page"}}, "needs fixed_checked.date as YYYY-MM-DD"),
        ({**KNOWN, "fixed_checked": {"date": "20261217", "source": "page"}}, "needs fixed_checked.date as YYYY-MM-DD"),
        ({**KNOWN, "fixed_checked": "2026-12-17"}, "entry CVE-2026-2000 has fixed null and needs fixed_checked"),
    ],
)
def test_gate_refuses_a_known_issue_without_a_valid_fixed_field(tmp_path: Path, entry: dict, message: str) -> None:
    result = _gate(tmp_path, _finding("Low"), known=[entry])

    assert result.returncode == 1
    assert message in result.stderr
    assert result.stdout == ""


def test_gate_accepts_a_fixed_string_without_fixed_checked(tmp_path: Path) -> None:
    entry = _without(_without(KNOWN, "fixed_checked"), "fixed")

    result = _gate(tmp_path, _finding("Low"), known=[{**entry, "fixed": "1.1"}])

    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == "CVE-2026-2000 High libfoo 1.0 not covered, fix known (known)"


def test_gate_reads_the_empty_known_issues_file_of_the_repository(tmp_path: Path) -> None:
    known = MAC / "known-issues.json"
    assert json.loads(known.read_text(encoding="utf-8")) == []
    vex = _write_json(tmp_path / "openvex.json", {"statements": []})
    report = _write_json(tmp_path / "scan.json", {"results": []})

    result = _run("gate", report, "--vex", vex, "--digests", _digests(tmp_path), "--known", known)

    assert result.returncode == 0
    assert result.stdout == ""


OPENSSL_PURL = (
    "pkg:generic/OpenSSL@4.1.1?file_name=venv%2Flib%2Fcv2%2F.dylibs%2Flibssl.4.dylib"
    "&vcs_url=https%3A%2F%2Fgithub.com%2Fopenssl%2Fopenssl"
)
ZLIB_PURL = "pkg:generic/zlib-ng@2.3.3?file_name=venv%2Flib%2Fnumpy%2Fcore%2F_multiarray_umath.%2A.so"
STAMPED_ID = "https://github.com/fadenstack/core/vex/mac-runtime-arm64/" + "ab" * 32
def OTHER_IDENTITY(version: str, value: str) -> dict:
    return {
        "field": "version", "concludedValue": version, "confidence": 0.5,
        "methods": [{"technique": "other", "confidence": 0.5, "value": value}],
    }


NATIVE_LIST = {"libraries": [
    {
        "name": "OpenSSL", "version": "4.1.1", "version_source": "string in the library", "shipped_by": "opencv-python",
        "files": ["venv/lib/cv2/.dylibs/libssl.4.dylib", "venv/lib/cv2/.dylibs/libcrypto.4.dylib"],
        "osv": {
            "ecosystem": "GIT", "repo": "https://github.com/openssl/openssl", "tag": "openssl-4.1.1",
            "tag_commit": "0123456789abcdef0123456789abcdef01234567",
            "marker_tag": "openssl-3.0.1", "marker_id": "CVE-2022-0778",
        },
    },
    {
        "name": "zlib-ng", "version": "2.3.3", "version_source": "string in the extension", "shipped_by": "numpy",
        "static_in": ["venv/lib/numpy/core/_multiarray_umath.*.so"], "osv": {"none": "no tag in OSV"},
    },
]}


def _sbom_with(tmp_path: Path, *purls: str, metadata_purl: str | None = PRODUCT) -> Path:
    document = {
        "bomFormat": "CycloneDX", "specVersion": "1.6",
        "components": [{"type": "library", "name": "c", "version": "1", "purl": purl} for purl in purls],
    }
    if metadata_purl is not None:
        document["metadata"] = {"component": {
            "type": "container", "name": "mac-runtime-arm64", "purl": metadata_purl, "bom-ref": metadata_purl,
        }}
    return _write_json(tmp_path / "sbom.cdx.json", document)


def _statement(vuln: str, product: str = MAC_PRODUCT, purls: tuple[str, ...] | None = (OPENSSL_PURL,)) -> dict:
    target: dict = {"@id": product}
    if purls is not None:
        target["subcomponents"] = [{"@id": purl} for purl in purls]
    return {
        "vulnerability": {"name": vuln}, "timestamp": "2026-12-15T10:00:00Z", "products": [target],
        "status": "not_affected", "justification": "vulnerable_code_not_present",
    }


OTHER_COMMIT = "fedcba9876543210fedcba9876543210fedcba98"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-c", "core.hooksPath=/dev/null", "-c", "init.defaultBranch=main", "-C", str(repo), *args],
        capture_output=True, text=True, check=False, env=_git_env(),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _commit_files(repo: Path, files: dict[str, str | None], message: str = "step") -> str:
    """Write the files (None deletes one), commit them and return the commit."""
    for name, content in files.items():
        target = repo / name
        if content is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _new_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    return path


_BASE_REPO = Path(tempfile.mkdtemp(prefix="e4k-base-"))
atexit.register(shutil.rmtree, _BASE_REPO, ignore_errors=True)
_git(_BASE_REPO, "init", "-q")
# The build commit of the older vex-stamp tests: a real commit in a repository that holds one file.
COMMIT = _commit_files(_BASE_REPO, {"README.md": "base\n"})


def _stamp(
    tmp_path: Path, sbom: Path, *statements: dict, digest: str = DIGEST, commit: str = COMMIT, repo: Path = _BASE_REPO,
) -> subprocess.CompletedProcess:
    vex = _write_json(tmp_path / "source.json", {"statements": list(statements)})
    return _run("vex-stamp", "--digests", _digests(tmp_path, digest), "--sbom", sbom, "--vex", vex,
                "--out", tmp_path / "stamped.json", "--commit", commit, "--repo", repo)


def test_sbom_native_adds_one_component_per_list_entry_and_names_the_image(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, PURL, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", NATIVE_LIST)

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path))

    assert result.returncode == 0, result.stderr
    document = json.loads(sbom.read_text(encoding="utf-8"))
    assert document["metadata"]["component"] == {
        "type": "container", "name": "mac-runtime-arm64", "version": DIGEST, "purl": PRODUCT, "bom-ref": PRODUCT,
    }
    assert document["components"] == [
        {"type": "library", "name": "c", "version": "1", "purl": PURL},
        {
            "type": "library", "name": "OpenSSL", "version": "4.1.1", "purl": OPENSSL_PURL, "bom-ref": OPENSSL_PURL,
            "evidence": {"occurrences": [
                {"location": "venv/lib/cv2/.dylibs/libssl.4.dylib"},
                {"location": "venv/lib/cv2/.dylibs/libcrypto.4.dylib"},
            ], "identity": [OTHER_IDENTITY("4.1.1", "string in the library")]},
        },
        {
            "type": "library", "name": "zlib-ng", "version": "2.3.3", "purl": ZLIB_PURL, "bom-ref": ZLIB_PURL,
            "evidence": {
                "occurrences": [{"location": "venv/lib/numpy/core/_multiarray_umath.*.so"}],
                "identity": [OTHER_IDENTITY("2.3.3", "string in the extension")],
            },
        },
    ]


def test_sbom_native_run_twice_keeps_one_component_per_purl(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, PURL, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", NATIVE_LIST)
    args = ["sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path)]

    assert _run(*args).returncode == 0
    assert _run(*args).returncode == 0

    purls = [item["purl"] for item in json.loads(sbom.read_text(encoding="utf-8"))["components"]]
    assert purls == [PURL, OPENSSL_PURL, ZLIB_PURL]


def test_sbom_native_refuses_a_malformed_digest(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    before = sbom.read_bytes()
    listing = _write_json(tmp_path / "native.json", NATIVE_LIST)

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path, "sha256:xyz"))

    assert result.returncode == 1
    assert sbom.read_bytes() == before


def test_vex_stamp_writes_one_document_for_the_digest(tmp_path: Path) -> None:
    import hashlib
    import re

    sbom = _sbom_with(tmp_path, OPENSSL_PURL)
    statement = _statement("CVE-2026-3000")

    result = _stamp(tmp_path, sbom, statement)

    assert result.returncode == 0, result.stderr
    out = tmp_path / "stamped.json"
    document = json.loads(out.read_text(encoding="utf-8"))
    assert document["@context"] == "https://openvex.dev/ns/v0.2.0"
    assert document["@id"] == STAMPED_ID
    assert document["version"] == 1
    assert document["author"] == "Emagin8 UG (haftungsbeschränkt)"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", document["timestamp"])
    assert document["statements"] == [{
        **statement, "products": [{"@id": PRODUCT, "subcomponents": [{"@id": OPENSSL_PURL}]}],
    }]
    assert result.stdout.strip() == hashlib.sha256(out.read_bytes()).hexdigest()


def test_vex_stamp_ignores_statements_of_other_digests_and_products(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, OPENSSL_PURL)

    result = _stamp(
        tmp_path, sbom,
        _statement("CVE-2026-3000"),
        _statement("CVE-2026-3001", OTHER_DIGEST_PRODUCT),
        _statement("CVE-2026-3002", OTHER_PRODUCT),
    )

    assert result.returncode == 0, result.stderr
    stamped = json.loads((tmp_path / "stamped.json").read_text(encoding="utf-8"))["statements"]
    assert [item["vulnerability"]["name"] for item in stamped] == ["CVE-2026-3000"]


def test_vex_stamp_reads_every_file_of_a_directory(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, OPENSSL_PURL)
    source = tmp_path / "source"
    source.mkdir()
    _write_json(source / "a.json", {"statements": [_statement("CVE-2026-3000")]})
    _write_json(source / "b.json", {"statements": [_statement("CVE-2026-3001")]})

    result = _run("vex-stamp", "--digests", _digests(tmp_path), "--sbom", sbom, "--vex", source,
                  "--out", tmp_path / "stamped.json", "--commit", COMMIT, "--repo", _BASE_REPO)

    assert result.returncode == 0, result.stderr
    stamped = json.loads((tmp_path / "stamped.json").read_text(encoding="utf-8"))["statements"]
    assert [item["vulnerability"]["name"] for item in stamped] == ["CVE-2026-3000", "CVE-2026-3001"]


def _with_text(statement: dict, **texts: str) -> dict:
    return {**statement, **texts}


@pytest.mark.parametrize("field", ["impact_statement", "status_notes", "action_statement"])
def test_vex_stamp_passes_a_statement_that_names_the_builds_commit(tmp_path: Path, field: str) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), **{field: f"Checked in source commit {COMMIT}."})

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "stamped.json").is_file()


@pytest.mark.parametrize("field", ["impact_statement", "status_notes", "action_statement"])
def test_vex_stamp_refuses_a_statement_that_names_another_source_commit(tmp_path: Path, field: str) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), **{field: f"Checked in source commit {OTHER_COMMIT}."})

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        f"CVE-2026-3000: the text names source commit {OTHER_COMMIT}, this build is {COMMIT}",
    ]
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_refuses_the_builds_commit_written_in_capitals(tmp_path: Path) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), impact_statement=f"source commit {COMMIT.upper()}")

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        f"CVE-2026-3000: the text names source commit {COMMIT.upper()}, this build is {COMMIT}",
    ]


def test_vex_stamp_leaves_no_output_from_an_earlier_run_when_the_commit_is_wrong(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, OPENSSL_PURL)
    (tmp_path / "stamped.json").write_text("{}")
    statement = _with_text(_statement("CVE-2026-3000"), impact_statement=f"source commit {OTHER_COMMIT}")

    result = _stamp(tmp_path, sbom, statement)

    assert result.returncode == 1
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_names_every_statement_with_a_wrong_commit(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, OPENSSL_PURL)
    statements = [
        _with_text(_statement("CVE-2026-3000"), impact_statement=f"source commit {COMMIT}"),
        _with_text(_statement("CVE-2026-3001"), impact_statement=f"source commit {OTHER_COMMIT}"),
        _with_text(_statement("CVE-2026-3002"), status_notes=f"source commit {COMMIT}; later source commit {OTHER_COMMIT}"),
    ]

    result = _stamp(tmp_path, sbom, *statements)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        f"CVE-2026-3001: the text names source commit {OTHER_COMMIT}, this build is {COMMIT}",
        f"CVE-2026-3002: the text names source commit {OTHER_COMMIT}, this build is {COMMIT}",
    ]


def test_vex_stamp_does_not_check_an_upstream_fix_commit_or_a_tag_commit(tmp_path: Path) -> None:
    statement = _with_text(
        _statement("CVE-2026-3000"),
        impact_statement=f"The upstream fix commit {OTHER_COMMIT} is not in this build; tag v1 is commit {OTHER_COMMIT}.",
        status_notes=f"Checked in source commit {COMMIT}.",
    )

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 0, result.stderr


def test_vex_stamp_does_not_check_the_texts_of_a_statement_for_another_product(tmp_path: Path) -> None:
    other = _with_text(_statement("CVE-2026-3001", OTHER_PRODUCT, None), impact_statement=f"source commit {OTHER_COMMIT}")

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), _statement("CVE-2026-3000"), other)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("commit", ["", "abc1234", COMMIT.upper(), COMMIT[:-1], COMMIT + "0", "g" * 40, " " + COMMIT])
def test_vex_stamp_refuses_a_commit_that_is_not_40_lowercase_hex(tmp_path: Path, commit: str) -> None:
    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), _statement("CVE-2026-3000"), commit=commit)

    assert result.returncode == 2
    assert "40 lowercase hexadecimal characters" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_needs_a_commit(tmp_path: Path) -> None:
    vex = _write_json(tmp_path / "source.json", {"statements": [_statement("CVE-2026-3000")]})

    result = _run("vex-stamp", "--digests", _digests(tmp_path), "--sbom", _sbom_with(tmp_path, OPENSSL_PURL),
                  "--vex", vex, "--out", tmp_path / "stamped.json", "--repo", _BASE_REPO)

    assert result.returncode == 2
    assert "--commit" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


@pytest.mark.parametrize("digest", ["sha256:abc", "ab" * 32, "sha256:" + "AB" * 32])
def test_vex_stamp_refuses_a_malformed_digest(tmp_path: Path, digest: str) -> None:
    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), _statement("CVE-2026-3000"), digest=digest)

    assert result.returncode == 1
    assert "manifest_digest" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


@pytest.mark.parametrize("in_sbom", [None, "pkg:generic/OpenSSL@4.1.0?file_name=venv%2Flib%2Fcv2%2F.dylibs%2Flibssl.4.dylib&vcs_url=https%3A%2F%2Fgithub.com%2Fopenssl%2Fopenssl"])
def test_vex_stamp_fails_for_a_purl_that_this_build_does_not_have(tmp_path: Path, in_sbom: str | None) -> None:
    sbom = _sbom_with(tmp_path, *([in_sbom] if in_sbom else []))

    result = _stamp(tmp_path, sbom, _statement("CVE-2026-3000"))

    assert result.returncode == 1
    assert f"CVE-2026-3000: {OPENSSL_PURL} is not in the SBOM" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_fails_when_one_of_several_purls_is_missing(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, OPENSSL_PURL)

    result = _stamp(tmp_path, sbom, _statement("CVE-2026-3000", purls=(OPENSSL_PURL, ZLIB_PURL)))

    assert result.returncode == 1
    assert f"CVE-2026-3000: {ZLIB_PURL} is not in the SBOM" in result.stderr


@pytest.mark.parametrize("purls", [None, ()])
def test_vex_stamp_refuses_a_statement_without_subcomponents(tmp_path: Path, purls: tuple | None) -> None:
    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), _statement("CVE-2026-3000", purls=purls))

    assert result.returncode == 1
    assert "CVE-2026-3000: names no subcomponent" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_refuses_a_purl_without_version(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, "pkg:generic/OpenSSL")

    result = _stamp(tmp_path, sbom, _statement("CVE-2026-3000", purls=("pkg:generic/OpenSSL",)))

    assert result.returncode == 1
    assert "CVE-2026-3000: pkg:generic/OpenSSL has no version" in result.stderr


def test_vex_stamp_refuses_an_sbom_that_names_another_image(tmp_path: Path) -> None:
    other = "pkg:oci/mac-runtime-arm64@sha256:" + "cd" * 32 + "?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
    sbom = _sbom_with(tmp_path, OPENSSL_PURL, metadata_purl=other)

    result = _stamp(tmp_path, sbom, _statement("CVE-2026-3000"))

    assert result.returncode == 1
    assert "SBOM" in result.stderr and PRODUCT in result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_removes_an_older_output_when_it_fails(tmp_path: Path) -> None:
    _write_json(tmp_path / "stamped.json", {"old": True})

    result = _stamp(tmp_path, _sbom_with(tmp_path), _statement("CVE-2026-3000"))

    assert result.returncode == 1
    assert not (tmp_path / "stamped.json").exists()


def test_native_components_flow_from_sbom_native_into_vex_stamp_and_gate(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, PURL, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", NATIVE_LIST)
    assert _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path)).returncode == 0
    stamped = _stamp(tmp_path, sbom, _statement("CVE-2026-3000"), _statement("CVE-2026-3001", purls=(ZLIB_PURL,)))
    assert stamped.returncode == 0, stamped.stderr
    known = [
        {**KNOWN, "id": "CVE-2026-3000", "aliases": [], "purl": OPENSSL_PURL, "library": "OpenSSL", "version": "4.1.1"},
        {**KNOWN, "id": "CVE-2026-3001", "aliases": [], "purl": ZLIB_PURL, "library": "zlib-ng", "version": "2.3.3"},
    ]
    report = _write_json(tmp_path / "scan.json", {"results": []})

    gate = _run("gate", report, "--vex", tmp_path / "stamped.json", "--digests", _digests(tmp_path),
                "--known", _write_json(tmp_path / "known.json", known))

    assert gate.returncode == 0, gate.stdout
    assert gate.stdout.splitlines() == [
        "CVE-2026-3000 High OpenSSL 4.1.1 covered (known)",
        RECHECK.replace("CVE-2026-2000", "CVE-2026-3000"),
        "CVE-2026-3001 High zlib-ng 2.3.3 covered (known)",
        RECHECK.replace("CVE-2026-2000", "CVE-2026-3001"),
    ]


def _shipped(tmp_path: Path, *statements: dict, digest: str = DIGEST, doc_id: str | None = None) -> Path:
    product = f"pkg:oci/mac-runtime-arm64@{digest}?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
    return _write_json(tmp_path / "shipped.json", {
        "@context": "https://openvex.dev/ns/v0.2.0",
        "@id": doc_id or "https://github.com/fadenstack/core/vex/mac-runtime-arm64/" + digest.removeprefix("sha256:"),
        "author": "Emagin8 UG (haftungsbeschränkt)", "timestamp": "2026-12-15T12:00:00Z", "version": 1,
        "statements": [{**item, "products": [{**item["products"][0], "@id": product}]} for item in statements],
    })


def _repository_vex(tmp_path: Path, *statements: dict) -> Path:
    return _write_json(tmp_path / "openvex.json", {
        "@context": "https://openvex.dev/ns/v0.2.0", "@id": "https://example.com/vex", "author": "Example",
        "timestamp": "2026-01-01T00:00:00Z", "version": 8, "statements": list(statements),
    })


def test_vex_record_appends_the_shipped_statements_unchanged(tmp_path: Path) -> None:
    import hashlib

    first, second = _statement("CVE-2026-3000"), _statement("CVE-2026-3001", purls=(ZLIB_PURL,))
    existing = _statement("CVE-2026-1", OTHER_PRODUCT, purls=("pkg:npm/tar@7.5.22",))
    shipped = _shipped(tmp_path, first, second)
    repository = _repository_vex(tmp_path, existing)

    result = _run("vex-record", "--shipped", shipped, "--vex", repository)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == hashlib.sha256(shipped.read_bytes()).hexdigest()
    document = json.loads(repository.read_text(encoding="utf-8"))
    assert document["statements"] == [existing, *json.loads(shipped.read_text(encoding="utf-8"))["statements"]]
    assert {key: value for key, value in document.items() if key != "statements"} == {
        "@context": "https://openvex.dev/ns/v0.2.0", "@id": "https://example.com/vex", "author": "Example",
        "timestamp": "2026-01-01T00:00:00Z", "version": 8,
    }


def test_vex_record_twice_with_the_same_statements_keeps_one_copy(tmp_path: Path) -> None:
    shipped = _shipped(tmp_path, _statement("CVE-2026-3000"))
    repository = _repository_vex(tmp_path)

    assert _run("vex-record", "--shipped", shipped, "--vex", repository).returncode == 0
    assert _run("vex-record", "--shipped", shipped, "--vex", repository).returncode == 0

    assert len(json.loads(repository.read_text(encoding="utf-8"))["statements"]) == 1


def test_vex_record_refuses_different_content_for_a_recorded_digest(tmp_path: Path) -> None:
    repository = _repository_vex(tmp_path)
    assert _run("vex-record", "--shipped", _shipped(tmp_path, _statement("CVE-2026-3000")), "--vex", repository
                ).returncode == 0
    before = repository.read_bytes()
    changed = _shipped(tmp_path, {**_statement("CVE-2026-3000"), "status": "fixed"})

    result = _run("vex-record", "--shipped", changed, "--vex", repository)

    assert result.returncode == 1
    assert DIGEST in result.stderr
    assert repository.read_bytes() == before


def test_vex_record_keeps_statements_of_other_digests(tmp_path: Path) -> None:
    other = "sha256:" + "cd" * 32
    repository = _repository_vex(tmp_path)
    assert _run("vex-record", "--shipped", _shipped(tmp_path, _statement("CVE-2026-3000"), digest=other),
                "--vex", repository).returncode == 0

    result = _run("vex-record", "--shipped", _shipped(tmp_path, _statement("CVE-2026-3001")), "--vex", repository)

    assert result.returncode == 0, result.stderr
    names = [item["vulnerability"]["name"] for item in json.loads(repository.read_text(encoding="utf-8"))["statements"]]
    assert names == ["CVE-2026-3000", "CVE-2026-3001"]


@pytest.mark.parametrize("kind", ["two-digests", "mixed-products", "digestless", "other-document-id", "no-statements"])
def test_vex_record_refuses_a_shipped_document_for_no_single_digest(tmp_path: Path, kind: str) -> None:
    repository = _repository_vex(tmp_path)
    before = repository.read_bytes()
    if kind == "two-digests":
        shipped = _shipped(tmp_path, _statement("CVE-2026-3000"))
        document = json.loads(shipped.read_text(encoding="utf-8"))
        other = {**document["statements"][0], "products": [{"@id": OTHER_DIGEST_PRODUCT}]}
        document["statements"].append(other)
        _write_json(shipped, document)
    elif kind == "mixed-products":
        shipped = _shipped(tmp_path, _statement("CVE-2026-3000"))
        document = json.loads(shipped.read_text(encoding="utf-8"))
        document["statements"][0]["products"].append({"@id": OTHER_PRODUCT})
        _write_json(shipped, document)
    elif kind == "digestless":
        shipped = _write_json(tmp_path / "shipped.json", {"statements": [_statement("CVE-2026-3000")]})
    elif kind == "other-document-id":
        shipped = _shipped(tmp_path, _statement("CVE-2026-3000"), doc_id="https://example.com/other")
    else:
        shipped = _shipped(tmp_path)

    result = _run("vex-record", "--shipped", shipped, "--vex", repository)

    assert result.returncode == 1
    assert repository.read_bytes() == before


def test_vex_record_check_passes_on_equal_statements_and_fails_on_changed_ones(tmp_path: Path) -> None:
    statement = _statement("CVE-2026-3000")
    shipped = _shipped(tmp_path, statement)
    repository = _repository_vex(tmp_path)

    missing = _run("vex-record", "--shipped", shipped, "--vex", repository, "--check")
    assert missing.returncode == 1

    assert _run("vex-record", "--shipped", shipped, "--vex", repository).returncode == 0
    before = repository.read_bytes()
    equal = _run("vex-record", "--shipped", shipped, "--vex", repository, "--check")
    assert equal.returncode == 0, equal.stderr
    assert repository.read_bytes() == before

    document = json.loads(repository.read_text(encoding="utf-8"))
    document["statements"][0]["status"] = "fixed"
    _write_json(repository, document)
    changed = _run("vex-record", "--shipped", shipped, "--vex", repository, "--check")
    assert changed.returncode == 1
    assert DIGEST in changed.stderr


def test_vex_record_check_fails_on_an_extra_statement_for_the_digest(tmp_path: Path) -> None:
    shipped = _shipped(tmp_path, _statement("CVE-2026-3000"))
    repository = _repository_vex(tmp_path)
    assert _run("vex-record", "--shipped", shipped, "--vex", repository).returncode == 0
    document = json.loads(repository.read_text(encoding="utf-8"))
    document["statements"].append({**document["statements"][0], "vulnerability": {"name": "CVE-2026-3009"}})
    _write_json(repository, document)

    result = _run("vex-record", "--shipped", shipped, "--vex", repository, "--check")

    assert result.returncode == 1


def test_vex_stamp_finds_a_purl_in_a_nested_component(tmp_path: Path) -> None:
    sbom = _write_json(tmp_path / "sbom.cdx.json", {
        "bomFormat": "CycloneDX", "specVersion": "1.6",
        "components": [{
            "type": "application", "name": "outer", "version": "1",
            "components": [{
                "type": "library", "name": "mid", "version": "1",
                "components": [{"type": "library", "name": "OpenSSL", "version": "4.1.1", "purl": OPENSSL_PURL}],
            }],
        }],
    })

    result = _stamp(tmp_path, sbom, _statement("CVE-2026-3000"))

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("aliases", ["CVE-2026-2001", None, {"id": "CVE-2026-2001"}])
def test_gate_refuses_a_known_issue_whose_aliases_are_not_a_list(tmp_path: Path, aliases: object) -> None:
    entry = {**KNOWN, "aliases": aliases}
    if aliases is None:
        del entry["aliases"]

    result = _gate(tmp_path, _finding("Low"), known=[entry])

    assert result.returncode == 1
    assert result.stdout == ""
    assert "CVE-2026-2000 needs aliases" in result.stderr


# -- check-sbom with the build's removal record (native-swaps.json) ------------------------------------

# The shape of the entries the build's remove step writes (what the E4c2 build recorded, with fewer files).
REMOVAL_RECORD = [
    {"library": "brotli", "version": "1.2.1", "files": {"PIL/.dylibs/libbrotlicommon.1.2.0.dylib": {"old_sha256": "a"}}},
    {"library": "vllm-rs", "action": "removed", "files": {"vllm/vllm-rs": "0" * 64}, "records_updated": []},
    {"library": "torchcodec", "action": "removed", "records_updated": [],
     "files": {"torchcodec/__init__.py": "1" * 64, "torchcodec-1.0.0.dist-info/METADATA": "2" * 64, "torchcodec-1.0.0.dist-info/RECORD": "3" * 64}},
    {"library": "orjson", "action": "removed", "records_updated": [],
     "files": {"orjson/__init__.py": "4" * 64, "orjson-3.13.0.dist-info/METADATA": "5" * 64}},
    {"library": "pillow-jpeg2000", "action": "removed", "files": {"PIL/Jpeg2KImagePlugin.py": "6" * 64},
     "records_updated": ["pillow-13.0.0.dist-info/RECORD"]},
]


def _removal_case(tmp_path: Path, *, sbom_packages=("example==1.2",), lock_text="example==1.2\norjson==3.13.0\ntorchcodec==1.0.0\n", record=REMOVAL_RECORD):
    lock = tmp_path / "requirements-lock.txt"
    lock.write_text(lock_text, encoding="utf-8")
    sbom = _write_json(tmp_path / "sbom.json", {
        "bomFormat": "CycloneDX", "specVersion": "1.6",
        "components": [{"name": name, "version": version, "purl": f"pkg:pypi/{name}@{version}"} for name, version in (p.split("==") for p in sbom_packages)],
    })
    swaps = tmp_path / "native-swaps.json"
    swaps.write_text(json.dumps(record) if not isinstance(record, str) else record, encoding="utf-8")
    site = tmp_path / "runtime" / "venv" / "lib" / "python3.12" / "site-packages"
    (site / "example-1.2.dist-info").mkdir(parents=True)
    (site / "example").mkdir()
    return sbom, lock, swaps


def test_check_sbom_without_the_removal_record_still_requires_every_pin(tmp_path: Path) -> None:
    sbom, lock, _ = _removal_case(tmp_path)
    result = _run("check-sbom", sbom, lock)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["Missing: orjson==3.13.0", "Missing: torchcodec==1.0.0"]


def test_check_sbom_leaves_out_exactly_the_packages_the_record_removed(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path)
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 0, result.stdout


def _site(tmp_path: Path) -> Path:
    return tmp_path / "runtime" / "venv" / "lib" / "python3.12" / "site-packages"


def test_check_sbom_fails_when_the_record_names_a_library_that_is_not_on_the_fixed_list(tmp_path: Path) -> None:
    extra = [*REMOVAL_RECORD, {"library": "example", "action": "removed", "files": {"example-1.2.dist-info/METADATA": "7" * 64}}]
    sbom, lock, swaps = _removal_case(tmp_path, sbom_packages=(), record=extra)
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["native-swaps.json: example is not on the fixed removal list"]


def test_check_sbom_fails_when_an_entry_lists_the_dist_info_of_another_package(tmp_path: Path) -> None:
    other = [{"library": "orjson", "action": "removed", "files": {"example-1.2.dist-info/METADATA": "7" * 64}}]
    sbom, lock, swaps = _removal_case(tmp_path, record=other)
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert "lists the dist-info of example, which the removal list does not remove" in result.stdout


def test_check_sbom_fails_when_the_removed_package_is_still_in_the_tree_as_dist_info(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path)
    (_site(tmp_path) / "orjson-3.13.0.dist-info").mkdir()
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["Removed but in the runtime tree: orjson-3.13.0.dist-info"]


@pytest.mark.parametrize("leftover", ["torchcodec", "torchcodec.py", "torchcodec.cpython-312-darwin.so"])
def test_check_sbom_fails_when_the_removed_package_is_still_in_the_tree_as_folder_or_module(tmp_path: Path, leftover: str) -> None:
    sbom, lock, swaps = _removal_case(tmp_path)
    path = _site(tmp_path) / leftover
    path.mkdir() if leftover == "torchcodec" else path.write_text("")
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert result.stdout.splitlines() == [f"Removed but in the runtime tree: {leftover}"]


@pytest.mark.parametrize("name", ["orjson", "torchcodec.so"])
def test_check_sbom_fails_when_a_dangling_symlink_is_named_like_a_removed_package(tmp_path: Path, name: str) -> None:
    sbom, lock, swaps = _removal_case(tmp_path)
    (_site(tmp_path) / name).symlink_to(tmp_path / "nowhere")
    assert not (_site(tmp_path) / name).exists()
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert result.stdout.splitlines() == [f"Removed but in the runtime tree: {name}"]


def test_check_sbom_fails_when_the_tree_has_no_site_packages_folder(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path)
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "nowhere")
    assert result.returncode == 1
    assert "expected exactly one venv/lib/python*/site-packages folder" in result.stdout


@pytest.mark.parametrize("given", ["removed", "runtime"])
def test_check_sbom_takes_the_record_and_the_tree_together(tmp_path: Path, given: str) -> None:
    sbom, lock, swaps = _removal_case(tmp_path)
    extra = ["--removed", swaps] if given == "removed" else ["--runtime", tmp_path / "runtime"]
    result = _run("check-sbom", sbom, lock, *extra)
    assert result.returncode == 2
    assert "--removed and --runtime come together" in result.stderr


def test_check_sbom_still_lists_a_missing_pin_the_record_did_not_remove(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path, lock_text="example==1.2\norjson==3.13.0\ntorchcodec==1.0.0\nother==2.0\n")
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["Missing: other==2.0"]


def test_check_sbom_does_not_leave_out_a_pin_whose_version_differs_from_the_removed_one(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path, lock_text="example==1.2\norjson==3.14.0\ntorchcodec==1.0.0\n")
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert "Missing: orjson==3.14.0" in result.stdout.splitlines()
    assert "Removal record names orjson==3.13.0, which requirements-lock.txt does not pin (it pins 3.14.0)" in result.stdout.splitlines()


def test_check_sbom_fails_when_a_removed_package_is_in_the_sbom_after_all(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path, sbom_packages=("example==1.2", "Orjson==3.13.0"))
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["Removed but in the SBOM: orjson==3.13.0"]


def test_check_sbom_fails_when_the_record_names_a_package_the_lock_does_not_pin(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path, lock_text="example==1.2\ntorchcodec==1.0.0\n")
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["Removal record names orjson==3.13.0, which requirements-lock.txt does not pin"]


@pytest.mark.parametrize(
    ("record", "message"),
    [
        ("not json", "cannot be read as the removal record"),
        ('{"library": "orjson"}', "expected a list of removal entries"),
        ('["orjson"]', "expected a list of removal entries"),
        ('[{"library": "orjson", "action": "removed"}]', "a removal entry has no library name or no file list"),
        ('[{"action": "removed", "files": {}}]', "a removal entry has no library name or no file list"),
        ('[{"library": "orjson", "action": "removed", "files": []}]', "a removal entry has no library name or no file list"),
    ],
)
def test_check_sbom_fails_on_a_malformed_removal_record(tmp_path: Path, record: str, message: str) -> None:
    sbom, lock, swaps = _removal_case(tmp_path, record=record)
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert message in result.stdout


def test_check_sbom_fails_when_the_removal_record_is_missing(tmp_path: Path) -> None:
    sbom, lock, swaps = _removal_case(tmp_path)
    swaps.unlink()
    result = _run("check-sbom", sbom, lock, "--removed", swaps, "--runtime", tmp_path / "runtime")
    assert result.returncode == 1
    assert "cannot be read as the removal record" in result.stdout


def test_the_workflow_passes_the_removal_record_to_check_sbom() -> None:
    workflow = (MAC.parents[1] / ".github" / "workflows" / "mac-runtime-release.yml").read_text(encoding="utf-8")
    assert (
        'supply_chain.py check-sbom "$sbom" runtime-image/mac/requirements-lock.txt '
        '--removed "$build/native-swaps.json" --runtime "$build/stage/runtime"'
    ) in workflow


def _inventory_file(tmp_path: Path, *entries: dict) -> Path:
    return _write_json(tmp_path / "native.json", {"libraries": list(entries)})


def _entry(name: str, version: str, *, files: list[str] | None = None, static_in: list[str] | None = None,
           repo: str | None = None, shipped_by: str = "fixture") -> dict:
    entry: dict = {"name": name, "version": version, "version_source": "fixture", "shipped_by": shipped_by}
    if files is not None:
        entry["files"] = files
    if static_in is not None:
        entry["static_in"] = static_in
    entry["osv"] = {"ecosystem": "GIT", "repo": repo, "tag": version, "tag_commit": "0" * 40,
                    "marker_tag": "1", "marker_id": "CVE-1"} if repo else {"none": "fixture"}
    return entry


def _native_components(tmp_path: Path, *entries: dict) -> list[dict]:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    result = _run("sbom-native", "--list", _inventory_file(tmp_path, *entries), "--sbom", sbom,
                  "--digests", _digests(tmp_path))
    assert result.returncode == 0, result.stderr
    return json.loads(sbom.read_text(encoding="utf-8"))["components"]


def test_a_native_purl_names_the_first_location_before_the_repository(tmp_path: Path) -> None:
    repo = "https://github.com/madler/zlib"
    components = _native_components(
        tmp_path,
        _entry("zlib", "1.3.2", files=["lib/libz.1.3.2.dylib", "lib/other.dylib"], repo=repo),
        _entry("Brotli", "1.2.1", files=["lib/libbrotli*.dylib"]),
    )

    assert [item["purl"] for item in components] == [
        "pkg:generic/zlib@1.3.2?file_name=lib%2Flibz.1.3.2.dylib&vcs_url=https%3A%2F%2Fgithub.com%2Fmadler%2Fzlib",
        "pkg:generic/Brotli@1.2.1?file_name=lib%2Flibbrotli%2A.dylib",
    ]


def test_a_native_purl_encodes_the_location_and_takes_a_static_in_only_entry(tmp_path: Path) -> None:
    components = _native_components(
        tmp_path, _entry("zstd", "1.5.7", static_in=["pkg/a b+c/\u00e4.so", "pkg/second.so"]),
    )

    assert [item["purl"] for item in components] == ["pkg:generic/zstd@1.5.7?file_name=pkg%2Fa%20b%2Bc%2F%C3%A4.so"]


def test_a_native_purl_takes_the_first_of_files_before_static_in(tmp_path: Path) -> None:
    components = _native_components(
        tmp_path, _entry("libsndfile", "1.2.2", files=["a/lib.dylib"], static_in=["b/other.dylib"]),
    )

    assert components[0]["purl"] == "pkg:generic/libsndfile@1.2.2?file_name=a%2Flib.dylib"


@pytest.mark.parametrize("locations", [{}, {"files": []}, {"static_in": []}, {"files": [], "static_in": []}])
def test_sbom_native_fails_for_an_entry_without_a_location(tmp_path: Path, locations: dict) -> None:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    before = sbom.read_bytes()
    listing = _inventory_file(tmp_path, _entry("zstd", "1.5.7", **locations))

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path))

    assert result.returncode == 1
    assert "zstd 1.5.7" in result.stderr and "location" in result.stderr
    assert sbom.read_bytes() == before


def test_sbom_native_gives_two_copies_of_one_version_two_components(tmp_path: Path) -> None:
    components = _native_components(
        tmp_path,
        _entry("OpenJPEG", "2.5.4", files=["PIL/.dylibs/libopenjp2.2.5.4.dylib"]),
        _entry("OpenJPEG", "2.5.4", static_in=["cv2/cv2.abi3.so"]),
    )

    assert [(item["purl"], item["evidence"]["occurrences"]) for item in components] == [
        ("pkg:generic/OpenJPEG@2.5.4?file_name=PIL%2F.dylibs%2Flibopenjp2.2.5.4.dylib",
         [{"location": "PIL/.dylibs/libopenjp2.2.5.4.dylib"}]),
        ("pkg:generic/OpenJPEG@2.5.4?file_name=cv2%2Fcv2.abi3.so", [{"location": "cv2/cv2.abi3.so"}]),
    ]


def test_sbom_native_fails_for_two_entries_with_one_first_location_and_names_both(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    before = sbom.read_bytes()
    listing = _inventory_file(
        tmp_path,
        _entry("OpenJPEG", "2.5.4", files=["a/lib.dylib", "a/one.dylib"], shipped_by="pillow"),
        _entry("OpenJPEG", "2.5.4", files=["a/lib.dylib", "a/two.dylib"], shipped_by="opencv-python"),
    )

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path))

    assert result.returncode == 1
    assert "OpenJPEG 2.5.4 (pillow)" in result.stderr and "OpenJPEG 2.5.4 (opencv-python)" in result.stderr
    assert "pkg:generic/OpenJPEG@2.5.4?file_name=a%2Flib.dylib" in result.stderr
    assert sbom.read_bytes() == before


def test_sbom_native_keeps_two_versions_in_one_file_apart(tmp_path: Path) -> None:
    components = _native_components(
        tmp_path,
        _entry("FLAC", "1.4.3", static_in=["snd/libsndfile.dylib"]),
        _entry("libvorbis", "1.3.7", static_in=["snd/libsndfile.dylib"]),
    )

    assert [item["purl"] for item in components] == [
        "pkg:generic/FLAC@1.4.3?file_name=snd%2Flibsndfile.dylib",
        "pkg:generic/libvorbis@1.3.7?file_name=snd%2Flibsndfile.dylib",
    ]


COPY_A = "pkg:generic/OpenJPEG@2.5.4?file_name=PIL%2F.dylibs%2Flibopenjp2.2.5.4.dylib"
COPY_B = "pkg:generic/OpenJPEG@2.5.4?file_name=cv2%2Fcv2.abi3.so"
BARE_BASE = "pkg:generic/OpenJPEG@2.5.4"


def test_vex_stamp_passes_one_statement_per_copy(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, COPY_A, COPY_B)

    result = _stamp(
        tmp_path, sbom, _statement("CVE-2026-3000", purls=(COPY_A,)), _statement("CVE-2026-3000", purls=(COPY_B,)),
    )

    assert result.returncode == 0, result.stderr
    stamped = json.loads((tmp_path / "stamped.json").read_text(encoding="utf-8"))["statements"]
    assert [item["products"][0]["subcomponents"] for item in stamped] == [[{"@id": COPY_A}], [{"@id": COPY_B}]]


def test_vex_stamp_fails_for_a_purl_that_matches_no_component_when_copies_exist(tmp_path: Path) -> None:
    other = "pkg:generic/OpenJPEG@2.5.4?file_name=elsewhere.so"

    result = _stamp(tmp_path, _sbom_with(tmp_path, COPY_A, COPY_B), _statement("CVE-2026-3000", purls=(other,)))

    assert result.returncode == 1
    assert f"CVE-2026-3000: {other} is not in the SBOM" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_fails_for_a_purl_that_matches_more_than_one_component(tmp_path: Path) -> None:
    result = _stamp(tmp_path, _sbom_with(tmp_path, COPY_A, COPY_A), _statement("CVE-2026-3000", purls=(COPY_A,)))

    assert result.returncode == 1
    assert f"CVE-2026-3000: {COPY_A} matches more than one component" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_counts_nested_components(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, COPY_A)
    document = json.loads(sbom.read_text(encoding="utf-8"))
    document["components"][0]["components"] = [{"type": "library", "name": "n", "version": "1", "purl": COPY_A}]
    _write_json(sbom, document)

    result = _stamp(tmp_path, sbom, _statement("CVE-2026-3000", purls=(COPY_A,)))

    assert result.returncode == 1
    assert f"CVE-2026-3000: {COPY_A} matches more than one component" in result.stderr


def test_vex_stamp_fails_for_a_purl_without_file_name_when_copies_share_its_base(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, COPY_A, COPY_B, BARE_BASE)

    result = _stamp(tmp_path, sbom, _statement("CVE-2026-3000", purls=(BARE_BASE,)))

    assert result.returncode == 1
    assert f"CVE-2026-3000: {BARE_BASE} has no file_name, and several components share OpenJPEG 2.5.4" in result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_accepts_a_purl_without_file_name_when_one_component_has_its_base(tmp_path: Path) -> None:
    result = _stamp(tmp_path, _sbom_with(tmp_path, BARE_BASE, "pkg:generic/OpenJPEG@2.5.3"),
                    _statement("CVE-2026-3000", purls=(BARE_BASE,)))

    assert result.returncode == 0, result.stderr


def test_a_statement_for_one_copy_does_not_cover_the_finding_of_the_other(tmp_path: Path) -> None:
    def finding(purl: str) -> dict:
        return {
            "package": {"name": "OpenJPEG", "version": "2.5.4", "purl": purl},
            "vulnerabilities": [{"id": "CVE-2026-3000", "database_specific": {"severity": "High"}}],
            "groups": [{"ids": ["CVE-2026-3000"]}],
        }

    vex = tmp_path / "vex"
    vex.mkdir()
    statement = {**_statement("CVE-2026-3000", PRODUCT, purls=(COPY_A,)), "status": "not_affected"}
    _write_json(vex / "openvex.json", {"statements": [statement]})
    report = _write_json(tmp_path / "scan.json", {"results": [
        {"source": {"type": "native"}, "packages": [finding(COPY_A), finding(COPY_B)]},
    ]})

    result = _run("gate", report, "--vex", vex, "--digests", _digests(tmp_path))

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "CVE-2026-3000 High OpenJPEG 2.5.4 covered (native-scan)",
        "CVE-2026-3000 High OpenJPEG 2.5.4 not covered (native-scan)",
    ]


@pytest.mark.parametrize(("known_purl", "exit_code"), [(BARE_BASE, 1), (COPY_B, 0)])
def test_gate_covers_a_known_issue_only_in_the_form_with_file_name(
    tmp_path: Path, known_purl: str, exit_code: int,
) -> None:
    statement = _statement("CVE-2026-2000", PRODUCT, purls=(COPY_B,))
    known = {**KNOWN, "purl": known_purl, "library": "OpenJPEG", "version": "2.5.4"}

    result = _gate(tmp_path, _finding("Low"), statement, known=[known])

    assert result.returncode == exit_code
    assert result.stdout.splitlines()[1] == (
        "CVE-2026-2000 High OpenJPEG 2.5.4 " + ("covered" if exit_code == 0 else "not covered") + " (known)"
    )


def _identity_of(tmp_path: Path, entry: dict) -> list[dict]:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", {"libraries": [entry]})

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path))

    assert result.returncode == 0, result.stderr
    (component,) = json.loads(sbom.read_text(encoding="utf-8"))["components"]
    return component["evidence"]["identity"]


STATIC = {
    "name": "zlib-ng", "version": "2.3.3", "version_source": "string in the extension", "shipped_by": "numpy",
    "static_in": ["venv/lib/numpy/core/_multiarray_umath.*.so"], "osv": {"none": "no tag in OSV"},
}


def test_sbom_native_marks_a_version_read_from_the_bytes_as_binary_analysis(tmp_path: Path) -> None:
    entry = {**STATIC, "version_check": {"file": "venv/lib/numpy/core/x.so", "pattern": "zlib-ng (\\d+)"}}

    assert _identity_of(tmp_path, entry) == [{
        "field": "version", "concludedValue": "2.3.3", "confidence": 1.0,
        "methods": [{"technique": "binary-analysis", "confidence": 1.0, "value": "string in the extension"}],
    }]


def test_sbom_native_marks_a_pinned_version_as_source_code_analysis_below_full_confidence(tmp_path: Path) -> None:
    entry = {**STATIC, "version_pin": {"checks": [], "source": "grpc tag v1.86.0, submodule 427ec40c"}}

    identity = _identity_of(tmp_path, entry)

    assert identity == [{
        "field": "version", "concludedValue": "2.3.3", "confidence": 0.7,
        "methods": [{"technique": "source-code-analysis", "confidence": 0.7, "value": "grpc tag v1.86.0, submodule 427ec40c"}],
    }]
    assert identity[0]["confidence"] < 1 and identity[0]["methods"][0]["confidence"] < 1


def test_sbom_native_marks_every_pinned_entry_of_the_reviewed_inventory_below_full_confidence(tmp_path: Path) -> None:
    inventory = MAC / "native-libraries.json"
    sbom = _sbom_with(tmp_path, metadata_purl=None)

    result = _run("sbom-native", "--list", inventory, "--sbom", sbom, "--digests", _digests(tmp_path))

    assert result.returncode == 0, result.stderr
    pinned = {(i["name"], i["static_in"][0]) for i in json.loads(inventory.read_text(encoding="utf-8"))["libraries"] if "version_pin" in i}
    seen = set()
    for component in json.loads(sbom.read_text(encoding="utf-8"))["components"]:
        (identity,) = component["evidence"]["identity"]
        key = (component["name"], component["evidence"]["occurrences"][0]["location"])
        if key in pinned:
            seen.add(key)
            assert identity["confidence"] < 1 and identity["methods"][0]["technique"] == "source-code-analysis"
        else:
            assert identity["methods"][0]["technique"] in {"binary-analysis", "other"}
    assert seen == pinned and len(pinned) == 15  # 37 before E5h took the 21 pyarrow pins and the fastar pin out


def test_sbom_native_prefers_the_binary_check_when_an_entry_has_both(tmp_path: Path) -> None:
    entry = {
        **STATIC,
        "version_check": {"file": "venv/lib/numpy/core/x.so", "pattern": "zlib-ng (\\d+)"},
        "version_pin": {"checks": [], "source": "tag 1"},
    }

    assert _identity_of(tmp_path, entry) == [{
        "field": "version", "concludedValue": "2.3.3", "confidence": 1.0,
        "methods": [{"technique": "binary-analysis", "confidence": 1.0, "value": "string in the extension"}],
    }]


def test_sbom_native_lists_the_vendored_code_of_an_entry_as_properties(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    entry = {**STATIC, "vendored": ["xxhash", "date"]}
    listing = _write_json(tmp_path / "native.json", {"libraries": [entry, {**STATIC, "name": "other", "static_in": ["venv/x.so"]}]})

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path))

    assert result.returncode == 0, result.stderr
    first, second = json.loads(sbom.read_text(encoding="utf-8"))["components"]
    assert first["properties"] == [{"name": "vendored", "value": "xxhash"}, {"name": "vendored", "value": "date"}]
    assert "properties" not in second


@pytest.mark.parametrize("vendored", ["xxhash", [""], [3], []])
def test_sbom_native_refuses_a_vendored_list_that_is_not_a_list_of_names(tmp_path: Path, vendored: object) -> None:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", {"libraries": [{**STATIC, "vendored": vendored}]})

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path))

    assert result.returncode != 0 and "vendored must be a list of names" in result.stderr


# -- Rust crates and the Rust standard library in the SBOM ---------------------------------------

MACHO_MAGIC = b"\xcf\xfa\xed\xfe"
REGISTRY = b"/work/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/"
ALPHA = "venv/lib/python3.12/site-packages/alpha/_alpha.abi3.so"
BETA = "venv/lib/python3.12/site-packages/beta/_beta.abi3.so"
ALPHA_Q = "venv%2Flib%2Fpython3.12%2Fsite-packages%2Falpha%2F_alpha.abi3.so"
BETA_Q = "venv%2Flib%2Fpython3.12%2Fsite-packages%2Fbeta%2F_beta.abi3.so"
RUSTC_92 = "ded5c06cf21d2b93bffd5d884aa6e96934ee4234"
RUSTC_100 = "0ef1bc386059596dada8fb65b50425aab2ea637a"
TOOLCHAINS = {RUSTC_92: "1.92.0", RUSTC_100: "1.100.0"}


def _tree(tmp_path: Path, files: dict[str, bytes]) -> Path:
    runtime = tmp_path / "runtime"
    for relative, content in files.items():
        (runtime / relative).parent.mkdir(parents=True, exist_ok=True)
        (runtime / relative).write_bytes(MACHO_MAGIC + content)
    return runtime


def _own_by_paths(tmp_path: Path, runtime: Path) -> Path:
    """Give each dist folder of a fake tree's site-packages a dist-info (METADATA, RECORD of its .so files) and a
    registry_paths_only entry in a rust-crates.json, which is returned: the files have an owner, and the crate list is
    what their bytes show and nothing else."""
    site = runtime / "venv/lib/python3.12/site-packages"
    entries = []
    for folder in sorted(item for item in site.iterdir() if item.is_dir()) if site.is_dir() else []:
        files = [item.relative_to(site).as_posix() for item in sorted(folder.rglob("*.so"))]
        if not files:
            continue
        info = site / f"{folder.name}-1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {folder.name}\nVersion: 1.0\n\nbody\n", encoding="utf-8")
        (info / "RECORD").write_text("".join(f"{name},,\n" for name in files), encoding="utf-8")
        entries.append({
            "dist": folder.name, "version": "1.0",
            "source": {"registry_paths_only": REGISTRY_PATHS_ONLY_TEXT, "sdist": f"{folder.name}-1.0.tar.gz",
                       "sha256": "cd" * 32, "cargo_toml": f"{folder.name}-1.0/Cargo.toml"},
            "dependencies": [["pyo3", "0.29.2"]],
        })
    return _write_json(tmp_path / "owners.json", entries)


REGISTRY_PATHS_ONLY_TEXT = "crate list from registry paths in the binary; no lock file upstream; a lower bound"


def _rust_sbom(tmp_path: Path, files: dict[str, bytes], *, toolchains: dict | None = None,
               runtime_option: bool = True, own: bool = True) -> tuple[subprocess.CompletedProcess, list[dict]]:
    runtime = _tree(tmp_path, files)
    owners = _own_by_paths(tmp_path, runtime) if own else None
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    inventory = {"libraries": []} if toolchains is None else {"libraries": [], "rust_toolchains": toolchains}
    listing = _write_json(tmp_path / "native.json", inventory)
    extra = ["--runtime", runtime, *(["--rust-crates", owners] if owners else [])] if runtime_option else []
    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path), *extra)
    return result, json.loads(sbom.read_text(encoding="utf-8"))["components"]


def _crate_component(name: str, version: str, quoted_version: str, file: str, quoted_file: str) -> dict:
    purl = f"pkg:cargo/{name}@{quoted_version}?file_name={quoted_file}"
    return {
        "type": "library", "name": name, "version": version, "purl": purl, "bom-ref": purl,
        "evidence": {
            "occurrences": [{"location": file}],
            "identity": [{
                "field": "version", "concludedValue": version, "confidence": 1.0,
                "methods": [{"technique": "binary-analysis", "confidence": 1.0, "value": "cargo registry path in the bytes"}],
            }],
        },
    }


def test_sbom_native_adds_one_component_per_crate_and_file_with_the_registry_path_as_evidence(tmp_path: Path) -> None:
    result, components = _rust_sbom(tmp_path, {ALPHA: REGISTRY + b"serde-1.0.200/src/lib.rs"})

    assert result.returncode == 0, result.stderr
    assert components == [_crate_component("serde", "1.0.200", "1.0.200", ALPHA, ALPHA_Q)]


def test_sbom_native_gives_a_crate_in_two_files_two_components(tmp_path: Path) -> None:
    both = REGISTRY + b"serde-1.0.200/src/lib.rs"

    result, components = _rust_sbom(tmp_path, {ALPHA: both, BETA: both})

    assert result.returncode == 0, result.stderr
    assert [item["purl"] for item in components] == [
        f"pkg:cargo/serde@1.0.200?file_name={ALPHA_Q}", f"pkg:cargo/serde@1.0.200?file_name={BETA_Q}",
    ]


def test_sbom_native_writes_the_build_metadata_of_a_crate_version_into_the_purl_encoded(tmp_path: Path) -> None:
    result, components = _rust_sbom(tmp_path, {ALPHA: REGISTRY + b"zstd-sys-2.0.16+zstd.1.5.7/zstd/lib.c"})

    assert result.returncode == 0, result.stderr
    assert components == [_crate_component("zstd-sys", "2.0.16+zstd.1.5.7", "2.0.16%2Bzstd.1.5.7", ALPHA, ALPHA_Q)]


def test_sbom_native_without_a_runtime_adds_no_crate(tmp_path: Path) -> None:
    result, components = _rust_sbom(tmp_path, {ALPHA: REGISTRY + b"serde-1.0.200/src/lib.rs"}, runtime_option=False)

    assert result.returncode == 0, result.stderr
    assert components == []


def test_sbom_native_with_crates_run_twice_keeps_one_component_per_purl(tmp_path: Path) -> None:
    runtime = _tree(tmp_path, {ALPHA: REGISTRY + b"serde-1.0.200/src/lib.rs"})
    owners = _own_by_paths(tmp_path, runtime)
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", {"libraries": []})
    args = ["sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path), "--runtime", runtime,
            "--rust-crates", owners]

    assert _run(*args).returncode == 0
    assert _run(*args).returncode == 0

    assert len(json.loads(sbom.read_text(encoding="utf-8"))["components"]) == 1


def _std_component(version: str, commit: str, file_quoted: str, file: str) -> dict:
    purl = (f"pkg:generic/rust-std@{version}?file_name={file_quoted}"
            f"&vcs_url=git%2Bhttps%3A%2F%2Fgithub.com%2Frust-lang%2Frust%40{commit}")
    return {
        "type": "library", "name": "rust-std", "version": version, "purl": purl, "bom-ref": purl,
        "evidence": {
            "occurrences": [{"location": file}],
            "identity": [{
                "field": "version", "concludedValue": version, "confidence": 1.0,
                "methods": [{
                    "technique": "binary-analysis", "confidence": 1.0,
                    "value": "rustc commit in the bytes, equal to the release tag's commit",
                }],
            }],
        },
    }


def test_sbom_native_gives_a_known_rustc_commit_one_rust_std_component_per_file(tmp_path: Path) -> None:
    text = b"/rustc/" + RUSTC_92.encode() + b"/library/core/src/fmt/mod.rs\0/rustc/" + RUSTC_92.encode() + b"/library/std/src/io.rs"

    result, components = _rust_sbom(tmp_path, {ALPHA: text, BETA: text}, toolchains=TOOLCHAINS)

    assert result.returncode == 0, result.stderr
    assert components == [
        _std_component("1.92.0", RUSTC_92, ALPHA_Q, ALPHA),
        _std_component("1.92.0", RUSTC_92, BETA_Q, BETA),
    ]


def test_sbom_native_gives_two_toolchains_in_one_file_two_components(tmp_path: Path) -> None:
    text = b"/rustc/" + RUSTC_100.encode() + b"/library/core/src/a.rs\0/rustc/" + RUSTC_92.encode() + b"/library/std/src/b.rs"

    result, components = _rust_sbom(tmp_path, {ALPHA: text}, toolchains=TOOLCHAINS)

    assert result.returncode == 0, result.stderr
    assert [(item["name"], item["version"]) for item in components] == [("rust-std", "1.100.0"), ("rust-std", "1.92.0")]


@pytest.mark.parametrize("table", [None, {RUSTC_100: "1.100.0"}])
def test_sbom_native_fails_for_a_rustc_commit_that_the_table_does_not_know_and_names_it(tmp_path: Path, table: dict | None) -> None:
    text = b"/rustc/" + RUSTC_92.encode() + b"/library/core/src/a.rs"

    result, _ = _rust_sbom(tmp_path, {ALPHA: text}, toolchains=table)

    assert result.returncode == 1
    assert RUSTC_92 in result.stderr and ALPHA in result.stderr


def test_sbom_native_fails_when_the_runtime_folder_does_not_exist(tmp_path: Path) -> None:
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", {"libraries": []})

    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path),
                  "--runtime", tmp_path / "missing")

    assert result.returncode == 1
    assert "missing" in result.stderr


# -- the commit phrase in every form (vex-stamp) ---------------------------------------------------

@pytest.mark.parametrize("phrase", [
    "source commit {}", "source  commit  {}", "source\ncommit\n{}", "source commit\n{}", "source\tcommit\t{}",
    "Source commit {}", "SOURCE COMMIT {}", "source-commit {}", "source-commit: {}", "source commit: {}",
    "source commit:{}", "source commit:\n  {}", "source commit {}.", "(source commit {})", "source commit {},",
])
def test_vex_stamp_passes_the_builds_commit_in_every_form_of_the_phrase(tmp_path: Path, phrase: str) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), impact_statement=phrase.format(COMMIT))

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("phrase", [
    "source  commit  {}", "source\ncommit\n{}", "source\tcommit\t{}", "Source commit {}", "SOURCE-COMMIT: {}",
    "source-commit: {}", "source commit:\n{}", "Checked in\nsource commit\n{}.",
])
@pytest.mark.parametrize("other", [OTHER_COMMIT, COMMIT[:7] + "0" * 33])
def test_vex_stamp_refuses_another_commit_in_every_form_of_the_phrase_and_names_the_statement_and_token(
    tmp_path: Path, phrase: str, other: str,
) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), status_notes=phrase.format(other))

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [f"CVE-2026-3000: the text names source commit {other}, this build is {COMMIT}"]
    assert not (tmp_path / "stamped.json").exists()


@pytest.mark.parametrize("token", [COMMIT + "a", COMMIT[:39], COMMIT[:12], COMMIT[:7], COMMIT + "0123456789abcdef", COMMIT.upper()])
@pytest.mark.parametrize("phrase", ["source commit {}", "source  commit:  {}", "Source-Commit\n{}"])
def test_vex_stamp_refuses_a_token_that_is_not_exactly_the_builds_commit(tmp_path: Path, token: str, phrase: str) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), action_statement=phrase.format(token) + ".")

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [f"CVE-2026-3000: the text names source commit {token}, this build is {COMMIT}"]


def test_vex_stamp_does_not_read_a_word_that_ends_in_source_as_the_phrase(tmp_path: Path) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), impact_statement=f"open resource commit {OTHER_COMMIT}; source commit {COMMIT}")

    assert _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement).returncode == 0


# -- the fix lookup reads every report; a malformed affected entry is a readable error --------------

FIX_AFFECTED = [{"ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "1.3"}]}]}]
OTHER_PURL = "pkg:pypi/other@2.0"


def _gate_reports(tmp_path: Path, *reports: dict, statements: list[dict] | None = None) -> subprocess.CompletedProcess:
    vex = _write_json(tmp_path / "openvex.json", {"statements": statements or []})
    files = [_write_json(tmp_path / f"report{number}.json", report) for number, report in enumerate(reports)]
    return _run("gate", *files, "--vex", vex, "--digests", _digests(tmp_path))


def _covered_by_vex(vuln: str, purl: str) -> dict:
    return {"vulnerability": {"name": vuln}, "products": [{"@id": PRODUCT, "subcomponents": [{"@id": purl}]}], "status": "not_affected"}


def test_gate_blocks_a_finding_of_one_report_whose_fixed_record_is_only_in_another_report(tmp_path: Path) -> None:
    first = {"results": [{"packages": [_finding("Low")]}]}
    second_package = {
        "package": {"name": "other", "version": "2.0", "purl": OTHER_PURL},
        "vulnerabilities": [{"id": "GHSA-xxxx-xxxx-xxxx", "database_specific": {"severity": "Low"}, "affected": FIX_AFFECTED}],
        "groups": [{"ids": ["GHSA-xxxx-xxxx-xxxx"]}],
    }
    second = {"results": [{"packages": [second_package]}]}
    statements = [_covered_by_vex("GHSA-xxxx-xxxx-xxxx", OTHER_PURL)]

    result = _gate_reports(tmp_path, first, second, statements=statements)

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "GHSA-xxxx-xxxx-xxxx Low example 1.2 not covered, fix known (osv-scanner)",
        "GHSA-xxxx-xxxx-xxxx Low other 2.0 covered (osv-scanner)",
    ]
    # the same finding alone has no fix known, so a Low finding does not block
    assert _gate_reports(tmp_path, first).returncode == 0


@pytest.mark.parametrize("affected", [
    [None], ["text"], "text", {"ranges": []},
    [{"ranges": "text"}], [{"ranges": [None]}], [{"ranges": {"events": []}}],
    [{"ranges": [{"events": "text"}]}], [{"ranges": [{"events": [None]}]}], [{"ranges": [{"events": ["fixed"]}]}],
])
def test_gate_refuses_a_malformed_affected_entry_with_the_report_and_the_record_id(tmp_path: Path, affected: object) -> None:
    finding = _finding("Low")
    finding["vulnerabilities"][0]["affected"] = affected

    result = _gate_reports(tmp_path, {"results": [{"packages": [finding]}]})

    assert result.returncode == 1
    assert result.stderr.startswith("report0.json: record GHSA-xxxx-xxxx-xxxx: ")
    assert "Traceback" not in result.stderr and result.stdout == ""


def test_gate_names_the_report_that_holds_the_malformed_record(tmp_path: Path) -> None:
    good = {"results": [{"packages": [_finding("Low")]}]}
    bad = _finding("Low")
    bad["vulnerabilities"][0] = {**bad["vulnerabilities"][0], "id": "OSV-BAD-1", "affected": [None]}
    bad["groups"] = [{"ids": ["OSV-BAD-1"]}]

    result = _gate_reports(tmp_path, good, {"results": [{"packages": [bad]}]})

    assert result.returncode == 1
    assert result.stderr.startswith("report1.json: record OSV-BAD-1: ")


def test_gate_accepts_a_record_without_affected_ranges_or_events(tmp_path: Path) -> None:
    finding = _finding("Low")
    finding["vulnerabilities"][0]["affected"] = [{"package": {"name": "example"}}, {"ranges": [{"type": "GIT"}]}]

    assert _gate_reports(tmp_path, {"results": [{"packages": [finding]}]}).returncode == 0


# -- the crate lists of the Rust modules: bytes, the wheel's own SBOM, the sdist's Cargo.lock ------------------

SITE = "venv/lib/python3.12/site-packages"
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
GIT_REF = "git+https://github.com/example/hub?rev=fda205e21db9be05bc0de80c73f82eca75d620a2#1.1.0"
PATH_REF = "path+file:///Users/runner/work/kernels/kernels-common#0.19.1"
REGISTRY_PATHS_ONLY = "crate list from registry paths in the binary; no lock file upstream; a lower bound"
SBOM_PATH = f"{SITE}/alpha-1.0.dist-info/sboms/alpha.cyclonedx.json"
GAMMA_SO = "gamma/_gamma.abi3.so"


def _cargo(name: str, version: str, *, scope: str | None = "required", ref: str | None = None, purl: str | None = None) -> dict:
    component = {
        "type": "library", "bom-ref": ref or f"{CRATES_IO}#{name}@{version}", "name": name, "version": version,
        "purl": purl or f"pkg:cargo/{name}@{version}",
    }
    if scope is not None:
        component["scope"] = scope
    return component


def _cdx(*components: dict, tool: str = "cargo-cyclonedx") -> dict:
    return {
        "bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
        "metadata": {"tools": [{"vendor": "CycloneDX", "name": tool, "version": "0.5.9"}]},
        "components": list(components),
    }


def _dist(runtime: Path, dist: str, version: str, files: dict[str, bytes], sboms: dict[str, object] | None = None,
          *, record: bool = True) -> None:
    """A dist-info with METADATA, RECORD and SBOMs, and its Mach-O files (names relative to site-packages)."""
    site = runtime / SITE
    info = site / f"{dist}-{version}.dist-info"
    (info / "sboms").mkdir(parents=True, exist_ok=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n\nbody\n", encoding="utf-8")
    rows = [f"{info.name}/METADATA,,"]
    for relative, content in files.items():
        (site / relative).parent.mkdir(parents=True, exist_ok=True)
        (site / relative).write_bytes(MACHO_MAGIC + content)
        rows.append(f"{relative},sha256=x,1")
    for name, document in (sboms or {}).items():
        (info / "sboms" / name).write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        rows.append(f"{info.name}/sboms/{name},,")
    if record:
        (info / "RECORD").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _lock_entry(dist: str, version: str, crates: list[tuple[str, str]], first_party: list[tuple[str, str]] = ()) -> dict:
    return {
        "dist": dist, "version": version,
        "source": {"sdist": f"{dist}-{version}.tar.gz", "sha256": "ab" * 32, "lock": f"{dist}-{version}/Cargo.lock"},
        "crates": [list(item) for item in crates], "first_party": [list(item) for item in first_party],
    }


def _paths_only_entry(dist: str, version: str) -> dict:
    return {
        "dist": dist, "version": version,
        "source": {"registry_paths_only": REGISTRY_PATHS_ONLY, "sdist": f"{dist}-{version}.tar.gz", "sha256": "cd" * 32,
                   "cargo_toml": f"{dist}-{version}/Cargo.toml"},
        "dependencies": [["pyo3", "0.29.2"]],
    }


def _sbom_native(tmp_path: Path, runtime: Path, entries: list[dict] | None = None) -> tuple[subprocess.CompletedProcess, list[dict]]:
    rust_crates = _write_json(tmp_path / "rust-crates.json", entries or [])
    sbom = _sbom_with(tmp_path, metadata_purl=None)
    listing = _write_json(tmp_path / "native.json", {"libraries": []})
    result = _run("sbom-native", "--list", listing, "--sbom", sbom, "--digests", _digests(tmp_path),
                  "--runtime", runtime, "--rust-crates", rust_crates)
    return result, json.loads(sbom.read_text(encoding="utf-8"))["components"]


def _crates_of(components: list[dict], file: str | None = None) -> list[tuple[str, str]]:
    return [
        (item["name"], item["version"]) for item in components
        if item["purl"].startswith("pkg:cargo/") and (file is None or item["evidence"]["occurrences"][0]["location"] == file)
    ]


def _methods(component: dict) -> list[str]:
    return [method["value"] for method in component["evidence"]["identity"][0]["methods"]]


def _alpha(tmp_path: Path, *components: dict, bytes_: bytes = b"", extra: dict[str, bytes] | None = None) -> Path:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": bytes_, **(extra or {})}, {"alpha.cyclonedx.json": _cdx(*components)})
    return runtime


def test_wheel_sbom_crates_join_the_sbom_with_excluded_skipped_and_required_taken(tmp_path: Path) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200"), _cargo("trybuild", "1.0.1", scope="excluded"))

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("serde", "1.0.200")]
    assert components[0]["purl"] == f"pkg:cargo/serde@1.0.200?file_name={ALPHA_Q}"


@pytest.mark.parametrize("scope", ["optional", None])
def test_wheel_sbom_crates_of_scope_optional_or_without_a_scope_count(tmp_path: Path, scope: str | None) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200", scope=scope))

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("serde", "1.0.200")]
    assert f"scope {scope or 'not set'})" in _methods(components[0])[0]


def test_a_cyclonedx_file_without_cargo_components_adds_nothing(tmp_path: Path) -> None:
    other = {"type": "library", "name": "libjpeg-turbo", "version": "3.2.0", "purl": "pkg:generic/libjpeg-turbo@3.2.0"}
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""}, {"a.cdx.json": _cdx(other), "b.cdx.json": _cdx()})

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert components == []


def test_path_and_git_crates_are_in_the_sbom_with_their_source_kind_from_the_bom_ref(tmp_path: Path) -> None:
    runtime = _alpha(
        tmp_path, _cargo("serde", "1.0.200"), _cargo("alpha-common", "0.19.1", ref=PATH_REF), _cargo("hub", "1.1.0", ref=GIT_REF),
    )

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("alpha-common", "0.19.1"), ("hub", "1.1.0"), ("serde", "1.0.200")]


@pytest.mark.parametrize("ref", ["registry-less", None, "http+https://example.com#x@1", ""])
def test_a_cargo_component_with_another_source_kind_fails_and_names_the_file(tmp_path: Path, ref: str | None) -> None:
    component = _cargo("serde", "1.0.200")
    if ref is None:
        del component["bom-ref"]
    else:
        component["bom-ref"] = ref
    runtime = _alpha(tmp_path, component)

    result, _ = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1
    assert SBOM_PATH in result.stderr and "serde 1.0.200" in result.stderr


@pytest.mark.parametrize("broken", [{"version": None}, {"version": ""}, {"name": None}, {"name": ""}])
def test_a_cargo_component_without_a_name_or_a_version_fails_and_names_the_file(tmp_path: Path, broken: dict) -> None:
    component = {**_cargo("serde", "1.0.200"), **broken}
    for key in [key for key, value in broken.items() if value is None]:
        del component[key]
    runtime = _alpha(tmp_path, component)

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1
    assert SBOM_PATH in result.stderr and "no name or no version" in result.stderr


def test_a_component_without_a_version_in_an_excluded_scope_still_fails_only_when_taken(tmp_path: Path) -> None:
    broken = {**_cargo("trybuild", "1"), "scope": "excluded"}
    del broken["version"]
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200"), broken)

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("serde", "1.0.200")]


def test_an_sbom_that_is_not_json_fails_and_names_the_file(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""}, {"alpha.cyclonedx.json": "{not json"})

    result, _ = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1
    assert SBOM_PATH in result.stderr and "JSON" in result.stderr


@pytest.mark.parametrize("document", [{"bomFormat": "SPDX", "components": []}, {"components": []}, [], "text"])
def test_an_sbom_that_is_not_cyclonedx_fails_and_names_the_file(tmp_path: Path, document: object) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""}, {"alpha.cyclonedx.json": json.dumps(document)})

    result, _ = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1
    assert SBOM_PATH in result.stderr and "CycloneDX" in result.stderr


def test_the_sbom_crates_go_to_every_mach_o_of_the_dist_and_to_no_other_file(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b"", "alpha/_second.so": b"", "alpha/data.txt": b"text"},
          {"alpha.cyclonedx.json": _cdx(_cargo("serde", "1.0.200"))})
    _dist(runtime, "beta", "2.0", {"beta/_beta.abi3.so": REGISTRY + b"tiny-2.0.0/a.rs"},
          {"beta.cyclonedx.json": _cdx(_cargo("tiny", "2.0.0"))})
    (runtime / SITE / "stray.so").write_bytes(MACHO_MAGIC)
    (runtime / SITE / "alpha" / "data.txt").write_bytes(b"text, no Mach-O magic")

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert _crates_of(components, f"{SITE}/alpha/_alpha.abi3.so") == [("serde", "1.0.200")]
    assert _crates_of(components, f"{SITE}/alpha/_second.so") == [("serde", "1.0.200")]
    assert _crates_of(components, f"{SITE}/beta/_beta.abi3.so") == [("tiny", "2.0.0")]
    assert len(_crates_of(components)) == 3


def test_a_dist_with_cargo_components_but_no_mach_o_in_its_record_fails_and_names_it(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/notes.txt": b"x"}, {"alpha.cyclonedx.json": _cdx(_cargo("serde", "1.0.200"))})
    (runtime / SITE / "alpha" / "notes.txt").write_bytes(b"plain text, no magic")

    result, _ = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1
    assert "alpha-1.0.dist-info" in result.stderr and "no Mach-O" in result.stderr


def test_a_mach_o_that_the_record_does_not_list_gets_no_sbom_crate(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""}, {"alpha.cyclonedx.json": _cdx(_cargo("serde", "1.0.200"))})
    (runtime / SITE / "alpha" / "_unlisted.so").write_bytes(MACHO_MAGIC)

    _, components = _sbom_native(tmp_path, runtime)

    assert _crates_of(components, f"{SITE}/alpha/_unlisted.so") == []


def test_a_mach_o_with_registry_paths_whose_dist_has_neither_a_wheel_sbom_nor_an_entry_fails_and_names_it(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs"})

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1
    assert f"{SITE}/alpha/_alpha.abi3.so" in result.stderr and "alpha" in result.stderr
    assert "neither a wheel SBOM" in result.stderr


def test_a_dist_with_no_crate_list_and_no_registry_paths_is_fine(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b"plain"})

    result, components = _sbom_native(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert components == []


def test_a_lock_entry_gives_its_crates_to_the_mach_o_of_its_dist(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs"})
    entry = _lock_entry("alpha", "1.0", [("serde", "1.0.200"), ("tiny", "2.0.0")], [("alpha-core", "1.0.0")])

    result, components = _sbom_native(tmp_path, runtime, [entry])

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("serde", "1.0.200"), ("tiny", "2.0.0")]
    lock = f"Cargo.lock alpha-1.0/Cargo.lock in alpha-1.0.tar.gz (sha256 {'ab' * 32})"
    assert _methods(components[0]) == ["cargo registry path in the bytes", lock]
    assert _methods(components[1]) == [lock]


def test_an_entry_names_the_dist_in_any_spelling_of_its_name(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "oss_harmony", "1.0", {"oss_harmony/_x.so": b""})
    entry = _lock_entry("oss-harmony", "1.0", [("serde", "1.0.200")])

    result, components = _sbom_native(tmp_path, runtime, [entry])

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("serde", "1.0.200")]


def test_an_entry_whose_version_differs_from_the_installed_dist_info_fails(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.1", {"alpha/_alpha.abi3.so": b""})

    result, _ = _sbom_native(tmp_path, runtime, [_lock_entry("alpha", "1.0", [("serde", "1.0.200")])])

    assert result.returncode == 1
    assert "alpha" in result.stderr and "1.0" in result.stderr and "1.1" in result.stderr


def test_an_entry_for_a_dist_that_is_not_installed_is_ignored(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""})

    result, components = _sbom_native(tmp_path, runtime, [_lock_entry("gamma", "9.9", [("serde", "1.0.200")])])

    assert result.returncode == 0, result.stderr
    assert components == []


def test_a_dist_with_an_entry_but_no_mach_o_in_its_record_fails(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {})

    result, _ = _sbom_native(tmp_path, runtime, [_lock_entry("alpha", "1.0", [("serde", "1.0.200")])])

    assert result.returncode == 1
    assert "alpha-1.0.dist-info" in result.stderr


@pytest.mark.parametrize("entry", [_lock_entry("alpha", "1.0", [("tiny", "2.0.0")])], ids=["lock"])
def test_a_crate_that_the_bytes_show_and_the_lock_does_not_list_fails_naming_file_crate_and_list(tmp_path: Path, entry: dict) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs"})

    result, _ = _sbom_native(tmp_path, runtime, [entry])

    assert result.returncode == 1
    assert f"{SITE}/alpha/_alpha.abi3.so" in result.stderr and "serde 1.0.200" in result.stderr
    assert "Cargo.lock alpha-1.0/Cargo.lock in alpha-1.0.tar.gz" in result.stderr


def test_a_crate_that_the_bytes_show_and_the_wheel_sbom_does_not_list_fails_naming_file_crate_and_list(tmp_path: Path) -> None:
    runtime = _alpha(tmp_path, _cargo("tiny", "2.0.0"), bytes_=REGISTRY + b"serde-1.0.200/src/lib.rs")

    result, _ = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1
    assert f"{SITE}/alpha/_alpha.abi3.so" in result.stderr and "serde 1.0.200" in result.stderr
    assert f"wheel SBOM {SBOM_PATH}" in result.stderr


def test_a_crate_that_the_bytes_show_in_another_version_than_the_list_fails(tmp_path: Path) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.199"), bytes_=REGISTRY + b"serde-1.0.200/src/lib.rs")

    result, _ = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1 and "serde 1.0.200" in result.stderr


def test_a_crate_that_the_bytes_show_but_the_sbom_marks_excluded_fails(tmp_path: Path) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200", scope="excluded"), _cargo("tiny", "2.0.0"),
                     bytes_=REGISTRY + b"serde-1.0.200/src/lib.rs")

    result, _ = _sbom_native(tmp_path, runtime)

    assert result.returncode == 1 and "serde 1.0.200" in result.stderr


def test_a_module_with_registry_paths_only_is_exempt_from_the_listed_check(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs"})

    result, components = _sbom_native(tmp_path, runtime, [_paths_only_entry("alpha", "1.0")])

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("serde", "1.0.200")]
    assert _methods(components[0]) == ["cargo registry path in the bytes"]


def test_a_paths_only_entry_whose_version_differs_from_the_installed_dist_info_fails(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.1", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs"})

    result, _ = _sbom_native(tmp_path, runtime, [_paths_only_entry("alpha", "1.0")])

    assert result.returncode == 1


def test_the_evidence_names_every_source_that_gave_a_crate(tmp_path: Path) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200"), _cargo("tiny", "2.0.0"), bytes_=REGISTRY + b"serde-1.0.200/src/lib.rs")
    entry = _lock_entry("alpha", "1.0", [("serde", "1.0.200")])

    result, components = _sbom_native(tmp_path, runtime, [entry])

    assert result.returncode == 0, result.stderr
    serde, tiny = components
    assert _methods(serde) == [
        "cargo registry path in the bytes",
        f"wheel SBOM {SBOM_PATH} (cargo-cyclonedx, scope required)",
        f"Cargo.lock alpha-1.0/Cargo.lock in alpha-1.0.tar.gz (sha256 {'ab' * 32})",
    ]
    assert [method["technique"] for method in serde["evidence"]["identity"][0]["methods"]] == [
        "binary-analysis", "manifest-analysis", "manifest-analysis",
    ]
    assert _methods(tiny) == [f"wheel SBOM {SBOM_PATH} (cargo-cyclonedx, scope required)"]


def test_a_version_with_build_metadata_round_trips_through_every_source(tmp_path: Path) -> None:
    version = "2.0.16+zstd.1.5.7"
    runtime = _alpha(tmp_path, _cargo("zstd-sys", version), bytes_=REGISTRY + f"zstd-sys-{version}/zstd/lib.c".encode())

    result, components = _sbom_native(tmp_path, runtime, [_lock_entry("alpha", "1.0", [("zstd-sys", version)])])

    assert result.returncode == 0, result.stderr
    assert len(components) == 1 and components[0]["version"] == version
    assert components[0]["purl"] == f"pkg:cargo/zstd-sys@2.0.16%2Bzstd.1.5.7?file_name={ALPHA_Q}"
    assert unquote(components[0]["purl"].split("@", 1)[1].split("?", 1)[0]) == version
    assert len(_methods(components[0])) == 3


def test_a_lock_version_with_build_metadata_reaches_the_sbom_whole(tmp_path: Path) -> None:
    version = "2.0.16+zstd.1.5.7"
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""})

    _, components = _sbom_native(tmp_path, runtime, [_lock_entry("alpha", "1.0", [("zstd-sys", version)])])

    assert components[0]["purl"] == f"pkg:cargo/zstd-sys@2.0.16%2Bzstd.1.5.7?file_name={ALPHA_Q}"


def test_the_sbom_fails_for_a_file_with_registry_paths_that_no_dist_info_lists(tmp_path: Path) -> None:
    # E4i kept the bytes-only crates here; E4j rule 1 fails it, so a green SBOM is not a lower bound
    result, components = _rust_sbom(tmp_path, {ALPHA: REGISTRY + b"serde-1.0.200/src/lib.rs"}, own=False)

    assert result.returncode == 1
    assert ALPHA in result.stderr and "no dist-info RECORD lists the file" in result.stderr
    assert components == []


def _module(name: str = "mac_supply_chain_e4i"):
    spec = importlib.util.spec_from_file_location(name, MAC / "supply_chain.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_collect_crates_returns_the_union_in_its_old_shape_and_the_companion_gives_each_triples_sources(tmp_path: Path) -> None:
    supply_chain = _module()
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200"), _cargo("tiny", "2.0.0"), bytes_=REGISTRY + b"serde-1.0.200/src/lib.rs")
    rust_crates = _write_json(tmp_path / "rust-crates.json", [_lock_entry("alpha", "1.0", [("serde", "1.0.200"), ("zed", "3.0.0")])])

    triples = supply_chain.collect_crates(runtime, rust_crates)
    sources = supply_chain.collect_crate_sources(runtime, rust_crates)

    file = f"{SITE}/alpha/_alpha.abi3.so"
    assert triples == [(file, "serde", "1.0.200"), (file, "tiny", "2.0.0"), (file, "zed", "3.0.0")]
    assert list(sources) == sorted(sources) == triples
    assert [[item["kind"] for item in sources[triple]] for triple in triples] == [["bytes", "sbom", "lock"], ["sbom"], ["lock"]]


def test_collect_crates_fails_for_a_file_with_registry_paths_that_no_dist_info_lists(tmp_path: Path) -> None:
    # E4i returned the bytes' crates here; E4j rule 1 fails it
    supply_chain = _module()
    runtime = _tree(tmp_path, {ALPHA: REGISTRY + b"serde-1.0.200/src/lib.rs"})

    with pytest.raises(ValueError, match=ALPHA):
        supply_chain.collect_crates(runtime)


# -- the scan queries each registry crate version once and leaves path and git crates unqueried -------------

class _CrateOSV:
    def __init__(self) -> None:
        self.queries: list[tuple[str, str]] = []

    def __call__(self, request, *, timeout):
        assert request.full_url == "https://api.osv.dev/v1/querybatch"
        queries = json.loads(request.data)["queries"]
        self.queries += [(item["package"]["name"], item["version"]) for item in queries]
        return io.BytesIO(json.dumps({"results": [{} for _ in queries]}).encode())


def _scan_crates(tmp_path: Path, runtime: Path, entries: list[dict] | None = None, capsys=None) -> tuple[int, dict, _CrateOSV]:
    supply_chain = _module()
    opener = _CrateOSV()
    inventory = _write_json(tmp_path / "native.json", {"libraries": []})
    rust_crates = _write_json(tmp_path / "rust-crates.json", entries or [])
    output = tmp_path / "native-osv.json"
    code = supply_chain.main(["native-scan", str(inventory), str(output), "--runtime", str(runtime), "--rust-crates", str(rust_crates)],
                             opener=opener)
    return code, json.loads(output.read_text(encoding="utf-8")) if output.exists() else {}, opener


def test_the_scan_queries_every_distinct_registry_crate_version_of_the_three_sources_once(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs", "alpha/_two.so": b""},
          {"alpha.cyclonedx.json": _cdx(_cargo("serde", "1.0.200"), _cargo("tiny", "2.0.0"), _cargo("skip", "1.0.0", scope="excluded"))})
    _dist(runtime, "beta", "1.0", {"beta/_beta.abi3.so": b""})
    entry = _lock_entry("beta", "1.0", [("serde", "1.0.200"), ("zed", "3.0.0")])

    code, report, opener = _scan_crates(tmp_path, runtime, [entry])

    assert code == 0
    assert opener.queries == [("serde", "1.0.200"), ("tiny", "2.0.0"), ("zed", "3.0.0")]
    assert report["unscanned"] == []


def test_the_scan_leaves_path_and_git_crates_unqueried_and_lists_them_as_unscanned_with_their_source(tmp_path: Path, capsys) -> None:
    runtime = _alpha(
        tmp_path, _cargo("serde", "1.0.200"), _cargo("alpha-common", "0.19.1", ref=PATH_REF), _cargo("hub", "1.1.0", ref=GIT_REF),
    )

    code, report, opener = _scan_crates(tmp_path, runtime)

    assert code == 0
    assert opener.queries == [("serde", "1.0.200")]
    file = f"{SITE}/alpha/_alpha.abi3.so"
    assert [(item["name"], item["version"], item["file"], item["source"]) for item in report["unscanned"]] == [
        ("alpha-common", "0.19.1", file, PATH_REF), ("hub", "1.1.0", file, GIT_REF),
    ]
    assert "rev=fda205e21db9be05bc0de80c73f82eca75d620a2" in report["unscanned"][1]["source"]
    assert "https://github.com/example/hub" in report["unscanned"][1]["source"]
    assert all(item["reason"] for item in report["unscanned"])


def test_the_summary_line_gives_the_counts_per_source(tmp_path: Path, capsys) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs"},
          {"alpha.cyclonedx.json": _cdx(_cargo("serde", "1.0.200"), _cargo("tiny", "2.0.0"), _cargo("alpha-common", "0.19.1", ref=PATH_REF))})
    _dist(runtime, "beta", "1.0", {"beta/_beta.abi3.so": b""})
    entry = _lock_entry("beta", "1.0", [("serde", "1.0.200"), ("zed", "3.0.0")])

    code, _, _ = _scan_crates(tmp_path, runtime, [entry])

    assert code == 0
    line = next(item for item in capsys.readouterr().out.splitlines() if item.startswith("Rust crates:"))
    assert line == (
        "Rust crates: 4 copies of 3 crate versions queried, 0 advisories; "
        "copies by source: registry paths in the bytes 1, wheel SBOMs 3, Cargo.lock files 2; not queried (path or git): 1"
    )


def test_the_scan_fails_for_a_file_whose_dist_has_no_crate_list(tmp_path: Path, capsys) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": REGISTRY + b"serde-1.0.200/src/lib.rs"})

    code, _, opener = _scan_crates(tmp_path, runtime)

    assert code == 1
    assert opener.queries == []
    assert f"{SITE}/alpha/_alpha.abi3.so" in capsys.readouterr().err


# -- lock-crates reads the entry from the tarball --------------------------------------------------

LOCK_TEXT = """version = 4

[[package]]
name = "zeta"
version = "0.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "aa"

[[package]]
name = "alpha-core"
version = "1.0.0"
dependencies = ["zeta"]

[[package]]
name = "zstd-sys"
version = "2.0.16+zstd.1.5.7"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "serde"
version = "1.0.200"
source = "registry+https://github.com/rust-lang/crates.io-index"
"""
TOML_TEXT = """[package]
name = "alpha"

[dependencies]
pyo3 = { version = "0.29.2", optional = true, features = ["macros"] }
regex = "1.13.1"
"""


def _sdist(tmp_path: Path, members: dict[str, str], name: str = "alpha-1.0.tar.gz") -> tuple[Path, str]:
    path = tmp_path / "sdists" / name
    path.parent.mkdir(exist_ok=True)
    with tarfile.open(path, "w:gz") as archive:
        for member, text in members.items():
            data = text.encode()
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def test_lock_crates_prints_the_registry_crates_sorted_and_the_workspace_crates_as_first_party(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": LOCK_TEXT})

    result = _run("lock-crates", sdist, "--sha256", sha, "--lock", "alpha-1.0/Cargo.lock")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "dist": "alpha", "version": "1.0",
        "source": {"sdist": "alpha-1.0.tar.gz", "sha256": sha, "lock": "alpha-1.0/Cargo.lock"},
        "crates": [["serde", "1.0.200"], ["zeta", "0.1.0"], ["zstd-sys", "2.0.16+zstd.1.5.7"]],
        "first_party": [["alpha-core", "1.0.0"]],
    }


def test_lock_crates_takes_the_dist_name_and_version_from_the_sdist_name(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"x/Cargo.lock": LOCK_TEXT}, name="outlines_core-0.2.14.tar.gz")

    entry = json.loads(_run("lock-crates", sdist, "--sha256", sha, "--lock", "x/Cargo.lock").stdout)

    assert (entry["dist"], entry["version"]) == ("outlines_core", "0.2.14")


def test_lock_crates_refuses_a_wrong_sha256(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": LOCK_TEXT})

    result = _run("lock-crates", sdist, "--sha256", "0" * 64, "--lock", "alpha-1.0/Cargo.lock")

    assert result.returncode == 1 and result.stdout == ""
    assert sha in result.stderr and "SHA-256" in result.stderr


@pytest.mark.parametrize("sha", ["", "ABC", "0" * 63, "A" * 64])
def test_lock_crates_refuses_a_sha256_that_is_not_64_lowercase_hexadecimal_characters(tmp_path: Path, sha: str) -> None:
    sdist, _ = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": LOCK_TEXT})

    result = _run("lock-crates", sdist, "--sha256", sha, "--lock", "alpha-1.0/Cargo.lock")

    assert result.returncode != 0 and result.stdout == ""


def test_lock_crates_refuses_a_missing_member(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": LOCK_TEXT})

    result = _run("lock-crates", sdist, "--sha256", sha, "--lock", "alpha-1.0/rust/Cargo.lock")

    assert result.returncode == 1 and result.stdout == ""
    assert "has no member alpha-1.0/rust/Cargo.lock" in result.stderr


def test_lock_crates_reads_the_member_and_extracts_nothing(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": LOCK_TEXT, "alpha-1.0/extra.txt": "x", "../escape.txt": "x"})
    work = tmp_path / "work"
    work.mkdir()

    result = subprocess.run([sys.executable, "-I", "-B", str(MAC / "supply_chain.py"), "lock-crates", str(sdist), "--sha256", sha,
                             "--lock", "alpha-1.0/Cargo.lock"], cwd=work, capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert list(work.iterdir()) == [] and sorted(p.name for p in tmp_path.iterdir()) == ["sdists", "work"]
    assert sorted(p.name for p in sdist.parent.iterdir()) == ["alpha-1.0.tar.gz"]


@pytest.mark.parametrize("source", ['source = "git+https://github.com/example/hub?rev=abc#abc"', 'source = "path+file:///x"'])
def test_lock_crates_refuses_a_package_from_neither_a_registry_nor_the_workspace(tmp_path: Path, source: str) -> None:
    text = f'version = 4\n\n[[package]]\nname = "hub"\nversion = "1.1.0"\n{source}\n'
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": text})

    result = _run("lock-crates", sdist, "--sha256", sha, "--lock", "alpha-1.0/Cargo.lock")

    assert result.returncode == 1 and "hub 1.1.0" in result.stderr


def test_lock_crates_refuses_text_that_is_not_a_lock(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": "not = [toml"})

    result = _run("lock-crates", sdist, "--sha256", sha, "--lock", "alpha-1.0/Cargo.lock")

    assert result.returncode == 1 and "Cargo.lock" in result.stderr


def test_lock_crates_without_a_lock_file_prints_the_dependency_requirements_and_the_reason(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.toml": TOML_TEXT})

    result = _run("lock-crates", sdist, "--sha256", sha, "--cargo-toml", "alpha-1.0/Cargo.toml")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "dist": "alpha", "version": "1.0",
        "source": {"registry_paths_only": REGISTRY_PATHS_ONLY, "sdist": "alpha-1.0.tar.gz", "sha256": sha,
                   "cargo_toml": "alpha-1.0/Cargo.toml"},
        "dependencies": [["pyo3", "0.29.2"], ["regex", "1.13.1"]],
    }


def test_lock_crates_needs_exactly_one_of_lock_and_cargo_toml(tmp_path: Path) -> None:
    sdist, sha = _sdist(tmp_path, {"alpha-1.0/Cargo.lock": LOCK_TEXT, "alpha-1.0/Cargo.toml": TOML_TEXT})

    neither = _run("lock-crates", sdist, "--sha256", sha)
    both = _run("lock-crates", sdist, "--sha256", sha, "--lock", "alpha-1.0/Cargo.lock", "--cargo-toml", "alpha-1.0/Cargo.toml")

    assert neither.returncode == 1 and both.returncode == 1


# -- the committed rust-crates.json ------------------------------------------------------------------

RUST_CRATES = MAC / "rust-crates.json"
SDISTS = Path("/Users/Shared/faden-build-mac-preview/sources/rust-locks")


def test_the_committed_crate_lists_name_the_four_dists_without_a_wheel_sbom() -> None:
    entries = json.loads(RUST_CRATES.read_text(encoding="utf-8"))

    assert [(item["dist"], item["version"]) for item in entries] == [
        ("cbor2", "6.3.0"), ("llguidance", "1.7.6"), ("outlines_core", "0.2.14"), ("tiktoken", "0.14.0"),
    ]
    for item in entries[:3]:
        assert item["source"]["lock"].endswith("Cargo.lock") and len(item["source"]["sha256"]) == 64
        assert item["crates"] == sorted(item["crates"]) and item["crates"]
        assert all(len(pair) == 2 for pair in [*item["crates"], *item["first_party"]])
    tiktoken = entries[3]
    assert tiktoken["source"]["registry_paths_only"] == REGISTRY_PATHS_ONLY
    assert tiktoken["source"]["sdist"] == "tiktoken-0.14.0.tar.gz" and len(tiktoken["source"]["sha256"]) == 64
    assert {name for name, _ in tiktoken["dependencies"]} >= {"pyo3", "fancy-regex", "regex", "rustc-hash", "bstr"}
    assert "crates" not in tiktoken
    supply_chain = _module()
    assert sorted(supply_chain._read_rust_crates(RUST_CRATES)) == ["cbor2", "llguidance", "outlines-core", "tiktoken"]


@pytest.mark.skipif(not (SDISTS / "cbor2-6.3.0.tar.gz").is_file(), reason="the cbor2 sdist is not on this machine")
def test_the_committed_cbor2_entry_equals_what_lock_crates_reads_from_the_sdist() -> None:
    committed = next(item for item in json.loads(RUST_CRATES.read_text(encoding="utf-8")) if item["dist"] == "cbor2")

    result = _run("lock-crates", SDISTS / "cbor2-6.3.0.tar.gz", "--sha256", committed["source"]["sha256"],
                  "--lock", committed["source"]["lock"])

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == committed


@pytest.mark.parametrize("change", [
    lambda entry: entry["source"].pop("sha256"), lambda entry: entry["source"].update(sha256="xyz"),
    lambda entry: entry.pop("crates"), lambda entry: entry.update(crates=[["serde"]]), lambda entry: entry.update(version=""),
    lambda entry: entry["source"].pop("lock"),
])
def test_a_malformed_crate_list_entry_is_refused_with_its_dist(tmp_path: Path, change) -> None:
    entry = _lock_entry("alpha", "1.0", [("serde", "1.0.200")])
    change(entry)
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""})

    result, _ = _sbom_native(tmp_path, runtime, [entry])

    assert result.returncode == 1 and "rust-crates.json" in result.stderr


def test_a_paths_only_entry_must_carry_the_reason_word_for_word(tmp_path: Path) -> None:
    entry = _paths_only_entry("alpha", "1.0")
    entry["source"]["registry_paths_only"] = "a lower bound"
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""})

    result, _ = _sbom_native(tmp_path, runtime, [entry])

    assert result.returncode == 1 and "word for word" in result.stderr


# -- E4j: the crate list fails where it would only be a lower bound --------------------------------------------

def _crate_failure(tmp_path: Path, runtime: Path, how: str, capsys: pytest.CaptureFixture[str],
                   entries: list[dict] | None = None) -> str | None:
    """The error text that sbom-native, native-scan or collect_crates gives for the tree, or None when it passes."""
    if how == "sbom-native":
        result, _ = _sbom_native(tmp_path, runtime, entries)
        return result.stderr if result.returncode else None
    if how == "native-scan":
        code, _, _ = _scan_crates(tmp_path, runtime, entries)
        return capsys.readouterr().err if code else None
    try:
        _module().collect_crates(runtime, _write_json(tmp_path / "rust-crates.json", entries or []))
    except ValueError as error:
        return str(error)
    return None


HOW = ["sbom-native", "native-scan", "collect_crates"]
SERDE_BYTES = REGISTRY + b"serde-1.0.200/src/lib.rs"


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("stray", [f"{SITE}/stray/b.so", f"{SITE}/alpha/b.so"])
def test_a_mach_o_with_registry_paths_that_no_record_lists_fails_in_every_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str, stray: str,
) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200"), bytes_=SERDE_BYTES)
    (runtime / stray).parent.mkdir(parents=True, exist_ok=True)
    (runtime / stray).write_bytes(MACHO_MAGIC + REGISTRY + b"zzz-1.2.3/src/lib.rs")

    error = _crate_failure(tmp_path, runtime, how, capsys)

    assert error is not None and stray in error and "no dist-info RECORD lists the file" in error


@pytest.mark.parametrize("how", HOW)
def test_a_mach_o_without_registry_paths_that_no_record_lists_is_no_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str,
) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200"), bytes_=SERDE_BYTES)
    (runtime / SITE / "stray").mkdir()
    (runtime / SITE / "stray" / "b.so").write_bytes(MACHO_MAGIC + b"no crates here")

    assert _crate_failure(tmp_path, runtime, how, capsys) is None


def _break_record(case: str, info: Path) -> None:
    record = info / "RECORD"
    if case == "missing":
        record.unlink()
    elif case == "directory":
        record.unlink()
        record.mkdir()
    elif case == "encoding":
        record.write_bytes(b"alpha/_alpha.abi3.so,,\n\xff\xfe\x00\n")
    else:  # a field above the csv module's size limit
        record.write_text("alpha/_alpha.abi3.so," + "x" * 200_000 + ",1\n", encoding="utf-8")


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("case", ["missing", "directory", "encoding", "csv-limit"])
@pytest.mark.parametrize("with_list", [False, True])
def test_a_dist_info_whose_record_cannot_be_read_fails_in_every_command_and_names_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str, case: str, with_list: bool,
) -> None:
    runtime = tmp_path / "runtime"
    sboms = {"alpha.cyclonedx.json": _cdx(_cargo("serde", "1.0.200"))} if with_list else None
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": SERDE_BYTES}, sboms)
    _break_record(case, runtime / SITE / "alpha-1.0.dist-info")

    error = _crate_failure(tmp_path, runtime, how, capsys)

    assert error is not None and "alpha-1.0.dist-info/RECORD: cannot be read" in error


@pytest.mark.parametrize("how", HOW)
def test_a_dist_with_registry_paths_and_neither_a_wheel_sbom_nor_an_entry_fails_in_every_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str,
) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": SERDE_BYTES})

    error = _crate_failure(tmp_path, runtime, how, capsys)

    assert error is not None and f"{SITE}/alpha/_alpha.abi3.so" in error and "neither a wheel SBOM" in error


def _sbom_components_of(tmp_path: Path, document: dict) -> tuple[subprocess.CompletedProcess, list[dict]]:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""}, {"alpha.cyclonedx.json": document})
    return _sbom_native(tmp_path, runtime)


def test_cargo_components_are_read_wherever_they_nest(tmp_path: Path) -> None:
    deep = _cargo("deepest", "3.0.0")
    outer = {**_cargo("outer", "1.0.0"), "components": [{**_cargo("middle", "2.0.0"), "components": [deep]}]}

    result, components = _sbom_components_of(tmp_path, _cdx(outer))

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("deepest", "3.0.0"), ("middle", "2.0.0"), ("outer", "1.0.0")]


def test_a_nested_excluded_component_is_skipped_and_a_nested_non_cargo_component_is_ignored(tmp_path: Path) -> None:
    other = {"type": "library", "name": "zlib", "version": "1.3", "purl": "pkg:generic/zlib@1.3"}
    outer = {**_cargo("outer", "1.0.0"), "components": [_cargo("skipped", "2.0.0", scope="excluded"), other]}

    result, components = _sbom_components_of(tmp_path, _cdx(outer))

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("outer", "1.0.0")]


@pytest.mark.parametrize("nested", ["text", {"a": 1}, 7])
def test_a_nested_components_that_is_not_a_list_fails_naming_the_file(tmp_path: Path, nested: object) -> None:
    result, _ = _sbom_components_of(tmp_path, _cdx({**_cargo("outer", "1.0.0"), "components": nested}))

    assert result.returncode == 1 and "alpha.cyclonedx.json" in result.stderr and "components must be a list" in result.stderr


@pytest.mark.parametrize("kind", ["registry+https://github.com/rust-lang/crates.io-index#x@1.0.0", "path+file:///w/x#1.0.0",
                                  "git+https://example.com/x?rev=abc#1.0.0"])
@pytest.mark.parametrize("nested", [False, True])
def test_a_component_with_a_registry_path_or_git_bom_ref_and_no_purl_fails_naming_the_file(
    tmp_path: Path, kind: str, nested: bool,
) -> None:
    bare = {"type": "library", "name": "x", "version": "1.0.0", "bom-ref": kind}
    document = _cdx({**_cargo("outer", "1.0.0"), "components": [bare]}) if nested else _cdx(bare)

    result, _ = _sbom_components_of(tmp_path, document)

    assert result.returncode == 1 and "alpha.cyclonedx.json" in result.stderr and "no purl" in result.stderr


def test_a_component_with_another_kind_of_bom_ref_and_no_purl_is_ignored(tmp_path: Path) -> None:
    bare = {"type": "library", "name": "x", "version": "1.0.0", "bom-ref": "pkg-x"}

    result, components = _sbom_components_of(tmp_path, _cdx(bare, _cargo("serde", "1.0.200")))

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("serde", "1.0.200")]


@pytest.mark.parametrize("purl", ["PKG:cargo/serde@1.0.200", "Pkg:cargo/serde@1.0.200", "pKg:generic/zlib@1.3"])
def test_a_purl_scheme_in_any_case_other_than_lower_case_fails_naming_the_file(tmp_path: Path, purl: str) -> None:
    result, _ = _sbom_components_of(tmp_path, _cdx({**_cargo("serde", "1.0.200"), "purl": purl}))

    assert result.returncode == 1 and "alpha.cyclonedx.json" in result.stderr and "lower-case pkg:" in result.stderr


@pytest.mark.parametrize("purl", ["pkg:cargo/", "pkg:cargo/serde", "pkg:cargo/@1.0.200", "pkg:cargo/serde@", "pkg:cargo/serde@?x=1",
                                  "pkg:cargo/a/b@1.0"])
def test_a_cargo_purl_that_does_not_parse_fails_naming_the_file(tmp_path: Path, purl: str) -> None:
    result, _ = _sbom_components_of(tmp_path, _cdx({**_cargo("serde", "1.0.200"), "purl": purl}))

    assert result.returncode == 1 and "alpha.cyclonedx.json" in result.stderr and "cannot be parsed" in result.stderr


def test_a_cargo_purl_with_qualifiers_and_encoded_build_metadata_parses(tmp_path: Path) -> None:
    purl = "pkg:cargo/zstd-sys@2.0.9%2Bzstd.1.5.5?download_url=file://."

    result, components = _sbom_components_of(tmp_path, _cdx({**_cargo("zstd-sys", "2.0.9+zstd.1.5.5"), "purl": purl}))

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("zstd-sys", "2.0.9+zstd.1.5.5")]


def _with_root(document: dict, root: dict) -> dict:
    document["metadata"]["component"] = root
    return document


ROOT = {"type": "library", "bom-ref": "path+file:///work/alpha-py#alpha-py@0.1.0", "name": "alpha-py", "version": "0.1.0",
        "purl": "pkg:cargo/alpha-py@0.1.0?download_url=file://."}


def test_the_wheels_own_crate_is_a_path_crate_of_the_sbom_and_is_not_queried(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""},
          {"alpha.cyclonedx.json": _with_root(_cdx(_cargo("serde", "1.0.200")), ROOT)})

    result, components = _sbom_native(tmp_path, runtime)
    code, report, opener = _scan_crates(tmp_path, runtime)

    assert result.returncode == 0, result.stderr
    assert _crates_of(components) == [("alpha-py", "0.1.0"), ("serde", "1.0.200")]
    assert code == 0 and opener.queries == [("serde", "1.0.200")]
    assert [(item["name"], item["version"], item["file"], item["source"]) for item in report["unscanned"]] == [
        ("alpha-py", "0.1.0", f"{SITE}/alpha/_alpha.abi3.so", "path+file:///work/alpha-py#alpha-py@0.1.0"),
    ]
    assert report["unscanned"][0]["reason"].startswith("path crate")


def test_the_wheels_own_crate_is_one_component_when_the_components_list_it_too(tmp_path: Path) -> None:
    listed = {**ROOT, "scope": "required"}
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""}, {"alpha.cyclonedx.json": _with_root(_cdx(listed), ROOT)})

    _, components = _sbom_native(tmp_path, runtime)

    assert _crates_of(components) == [("alpha-py", "0.1.0")]


def test_a_wheels_own_component_that_is_not_a_cargo_crate_is_not_taken(tmp_path: Path) -> None:
    root = {"type": "application", "name": "alpha", "version": "1.0", "purl": "pkg:pypi/alpha@1.0"}
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b""},
          {"alpha.cyclonedx.json": _with_root(_cdx(_cargo("serde", "1.0.200")), root)})

    _, components = _sbom_native(tmp_path, runtime)

    assert _crates_of(components) == [("serde", "1.0.200")]


def test_a_wheels_own_crate_with_a_purl_that_does_not_parse_fails_naming_the_file(tmp_path: Path) -> None:
    result, _ = _sbom_components_of(tmp_path, _with_root(_cdx(_cargo("serde", "1.0.200")), {**ROOT, "purl": "pkg:cargo/alpha-py"}))

    assert result.returncode == 1 and "alpha.cyclonedx.json" in result.stderr and "cannot be parsed" in result.stderr


@pytest.mark.parametrize("how", HOW)
def test_a_byte_shown_crate_that_the_wheel_sbom_marks_excluded_fails_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str,
) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200", scope="excluded"), _cargo("tiny", "2.0.0"), bytes_=SERDE_BYTES)

    error = _crate_failure(tmp_path, runtime, how, capsys)

    assert error is not None and f"{SITE}/alpha/_alpha.abi3.so" in error and "serde 1.0.200" in error
    assert "alpha.cyclonedx.json marks excluded" in error and "neither a wheel SBOM" not in error


@pytest.mark.parametrize("how", HOW)
def test_a_byte_shown_crate_that_is_the_only_component_and_excluded_says_so_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], how: str,
) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200", scope="excluded"), bytes_=SERDE_BYTES)

    error = _crate_failure(tmp_path, runtime, how, capsys)

    assert error is not None and "marks excluded" in error and "neither a wheel SBOM" not in error


def test_a_crate_that_is_in_no_list_still_gets_the_old_message_not_the_excluded_one(tmp_path: Path, capsys) -> None:
    runtime = _alpha(tmp_path, _cargo("tiny", "2.0.0"), bytes_=SERDE_BYTES)

    error = _crate_failure(tmp_path, runtime, "collect_crates", capsys)

    assert error is not None and "serde 1.0.200" in error and "does not hold" in error and "excluded" not in error


def test_an_excluded_crate_that_the_lock_lists_is_no_gap(tmp_path: Path, capsys) -> None:
    runtime = _alpha(tmp_path, _cargo("serde", "1.0.200", scope="excluded"), _cargo("tiny", "2.0.0"), bytes_=SERDE_BYTES)

    assert _crate_failure(tmp_path, runtime, "collect_crates", capsys, [_lock_entry("alpha", "1.0", [("serde", "1.0.200")])]) is None


def test_every_mach_o_of_a_listed_dist_has_a_crate_sources_line_also_without_crates_in_its_bytes(tmp_path: Path) -> None:
    supply_chain = _module()
    runtime = tmp_path / "runtime"
    _dist(runtime, "alpha", "1.0", {"alpha/_alpha.abi3.so": b"no registry path", "alpha/_two.so": b""})
    rust_crates = _write_json(tmp_path / "rust-crates.json", [_lock_entry("alpha", "1.0", [])])

    lines = supply_chain.crate_sources(runtime, rust_crates)

    assert [(line["file"], line["dist"], line["kind"]) for line in lines] == [
        (f"{SITE}/alpha/_alpha.abi3.so", "alpha", "cargo-lock"), (f"{SITE}/alpha/_two.so", "alpha", "cargo-lock"),
    ]


def test_a_paths_only_module_whose_bytes_show_no_registry_path_fails_the_record_lines(tmp_path: Path) -> None:
    supply_chain = _module()
    runtime = tmp_path / "runtime"
    _dist(runtime, "gamma", "3.0", {"gamma/_gamma.abi3.so": b"the paths are gone"})
    rust_crates = _write_json(tmp_path / "rust-crates.json", [_paths_only_entry("gamma", "3.0")])

    with pytest.raises(ValueError, match=r"_gamma\.abi3\.so: .*lower bound.*none"):
        supply_chain.crate_sources(runtime, rust_crates)


def test_a_paths_only_module_whose_bytes_show_a_registry_path_has_its_line(tmp_path: Path) -> None:
    supply_chain = _module()
    runtime = tmp_path / "runtime"
    _dist(runtime, "gamma", "3.0", {"gamma/_gamma.abi3.so": REGISTRY + b"regex-1.13.1/src/lib.rs"})
    rust_crates = _write_json(tmp_path / "rust-crates.json", [_paths_only_entry("gamma", "3.0")])

    assert [line["kind"] for line in supply_chain.crate_sources(runtime, rust_crates)] == ["registry-paths-only"]


# -- E4j: the vex-stamp phrase in markup, with sha or id ---------------------------------------------------

STAMP_FORMS = [
    "**source commit** {}", "source commit `{}`", "source commit ({})", "source commit sha {}", "source commit @{}",
    "source commit: : {}", "source commit id {}", "source commit [{}]", 'source commit "{}"', "__source commit__ {}",
    "source commit: sha: {}", "*source* *commit* '{}'", "source commit ID: {}", "Source-Commit (sha {})",
]


@pytest.mark.parametrize("form", STAMP_FORMS)
def test_vex_stamp_refuses_a_wrong_commit_in_every_markup_spelling_of_the_phrase(tmp_path: Path, form: str) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), impact_statement="Checked: " + form.format(OTHER_COMMIT) + " done.")

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [f"CVE-2026-3000: the text names source commit {OTHER_COMMIT}, this build is {COMMIT}"]


@pytest.mark.parametrize("form", STAMP_FORMS)
def test_vex_stamp_passes_the_right_commit_in_every_markup_spelling_of_the_phrase(tmp_path: Path, form: str) -> None:
    statement = _with_text(_statement("CVE-2026-3000"), status_notes="Checked: " + form.format(COMMIT) + ".")

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement)

    assert result.returncode == 0, result.stderr


def test_vex_stamp_does_not_read_a_hex_token_that_the_phrase_does_not_name(tmp_path: Path) -> None:
    text = f"Patch file `fix.diff` sha {OTHER_COMMIT}; the digest ({'ab' * 32}); commit {OTHER_COMMIT} of the patch; source commit {COMMIT}"
    statement = _with_text(_statement("CVE-2026-3000"), action_statement=text)

    assert _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement).returncode == 0


# -- E4j: a RUSTSEC "unmaintained" notice needs no statement --------------------------------------------------

NOTICE_LINE = "{id} unmaintained {name} {version} not covered, RUSTSEC unmaintained notice: no statement needed, list it in the release record"
CRATE_FILE = "venv/lib/python3.12/site-packages/alpha/_alpha.abi3.so"


def _notice(vid: str = "RUSTSEC-2024-0384", name: str = "instant", version: str = "0.1.13", *, informational: object = "unmaintained",
            purl: str | None = None, group: dict | None = None) -> dict:
    entry = {"package": {"ecosystem": "crates.io", "name": name}, "database_specific": {"informational": informational}}
    return {
        "package": {"name": name, "version": version,
                    "purl": purl or f"pkg:cargo/{name}@{version}?file_name={CRATE_FILE.replace('/', '%2F')}"},
        "vulnerabilities": [{"id": vid, "affected": [entry]}],
        "groups": [group or {"ids": [vid]}],
    }


def _unmaintained_gate(tmp_path: Path, *packages: dict, statements: list[dict] | None = None,
                       list_file: Path | None = None) -> subprocess.CompletedProcess:
    vex = _write_json(tmp_path / "openvex.json", {"statements": statements or []})
    report = _write_json(tmp_path / "scan.json", {"results": [{"packages": list(packages)}]})
    extra = ["--unmaintained-list", list_file] if list_file is not None else []
    return _run("gate", report, "--vex", vex, "--digests", _digests(tmp_path), *extra)


@pytest.mark.parametrize("group", [None, {"ids": ["RUSTSEC-2024-0384"], "max_severity": ""}, {"ids": ["RUSTSEC-2024-0384"], "aliases": []}])
def test_gate_passes_a_rustsec_unmaintained_notice_and_prints_it_as_such(tmp_path: Path, group: dict | None) -> None:
    result = _unmaintained_gate(tmp_path, _notice(group=group))

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [NOTICE_LINE.format(id="RUSTSEC-2024-0384", name="instant", version="0.1.13")]


@pytest.mark.parametrize("informational", ["unsound", "notice", "", "Unmaintained", None, 7, ["unmaintained"]])
def test_gate_blocks_a_rustsec_notice_that_is_not_unmaintained(tmp_path: Path, informational: object) -> None:
    result = _unmaintained_gate(tmp_path, _notice(informational=informational))

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)"]


def test_gate_lets_a_statement_cover_an_unsound_notice(tmp_path: Path) -> None:
    purl = f"pkg:cargo/instant@0.1.13?file_name={CRATE_FILE.replace('/', '%2F')}"
    statement = _covered_by_vex("RUSTSEC-2024-0384", purl)

    result = _unmaintained_gate(tmp_path, _notice(informational="unsound"), statements=[statement])

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["RUSTSEC-2024-0384 Unknown instant 0.1.13 covered (osv-scanner)"]


def test_gate_blocks_an_unmaintained_notice_grouped_with_an_alias_that_has_a_severity(tmp_path: Path) -> None:
    package = _notice(group={"ids": ["RUSTSEC-2024-0384", "GHSA-xxxx-xxxx-xxxx"]})
    package["vulnerabilities"].append({"id": "GHSA-xxxx-xxxx-xxxx", "database_specific": {"severity": "High"}})

    result = _unmaintained_gate(tmp_path, package)

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["RUSTSEC-2024-0384 High instant 0.1.13 not covered (osv-scanner)"]


def test_gate_blocks_an_unmaintained_notice_grouped_with_an_alias_that_has_no_severity(tmp_path: Path) -> None:
    package = _notice(group={"ids": ["RUSTSEC-2024-0384", "GHSA-xxxx-xxxx-xxxx"]})
    package["vulnerabilities"].append({"id": "GHSA-xxxx-xxxx-xxxx"})

    assert _unmaintained_gate(tmp_path, package).returncode == 1


def test_gate_blocks_an_unmaintained_notice_whose_alias_record_carries_a_severity(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["aliases"] = ["GHSA-xxxx-xxxx-xxxx"]
    package["vulnerabilities"].append({"id": "GHSA-xxxx-xxxx-xxxx", "database_specific": {"severity": "Low"}})

    result = _unmaintained_gate(tmp_path, package)

    assert result.returncode == 1
    assert result.stdout.splitlines()[0] == "RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)"


@pytest.mark.parametrize(
    ("carrier", "line", "code"),
    [
        ({"database_specific": {"severity": "High"}}, "RUSTSEC-2024-0384 High instant 0.1.13 not covered (osv-scanner)", 1),
        ({"database_specific": {"severity": "Low"}}, "RUSTSEC-2024-0384 Low instant 0.1.13 not covered (osv-scanner)", 0),
        ({"severity": [{"type": "CVSS_V3", "score": "x"}]}, "RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)", 1),
    ],
)
def test_an_unmaintained_notice_that_carries_a_severity_itself_is_a_finding_of_that_severity(
    tmp_path: Path, carrier: dict, line: str, code: int,
) -> None:
    package = _notice()
    package["vulnerabilities"][0].update(carrier)

    result = _unmaintained_gate(tmp_path, package)

    assert (result.returncode, result.stdout.splitlines()) == (code, [line])


def test_gate_blocks_an_unmaintained_notice_whose_group_has_a_score(tmp_path: Path) -> None:
    assert _unmaintained_gate(tmp_path, _notice(group={"ids": ["RUSTSEC-2024-0384"], "max_severity": "5.0"})).returncode == 0
    assert _unmaintained_gate(tmp_path, _notice(group={"ids": ["RUSTSEC-2024-0384"], "max_severity": "9.1"})).returncode == 1


def test_gate_blocks_a_notice_that_is_flagged_unmaintained_on_another_packages_entry_only(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["affected"] = [
        {"package": {"ecosystem": "crates.io", "name": "other"}, "database_specific": {"informational": "unmaintained"}},
        {"package": {"ecosystem": "crates.io", "name": "instant"}, "database_specific": {}},
    ]

    assert _unmaintained_gate(tmp_path, package).returncode == 1


def test_gate_blocks_a_notice_with_one_affected_entry_of_the_package_that_is_not_unmaintained(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["affected"].append(
        {"package": {"ecosystem": "crates.io", "name": "instant"}, "database_specific": {"informational": "unsound"}})

    assert _unmaintained_gate(tmp_path, package).returncode == 1


@pytest.mark.parametrize("affected", ["missing", None, [], "text", [None], [{"database_specific": {"informational": "unmaintained"}}]])
def test_gate_blocks_a_notice_without_a_usable_affected_entry(tmp_path: Path, affected: object) -> None:
    package = _notice()
    if affected == "missing":
        del package["vulnerabilities"][0]["affected"]
    else:
        package["vulnerabilities"][0]["affected"] = affected

    result = _unmaintained_gate(tmp_path, package)

    assert result.returncode == 1 and "unmaintained instant" not in result.stdout


@pytest.mark.parametrize("vid", ["GHSA-xxxx-xxxx-xxxx", "OSV-2024-1", "rustsec-2024-1", "XRUSTSEC-2024-1"])
def test_gate_blocks_an_unmaintained_notice_whose_id_is_not_a_rustsec_id(tmp_path: Path, vid: str) -> None:
    assert _unmaintained_gate(tmp_path, _notice(vid)).returncode == 1


def test_gate_blocks_a_group_when_one_member_is_not_a_rustsec_unmaintained_notice(tmp_path: Path) -> None:
    package = _notice(group={"ids": ["RUSTSEC-2024-0384", "RUSTSEC-2024-0385"]})
    package["vulnerabilities"].append(
        {"id": "RUSTSEC-2024-0385", "affected": [{"package": {"name": "instant"}, "database_specific": {"informational": "unsound"}}]})

    assert _unmaintained_gate(tmp_path, package).returncode == 1


def test_gate_does_not_exempt_a_known_issue(tmp_path: Path) -> None:
    known = [{"id": "RUSTSEC-2024-0384", "library": "instant", "version": "0.1.13", "purl": "pkg:cargo/instant@0.1.13",
              "severity": "High", "source": "x", "reason": "y", "aliases": [], "fixed": "1.0"}]
    vex = _write_json(tmp_path / "openvex.json", {"statements": []})
    report = _write_json(tmp_path / "scan.json", {"results": []})

    result = _run("gate", report, "--vex", vex, "--digests", _digests(tmp_path), "--known", _write_json(tmp_path / "known.json", known))

    assert result.returncode == 1 and "unmaintained" not in result.stdout


def test_unmaintained_list_holds_exactly_the_exempt_lines_and_refuses_an_existing_file(tmp_path: Path) -> None:
    other = _notice("RUSTSEC-2025-0001", "paste", "1.0.15", purl="pkg:cargo/paste@1.0.15")
    unsound = _notice("RUSTSEC-2025-0002", "bad", "2.0.0", informational="unsound")
    out = tmp_path / "unmaintained.json"

    result = _unmaintained_gate(tmp_path, _notice(), other, unsound, list_file=out)

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        NOTICE_LINE.format(id="RUSTSEC-2024-0384", name="instant", version="0.1.13"),
        NOTICE_LINE.format(id="RUSTSEC-2025-0001", name="paste", version="1.0.15"),
        "RUSTSEC-2025-0002 Unknown bad 2.0.0 not covered (osv-scanner)",
    ]
    assert json.loads(out.read_text(encoding="utf-8")) == [
        {"id": "RUSTSEC-2024-0384", "crate": "instant", "version": "0.1.13", "file": CRATE_FILE},
        {"id": "RUSTSEC-2025-0001", "crate": "paste", "version": "1.0.15", "file": None},
    ]

    before = out.read_text(encoding="utf-8")
    again = _unmaintained_gate(tmp_path, _notice(), list_file=out)

    assert again.returncode == 1 and again.stdout == "" and "unmaintained.json exists" in again.stderr
    assert out.read_text(encoding="utf-8") == before


def test_unmaintained_list_is_an_empty_list_without_exempt_findings_and_not_written_over_a_link(tmp_path: Path) -> None:
    out = tmp_path / "unmaintained.json"

    assert _unmaintained_gate(tmp_path, _finding("Low"), list_file=out).returncode == 0
    assert json.loads(out.read_text(encoding="utf-8")) == []

    link = tmp_path / "link.json"
    link.symlink_to(tmp_path / "target-does-not-exist.json")
    result = _unmaintained_gate(tmp_path, _notice(), list_file=link)
    assert result.returncode == 1 and not (tmp_path / "target-does-not-exist.json").exists()


def test_a_covered_unmaintained_notice_is_printed_as_covered_and_not_listed(tmp_path: Path) -> None:
    purl = f"pkg:cargo/instant@0.1.13?file_name={CRATE_FILE.replace('/', '%2F')}"
    out = tmp_path / "unmaintained.json"

    result = _unmaintained_gate(tmp_path, _notice(), statements=[_covered_by_vex("RUSTSEC-2024-0384", purl)], list_file=out)

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["RUSTSEC-2024-0384 Unknown instant 0.1.13 covered (osv-scanner)"]
    assert json.loads(out.read_text(encoding="utf-8")) == []


# -- E4j: the unmaintained exemption fails closed on a known fix and on records that the gate does not hold ------

def test_gate_blocks_an_unmaintained_notice_whose_affected_range_has_a_fixed_version(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["affected"][0]["ranges"] = [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "1.0.0"}]}]

    result = _unmaintained_gate(tmp_path, package)

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered, fix known (osv-scanner)"]


def test_gate_blocks_an_unmaintained_notice_whose_fix_is_in_another_report(tmp_path: Path) -> None:
    fixed = _notice("RUSTSEC-2024-0384", "instant", "0.2.0")
    fixed["vulnerabilities"][0]["affected"][0]["ranges"] = [{"type": "SEMVER", "events": [{"fixed": "1.0.0"}]}]
    vex = _write_json(tmp_path / "openvex.json", {"statements": []})
    reports = [_write_json(tmp_path / "a.json", {"results": [{"packages": [_notice()]}]}),
               _write_json(tmp_path / "b.json", {"results": [{"packages": [fixed]}]})]

    result = _run("gate", *reports, "--vex", vex, "--digests", _digests(tmp_path))

    assert result.returncode == 1
    assert "RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered, fix known (osv-scanner)" in result.stdout.splitlines()


def test_gate_blocks_an_unmaintained_group_with_an_id_that_has_no_record(tmp_path: Path) -> None:
    result = _unmaintained_gate(tmp_path, _notice(group={"ids": ["RUSTSEC-2024-0384", "RUSTSEC-2024-0999"]}))

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)"]


def test_gate_blocks_an_unmaintained_notice_with_an_alias_that_has_no_record(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["aliases"] = ["CVE-2024-1111"]

    assert _unmaintained_gate(tmp_path, package).returncode == 1


def test_gate_sees_the_severity_of_an_alias_record_that_sits_under_another_package(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["aliases"] = ["GHSA-xxxx-xxxx-xxxx"]
    elsewhere = _finding("High")  # GHSA-xxxx-xxxx-xxxx under the package "example"

    result = _unmaintained_gate(tmp_path, package, elsewhere)

    assert result.returncode == 1
    assert result.stdout.splitlines()[0] == "RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)"


def test_gate_still_exempts_a_notice_with_no_fix_and_no_alias(tmp_path: Path) -> None:
    result = _unmaintained_gate(tmp_path, _notice(), _notice("RUSTSEC-2025-0001", "paste", "1.0.15"))

    assert result.returncode == 0 and result.stdout.count("RUSTSEC unmaintained notice") == 2


def test_gate_blocks_a_notice_flagged_unmaintained_on_another_packages_entry_only_without_a_second_entry(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["affected"] = [
        {"package": {"ecosystem": "crates.io", "name": "other"}, "database_specific": {"informational": "unmaintained"}},
    ]

    result = _unmaintained_gate(tmp_path, package)

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)"]


def test_gate_blocks_a_group_whose_second_id_has_its_record_only_under_another_package(tmp_path: Path) -> None:
    first = _notice(group={"ids": ["RUSTSEC-2024-0384", "RUSTSEC-2024-0385"]})
    second = _notice("RUSTSEC-2024-0385", "paste", "1.0.15")

    result = _unmaintained_gate(tmp_path, first, second)

    assert result.returncode == 1 and "Traceback" not in result.stderr
    assert result.stdout.splitlines()[0] == "RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)"


# -- E4k: the stamp checks the code that the statements cite ------------------------------------------------------

LINES = "".join(f"line {number}\n" for number in range(1, 9))


def _cited(tmp_path: Path, text: str, *, field: str = "impact_statement", build: str | None = None, repo: Path | None = None,
           extra: tuple[dict, ...] = ()) -> subprocess.CompletedProcess:
    statement = _with_text(_statement("CVE-2026-3000"), **{field: text})
    return _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), statement, *extra, commit=build or COMMIT, repo=repo or _BASE_REPO)


def _history(tmp_path: Path, *steps: dict[str, str | None]) -> tuple[Path, list[str]]:
    repo = _new_repo(tmp_path / "core")
    return repo, [_commit_files(repo, files) for files in steps]


def _fails(result: subprocess.CompletedProcess, tmp_path: Path, *parts: str) -> None:
    assert result.returncode == 1, result.stdout + result.stderr
    for part in parts:
        assert part in result.stderr, result.stderr
    assert not (tmp_path / "stamped.json").exists()


def test_vex_stamp_passes_lines_cited_at_the_build_commit(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"docs/a.txt:2-4 at core {build} and docs/a.txt:7 at core {build}", build=build, repo=repo)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "stamped.json").is_file()


def test_vex_stamp_passes_an_ancestor_with_the_same_file(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"docs/a.txt": LINES, "docs/b.txt": "b\n"}, {"docs/b.txt": "changed\n"})

    result = _cited(tmp_path, f"docs/a.txt at core {old}", build=build, repo=repo)

    assert result.returncode == 0, result.stderr


def test_vex_stamp_refuses_a_commit_that_is_not_an_ancestor_of_the_build(tmp_path: Path) -> None:
    repo, (base, build) = _history(tmp_path, {"docs/a.txt": LINES}, {"docs/c.txt": "c\n"})
    _git(repo, "checkout", "-q", "-b", "side", base)
    side = _commit_files(repo, {"docs/d.txt": "d\n"})
    _git(repo, "checkout", "-q", "main")

    result = _cited(tmp_path, f"docs/a.txt at core {side}", build=build, repo=repo)

    _fails(result, tmp_path, f"docs/a.txt: commit {side}: the commit is neither the build commit nor an ancestor of it")


def test_vex_stamp_refuses_a_cited_commit_that_is_not_in_the_repository(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})
    missing = "ab" * 20

    result = _cited(tmp_path, f"docs/a.txt at core {missing}", build=build, repo=repo)

    _fails(result, tmp_path, f"docs/a.txt: commit {missing}: the commit is not in the repository")


def test_vex_stamp_refuses_a_build_commit_that_is_not_in_the_repository(tmp_path: Path) -> None:
    repo, _ = _history(tmp_path, {"docs/a.txt": LINES})
    missing = "cd" * 20

    result = _cited(tmp_path, "No citation here.", build=missing, repo=repo)

    _fails(result, tmp_path, f"--commit {missing} is not in the repository")


def test_vex_stamp_refuses_a_repo_that_is_not_a_git_repository(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()

    result = _cited(tmp_path, "No citation here.", repo=tmp_path / "plain")

    _fails(result, tmp_path, "is not a git work tree or repository")


def test_vex_stamp_needs_the_repo_option(tmp_path: Path) -> None:
    vex = _write_json(tmp_path / "source.json", {"statements": [_statement("CVE-2026-3000")]})

    result = _run("vex-stamp", "--digests", _digests(tmp_path), "--sbom", _sbom_with(tmp_path, OPENSSL_PURL),
                  "--vex", vex, "--out", tmp_path / "stamped.json", "--commit", COMMIT)

    assert result.returncode == 2
    assert "--repo" in result.stderr


@pytest.mark.parametrize("tail", ["abcdef012345", "abcdef0", "of the matter", "", "ABCDEF0123456789ABCDEF0123456789ABCDEF01"])
def test_vex_stamp_refuses_an_at_core_that_is_not_followed_by_40_lowercase_hex(tmp_path: Path, tail: str) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"Seen docs/a.txt at core {tail}".rstrip() + ".", build=build, repo=repo)

    _fails(result, tmp_path, "CVE-2026-3000: impact_statement: 'at core' is not followed by one space and 40 lowercase hexadecimal characters")


def test_vex_stamp_refuses_a_cited_patch_file_that_changed(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"patches/x.patch": "one\n"}, {"patches/x.patch": "two\n"})

    result = _cited(tmp_path, f"patches/x.patch at core {old}", build=build, repo=repo)

    _fails(result, tmp_path, f"patches/x.patch: commit {old}: the file differs between the cited commit and the build commit")


def test_vex_stamp_refuses_a_line_that_moved_and_passes_the_same_text_cited_at_the_build_commit(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"docs/a.txt": LINES}, {"docs/a.txt": "new first line\n" + LINES})

    moved = _cited(tmp_path, f"docs/a.txt:3 at core {old}", build=build, repo=repo)
    _fails(moved, tmp_path, f"docs/a.txt:3: commit {old}: the lines differ between the cited commit and the build commit")
    again = _cited(tmp_path, f"docs/a.txt:4 at core {build}", build=build, repo=repo)
    assert again.returncode == 0, again.stderr


def test_vex_stamp_checks_every_line_of_a_range(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"docs/a.txt": LINES}, {"docs/a.txt": LINES.replace("line 4", "changed 4")})

    inside = _cited(tmp_path, f"docs/a.txt:3-5 at core {old}", build=build, repo=repo)
    _fails(inside, tmp_path, f"docs/a.txt:3-5: commit {old}: the lines differ")
    outside = _cited(tmp_path, f"docs/a.txt:5-8 at core {old}", build=build, repo=repo)
    assert outside.returncode == 0, outside.stderr


def test_vex_stamp_refuses_lines_that_do_not_exist(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"docs/a.txt:7-12 at core {build}", build=build, repo=repo)

    _fails(result, tmp_path, "the lines do not exist at the cited commit or at the build commit")


@pytest.mark.parametrize("gone", ["deleted", "renamed"])
def test_vex_stamp_refuses_a_path_that_is_missing_at_the_build_commit(tmp_path: Path, gone: str) -> None:
    after = {"docs/a.txt": None} if gone == "deleted" else {"docs/a.txt": None, "docs/z.txt": LINES}
    repo, (old, build) = _history(tmp_path, {"docs/a.txt": LINES, "keep/k.txt": "k\n"}, after)

    result = _cited(tmp_path, f"docs/a.txt:2 at core {old}", build=build, repo=repo)

    _fails(result, tmp_path, f"docs/a.txt:2: commit {old}: the path is missing at the build commit")


def test_vex_stamp_refuses_a_path_that_is_missing_at_the_cited_commit(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"docs/other.txt": "o\n"}, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"docs/a.txt at core {old}", build=build, repo=repo)

    _fails(result, tmp_path, f"docs/a.txt: commit {old}: the path is missing at the cited commit")


def test_vex_stamp_checks_a_test_name_citation_by_the_blob(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"tests/t.py": "def test_x(): pass\n"}, {"tests/t.py": "def test_x(): assert 1\n"})

    changed = _cited(tmp_path, f"tests/t.py::test_x at core {old}", build=build, repo=repo)
    _fails(changed, tmp_path, f"tests/t.py::test_x: commit {old}: the file differs between the cited commit and the build commit")
    same = _cited(tmp_path, f"tests/t.py::test_x at core {build}", build=build, repo=repo)
    assert same.returncode == 0, same.stderr


def test_vex_stamp_refuses_a_test_name_that_the_file_does_not_define_and_names_each_checked_test(tmp_path: Path) -> None:
    body = "def test_x(): pass\n\nclass TestY:\n    async def test_z(self): pass\n"
    repo, (build,) = _history(tmp_path, {"tests/t.py": body})

    wrong = _cited(tmp_path, f"tests/t.py::test_nope at core {build}", build=build, repo=repo)
    _fails(wrong, tmp_path, f"tests/t.py::test_nope: commit {build}: the file defines no def, async def or class test_nope at the cited commit")
    right = _cited(tmp_path, f"tests/t.py::test_x at core {build}, tests/t.py::TestY::test_z at core {build}", build=build, repo=repo)
    assert right.returncode == 0, right.stderr
    assert right.stderr.splitlines() == [
        f"checked tests/t.py::test_x at core {build}", f"checked tests/t.py::TestY::test_z at core {build}",
    ]


def test_vex_stamp_refuses_a_core_path_that_is_not_bound_to_a_commit(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, "The code in docs/a.txt:3 decides this.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, "CVE-2026-3000: status_notes: the core path docs/a.txt is not bound to a commit")


@pytest.mark.parametrize("written", ["./docs/a.txt", "././docs/a.txt", "./AGENTS.md", "AGENTS.md"])
def test_vex_stamp_refuses_a_dot_slash_path_and_a_top_level_file_that_are_not_bound(tmp_path: Path, written: str) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES, "AGENTS.md": "a\nb\n"})

    result = _cited(tmp_path, f"The code in {written} decides this.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, f"CVE-2026-3000: status_notes: the core path {written.removeprefix('./').removeprefix('./')} is not bound to a commit")


def test_vex_stamp_checks_a_bound_dot_slash_path_like_the_plain_path(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"docs/a.txt": LINES}, {"docs/a.txt": LINES.replace("line 4", "changed 4")})

    changed = _cited(tmp_path, f"./docs/a.txt:3-5 at core {old}", build=build, repo=repo)
    _fails(changed, tmp_path, f"docs/a.txt:3-5: commit {old}: the lines differ between the cited commit and the build commit")
    same = _cited(tmp_path, f"./docs/a.txt:5-8 at core {old} and ././docs/a.txt:3 at core {build}", build=build, repo=repo)
    assert same.returncode == 0, same.stderr


def test_vex_stamp_checks_a_bound_top_level_file(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"AGENTS.md": "one\ntwo\n"}, {"AGENTS.md": "one\nchanged\n"})

    moved = _cited(tmp_path, f"AGENTS.md:2 at core {old}", build=build, repo=repo)
    _fails(moved, tmp_path, f"AGENTS.md:2: commit {old}: the lines differ between the cited commit and the build commit")
    kept = _cited(tmp_path, f"AGENTS.md:1 at core {old}", build=build, repo=repo)
    assert kept.returncode == 0, kept.stderr


def test_vex_stamp_leaves_a_bare_directory_name_as_prose(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"agent/x.py": "x\n", "backend/y.py": "y\n", "AGENTS.md": "a\n"})

    result = _cited(tmp_path, "The agent and the backend are not changed; the agent restarts; an agents meeting; a name.", build=build, repo=repo, field="status_notes")

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("written", [
    "/docs/a.txt", ".//docs/a.txt", "//docs/a.txt", "./docs//a.txt", "docs//a.txt", "docs/./a.txt", "./docs/./a.txt", "/AGENTS.md",
    ".//AGENTS.md",
])
def test_vex_stamp_refuses_every_spelling_of_an_unbound_core_path(tmp_path: Path, written: str) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES, "AGENTS.md": "a\n"})

    result = _cited(tmp_path, f"The code in {written} decides this.", build=build, repo=repo, field="status_notes")

    name = "AGENTS.md" if "AGENTS" in written else "docs/a.txt"
    _fails(result, tmp_path, f"CVE-2026-3000: status_notes: the core path {name} is not bound to a commit")


@pytest.mark.parametrize("written", ["docs/../AGENTS.md", "docs/../docs/a.txt", "./docs/../x"])
def test_vex_stamp_refuses_a_core_path_with_a_dot_dot_part(tmp_path: Path, written: str) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES, "AGENTS.md": "a\n"})

    result = _cited(tmp_path, f"The code in {written} decides this.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, "must not contain ..")


def test_vex_stamp_refuses_a_slash_path_written_before_at_core(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"/docs/a.txt:2 at core {build}", build=build, repo=repo)

    assert result.returncode == 1, result.stderr


@pytest.mark.parametrize("text", [
    "See https://github.com/x/y and https://example.com/z.", "The file /usr/lib/x and /Library/Fadenstack are system paths.",
    "A mix of and/or, e.g. this, i.e. that.", "The docs and AGENTS are names.",
])
def test_vex_stamp_leaves_urls_and_system_paths_as_prose(tmp_path: Path, text: str) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES, "AGENTS.md": "a\n"})

    result = _cited(tmp_path, text, build=build, repo=repo, field="status_notes")

    assert result.returncode == 0, result.stderr


def test_vex_stamp_binds_nothing_by_position(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"docs/a.txt (see the note) at core {build}", build=build, repo=repo)

    _fails(
        result, tmp_path,
        f"impact_statement: commit {build} is cited without a path directly before 'at core'",
        "impact_statement: the core path docs/a.txt is not bound to a commit",
    )


@pytest.mark.parametrize("form", ["(at core {c}: docs/a.txt)", "at core {c}", "docs/a.txt, at core {c}"])
def test_vex_stamp_refuses_a_commit_without_a_path_directly_before_it(tmp_path: Path, form: str) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, form.format(c=build), build=build, repo=repo)

    _fails(result, tmp_path, f"commit {build} is cited without a path directly before 'at core'")


def test_vex_stamp_refuses_the_old_line_wording(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"At core {build}: docs/a.txt line 3", build=build, repo=repo)

    _fails(result, tmp_path, "the core path docs/a.txt is not bound to a commit")


def test_vex_stamp_checks_each_citation_at_its_own_commit_only(tmp_path: Path) -> None:
    repo, (first, second, build) = _history(
        tmp_path, {"docs/one.txt": "1\n"}, {"docs/two.txt": "2\n"}, {"docs/three.txt": "3\n"},
    )

    result = _cited(tmp_path, f"docs/one.txt at core {first}; docs/two.txt at core {second}", build=build, repo=repo)
    assert result.returncode == 0, result.stderr
    swapped = _cited(tmp_path, f"docs/two.txt at core {first}", build=build, repo=repo)
    _fails(swapped, tmp_path, f"docs/two.txt: commit {first}: the path is missing at the cited commit")


def test_vex_stamp_allows_one_path_bound_to_two_commits_and_checks_each(tmp_path: Path) -> None:
    repo, (first, second, build) = _history(
        tmp_path, {"docs/a.txt": "1\n"}, {"docs/a.txt": "2\n"}, {"docs/a.txt": "2\n", "docs/b.txt": "b\n"},
    )

    result = _cited(tmp_path, f"docs/a.txt at core {first} and docs/a.txt at core {second}", build=build, repo=repo)

    _fails(result, tmp_path, f"docs/a.txt: commit {first}: the file differs")
    assert f"commit {second}" not in result.stderr


def test_vex_stamp_does_not_refuse_an_upstream_path_without_a_commit(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, f"The fix is in libfoo/bar.c:12 and src/x/y.c; docs/a.txt at core {build}.", build=build, repo=repo)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("form", [
    "`docs/a.txt:2-3` at core `{c}`", "**docs/a.txt:2-3** at core {c}", "`docs/a.txt:2-3 at core {c}`", "docs/a.txt:2-3 at core {c}",
])
def test_vex_stamp_reads_the_backtick_and_asterisk_forms_like_the_plain_form(tmp_path: Path, form: str) -> None:
    repo, (old, build) = _history(tmp_path, {"docs/a.txt": LINES}, {"docs/a.txt": LINES.replace("line 6", "x")})

    passing = _cited(tmp_path, form.format(c=old), build=build, repo=repo)
    failing = _cited(tmp_path, form.format(c=old).replace("2-3", "5-6"), build=build, repo=repo)

    assert passing.returncode == 0, passing.stderr
    _fails(failing, tmp_path, "the lines differ")


def test_vex_stamp_prints_every_failure_of_the_document_and_writes_no_output(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"docs/a.txt": LINES, "patches/x.patch": "1\n"}, {"patches/x.patch": "2\n"})
    first = _with_text(_statement("CVE-2026-3000"), impact_statement=f"patches/x.patch at core {old}")
    second = _with_text(_statement("CVE-2026-3001"), status_notes="docs/a.txt:2 is the proof.", action_statement="at core nothing")
    (tmp_path / "stamped.json").write_text("{}")

    result = _stamp(tmp_path, _sbom_with(tmp_path, OPENSSL_PURL), first, second, commit=build, repo=repo)

    _fails(
        result, tmp_path,
        f"CVE-2026-3000: {MAC_PRODUCT}: patches/x.patch: commit {old}: the file differs",
        "CVE-2026-3001: status_notes: the core path docs/a.txt is not bound",
        "CVE-2026-3001: action_statement: 'at core' is not followed",
    )


def test_vex_stamp_does_not_check_the_citations_of_a_statement_for_another_product(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})
    other = _with_text(_statement("CVE-2026-3001", OTHER_PRODUCT, None), impact_statement="docs/a.txt:2 at core nonsense")

    result = _cited(tmp_path, "No citation.", build=build, repo=repo, extra=(other,))

    assert result.returncode == 0, result.stderr


def test_an_unmaintained_notice_whose_affected_entry_carries_a_severity_blocks(tmp_path: Path) -> None:
    package = _notice()
    package["vulnerabilities"][0]["affected"][0]["severity"] = [{"type": "CVSS_V3", "score": "x"}]

    result = _unmaintained_gate(tmp_path, package)

    assert result.returncode == 1
    assert result.stdout.splitlines()[0] == "RUSTSEC-2024-0384 Unknown instant 0.1.13 not covered (osv-scanner)"


def test_the_workflow_fetches_all_history_and_stamps_against_the_checkout_and_lists_unmaintained_notices() -> None:
    workflow = (MAC.parents[1] / ".github" / "workflows" / "mac-runtime-release.yml").read_text(encoding="utf-8")
    build_job = workflow.split("\n  build:\n", 1)[1].split("\n  push:\n", 1)[0]
    checkout = build_job.split("actions/checkout@", 1)[1].split("\n      - ", 1)[0]
    assert "fetch-depth: 0" in checkout
    stamp = build_job.split("vex-stamp", 2)[2].split("test ", 1)[0]
    assert "--repo ." in stamp
    gate = build_job.split('"$mac" gate', 1)[1].split("{", 1)[0]
    assert '--unmaintained-list "$build/rustsec-unmaintained.json"' in gate
    upload = build_job.split("Upload the stamped statements", 1)[1].split("Upload the image", 1)[0]
    assert "openvex.stamped.json" in upload and "rustsec-unmaintained.json" in upload


@pytest.mark.parametrize("written", ["AGENTS.md", "./agent/faden_agent/native/sandbox.py"])
def test_vex_stamp_refuses_the_two_reported_spellings_when_unbound(tmp_path: Path, written: str) -> None:
    repo, (build,) = _history(tmp_path, {"agent/faden_agent/native/sandbox.py": LINES, "AGENTS.md": "a\n"})

    result = _cited(tmp_path, f"The code in {written} decides this.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, f"CVE-2026-3000: status_notes: the core path {written.removeprefix('./')} is not bound to a commit")


SPELLINGS = [
    ("agent/", "agent/"), ("./agent/", "agent/"), ("/agent/", "agent/"), ("the agent/ folder", "agent/"),
    ("Agent/faden_agent/native/sandbox.py", "Agent/faden_agent/native/sandbox.py"),
    ("AGENT/faden_agent/native/sandbox.py", "AGENT/faden_agent/native/sandbox.py"),
    ("agents.md", "agents.md"), ("Agents.MD", "Agents.MD"), (".GITATTRIBUTES", ".GITATTRIBUTES"),
    ("agent\\faden_agent\\native\\sandbox.py", "agent/faden_agent/native/sandbox.py"),
    ("agent / faden_agent / native", "agent/faden_agent/native"),
    ("agent%2Ffaden_agent", "agent/faden_agent"), ("agent%2ffaden_agent", "agent/faden_agent"),
    ("agent\u2215faden_agent", "agent/faden_agent"),
]


def _spelling_repo(tmp_path: Path):
    return _history(tmp_path, {"agent/faden_agent/native/sandbox.py": LINES, "AGENTS.md": "a\n", ".gitattributes": "x\n"})


@pytest.mark.parametrize("written, name", SPELLINGS)
def test_vex_stamp_refuses_more_spellings_of_an_unbound_core_path(tmp_path: Path, written: str, name: str) -> None:
    repo, (build,) = _spelling_repo(tmp_path)

    result = _cited(tmp_path, f"The code in {written} decides this.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, f"CVE-2026-3000: status_notes: the core path {name} is not bound to a commit")


@pytest.mark.parametrize("written", ["agent/faden_agent/native/sandbox.py", "AGENTS.md", ".gitattributes", "./agent/faden_agent/native/sandbox.py"])
def test_vex_stamp_accepts_a_core_path_with_a_bound_commit(tmp_path: Path, written: str) -> None:
    repo, (build,) = _spelling_repo(tmp_path)

    result = _cited(tmp_path, f"The code in {written} at core {build} decides this.", build=build, repo=repo, field="status_notes")

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("written, name", [item for item in SPELLINGS if item[0] != "the agent/ folder"])
def test_vex_stamp_does_not_take_another_spelling_as_a_bound_path(tmp_path: Path, written: str, name: str) -> None:
    repo, (build,) = _spelling_repo(tmp_path)

    result = _cited(tmp_path, f"The code in {written} at core {build} decides this.", build=build, repo=repo, field="status_notes")

    assert result.returncode == 1, result.stderr


@pytest.mark.parametrize("text", [
    "The agent restarts.", "An agents meeting.", "The agent and the backend, and the docs.",
])
def test_vex_stamp_still_leaves_plain_words_as_prose(tmp_path: Path, text: str) -> None:
    repo, (build,) = _spelling_repo(tmp_path)

    result = _cited(tmp_path, text, build=build, repo=repo, field="status_notes")

    assert result.returncode == 0, result.stderr


NESTED = [
    "x/agent/faden_agent/native/sandbox.py", "docs/../agent/faden_agent/native/sandbox.py",
    "github.com/o/r/blob/main/agent/faden_agent/native/sandbox.py", "x/AGENTS.md",
]


@pytest.mark.parametrize("written", NESTED)
def test_vex_stamp_refuses_a_core_path_that_follows_other_parts(tmp_path: Path, written: str) -> None:
    repo, (build,) = _spelling_repo(tmp_path)

    result = _cited(tmp_path, f"The code in {written} decides this.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, "CVE-2026-3000: status_notes: the core path")
    assert "not bound to a commit" in result.stderr or "must not contain .." in result.stderr


@pytest.mark.parametrize("written", NESTED)
def test_vex_stamp_does_not_take_a_nested_spelling_as_a_bound_path(tmp_path: Path, written: str) -> None:
    repo, (build,) = _spelling_repo(tmp_path)

    result = _cited(tmp_path, f"The code in {written} at core {build} decides this.", build=build, repo=repo, field="status_notes")

    assert result.returncode == 1, result.stderr


@pytest.mark.parametrize("text", ["Use and/or, read/write access, input/output.", "The agent restarts; read / write."])
def test_vex_stamp_leaves_slash_prose_alone(tmp_path: Path, text: str) -> None:
    repo, (build,) = _spelling_repo(tmp_path)

    result = _cited(tmp_path, text, build=build, repo=repo, field="status_notes")

    assert result.returncode == 0, result.stderr


def _supply_chain_module():
    spec = importlib.util.spec_from_file_location("supply_chain_timing", MAC / "supply_chain.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("text", [" " * 200_000 + "agent", "a " * 200_000, "\t" * 200_000 + "agent / x", "a" * 200_000 + " " * 200_000])
def test_the_path_token_reads_long_runs_of_spaces_in_linear_time(text: str) -> None:
    import time

    token = _supply_chain_module().PATH_TOKEN
    started = time.monotonic()
    list(token.finditer(text))
    assert time.monotonic() - started < 1


def test_vex_stamp_reads_a_long_text_quickly_and_refuses_one_over_64_kib(tmp_path: Path) -> None:
    import time

    repo, (build,) = _spelling_repo(tmp_path)
    started = time.monotonic()
    quick = _cited(tmp_path, " " * 60_000 + "agent " + "a " * 2_000, build=build, repo=repo, field="status_notes")
    assert quick.returncode == 0, quick.stderr
    assert time.monotonic() - started < 10
    long = _cited(tmp_path, "a " * 40_000, build=build, repo=repo, field="status_notes")
    _fails(long, tmp_path, "CVE-2026-3000: status_notes: the text is longer than 64 KiB")


def test_vex_stamp_names_the_text_a_core_path_problem_matched(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})

    result = _cited(tmp_path, "The code in docs/a.txt:3 decides this.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, 'the core path docs/a.txt is not bound to a commit', '(text: "docs/a.txt")')


def test_vex_stamp_names_the_text_of_a_citation_and_of_a_loose_at_core(tmp_path: Path) -> None:
    repo, (old, build) = _history(tmp_path, {"patches/x.patch": "one\n"}, {"patches/x.patch": "two\n"})

    result = _cited(tmp_path, f"patches/x.patch at core {old}", build=build, repo=repo)
    _fails(result, tmp_path, "the file differs between the cited commit and the build commit",
           f'(text: "patches/x.patch at core {old}")')
    loose = _cited(tmp_path, "Seen patches/x.patch at core abcdef0.", build=build, repo=repo)
    _fails(loose, tmp_path, "'at core' is not followed by one space", '(text: "at core abcdef0.")')


def test_vex_stamp_shows_at_most_80_characters_of_the_matched_text(tmp_path: Path) -> None:
    repo, (build,) = _history(tmp_path, {"docs/a.txt": LINES})
    long_name = "docs/" + "x" * 120 + ".txt"

    result = _cited(tmp_path, f"See {long_name} here.", build=build, repo=repo, field="status_notes")

    _fails(result, tmp_path, '(text: "docs/' + "x" * 75 + '…")')

"""Verify the runtime build's notice inputs without running the build."""

import re
import shlex
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"

# Names in the table's Inside column that no line of requirements-lock.txt pins: Tcl is part of the Python runtime.
NOT_IN_LOCK = {"tcl"}


@pytest.mark.parametrize("source", ["NOTICE", "../../LICENSE"])
def test_build_stages_notice_before_manifest_and_pack(source: str) -> None:
    lines = (MAC / "build_mac_runtime.sh").read_text(encoding="utf-8").splitlines()
    copies = [
        number
        for number, line in enumerate(lines)
        if line.startswith("cp ") and shlex.split(line) == ["cp", f"$HERE/{source}", "$RT/"]
    ]
    manifest = next(number for number, line in enumerate(lines) if '"$HERE/runtime_manifest.py"' in line)
    pack = next(number for number, line in enumerate(lines) if '"$HERE/oci_pack.py"' in line)

    assert copies, f"{source} must be copied into the runtime tree"
    assert copies[0] < manifest < pack
    assert (MAC / source).is_file()


def test_notice_offers_the_sources_for_three_years() -> None:
    notice = (MAC / "NOTICE").read_text(encoding="utf-8")
    paragraphs = [" ".join(paragraph.split()) for paragraph in notice.split("\n\n")]

    assert (
        "We also provide the source of every part of this image under the GNU GPL, the GNU LGPL or the MPL on "
        "request. This offer lasts three years after each release, and longer while we still support that release: "
        "<https://emagin8.de/contact?subject=Fadenstack%20source%20request>."
    ) in paragraphs


def _table_and_sources() -> tuple[list[list[str]], list[str]]:
    notice = (MAC / "NOTICE").read_text(encoding="utf-8")
    table, _, rest = notice.partition("\nWhere the source is\n")
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in table.splitlines() if line[:2] == "| "]
    assert rows[0] == ["Component", "Licence", "Inside"]
    listed = rest.partition("We also provide the source")[0]
    return rows[2:], [" ".join(item.split()) for item in re.split(r"^- ", listed, flags=re.MULTILINE)[1:]]


def _parts(component: str) -> list[str]:
    """The parts a table row names, without versions and remarks: "PyInstaller hook of lark (hook-lark.py)" is lark."""
    text = re.sub(r"\(.*?\)", "", component)
    text = re.sub(r"^(?:PyInstaller hook of|Build scripts of) ", "", text).removesuffix(", included as source")
    return [re.sub(r" \d+(?:\.\d+)+$", "", part.strip()) for part in re.split(r",| and ", text) if part.strip()]


def test_every_part_of_the_table_has_a_source_address() -> None:
    rows, sources = _table_and_sources()
    leads = [source.partition(":")[0] if "<https://" in source else source for source in sources]
    parts = [part for component, _, _ in rows for part in _parts(component)]

    assert all(re.match(r"(?:L?GPL|MPL)-", licence) for _, licence, _ in rows)
    assert len(parts) > len(rows)
    for part in parts:
        named = re.compile(rf"(?<![\w-]){re.escape(part)}(?![\w-])")
        assert any(named.search(lead) for lead in leads), part
    for source in sources:
        assert re.search(r"<https://[^>\s]+\.(?:tar\.(?:gz|xz|bz2)|crate)>", source) or source.endswith(
            " ship as source in this image."
        ), source


def test_notice_names_the_package_versions_of_the_lock() -> None:
    lock = (MAC / "requirements-lock.txt").read_text(encoding="utf-8")
    pins = dict(re.findall(r"^([a-z0-9-]+)==(\S+)", lock, flags=re.MULTILINE))
    rows, _ = _table_and_sources()
    named = [
        (re.sub(r"[-_.]+", "-", name.lower()), version)
        for row in rows
        for name, version in re.findall(r"([A-Za-z0-9][\w.-]*) (\d+(?:\.\d+)+)", row[2])
    ]

    assert not NOT_IN_LOCK & pins.keys()
    assert len(named) >= len(rows)
    assert {name: version for name, version in named if name not in NOT_IN_LOCK and pins.get(name) != version} == {}

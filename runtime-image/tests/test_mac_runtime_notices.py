"""Verify the runtime build's notice inputs without running the build."""

import re
import shlex
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"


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


def test_notice_offers_lgpl_sources_for_three_years() -> None:
    notice = (MAC / "NOTICE").read_text(encoding="utf-8")
    paragraphs = [" ".join(paragraph.split()) for paragraph in notice.split("\n\n")]

    assert (
        "We provide the source of the LGPL components named above on request, for three years after each release: "
        "<https://emagin8.de/contact?subject=Fadenstack%20source%20request>."
    ) in paragraphs


def _table_and_sources() -> tuple[list[list[str]], list[str]]:
    notice = (MAC / "NOTICE").read_text(encoding="utf-8")
    table, _, rest = notice.partition("Source of the LGPL components")
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in table.splitlines() if line[:2] == "| "]
    assert rows[0] == ["Component", "Licence", "Inside"]
    listed = rest.partition("We provide the source")[0]
    return rows[2:], [" ".join(item.split()) for item in re.split(r"^- ", listed, flags=re.MULTILINE)[1:]]


def test_every_lgpl_component_has_a_source_address() -> None:
    rows, sources = _table_and_sources()
    names = [
        re.match(r"[\w-]+", part).group()
        for component, licence, _ in rows
        if licence.startswith("LGPL")
        for part in re.sub(r"\(.*?\)", "", component).split(" and ")
    ]

    assert names == [re.match(r"[\w-]+", source).group() for source in sources]
    for source in sources:
        assert re.search(r"<https://[^>\s]+\.(?:tar\.(?:gz|xz|bz2))>", source), source


def test_notice_names_the_package_versions_of_the_lock() -> None:
    lock = (MAC / "requirements-lock.txt").read_text(encoding="utf-8")
    pins = dict(re.findall(r"^([a-z0-9-]+)==(\S+)", lock, flags=re.MULTILINE))
    rows, _ = _table_and_sources()
    named = [pin for row in rows for pin in re.findall(r"([a-z0-9-]+) (\d+(?:\.\d+)+)", row[2])]

    assert len(named) >= len(rows)
    assert {name: version for name, version in named if pins.get(name) != version} == {}

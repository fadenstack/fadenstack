"""Verify the runtime build's notice inputs without running the build."""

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

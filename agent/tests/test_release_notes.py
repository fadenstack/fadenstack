"""The release notes and the release workflow's wording: fixed bytes, no stray placeholders."""

from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NOTES = ROOT / "release" / "node-agent-notes"
WORKFLOW = ROOT / ".github" / "workflows" / "node-agent-release.yml"
PACKAGE = ROOT / "agent" / "macos-package.sh"
SHA256 = {
    "adhoc.md": "65d4cab2e992891d71d0da91cc029afc96741411e5180259ecca307c0247e9db",
    "developer-id.md": "6a68890301bbee8f0f814e8e98bd4422d5300edeab793344970ebaa68d7a465e",
    "linux-only.md": "265653b0360edf80f1965ff5ccdebf1691d520c61cd9e97b629738c366c4058d",
}
DEVELOPER_ID_LINE = (
    'Mac build: signed with the Developer ID of Emagin8 UG (haftungsbeschr\u00e4nkt), which codesign shows as '
    '"Developer ID Application: Emagin8 UG (haftungsbeschrankt) (MK48G695FY)". '
    "Only the installer package (.pkg) is notarised."
)
ADHOC_LINE = "Mac build: ad-hoc signed (not notarised)."


def test_the_notes_have_their_fixed_bytes() -> None:
    for name, digest in SHA256.items():
        assert hashlib.sha256((NOTES / name).read_bytes()).hexdigest() == digest, name


def test_the_notes_have_one_mac_line_placeholder_or_none() -> None:
    for name, count in (("adhoc.md", 1), ("developer-id.md", 1), ("linux-only.md", 0)):
        text = (NOTES / name).read_text(encoding="utf-8")
        assert text.count("[[mac-line]]") == count, name
        assert text.replace("[[mac-line]]", "").count("[[") == 0, name


def test_the_workflow_wording() -> None:
    raw = WORKFLOW.read_bytes()
    text = raw.decode("utf-8")
    assert "generate_release_notes: false" in text
    assert "generate_release_notes: true" not in text
    assert "macOS 26" not in text
    # The lines the job writes, not only the header comment that quotes them.
    assert ("developer-id) line='" + DEVELOPER_ID_LINE + "' ;;").encode("utf-8") in raw
    assert b"haftungsbeschr\xc3\xa4nkt" in raw
    assert "\u0308" not in text
    assert '*) line="' + ADHOC_LINE + '" ;;' in text


def test_the_notarisation_wait() -> None:
    assert "--timeout 90m" in PACKAGE.read_text(encoding="utf-8")

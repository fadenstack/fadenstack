"""Attach the French and the Spanish spaCy wheels to a release, checked against their pinned sha256.

The neural PII images carry spaCy's French model (LGPL-LR) and Spanish model (GNU GPL 3.0).
pii/NOTICE and THIRD-PARTY-NOTICES.md say that each release on GitHub carries both wheels.
Their pins are the ones the images install from: pii/model-wheels/neural.txt, a hashed
requirements file (``name @ url --hash=sha256:...``).

    python release/model_wheels.py fetch --out DIR   # CI, before anything is published: download and check
    gh api repos/OWNER/REPO/releases/tags/vX.Y.Z --jq .assets | python release/model_wheels.py check-assets

``fetch`` writes each wheel under its own file name into DIR and refuses one whose sha256 differs
from its pin. ``check-assets`` reads the release's assets (GitHub's JSON) and fails unless each
wheel is there with the pinned digest. .github/workflows/cli-release.yml runs both.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

PINS = Path(__file__).resolve().parents[1] / "pii" / "model-wheels" / "neural.txt"
#: The wheels each release attaches: their licences ask for the files to be offered (pii/NOTICE).
ATTACHED = ("fr_core_news_sm", "es_core_news_sm")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
LINE = re.compile(r"^(?P<name>[A-Za-z0-9_.-]+) @ (?P<url>https://\S+)\s+--hash=sha256:(?P<sha256>\S+)$")
CHUNK = 1 << 20


@dataclass(frozen=True)
class Pin:
    """One pinned wheel: its package name, its URL and the sha256 of the file."""

    name: str
    url: str
    sha256: str

    @property
    def file_name(self) -> str:
        """The wheel's file name, the last part of its URL."""
        return urllib.parse.unquote(urllib.parse.urlsplit(self.url).path.rsplit("/", 1)[-1])


def read_pins(path: Path = PINS) -> dict[str, Pin]:
    """The pins of a hashed requirements file, by package name. Comments and blank lines are skipped."""
    text = path.read_text(encoding="utf-8").replace("\\\r\n", " ").replace("\\\n", " ")
    pins: dict[str, Pin] = {}
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if not line or line.startswith("#"):
            continue
        match = LINE.match(line)
        if not match:
            sys.exit(f"{path.name}: not a pinned wheel: {line}")
        pin = Pin(match["name"], match["url"], match["sha256"])
        if not HEX64.match(pin.sha256):
            sys.exit(f"{path.name}: {pin.name}: the sha256 is not 64 lower-case hex characters")
        if not pin.file_name.endswith(".whl"):
            sys.exit(f"{path.name}: {pin.name}: {pin.url} is not a wheel")
        if pin.name in pins:
            sys.exit(f"{path.name}: {pin.name} is pinned twice")
        pins[pin.name] = pin
    return pins


def attached(path: Path = PINS) -> list[Pin]:
    """The pins of the wheels a release attaches; each must be in *path*."""
    pins = read_pins(path)
    missing = [name for name in ATTACHED if name not in pins]
    if missing:
        sys.exit(f"{path.name} does not pin {', '.join(missing)}")
    return [pins[name] for name in ATTACHED]


def _open(url: str):  # noqa: ANN202 - a urlopen response
    request = urllib.request.Request(url, headers={"User-Agent": "fadenstack-release"})  # noqa: S310
    return urllib.request.urlopen(request, timeout=120)  # noqa: S310


def fetch(out: Path, path: Path = PINS) -> list[Path]:
    """Download each attached wheel into *out* and check its sha256; a file that differs is removed."""
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for pin in attached(path):
        target = out / pin.file_name
        digest = hashlib.sha256()
        with _open(pin.url) as response, target.open("wb") as stream:
            while chunk := response.read(CHUNK):
                digest.update(chunk)
                stream.write(chunk)
        got = digest.hexdigest()
        if got != pin.sha256:
            target.unlink()
            sys.exit(f"{pin.file_name}: sha256 {got}, pinned {pin.sha256}; refusing it")
        print(f"{pin.file_name} sha256:{got}")  # noqa: T201 - the release log
        written.append(target)
    return written


def check_assets(assets: list[dict], path: Path = PINS) -> None:
    """Fail unless the release's *assets* (GitHub's JSON) hold each attached wheel with its pinned digest."""
    by_name = {asset.get("name"): asset.get("digest") for asset in assets}
    wrong = []
    for pin in attached(path):
        want = f"sha256:{pin.sha256}"
        got = by_name.get(pin.file_name)
        if got != want:
            wrong.append(f"{pin.file_name}: the release has {got or 'nothing'}, pinned {want}")
    if wrong:
        sys.exit("\n".join(wrong))
    names = ", ".join(pin.file_name for pin in attached(path))
    print(f"the release carries {names} as pinned")  # noqa: T201 - the release log


def main() -> None:
    """Run ``fetch`` or ``check-assets``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch").add_argument("--out", type=Path, required=True)
    sub.add_parser("check-assets")
    args = parser.parse_args()
    if args.command == "fetch":
        fetch(args.out)
    else:
        check_assets(json.load(sys.stdin))


if __name__ == "__main__":
    main()

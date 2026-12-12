"""The images that hold an install's data are fixed, and CI tests with the same database.

The tag ``pgvector/pgvector:pg17`` moved to another Debian on 8 December 2026. ``faden upgrade`` pulls what the
compose file names, so a tag alone changes the C library under an install's data, and with it the collations.
MinIO has only the tag ``latest``, a new build every few days.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IMAGE = re.compile(r"image: (pgvector/\S+)")


def test_the_database_image_is_fixed_by_digest() -> None:
    named = IMAGE.findall((ROOT / "shared" / "docker-compose.yaml").read_text("utf-8"))
    assert len(named) == 1
    assert re.fullmatch(r"pgvector/pgvector:\d+\.\d+\.\d+-pg17@sha256:[0-9a-f]{64}", named[0])


def test_ci_runs_the_database_of_the_install() -> None:
    install = IMAGE.findall((ROOT / "shared" / "docker-compose.yaml").read_text("utf-8"))
    ci = IMAGE.findall((ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    assert ci
    assert set(ci) == set(install)


def test_the_object_store_image_is_fixed_by_digest() -> None:
    compose = (ROOT / "shared" / "docker-compose.yaml").read_text("utf-8")
    assert re.search(r"image: cgr\.dev/chainguard/minio:latest@sha256:[0-9a-f]{64}\n", compose)

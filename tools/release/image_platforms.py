#!/usr/bin/env python3
"""List the platform images of an image index, so that each platform gets its own SBOM.

release-supply-chain.yml resolves every image reference to a digest. When that digest names an image index (an OCI
image index or a Docker manifest list) with more than one platform, syft would describe only the platform of the
runner. This script reads the raw bytes of the manifest, fetched by digest (``docker buildx imagetools inspect
--raw``), checks that they hash to that digest, and prints a JSON list with one entry per platform image:
``[{"digest": "sha256:...", "platform": "linux/arm64"}, ...]``, in the order of the index.

Attestation manifests are no platform: BuildKit marks them with the platform unknown/unknown and the annotation
``vnd.docker.reference.type: attestation-manifest``, and only an entry with both is skipped. An image manifest gives an empty list: the image is its only
platform. Anything else stops the run: bytes that do not hash to the digest, a document that is neither an index nor
an image manifest, an entry without a sha256 digest or platform, an entry with only one of the two attestation marks,
a nested index, and a platform or an image named twice.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
INDEX_TYPES = {"application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"}
IMAGE_TYPES = {"application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"}
ATTESTATION = "attestation-manifest"


class PlatformError(Exception):
    """The manifest cannot be split into platforms safely."""


def platforms(raw: bytes, digest: str) -> list[dict[str, str]]:
    """The platform images of the manifest ``raw``, which must hash to ``digest``."""
    if not DIGEST.fullmatch(digest):
        raise PlatformError(f"not a sha256 digest: {digest!r}")
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise PlatformError(f"the manifest bytes do not hash to {digest}")
    try:
        document = json.loads(raw)
    except ValueError as error:
        raise PlatformError(f"the manifest is not JSON: {error}") from None
    if not isinstance(document, dict):
        raise PlatformError("the manifest is not a JSON object")
    media_type = document.get("mediaType", "")
    if not isinstance(media_type, str):
        raise PlatformError(f"the manifest has a malformed media type: {media_type!r}")
    if media_type in IMAGE_TYPES or (not media_type and "manifests" not in document and "layers" in document):
        return []
    if media_type not in INDEX_TYPES and not (not media_type and "manifests" in document):
        raise PlatformError(f"neither an image index nor an image manifest: {media_type or 'no media type'!r}")
    entries = document.get("manifests")
    if not isinstance(entries, list):
        raise PlatformError("the index has no list of manifests")
    found: list[dict[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise PlatformError("an index entry is not a JSON object")
        annotations = entry.get("annotations") or {}
        platform = entry.get("platform") or {}
        if not isinstance(annotations, dict) or not isinstance(platform, dict):
            raise PlatformError("an index entry has a malformed platform or annotations")
        child = entry.get("digest", "")
        if not isinstance(child, str) or not DIGEST.fullmatch(child):
            raise PlatformError(f"an index entry has no sha256 digest: {child!r}")
        if entry.get("mediaType") in INDEX_TYPES:
            raise PlatformError(f"{child} is an index inside the index")
        marked = annotations.get("vnd.docker.reference.type") == ATTESTATION
        unknown = platform.get("os") == "unknown" or platform.get("architecture") == "unknown"
        if marked and platform.get("os") == "unknown" and platform.get("architecture") == "unknown":
            continue
        if marked or unknown:
            # A platform marked as an attestation would get no SBOM and no scan; refuse what is only half marked.
            raise PlatformError(f"{child} is marked as an attestation only in part: {platform!r}")
        parts = [platform.get("os"), platform.get("architecture")]
        if platform.get("variant"):
            parts.append(platform["variant"])
        if not all(isinstance(part, str) and NAME.fullmatch(part) for part in parts):
            raise PlatformError(f"{child} has no usable platform: {platform!r}")
        name = "/".join(parts)
        if any(item["platform"] == name for item in found):
            raise PlatformError(f"the index names {name} twice")
        if any(item["digest"] == child for item in found):
            raise PlatformError(f"the index names {child} for two platforms")
        found.append({"digest": child, "platform": name})
    return found


def _escape(text: str) -> str:
    """Text for a workflow command: a line break in it would start a command of its own."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest-file", required=True, help="the raw manifest bytes, fetched by digest")
    parser.add_argument("--digest", required=True, help="the digest the manifest was fetched by")
    parser.add_argument("--label", default="", help="the image reference, for messages")
    args = parser.parse_args(argv)
    try:
        result = platforms(Path(args.manifest_file).read_bytes(), args.digest)
    except (OSError, PlatformError) as error:
        print(f"::error::{_escape(args.label or args.digest)}: {_escape(str(error))}", file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

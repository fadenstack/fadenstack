"""Tests for image_platforms.py."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import image_platforms  # noqa: E402

AMD = "sha256:" + "a" * 64
ARM = "sha256:" + "b" * 64
ATT = "sha256:" + "c" * 64
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_IMAGE = "application/vnd.oci.image.manifest.v1+json"


def entry(digest: str, os: str, arch: str, **extra: object) -> dict:
    return {"mediaType": OCI_IMAGE, "digest": digest, "size": 1, "platform": {"os": os, "architecture": arch}, **extra}


def attestation(child: str) -> dict:
    return entry(ATT, "unknown", "unknown", annotations={
        "vnd.docker.reference.type": "attestation-manifest", "vnd.docker.reference.digest": child,
    })


def index(*entries: dict, media_type: str = OCI_INDEX) -> bytes:
    return json.dumps({"schemaVersion": 2, "mediaType": media_type, "manifests": list(entries)}).encode()


def digest_of(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def test_an_index_gives_its_platforms_in_order_without_attestations() -> None:
    raw = index(entry(AMD, "linux", "amd64"), entry(ARM, "linux", "arm64"), attestation(AMD), attestation(ARM))
    assert image_platforms.platforms(raw, digest_of(raw)) == [
        {"digest": AMD, "platform": "linux/amd64"}, {"digest": ARM, "platform": "linux/arm64"},
    ]


def test_a_variant_is_part_of_the_platform() -> None:
    arm = entry(ARM, "linux", "arm64")
    arm["platform"]["variant"] = "v8"
    raw = index(entry(AMD, "linux", "amd64"), arm)
    assert [p["platform"] for p in image_platforms.platforms(raw, digest_of(raw))] == ["linux/amd64", "linux/arm64/v8"]


def test_a_docker_manifest_list_works_too() -> None:
    raw = index(entry(AMD, "linux", "amd64"), media_type="application/vnd.docker.distribution.manifest.list.v2+json")
    assert image_platforms.platforms(raw, digest_of(raw)) == [{"digest": AMD, "platform": "linux/amd64"}]


def test_a_single_platform_index_with_its_attestation_gives_one_platform() -> None:
    raw = index(entry(AMD, "linux", "amd64"), attestation(AMD))
    assert image_platforms.platforms(raw, digest_of(raw)) == [{"digest": AMD, "platform": "linux/amd64"}]


@pytest.mark.parametrize("raw", [
    json.dumps({"schemaVersion": 2, "mediaType": OCI_IMAGE, "config": {}, "layers": []}).encode(),
    json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                "config": {}, "layers": []}).encode(),
    json.dumps({"schemaVersion": 2, "config": {}, "layers": []}).encode(),
])
def test_an_image_manifest_is_its_only_platform(raw: bytes) -> None:
    assert image_platforms.platforms(raw, digest_of(raw)) == []


BAD = [
    pytest.param(index(entry("sha256:" + "a" * 63, "linux", "amd64")), "no sha256 digest", id="short-child-digest"),
    pytest.param(index(entry(AMD, "linux", "amd64", mediaType=OCI_INDEX)), "index inside", id="nested-index"),
    pytest.param(index(entry(AMD, "linux", "amd64"), entry(ARM, "linux", "amd64")), "twice", id="platform-twice"),
    pytest.param(index(entry(AMD, "linux", "amd64"), entry(AMD, "linux", "arm64")), "two platforms", id="image-twice"),
    pytest.param(index(entry(AMD, "unknown", "unknown", mediaType=OCI_INDEX)), "index inside", id="nested-unknown"),
    pytest.param(index(entry(AMD, "linux", "arm64", annotations={"vnd.docker.reference.type": "attestation-manifest"})),
                 "only in part", id="attestation-with-a-platform"),
    pytest.param(index(entry(AMD, "linux", "amd64"), entry(ARM, "unknown", "unknown")), "only in part",
                 id="unknown-without-the-mark"),
    pytest.param(json.dumps({"mediaType": ["x"], "manifests": []}).encode(), "malformed media type", id="media-type-list"),
    pytest.param(index(entry(AMD, "linux", "")), "no usable platform", id="no-architecture"),
    pytest.param(index(entry(AMD, "linux", "amd64&x")), "no usable platform", id="odd-architecture"),
    pytest.param(index({"mediaType": OCI_IMAGE, "digest": AMD, "size": 1}), "no usable platform", id="no-platform"),
    pytest.param(json.dumps({"mediaType": "application/vnd.oci.artifact.manifest.v1+json"}).encode(), "neither",
                 id="other-media-type"),
    pytest.param(json.dumps({"mediaType": OCI_INDEX, "manifests": {}}).encode(), "no list", id="manifests-not-a-list"),
    pytest.param(json.dumps([1, 2]).encode(), "not a JSON object", id="not-an-object"),
    pytest.param(b"not json", "not JSON", id="not-json"),
]


@pytest.mark.parametrize(("raw", "message"), BAD)
def test_what_cannot_be_split_safely_stops_the_run(raw: bytes, message: str) -> None:
    with pytest.raises(image_platforms.PlatformError, match=message):
        image_platforms.platforms(raw, digest_of(raw))


def test_bytes_that_do_not_hash_to_the_digest_stop_the_run() -> None:
    raw = index(entry(AMD, "linux", "amd64"), entry(ARM, "linux", "arm64"))
    with pytest.raises(image_platforms.PlatformError, match="do not hash"):
        image_platforms.platforms(raw, "sha256:" + "0" * 64)
    with pytest.raises(image_platforms.PlatformError, match="not a sha256 digest"):
        image_platforms.platforms(raw, digest_of(raw) + "\n")


def test_the_command_line_prints_json_or_fails_with_an_annotation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = index(entry(AMD, "linux", "amd64"), entry(ARM, "linux", "arm64"), attestation(ARM))
    path = tmp_path / "raw.json"
    path.write_bytes(raw)
    assert image_platforms.main(["--manifest-file", str(path), "--digest", digest_of(raw)]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"digest": AMD, "platform": "linux/amd64"}, {"digest": ARM, "platform": "linux/arm64"},
    ]
    assert image_platforms.main(["--manifest-file", str(path), "--digest", AMD, "--label", "ghcr.io/a/b:1"]) == 1
    assert capsys.readouterr().err.startswith("::error::ghcr.io/a/b:1: the manifest bytes do not hash")
    # A line break in a message would start a workflow command of its own.
    odd = json.dumps({"mediaType": "x\n::warning::y"}).encode()
    path.write_bytes(odd)
    assert image_platforms.main(["--manifest-file", str(path), "--digest", digest_of(odd), "--label", "a\nb"]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.startswith("::error::a%0Ab: ")

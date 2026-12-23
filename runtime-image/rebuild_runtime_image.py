#!/usr/bin/env python3
"""Build a runtime image and emit its manifest, from the image itself.

Two images (see the README):

    gb10-vllm  Dockerfile.gb10-vllm  aarch64, NVIDIA DGX Spark (GB10), on vLLM's own image
    x86_64     Dockerfile.x86_64     generic x86_64 NVIDIA, Turing to Blackwell

Runs anywhere that can produce the image's platform: natively (a DGX node or
an arm64 CI runner for ``gb10-vllm``, any x86_64 machine for ``x86_64``) or through
``docker buildx`` with binfmt/QEMU (``--platform``). No step needs a GPU:
nothing compiles against the local CUDA stack, and the build-time assertions
only *execute* the target architecture, which emulation handles.

What still requires the hardware is **certification**, not the build. A build
asserts that the image is well-formed; a certification run on real machines is
what earns ``overall_status``. So every manifest written here says
``uncertified``; ``--record-certification`` adds a run's verdict.

Why this script exists
----------------------
The deployed image once drifted from every record of it: the manifest named a
build that existed on neither DGX node, and the two nodes held byte-identical
content under different config IDs. The cause was not the build -- it was that
identity was **transcribed by hand** into places that then disagreed.

So nothing is transcribed. Each runtime has its own manifest
(``runtime-manifest-<flavor>-<release>.json``; the backend ships every
``runtime-manifest*.json`` here as one runtime of its flavor). The manifest
carries ``rootfs_layers`` (the RootFS
layer diff IDs, which survive a save/load transfer and a registry round trip)
and the backend derives the content digest from them through
``RuntimeBundleManifest.from_runtime_manifest``. The digest algorithm lives in
exactly one place -- ``faden_backend.services.inference.bundles`` -- and is
deliberately *not* reimplemented here.

Stack versions come from the helper inside the finished image
(``llm-port-ray-runtime versions``), the same source the agent and the
``system_fingerprint`` use. The architectures the image's torch was compiled
for are read from torch itself, without a GPU (``get_arch_list`` returns
nothing on a machine that has none, which is every CI runner).

Usage
-----
    python3 rebuild_runtime_image.py --flavor gb10-vllm --build         # gb10, on a DGX node
    python3 rebuild_runtime_image.py --flavor x86_64 --build          # on any x86_64 box
    python3 rebuild_runtime_image.py --flavor gb10-vllm --build --platform linux/arm64   # gb10, off-node
    python3 rebuild_runtime_image.py --flavor gb10-vllm --build --distribute admin@spark-1
    python3 rebuild_runtime_image.py --verify-peer admin@spark-1

    # a new build of a release that is already out: a runtime of its own (-2 after its names)
    python3 rebuild_runtime_image.py --flavor x86_64 --build --revision 2

    # after certifying on the hardware (deploy_and_certify_2node.ps1):
    python3 rebuild_runtime_image.py --manifest runtime-manifest-gb10-vllm0.29.0.json \
        --record-certification dgx_spark_2node_certification_report.json --channel stable

    # CI (.github/workflows/runtime-image-release.yml):
    python3 rebuild_runtime_image.py --flavor x86_64 --build --push \\
        --tag ghcr.io/fadenstack/ray-runtime-x86_64:2.58.0-1

``--verify-peer`` re-reads both nodes' layer lists and fails if they differ,
which is the check that would have caught the original drift.

``--record-certification`` puts a certification run's verdict into the
manifest, and only when the report's layers are the manifest's: evidence from
one build never certifies another. ``--channel preview`` records that clusters
get the runtime only when an operator chooses it.
"""

from __future__ import annotations

import argparse
import json
import pprint
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _from_ref(dockerfile: str) -> str:
    """The image a Dockerfile builds on: its last ``FROM``; empty when none."""
    ref = ""
    for line in (HERE / dockerfile).read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words and words[0].upper() == "FROM":
            ref = next((w for w in words[1:] if not w.startswith("--")), "")
    return ref


#: The GB10 runtime is named after its vLLM base: ``FROM
#: vllm/vllm-openai:v0.29.0-aarch64-ubuntu2404`` makes it ``vllm0.29.0``. A new
#: release is the one edit to that line; its manifest, tag and runtime id
#: follow, so the runtimes already shipped keep theirs. What it holds besides
#: open source -- NVIDIA's CUDA packages, as vLLM's image carries them -- is under
#: NVIDIA's licences (runtime-image/NOTICE).
_GB10_VLLM_RELEASE = "vllm" + _from_ref("Dockerfile.gb10-vllm").rsplit(":", 1)[-1].split("-")[0].lstrip("v")


def _pinned_vllm(dockerfile: str) -> str:
    found = re.search(r'"vllm(?:\[[^\]]*\])?==([0-9][^"]*)"', (HERE / dockerfile).read_text(encoding="utf-8"))
    return "vllm" + found.group(1) if found else ""


#: The x86_64 runtime is named after the vLLM its Dockerfile installs: ``"vllm[audio]==0.31.0"`` makes it
#: ``vllm0.31.0``. The one before it, vLLM 0.26.0, keeps the names it shipped with
#: (runtime-manifest-x86_64.json, faden-ray-vllm-x86_64-ray2.58).
_X86_VLLM_RELEASE = _pinned_vllm("Dockerfile.x86_64")


@dataclass(frozen=True)
class Flavor:
    """One runtime image: how it is built and where its manifest goes.

    ``name`` goes into the manifest: the backend keeps what every runtime of a
    flavor shares (the machine it is for, mounts, tuning) under that name.
    """

    name: str
    dockerfile: str
    manifest: str
    default_tag: str
    runtime_id: str
    hardware_target: str
    #: What the image is for.
    target_hardware: dict = field(default_factory=dict, compare=False, hash=False)


_GB10_HARDWARE = {
    "platform": "NVIDIA DGX Spark", "gpu": "NVIDIA GB10", "compute_capability": "12.1",
    "architecture": "aarch64", "interconnect": "200Gb/s direct link",
}

#: By ``--flavor``. The GB10 runtimes are of the ``gb10`` flavor: the backend
#: keeps what they share (the machine, mounts, tuning) under that name.
FLAVORS: dict[str, Flavor] = {
    key: flavor
    for key, flavor in (
        ("gb10-vllm", Flavor(
            name="gb10",
            dockerfile="Dockerfile.gb10-vllm",
            manifest=f"runtime-manifest-gb10-{_GB10_VLLM_RELEASE}.json",
            default_tag=f"faden/ray-vllm-gb10:ray2.58-{_GB10_VLLM_RELEASE}",
            runtime_id=f"faden-ray-vllm-gb10-ray2.58-{_GB10_VLLM_RELEASE}",
            hardware_target="NVIDIA DGX Spark / GB10",
            target_hardware=dict(_GB10_HARDWARE),
        )),
        ("x86_64", Flavor(
            name="x86_64",
            dockerfile="Dockerfile.x86_64",
            manifest=f"runtime-manifest-x86_64-{_X86_VLLM_RELEASE}.json",
            default_tag=f"faden-ray-runtime-x86_64:ray2.58-{_X86_VLLM_RELEASE}",
            runtime_id=f"faden-ray-vllm-x86_64-ray2.58-{_X86_VLLM_RELEASE}",
            hardware_target="generic x86_64 NVIDIA",
            target_hardware={"platform": "generic x86_64", "gpu": "NVIDIA", "architecture": "x86_64"},
        )),
    )
}

def revised(flavor: Flavor, revision: int | None) -> Flavor:
    """The flavor's names for a new build of a release that is already out: ``-<revision>`` after each.

    Clusters record the ``runtime_id`` they run, and the Runtime card offers another id as an update. A new
    build under the old id would reach a cluster with no notice, at its next restart or recovery. So a new
    build is a runtime of its own, and the tag the earlier build was published under stays where it is.
    """
    if revision is None:
        return flavor
    if revision < 2:  # noqa: PLR2004 - the first build of a release has no suffix
        raise SystemExit("--revision starts at 2: the first build of a release has no suffix")
    suffix = f"-{revision}"
    return replace(
        flavor,
        manifest=flavor.manifest.removesuffix(".json") + suffix + ".json",
        default_tag=flavor.default_tag + suffix,
        runtime_id=flavor.runtime_id + suffix,
    )


#: The certification runner's verdicts, in the catalogue's words.
_VERDICTS = {"PASSED": "passed", "PASSED_WITH_PARTIAL": "partial", "FAILED": "failed"}
#: ``stable``: what clusters get unless they choose otherwise. ``preview``:
#: only a cluster whose operator chose it.
CHANNELS = ("stable", "preview")

#: Read inside the image, with no GPU: the SM architectures torch was built for
#: and the machine it runs on. ``torch.cuda.get_arch_list()`` would say [] on a
#: runner without a GPU, so this asks the compiled-in flags directly.
_ARCH_PROBE = (
    "import json, platform, torch\n"
    "flags = torch._C._cuda_getArchFlags() if hasattr(torch._C, '_cuda_getArchFlags') else ''\n"
    "print(json.dumps({'machine': platform.machine(), 'arch_list': (flags or '').split()}))\n"
)


class BuildError(RuntimeError):
    """A step failed; the message carries the command output."""


def _run(cmd: list[str], *, capture: bool = True) -> str:
    """Run a command, raising :class:`BuildError` with its output on failure."""
    proc = subprocess.run(
        cmd,
        capture_output=capture,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise BuildError(f"{' '.join(cmd)} failed ({proc.returncode}): {detail}")
    return (proc.stdout or "").strip()


def _ssh(target: str, remote_cmd: str) -> str:
    """Run one command on *target* over ssh."""
    return _run(["ssh", target, remote_cmd])


def _json_from(raw: str, what: str) -> dict:
    """The JSON document in a command's output, tolerating log lines around it."""
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    start = raw.find("{")
    if start < 0:
        raise BuildError(f"{what} produced no JSON: {raw[:200]}")
    return json.loads(raw[start:])


def build(tag: str, flavor: Flavor, *, no_cache: bool, platform: str | None = None) -> None:
    """Build the image from its Dockerfile in this directory.

    The Dockerfiles assert both the metrics import path and the helper's verb
    surface, so a build that would strand a node fails here instead of on a
    node at deploy time.

    *platform* selects a cross build through ``buildx`` with binfmt/QEMU;
    ``--load`` puts the result in the local image store, which is what
    ``inspect_image`` reads.
    """
    if platform:
        cmd = ["docker", "buildx", "build", "--platform", platform, "--load", "-t", tag]
    else:
        cmd = ["docker", "build", "-t", tag]
    cmd += ["-f", str(HERE / flavor.dockerfile)]
    # The x86_64 image installs the operating system's updates in a step keyed on this value, so a build takes the
    # updates of its own day, not those of a cached layer.
    cmd += ["--build-arg", f"SYSTEM_UPDATE={datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ}"]
    if no_cache:
        cmd.append("--no-cache")
    cmd.append(str(HERE))
    print(f"==> docker build {tag} ({flavor.dockerfile})")
    subprocess.run(cmd, check=True)


def push(tag: str) -> None:
    """Push to the registry the tag names, so the manifest can record its digest."""
    print(f"==> docker push {tag}")
    subprocess.run(["docker", "push", tag], check=True)


def inspect_image(tag: str) -> dict:
    """Read the identity fields off the built image."""
    raw = _run(["docker", "image", "inspect", tag])
    data = json.loads(raw)
    if not data:
        raise BuildError(f"docker image inspect returned nothing for {tag}")
    entry = data[0]
    layers = list((entry.get("RootFS") or {}).get("Layers") or [])
    if not layers:
        raise BuildError(f"{tag} reports no RootFS layers; cannot establish identity")
    # The digest of *this* reference, when it has been pushed or pulled; a
    # side-loaded image has none, which the backend accepts.
    repository = tag.rsplit(":", 1)[0] if ":" in tag.rsplit("/", 1)[-1] else tag
    repo_digest = None
    for ref in entry.get("RepoDigests") or []:
        name, _, digest = ref.partition("@")
        if name == repository:
            repo_digest = digest
            break
    return {
        "image_id": entry.get("Id"),
        "rootfs_layers": layers,
        "repo_digest": repo_digest,
        "architecture": entry.get("Architecture"),
        "os": entry.get("Os"),
    }


def base_image_of(flavor: Flavor) -> dict:
    """The image *flavor*'s Dockerfile builds on, as the local Docker knows it.

    Read from the last ``FROM`` line, then from the base image the build just
    pulled: its digest, architecture and OS. Empty when the Dockerfile names
    none; without a local copy, only the repository and tag.
    """
    ref = _from_ref(flavor.dockerfile)
    if not ref:
        return {}
    repository, tag = (ref.rsplit(":", 1) if ":" in ref.rsplit("/", 1)[-1] else (ref, "latest"))
    base: dict = {"repository": repository, "tag": tag}
    try:
        entry = json.loads(_run(["docker", "image", "inspect", ref]))[0]
    except (BuildError, ValueError, IndexError):
        return base
    for repo_digest in entry.get("RepoDigests") or []:
        name, _, digest = repo_digest.partition("@")
        if name in (repository, f"docker.io/library/{repository}", f"library/{repository}"):
            base["digest"] = digest
            break
    for key, value in (("architecture", entry.get("Architecture")), ("os", entry.get("Os"))):
        if value:
            base[key] = value
    return base


def read_stack_versions(tag: str, *, platform: str | None = None) -> dict:
    """Ask the helper inside the image what it actually has.

    One source for the versions, so the bundle catalog and the helper's own
    report cannot disagree. Under emulation the helper runs slower but reports
    the same thing.
    """
    cmd = ["docker", "run", "--rm"]
    if platform:
        cmd += ["--platform", platform]
    cmd += ["--entrypoint", "llm-port-ray-runtime", tag, "versions"]
    report = _json_from(_run(cmd), "helper 'versions'")
    return {key: value for key, value in report.items() if value is not None}


#: What the image can load, for the marketplace to say before a download
#: whether a model can run here at all: the model types its Transformers and
#: vLLM can parse a config.json of, and the architectures vLLM runs natively.
_SUPPORT_PROBE = (
    "import json\n"
    "from transformers.models.auto.configuration_auto import CONFIG_MAPPING_NAMES\n"
    "types = set(CONFIG_MAPPING_NAMES)\n"
    "try:\n"
    "    from vllm.transformers_utils.config import _CONFIG_REGISTRY\n"
    "    types |= set(_CONFIG_REGISTRY)\n"
    "except Exception:\n"
    "    pass\n"
    "from vllm import ModelRegistry\n"
    "try:\n"
    "    import diffusers\n"
    "    pipelines = sorted(n for n in dir(diffusers) if n.endswith('Pipeline'))\n"
    "except Exception:\n"
    "    pipelines = []\n"
    "print(json.dumps({'supported_model_types': sorted(types),"
    " 'supported_architectures': sorted(ModelRegistry.get_supported_archs()),"
    " 'supported_pipelines': pipelines}))\n"
)


def read_support(tag: str, *, platform: str | None = None) -> dict:
    """The model types and architectures the image can load (``_SUPPORT_PROBE``).

    A 132 GB model was downloaded to two DGX Sparks before vLLM said its
    ``model_type`` was one its Transformers did not know. Read off the image
    here, the marketplace says so before the download.
    """
    cmd = ["docker", "run", "--rm"]
    if platform:
        cmd += ["--platform", platform]
    cmd += ["--entrypoint", "python3", tag, "-c", _SUPPORT_PROBE]
    facts = _json_from(_run(cmd), "support probe")
    return {
        "supported_model_types": list(facts.get("supported_model_types") or []),
        "supported_architectures": list(facts.get("supported_architectures") or []),
        "supported_pipelines": list(facts.get("supported_pipelines") or []),
    }


def read_arch(tag: str, *, platform: str | None = None) -> dict:
    """The SM architectures the image's torch was compiled for, as capabilities too."""
    cmd = ["docker", "run", "--rm"]
    if platform:
        cmd += ["--platform", platform]
    cmd += ["--entrypoint", "python3", tag, "-c", _ARCH_PROBE]
    facts = _json_from(_run(cmd), "architecture probe")
    arch_list = [a for a in facts.get("arch_list") or [] if a.startswith("sm_")]
    # sm_75 -> "7.5", sm_121a -> "12.1": the form the node agent reports.
    # NVIDIA's builds name family-specific targets with a suffix.
    numbers = {m.group(1) for a in arch_list if (m := re.match(r"sm_(\d{2,3})", a))}
    caps = sorted(
        {f"{n[:-1]}.{n[-1]}" for n in numbers},
        key=lambda c: tuple(int(part) for part in c.split(".")),
    )
    return {"machine": facts.get("machine"), "arch_list": arch_list, "compute_capabilities": caps}


def remote_layers(target: str, tag: str) -> list[str]:
    """Read a peer node's RootFS layers for the same tag."""
    out = _ssh(
        target,
        "docker image inspect --format '{{json .RootFS.Layers}}' " + shlex.quote(tag),
    )
    return list(json.loads(out))


def distribute(tag: str, target: str) -> None:
    """Stream the image to a peer node.

    ``docker save | ssh docker load`` rather than a registry push: a site's
    nodes may be air-gapped, and this is the transfer under which the config
    ID changes but the layer diff IDs do not -- which is exactly why identity
    is based on the latter.
    """
    print(f"==> transferring {tag} to {target}")
    save = subprocess.Popen(["docker", "save", tag], stdout=subprocess.PIPE)
    load = subprocess.Popen(["ssh", target, "docker load"], stdin=save.stdout)
    if save.stdout is not None:
        save.stdout.close()
    load.communicate()
    save.wait()
    if load.returncode != 0 or save.wait() != 0:
        raise BuildError(f"transfer to {target} failed")


def verify_peer(tag: str, target: str, local_layers: list[str]) -> None:
    """Fail unless the peer holds byte-identical content.

    Comparing the layer lists directly means this check never needs the
    backend's digest function, so there is no second implementation of it to
    drift.
    """
    peer = remote_layers(target, tag)
    if peer != local_layers:
        raise BuildError(
            f"{target} holds different content for {tag}: "
            f"{len(peer)} layers vs {len(local_layers)} locally, lists differ. "
            "Re-run with --distribute."
        )
    print(f"==> {target} holds identical content ({len(peer)} layers)")


def write_manifest(
    path: Path, tag: str, flavor: Flavor, identity: dict, stack: dict, arch: dict, support: dict | None = None,
) -> dict:
    """Write the manifest with generated identity.

    ``rootfs_digest`` is deliberately absent: the backend computes it from
    ``rootfs_layers``. Writing both would reintroduce the transcription this
    script exists to remove.
    """
    manifest = {
        "schema_version": "1.1.0",
        # The flavor's: carried over from the manifest before it, a newer
        # build went on calling itself the older runtime.
        "runtime_id": flavor.runtime_id,
        "flavor": flavor.name,
        "release_tag": tag,
        "image_id": identity["image_id"],
        "rootfs_layers": identity["rootfs_layers"],
        "repo_digest": identity.get("repo_digest"),
        # What the image is built on: the Dockerfile's FROM and the base image
        # the build pulled (its digest is not recorded in the image itself).
        "base_image": base_image_of(flavor),
        "target_hardware": dict(flavor.target_hardware),
        "stack_components": stack,
        "machine": arch.get("machine") or identity.get("architecture"),
        "arch_list": arch.get("arch_list", []),
        "compute_capabilities": arch.get("compute_capabilities", []),
        # What it can load: model types (Transformers + vLLM configs) and the
        # architectures vLLM runs natively (``read_support``).
        "supported_model_types": (support or {}).get("supported_model_types", []),
        "supported_architectures": (support or {}).get("supported_architectures", []),
        # The picture pipelines its diffusers runs (a model_index.json's
        # ``_class_name``); none for an image without diffusers.
        "supported_pipelines": (support or {}).get("supported_pipelines", []),
        # Certification is evidence from a run, not from a build, so none of
        # it survives a rebuild (--record-certification adds it).
        "certification": {
            "hardware_target": flavor.hardware_target,
            "overall_status": "uncertified",
            "checks": [],
            "checks_passed": 0,
            "checks_total": 0,
            "timestamp": None,
            "detail": "built; certify it on its hardware before the catalogue points at it",
        },
    }
    _save(path, manifest)
    return manifest


def _save(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"==> wrote {path}")


def record_certification(path: Path, report_path: Path, *, channel: str = "stable") -> dict:
    """Put a certification run's verdict into the manifest of the image it ran.

    The report names the RootFS layers each machine ran
    (``deploy_and_certify_2node.ps1`` reads them off both), and they must be
    this manifest's: evidence from another build is refused.
    """
    manifest = json.loads(path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    ran = (report.get("image") or {}).get("rootfs_layers") or {}
    if not ran:
        raise BuildError(f"{report_path.name} does not say which image ran; certify with deploy_and_certify_2node.ps1")
    other = sorted(node for node, layers in ran.items() if list(layers) != manifest.get("rootfs_layers"))
    if other:
        raise BuildError(
            f"the {' and '.join(other)} ran other content than {path.name} describes "
            f"({manifest.get('release_tag')}); certify that image, or record against the right manifest"
        )
    verdict = _VERDICTS.get(str(report.get("overall_status") or "").upper())
    if verdict is None:
        raise BuildError(f"{report_path.name} carries no verdict (overall_status)")
    checks = [
        {"name": c.get("check"), "status": c.get("status"), "detail": str(c.get("detail") or "")}
        for c in report.get("checks") or []
    ]
    manifest["certification"] = {
        "hardware_target": (manifest.get("certification") or {}).get("hardware_target"),
        "overall_status": verdict,
        "channel": channel,
        "checks": checks,
        "checks_passed": sum(1 for c in checks if str(c["status"]).upper() == "PASS"),
        "checks_total": len(checks),
        "timestamp": report.get("timestamp"),
        # How many machines ran it, never their addresses: the manifest is published.
        "detail": f"{report.get('target') or 'certification run'}: {len(ran)} machines",
    }
    _save(path, manifest)
    return manifest


def print_summary(manifest: dict) -> None:
    """What was minted, in the terms the catalogue uses."""
    summary = {
        "runtime_id": manifest["runtime_id"],
        "release_tag": manifest["release_tag"],
        "image_id": manifest["image_id"],
        "repo_digest": manifest["repo_digest"],
        "layers": len(manifest["rootfs_layers"]),
        "stack_components": manifest["stack_components"],
        "compute_capabilities": manifest["compute_capabilities"],
    }
    print("\n==> minted:")
    print(pprint.pformat(summary, indent=4, width=100, sort_dicts=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--flavor", choices=sorted(FLAVORS), default="gb10-vllm", help="which runtime image (default gb10-vllm)")
    parser.add_argument("--tag", help="image reference to build/inspect (default: the flavor's local tag)")
    parser.add_argument(
        "--revision", type=int, metavar="N",
        help="a new build of a release that is out: -N after the manifest, runtime id and local tag (from 2)",
    )
    parser.add_argument("--build", action="store_true", help="run docker build first")
    parser.add_argument("--no-cache", action="store_true", help="build without the layer cache")
    parser.add_argument(
        "--platform",
        metavar="OS/ARCH",
        help="cross-build through buildx for this platform (e.g. linux/arm64); omit for a native build",
    )
    parser.add_argument("--push", action="store_true", help="push the tag and record its registry digest")
    parser.add_argument(
        "--manifest",
        metavar="PATH",
        help="where to write the manifest (default: the flavor's manifest in this directory)",
    )
    parser.add_argument(
        "--distribute",
        metavar="USER@HOST",
        help="stream the built image to this peer node and verify it landed identical",
    )
    parser.add_argument(
        "--verify-peer",
        metavar="USER@HOST",
        help="only compare this node's layers against a peer's, then exit",
    )
    parser.add_argument(
        "--record-certification",
        metavar="REPORT",
        help="only put this certification report's verdict into the manifest, then exit",
    )
    parser.add_argument(
        "--channel", choices=CHANNELS, default="stable",
        help="with --record-certification: stable (clusters get it) or preview (only when chosen)",
    )
    args = parser.parse_args(argv)
    flavor = revised(FLAVORS[args.flavor], args.revision)
    tag = args.tag or flavor.default_tag
    manifest_path = Path(args.manifest) if args.manifest else HERE / flavor.manifest

    try:
        if args.record_certification:
            cert = record_certification(
                manifest_path, Path(args.record_certification), channel=args.channel,
            )["certification"]
            print(
                f"==> {manifest_path.name}: {cert['overall_status']} "
                f"({cert['checks_passed']}/{cert['checks_total']}), {cert['channel']}"
            )
            return 0
        if args.verify_peer and not args.build:
            identity = inspect_image(tag)
            verify_peer(tag, args.verify_peer, identity["rootfs_layers"])
            return 0

        if args.build:
            build(tag, flavor, no_cache=args.no_cache, platform=args.platform)
        if args.push:
            push(tag)

        identity = inspect_image(tag)
        stack = read_stack_versions(tag, platform=args.platform)
        arch = read_arch(tag, platform=args.platform)
        support = read_support(tag, platform=args.platform)
        manifest = write_manifest(manifest_path, tag, flavor, identity, stack, arch, support)

        if args.distribute:
            distribute(tag, args.distribute)
            verify_peer(tag, args.distribute, identity["rootfs_layers"])

        print_summary(manifest)
        print(
            f"\n==> next: certify it on its hardware, record the report "
            f"(--record-certification), then commit {manifest_path.name}; "
            f"the backend ships it as a {flavor.name} runtime."
        )
        return 0
    except (BuildError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

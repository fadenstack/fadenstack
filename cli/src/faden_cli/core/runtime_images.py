"""Runtime images: the containers models run in, fetched onto the server.

A machine never pulls its runtime image from the internet. The Fadenstack
server exports the pinned image from its own Docker and the machine downloads
it from the server, or from a cluster peer that already has it. So the server
has to hold every runtime image a machine may ask for -- and nothing put it
there: a fresh install could take over a cluster that already had its image,
and could not give a new machine one.

``deploy`` and ``upgrade`` now fetch them from the registry the release
publishes to (``ghcr.io/fadenstack/ray-runtime-*``). Which images is not decided
here: they are read out of this release's backend image, from the same
runtime manifests the backend builds its catalogue from, so the CLI can never
fetch a build the backend would then refuse.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from faden_cli.core.env_gen import read_env_file

#: Architectures as machines report them (``uname -m``), with the names
#: registries and Docker use for the same thing.
ARCHITECTURES = ("x86_64", "aarch64")
_ARCH_ALIASES = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}
_PLATFORMS = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}

#: Run inside the backend image, whose working directory holds the manifests.
_READ_MANIFESTS = (
    "import glob, json\n"
    "print(json.dumps({p.rsplit('/', 1)[-1]: json.load(open(p))"
    " for p in sorted(glob.glob('runtime-image/runtime-manifest*.json'))}))\n"
)

DEFAULT_REGISTRY = "ghcr.io/fadenstack"


@dataclass(frozen=True)
class RuntimeImage:
    """One runtime image a release pins."""

    manifest: str
    ref: str
    arch: str
    rootfs_layers: tuple[str, ...]
    os: str = "linux"
    rootfs_digest: str = ""
    flavor: str = ""

    @property
    def target(self) -> str:
        """The target name an operator selects."""
        return self.flavor if self.os == "darwin" else self.arch

    @property
    def platform(self) -> str | None:
        """The platform of the Docker image, including the Linux carrier for Mac runtimes."""
        if self.os == "darwin":
            return "linux/arm64"
        return _PLATFORMS.get(self.arch)

    @property
    def published(self) -> bool:
        """Whether the reference names a registry to pull it from.

        Until a runtime release is certified, a manifest can still name a
        build that only ever existed on the machines it was made on
        (``faden/ray-vllm-gb10:…``); pulling that would ask Docker Hub for
        an image nobody published.
        """
        return is_registry_ref(self.ref)


@dataclass
class Outcome:
    """What became of one image."""

    image: RuntimeImage
    status: str  # present | pulled | skipped | not_published | failed | mismatch
    detail: str = ""


@dataclass
class Report:
    """Everything ``fetch`` did, for the caller to print."""

    backend_image: str
    outcomes: list[Outcome] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        """Whether everything that was wanted is on the server."""
        return not self.error and not any(o.status in {"failed", "mismatch"} for o in self.outcomes)


def is_registry_ref(ref: str) -> bool:
    """``ghcr.io/org/name:tag`` yes; ``org/name:tag`` or ``name:tag`` no (they mean Docker Hub)."""
    first, sep, _ = ref.partition("/")
    return bool(sep) and ("." in first or ":" in first or first == "localhost")


def normalise_arch(value: str) -> str:
    """``amd64`` -> ``x86_64``, ``arm64`` -> ``aarch64``; empty for anything else."""
    return _ARCH_ALIASES.get((value or "").strip().lower(), "")


def parse_selection(value: str | None) -> set[str]:
    """``all`` selects Linux targets; ``darwin-arm64`` must be named explicitly.

    Raises:
        ValueError: an architecture nobody builds a runtime for.
    """
    text = (value or "all").strip().lower()
    if not text:
        text = "all"
    if text == "none":
        return set()
    chosen: set[str] = set()
    for part in text.split(","):
        part = part.strip()
        if part == "all":
            chosen.update(ARCHITECTURES)
            continue
        target = part if part == "darwin-arm64" else normalise_arch(part)
        if not target:
            raise ValueError(f"unknown architecture {part!r}; use all, none, x86_64, aarch64 or darwin-arm64")
        chosen.add(target)
    return chosen


def backend_image(env_path: Path) -> str:
    """The backend image this install runs, as the compose file names it."""
    env = read_env_file(env_path) if env_path.exists() else {}
    registry = (env.get("REGISTRY") or DEFAULT_REGISTRY).rstrip("/")
    version = env.get("VERSION") or "latest"
    return f"{registry}/backend:{version}"


def _arch_of(manifest: dict) -> str:
    for value in (
        manifest.get("machine"),
        (manifest.get("target_hardware") or {}).get("architecture"),
        (manifest.get("base_image") or {}).get("architecture"),
    ):
        arch = normalise_arch(str(value or ""))
        if arch:
            return arch
    return ""


def _docker() -> str:
    docker = shutil.which("docker")
    if not docker:
        raise RuntimeError("docker is not on PATH")
    return docker


def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, text=True, **kwargs)  # noqa: S603


def pinned(image: str) -> list[RuntimeImage]:
    """The runtime images *image* (a backend image) pins, read out of it.

    Raises:
        RuntimeError: the backend image cannot be run or holds no manifests.
    """
    proc = _run(
        [_docker(), "run", "--rm", "--entrypoint", "python", image, "-c", _READ_MANIFESTS],
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
        raise RuntimeError(f"could not read the runtime manifests from {image}: {detail[0]}")
    manifests: dict[str, dict] = {}
    for line in reversed((proc.stdout or "").splitlines()):
        if line.strip().startswith("{"):
            manifests = json.loads(line)
            break
    images = []
    for name, manifest in manifests.items():
        ref = str(manifest.get("release_tag") or manifest.get("target_image") or "")
        if not ref:
            continue
        flavor = str(manifest.get("flavor") or "")
        images.append(
            RuntimeImage(
                manifest=name,
                ref=ref,
                arch=_arch_of(manifest),
                rootfs_layers=tuple(manifest.get("rootfs_layers") or ()),
                os="darwin" if flavor.startswith("darwin-") else "linux",
                rootfs_digest=str((manifest.get("native") or {}).get("rootfs_digest") or ""),
                flavor=flavor,
            )
        )
    return images


def local_layers(ref: str) -> tuple[str, ...] | None:
    """The layers of *ref* in this server's Docker, or None when it is not here."""
    proc = _run(
        [_docker(), "image", "inspect", "--format", "{{json .RootFS.Layers}}", ref],
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return tuple(json.loads(proc.stdout.strip() or "[]"))
    except ValueError:
        return None


def matches_layers(image: RuntimeImage, layers: tuple[str, ...] | None) -> bool:
    """Whether the inspected image has the layer identity pinned by the release."""
    if layers is None:
        return False
    if not image.rootfs_layers and image.rootfs_digest:
        return rootfs_digest(layers) == image.rootfs_digest
    return layers == image.rootfs_layers


def pull(image: RuntimeImage) -> int:
    """``docker pull`` it, for its own platform, showing Docker's progress."""
    cmd = [_docker(), "pull"]
    if image.platform:
        # The GB10 image exists only for arm64. An x86_64 server that hands it
        # to DGX machines has to be told which platform it wants, or Docker
        # finds "no matching manifest" for its own.
        cmd += ["--platform", image.platform]
    cmd.append(image.ref)
    return _run(cmd).returncode


def fetch(image: str, *, architectures: set[str]) -> Report:
    """Put every runtime image *image* pins, for the chosen targets, on this server."""
    report = Report(backend_image=image)
    try:
        images = pinned(image)
    except RuntimeError as exc:
        report.error = str(exc)
        return report
    if not images:
        report.error = f"{image} names no runtime images"
        return report

    for runtime in images:
        if runtime.target and runtime.target not in architectures:
            detail = f"{runtime.target} not chosen"
            if runtime.os == "darwin":
                detail = (
                    f"{runtime.target} is fetched only when chosen: add it to --runtime-images "
                    f"(for example all,{runtime.target})"
                )
            report.outcomes.append(Outcome(runtime, "skipped", detail))
            continue
        # Identity is the pinned layer list or the native carrier's layer digest.
        have = local_layers(runtime.ref)
        if matches_layers(runtime, have):
            report.outcomes.append(Outcome(runtime, "present"))
            continue
        if not runtime.published:
            report.outcomes.append(
                Outcome(runtime, "not_published", "names no registry; load it with docker load"),
            )
            continue
        if pull(runtime) != 0:
            report.outcomes.append(Outcome(runtime, "failed", "docker pull failed"))
            continue
        have = local_layers(runtime.ref)
        if (runtime.rootfs_layers or runtime.rootfs_digest) and not matches_layers(runtime, have):
            # The tag was moved, or the registry serves another build: the
            # backend would refuse to hand this to a machine.
            report.outcomes.append(
                Outcome(runtime, "mismatch", "the registry's image is not the build this release pins"),
            )
            continue
        report.outcomes.append(Outcome(runtime, "pulled"))
    return report


# ── the machines' model-TLS proxy ──────────────────────────────────────────

#: nginx in front of the models on every machine (the node agent's
#: ``model_tls.py`` pins the same build): one single-platform manifest per
#: architecture, and the content identity the agent checks (sha256 over the
#: ordered layer diff IDs). An air-gapped machine takes it from this server.
MODEL_TLS_NGINX = {
    "x86_64": (
        "nginx@sha256:0530961ff0592b58c10f767535cc0abdfccf9e389ff7cc90f87320c1bc7e8506",
        "sha256:268c8b4b4baa285e4082ade32c9f2f69a013617ea0b7d0ff25f711bdb10750e7",
    ),
    "aarch64": (
        "nginx@sha256:84dd96a0337ae0f15be81afa8c6bd99d06a514a2ab71a1503aba91ce4392ecc2",
        "sha256:2f89fd28b672e74bd0d11deb485485881ca606ccc04a6a14b05cca1272f0459a",
    ),
}
MODEL_TLS_TAG = "faden/model-tls-nginx:1.31.6-alpine-{arch}"


def rootfs_digest(layers: tuple[str, ...] | list[str]) -> str:
    """What the agent and the backend compare: sha256 over the layer IDs, one per line."""
    import hashlib  # noqa: PLC0415

    return "sha256:" + hashlib.sha256(chr(10).join(layers).encode()).hexdigest()


def fetch_model_tls(architectures: set[str]) -> list[tuple[str, str, str]]:
    """Hold the model-TLS proxy image for each chosen architecture: ``(tag, arch, outcome)``.

    Pulled by its single-platform manifest (so either Docker image store keeps
    exactly that platform under the tag) and checked against the pin before
    it is tagged where the agents ask for it.
    """
    out: list[tuple[str, str, str]] = []
    for arch, (ref, pin) in MODEL_TLS_NGINX.items():
        tag = MODEL_TLS_TAG.format(arch=arch)
        if arch not in architectures:
            out.append((tag, arch, "skipped"))
            continue
        have = local_layers(tag)
        if have and rootfs_digest(have) == pin:
            out.append((tag, arch, "present"))
            continue
        if _run([_docker(), "pull", "--platform", _PLATFORMS[arch], ref]).returncode != 0:
            out.append((tag, arch, "failed"))
            continue
        pulled = local_layers(ref)
        if not pulled or rootfs_digest(pulled) != pin:
            out.append((tag, arch, "mismatch"))
            continue
        if _run([_docker(), "tag", ref, tag], capture_output=True).returncode != 0:
            out.append((tag, arch, "failed"))
            continue
        out.append((tag, arch, "pulled"))
    return out

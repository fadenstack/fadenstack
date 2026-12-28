"""deploy and upgrade put the runtime images on the server; machines download them from it.

Nothing did before: a machine gets its runtime image from the server's own
Docker (or a cluster peer), and a fresh install had none to give -- it could
take over a cluster that already had its image, and could not equip a new
machine. The images a release pins are read out of its backend image, so the
CLI fetches exactly what the backend will hand out.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import runtime_images as cmd
from faden_cli.core import runtime_images as rt
from faden_cli.core.settings import FadenConfig

GB10 = "ghcr.io/fadenstack/ray-runtime-gb10:2.58.0-1"
X86 = "ghcr.io/fadenstack/ray-runtime-x86_64:2.58.0-1"
GB10_LAYERS = ["sha256:" + "1" * 64, "sha256:" + "2" * 64]
X86_LAYERS = ["sha256:" + "3" * 64]

MANIFESTS = {
    # The GB10 manifest names its architecture under target_hardware; the
    # x86_64 one as "machine" -- both shapes are in the repository.
    "runtime-manifest.json": {"release_tag": GB10, "rootfs_layers": GB10_LAYERS,
                              "target_hardware": {"architecture": "aarch64"}},
    "runtime-manifest-x86_64.json": {"release_tag": X86, "rootfs_layers": X86_LAYERS, "machine": "x86_64"},
}


class FakeDocker:
    """The docker commands the module runs, answered from a small image store."""

    def __init__(
        self,
        store: dict[str, list[str]] | None = None,
        *,
        registry: dict[str, list[str]] | None = None,
        manifests: dict[str, Any] | None = None,
        pull_fails: bool = False,
    ) -> None:
        self.store = dict(store or {})
        self.registry = registry if registry is not None else {GB10: GB10_LAYERS, X86: X86_LAYERS}
        self.manifests = MANIFESTS if manifests is None else manifests
        self.pull_fails = pull_fails
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        """Answer one docker command."""
        self.calls.append(argv)
        verb = argv[1]
        if verb == "run":
            out = "some log line\n" + json.dumps(self.manifests) + "\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if verb == "image":
            ref = argv[-1]
            if ref not in self.store:
                return subprocess.CompletedProcess(argv, 1, "", f"No such image: {ref}")
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.store[ref]), "")
        if verb == "pull":
            ref = argv[-1]
            if self.pull_fails or ref not in self.registry:
                return subprocess.CompletedProcess(argv, 1, "", "denied")
            self.store[ref] = self.registry[ref]
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    def pulls(self) -> list[list[str]]:
        """The pull commands run so far."""
        return [c for c in self.calls if c[1] == "pull"]


@pytest.fixture()
def docker(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.setattr(rt, "_run", fake)
    monkeypatch.setattr(rt.shutil, "which", lambda name: "docker")
    return fake


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeDocker) -> FakeDocker:
    monkeypatch.setattr(rt, "_run", fake)
    return fake


def test_the_images_come_from_the_backend_image_of_this_release(
    docker: FakeDocker, tmp_path: Path,
) -> None:
    env = tmp_path / ".env"
    env.write_text("VERSION=0.3.0\nREGISTRY=ghcr.io/fadenstack\n", encoding="utf-8")
    image = rt.backend_image(env)
    assert image == "ghcr.io/fadenstack/backend:0.3.0"

    pinned = {p.ref: p for p in rt.pinned(image)}
    assert set(pinned) == {GB10, X86}
    assert (pinned[GB10].arch, pinned[GB10].platform) == ("aarch64", "linux/arm64")
    assert (pinned[X86].arch, pinned[X86].platform) == ("x86_64", "linux/amd64")
    assert docker.calls[0][:5] == ["docker", "run", "--rm", "--entrypoint", "python"]


def test_an_install_without_a_version_pin_reads_latest(tmp_path: Path) -> None:
    assert rt.backend_image(tmp_path / ".env") == "ghcr.io/fadenstack/backend:latest"


def test_missing_images_are_pulled_for_their_own_platform(docker: FakeDocker) -> None:
    report = rt.fetch("backend:x", architectures={"x86_64", "aarch64"})
    assert report.ok
    assert sorted(o.status for o in report.outcomes) == ["pulled", "pulled"]
    # An x86_64 server that serves DGX machines holds the arm64 image too.
    assert ["docker", "pull", "--platform", "linux/arm64", GB10] in docker.pulls()
    assert ["docker", "pull", "--platform", "linux/amd64", X86] in docker.pulls()


def test_an_image_already_here_is_not_pulled_again(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker,
) -> None:
    fake = _use(monkeypatch, FakeDocker({GB10: GB10_LAYERS, X86: X86_LAYERS}))
    report = rt.fetch("backend:x", architectures={"x86_64", "aarch64"})
    assert [o.status for o in report.outcomes] == ["present", "present"]
    assert fake.pulls() == []


def test_only_the_chosen_architectures_are_fetched(docker: FakeDocker) -> None:
    report = rt.fetch("backend:x", architectures={"x86_64"})
    by_ref = {o.image.ref: o.status for o in report.outcomes}
    assert by_ref == {GB10: "skipped", X86: "pulled"}
    assert [c[-1] for c in docker.pulls()] == [X86]


def test_a_build_on_no_registry_is_not_asked_of_docker_hub(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker,
) -> None:
    """Before a runtime release is certified the manifest names a local build."""
    local = {"runtime-manifest.json": {"release_tag": "faden/ray-vllm-gb10:ray2.58-vllm0.29.0",
                                       "rootfs_layers": GB10_LAYERS, "base_image": {"architecture": "arm64"}}}
    fake = _use(monkeypatch, FakeDocker(manifests=local))
    report = rt.fetch("backend:x", architectures={"aarch64"})
    assert [o.status for o in report.outcomes] == ["not_published"]
    assert fake.pulls() == []


def test_a_refused_pull_is_reported_not_fatal(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker,
) -> None:
    _use(monkeypatch, FakeDocker(pull_fails=True))
    report = rt.fetch("backend:x", architectures={"x86_64"})
    assert [o.status for o in report.outcomes if o.image.ref == X86] == ["failed"]
    assert not report.ok


def test_a_moved_tag_is_caught(monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> None:
    """The registry serves another build under the tag: machines would refuse it."""
    _use(monkeypatch, FakeDocker(registry={X86: ["sha256:" + "9" * 64]}))
    report = rt.fetch("backend:x", architectures={"x86_64"})
    assert [o.status for o in report.outcomes if o.image.ref == X86] == ["mismatch"]


def test_a_backend_image_without_manifests_says_so(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker,
) -> None:
    _use(monkeypatch, FakeDocker(manifests={}))
    report = rt.fetch("backend:x", architectures={"x86_64"})
    assert "names no runtime images" in report.error


@pytest.mark.parametrize(("ref", "registry"), [
    (GB10, True),
    ("localhost:5000/ray-runtime:1", True),
    ("faden/ray-vllm-gb10:ray2.58-vllm0.29.0", False),
    ("faden-ray-runtime-x86_64:2.58.0", False),
])
def test_what_counts_as_a_registry(ref: str, registry: bool) -> None:
    assert rt.is_registry_ref(ref) is registry


def test_the_choice_is_read_and_checked() -> None:
    assert rt.parse_selection("all") == {"x86_64", "aarch64"}
    assert rt.parse_selection(None) == {"x86_64", "aarch64"}
    assert rt.parse_selection("none") == set()
    assert rt.parse_selection("amd64, arm64") == {"x86_64", "aarch64"}
    with pytest.raises(ValueError, match="riscv64"):
        rt.parse_selection("riscv64")


def test_a_choice_on_the_command_line_is_remembered_for_upgrades(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[str] = []
    monkeypatch.setattr(cmd, "save_config", lambda c: saved.append(c.runtime_images))
    cfg = FadenConfig()
    assert cmd.choose(cfg, "x86_64") == {"x86_64"}
    assert saved == ["x86_64"] and cfg.runtime_images == "x86_64"
    assert cmd.choose(cfg, None) == {"x86_64"}, "the next upgrade uses it"
    assert cmd.choose(cfg, "sparc") is None


@pytest.mark.parametrize(
    ("saved", "value", "fetched"),
    [
        ("all", None, "darwin-arm64"),  # the default: Linux images a Mac cannot run
        ("aarch64", None, "aarch64,darwin-arm64"),
        ("all,darwin-arm64", None, None),
        ("none", None, None),
        ("all", "x86_64", "x86_64"),
    ],
)
def test_a_mac_that_runs_the_models_fetches_its_own_runtime(
    saved: str, value: str | None, fetched: str | None,
) -> None:
    assert cmd.for_this_mac(FadenConfig(runtime_images=saved), value) == fetched


def test_none_fetches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_docker(*_: Any, **__: Any) -> None:
        raise AssertionError("docker must not run")

    monkeypatch.setattr(rt, "fetch", no_docker)
    assert cmd.run_step(FadenConfig(runtime_images="none")) is True


# ── the machines' model-TLS proxy ──────────────────────────────────────────


class TaggingDocker(FakeDocker):
    """FakeDocker that also tags: the tag points at what the reference holds."""

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "tag":
            self.calls.append(argv)
            self.store[argv[3]] = self.store[argv[2]]
            return subprocess.CompletedProcess(argv, 0, "", "")
        return super().__call__(argv, **kw)


def test_the_model_tls_proxy_is_held_per_architecture_by_its_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    layers = {arch: [f"sha256:{arch}-layer"] for arch in rt.MODEL_TLS_NGINX}
    monkeypatch.setattr(
        rt, "MODEL_TLS_NGINX",
        {arch: (ref, rt.rootfs_digest(layers[arch])) for arch, (ref, _pin) in rt.MODEL_TLS_NGINX.items()},
    )
    registry = {ref: layers[arch] for arch, (ref, _pin) in rt.MODEL_TLS_NGINX.items()}
    fake = _use(monkeypatch, TaggingDocker(registry=registry))
    monkeypatch.setattr(rt.shutil, "which", lambda name: "docker")

    out = rt.fetch_model_tls({"x86_64", "aarch64"})
    assert sorted(o for _t, _a, o in out) == ["pulled", "pulled"]
    arm_ref = rt.MODEL_TLS_NGINX["aarch64"][0]
    assert ["docker", "pull", "--platform", "linux/arm64", arm_ref] in fake.pulls()
    assert ["docker", "tag", arm_ref, "faden/model-tls-nginx:1.31.6-alpine-aarch64"] in fake.calls

    fake.calls.clear()
    assert [o for _t, _a, o in rt.fetch_model_tls({"x86_64", "aarch64"})] == ["present", "present"]
    assert fake.pulls() == []


def test_a_model_tls_image_that_is_not_the_pinned_build_is_not_tagged(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = {ref: ["sha256:someone-elses"] for ref, _pin in rt.MODEL_TLS_NGINX.values()}
    fake = _use(monkeypatch, TaggingDocker(registry=registry))
    monkeypatch.setattr(rt.shutil, "which", lambda name: "docker")
    assert [o for _t, _a, o in rt.fetch_model_tls({"x86_64"})] == ["mismatch", "skipped"]
    assert not [c for c in fake.calls if c[1] == "tag"]


def test_runtime_selection_keeps_mac_opt_in() -> None:
    assert rt.parse_selection("darwin-arm64") == {"darwin-arm64"}
    assert rt.parse_selection("all,darwin-arm64") == {"x86_64", "aarch64", "darwin-arm64"}
    assert rt.parse_selection("darwin-arm64, all") == {"x86_64", "aarch64", "darwin-arm64"}
    assert rt.parse_selection("arm64") == {"aarch64"}
    assert rt.parse_selection("all") == {"x86_64", "aarch64"}
    assert rt.parse_selection(None) == {"x86_64", "aarch64"}
    with pytest.raises(ValueError) as error:
        rt.parse_selection("mac")
    assert str(error.value) == "unknown architecture 'mac'; use all, none, x86_64, aarch64 or darwin-arm64"


def test_shipped_runtime_manifests_classify_by_target(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker,
) -> None:
    runtime_dir = Path(__file__).resolve().parents[2] / "runtime-image"
    manifests = {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(runtime_dir.glob("runtime-manifest*.json"))
    }
    _use(monkeypatch, FakeDocker(manifests=manifests))

    images = {image.manifest: image for image in rt.pinned("backend:x")}
    mac_manifests = {
        "runtime-manifest-darwin-arm64-vllm-metal0.34.0.json",
        "runtime-manifest-darwin-arm64-vllm-metal0.35.0.json",
    }
    for mac_manifest in mac_manifests:
        mac = images[mac_manifest]
        assert (mac.target, mac.platform) == ("darwin-arm64", "linux/arm64")
        assert mac.rootfs_digest == manifests[mac_manifest]["native"]["rootfs_digest"]
    assert {name: image.target for name, image in images.items() if name not in mac_manifests} == {
        "runtime-manifest-gb10-vllm0.29.0.json": "aarch64",
        "runtime-manifest-gb10-vllm0.31.0.json": "aarch64",
        "runtime-manifest-gb10-vllm0.31.0-2.json": "aarch64",
        "runtime-manifest-x86_64-vllm0.31.0.json": "x86_64",
        "runtime-manifest-x86_64-vllm0.31.0-2.json": "x86_64",
        "runtime-manifest-x86_64.json": "x86_64",
    }
    assert {image.manifest for image in images.values() if image.target not in rt.parse_selection("all")} == mac_manifests


MAC = "ghcr.io/fadenstack/mac-runtime-arm64:vllm0.34.0-metal0.34.0-1"
MAC_LAYERS = ["sha256:" + "4" * 64, "sha256:" + "5" * 64]
MANIFESTS_WITH_MAC = {
    **MANIFESTS,
    "runtime-manifest-darwin-arm64-vllm-metal0.34.0.json": {
        "flavor": "darwin-arm64",
        "release_tag": MAC,
        "target_hardware": {"architecture": "arm64", "min_os": "macOS 26"},
        "native": {"rootfs_digest": rt.rootfs_digest(MAC_LAYERS)},
    },
}
MAC_SKIP_DETAIL = (
    "darwin-arm64 is fetched only when chosen: add it to --runtime-images (for example all,darwin-arm64)"
)


def test_all_pulls_linux_images_and_skips_mac(monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> None:
    fake = _use(monkeypatch, FakeDocker(
        manifests=MANIFESTS_WITH_MAC,
        registry={GB10: GB10_LAYERS, X86: X86_LAYERS, MAC: MAC_LAYERS},
    ))

    report = rt.fetch("backend:x", architectures=rt.parse_selection("all"))

    assert report.ok
    by_ref = {outcome.image.ref: outcome for outcome in report.outcomes}
    assert {ref: outcome.status for ref, outcome in by_ref.items()} == {GB10: "pulled", X86: "pulled", MAC: "skipped"}
    assert by_ref[MAC].detail == MAC_SKIP_DETAIL
    assert fake.pulls() == [
        ["docker", "pull", "--platform", "linux/arm64", GB10],
        ["docker", "pull", "--platform", "linux/amd64", X86],
    ]


def test_mac_only_pulls_the_linux_arm64_carrier(monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> None:
    fake = _use(monkeypatch, FakeDocker(
        manifests=MANIFESTS_WITH_MAC,
        registry={GB10: GB10_LAYERS, X86: X86_LAYERS, MAC: MAC_LAYERS},
    ))

    report = rt.fetch("backend:x", architectures={"darwin-arm64"})

    assert report.ok
    assert {outcome.image.ref: outcome.status for outcome in report.outcomes} == {
        GB10: "skipped", X86: "skipped", MAC: "pulled",
    }
    assert fake.pulls() == [["docker", "pull", "--platform", "linux/arm64", MAC]]


def test_mac_only_skips_both_model_tls_images(docker: FakeDocker) -> None:
    assert rt.fetch_model_tls({"darwin-arm64"}) == [
        ("faden/model-tls-nginx:1.31.6-alpine-x86_64", "x86_64", "skipped"),
        ("faden/model-tls-nginx:1.31.6-alpine-aarch64", "aarch64", "skipped"),
    ]
    assert docker.calls == []


@pytest.mark.parametrize(("store", "registry", "status", "pulls"), [
    ({MAC: MAC_LAYERS}, {}, "present", []),
    ({}, {MAC: list(reversed(MAC_LAYERS))}, "mismatch", [["docker", "pull", "--platform", "linux/arm64", MAC]]),
])
def test_mac_carrier_identity_uses_its_native_digest(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker,
    store: dict[str, list[str]], registry: dict[str, list[str]], status: str, pulls: list[list[str]],
) -> None:
    fake = _use(monkeypatch, FakeDocker(store, registry=registry, manifests=MANIFESTS_WITH_MAC))

    report = rt.fetch("backend:x", architectures={"darwin-arm64"})

    assert [outcome.status for outcome in report.outcomes if outcome.image.ref == MAC] == [status]
    assert report.ok is (status == "present")
    assert fake.pulls() == pulls


@pytest.mark.parametrize(("mac_layers", "state", "exit_code"), [
    (MAC_LAYERS, "yes", 0),
    (list(reversed(MAC_LAYERS)), "a different build", 1),
])
def test_runtime_images_check_shows_the_mac_target_and_build(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, tmp_path: Path,
    mac_layers: list[str], state: str, exit_code: int,
) -> None:
    fake = _use(monkeypatch, FakeDocker(
        {GB10: GB10_LAYERS, X86: X86_LAYERS, MAC: mac_layers}, manifests=MANIFESTS_WITH_MAC,
    ))
    monkeypatch.setenv("FADEN_CONFIG", str(tmp_path / "faden.yaml"))
    monkeypatch.setenv("COLUMNS", "180")
    cmd.save_config(FadenConfig(install_dir=str(tmp_path)))

    with cmd.console.capture() as capture:
        result = CliRunner().invoke(cmd.runtime_images_cmd, ["--check"])

    assert "Architecture" in capture.get()
    mac_row, = [line for line in capture.get().splitlines() if MAC in line]
    assert [cell.strip() for cell in mac_row.strip("│").split("│")] == ["darwin-arm64", MAC, state]
    assert result.exit_code == exit_code
    assert fake.pulls() == []


def test_runtime_images_reports_how_to_select_the_skipped_mac_carrier(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, tmp_path: Path,
) -> None:
    _use(monkeypatch, FakeDocker({X86: X86_LAYERS}, manifests=MANIFESTS_WITH_MAC))
    cfg = FadenConfig(install_dir=str(tmp_path), runtime_images="x86_64")

    with cmd.console.capture() as capture:
        cmd.run_step(cfg)

    output = " ".join(capture.get().split())
    assert f"{MAC} (darwin-arm64): skipped, {MAC_SKIP_DETAIL}." in output
    assert f"{GB10} (aarch64): skipped, not chosen (--runtime-images)." in output


def test_runtime_layer_list_takes_precedence_over_a_native_digest(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker,
) -> None:
    manifests = {
        "runtime-manifest.json": {
            **MANIFESTS["runtime-manifest.json"],
            "native": {"rootfs_digest": rt.rootfs_digest(X86_LAYERS)},
        },
    }
    fake = _use(monkeypatch, FakeDocker({GB10: GB10_LAYERS}, manifests=manifests))

    report = rt.fetch("backend:x", architectures={"aarch64"})

    assert [outcome.status for outcome in report.outcomes] == ["present"]
    assert fake.pulls() == []


def test_runtime_images_help_shows_how_to_select_mac_alongside_linux() -> None:
    result = CliRunner().invoke(cmd.runtime_images_cmd, ["--help"])

    assert result.exit_code == 0
    assert "all (Linux images)" in result.output
    assert "Include darwin-arm64 for a Mac cluster." in result.output
    assert any(
        line.strip().startswith("faden runtime-images --arch all,darwin-arm64 ")
        for line in result.output.splitlines()
    )

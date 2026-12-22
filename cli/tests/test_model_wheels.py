"""The spaCy wheels: pinned by sha256 where the images install them, attached to each release as pinned."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import re
import sys
from pathlib import Path

import pytest

from faden_cli.core.registry import MODULES

ROOT = Path(__file__).resolve().parents[2]

if not (ROOT / "pii" / "Dockerfile").exists():  # the CLI's own sdist has no services
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)

SCRIPT = ROOT / "release" / "model_wheels.py"
spec = importlib.util.spec_from_file_location("model_wheels", SCRIPT)
assert spec and spec.loader
model_wheels = importlib.util.module_from_spec(spec)
sys.modules.setdefault("model_wheels", model_wheels)  # its dataclass looks its module up there
spec.loader.exec_module(model_wheels)

WHEELS = ROOT / "pii" / "model-wheels"
EXPLOSION = "https://github.com/explosion/spacy-models/releases/download/"


def _workflow(name: str) -> str:
    return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")


def _job(workflow: str, job: str) -> str:
    """The text of one job of a workflow: from its key to the next job's key."""
    start = workflow.index(f"\n  {job}:\n")
    following = re.search(r"\n  [a-z][a-z0-9_-]*:\n", workflow[start + 1 :])
    return workflow[start : start + 1 + following.start()] if following else workflow[start:]


@pytest.mark.parametrize(
    ("requirements", "names"),
    [
        ("standard.txt", ["en_core_web_lg"]),
        ("neural.txt", ["en_core_web_sm", "de_core_news_sm", "fr_core_news_sm", "es_core_news_sm"]),
    ],
)
def test_each_model_wheel_is_pinned_by_sha256(requirements: str, names: list[str]) -> None:
    pins = model_wheels.read_pins(WHEELS / requirements)
    assert list(pins) == names
    for name, pin in pins.items():
        assert pin.url == f"{EXPLOSION}{name}-3.8.0/{name}-3.8.0-py3-none-any.whl"
        assert re.fullmatch(r"[0-9a-f]{64}", pin.sha256)


def test_the_images_install_the_models_only_from_the_pinned_files() -> None:
    dockerfile = (ROOT / "pii" / "Dockerfile").read_text(encoding="utf-8")
    assert "explosion/spacy-models" not in dockerfile
    pattern = r"^RUN [^\n]*model-wheels/(\w+)\.txt[^\n]*\n\s*(uv pip install[^\n]*)$"
    installs = re.findall(pattern, dockerfile, re.M)
    assert [name for name, _ in installs] == ["standard", "neural"]
    for _, command in installs:
        assert command == "uv pip install --system --no-deps --require-hashes -r /tmp/model-wheels.txt"


def test_ci_installs_the_pinned_english_model() -> None:
    ci = _workflow("ci.yml")
    assert "explosion/spacy-models" not in ci
    assert "uv pip install --no-deps --require-hashes -r model-wheels/standard.txt" in _job(ci, "pii")


def test_dev_up_installs_the_wheel_the_image_pins() -> None:
    pinned = model_wheels.read_pins(WHEELS / "standard.txt")
    assert dict(MODULES["pii"].extra_wheels) == {name: pin.url for name, pin in pinned.items()}


def test_the_attached_wheels_are_pinned_and_named_in_the_notice() -> None:
    notice = (ROOT / "pii" / "NOTICE").read_text(encoding="utf-8")
    names = [pin.name for pin in model_wheels.attached()]
    assert names == ["fr_core_news_sm", "es_core_news_sm"]
    assert all(f"{name} 3.8.0" in notice for name in names)


def _serve(monkeypatch: pytest.MonkeyPatch, body: dict[str, bytes]) -> list[str]:
    asked: list[str] = []

    def opener(url: str) -> io.BytesIO:
        asked.append(url)
        return io.BytesIO(body[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(model_wheels, "_open", opener)
    return asked


def _pins(tmp_path: Path, content: dict[str, bytes], digest: dict[str, str] | None = None) -> Path:
    lines = []
    for name in model_wheels.ATTACHED:
        wheel = f"{name}-3.8.0-py3-none-any.whl"
        sha256 = (digest or {}).get(name) or hashlib.sha256(content[wheel]).hexdigest()
        lines.append(f"{name} @ {EXPLOSION}{name}-3.8.0/{wheel} \\\n    --hash=sha256:{sha256}\n")
    path = tmp_path / "neural.txt"
    path.write_text("# pins\n" + "".join(lines), encoding="utf-8")
    return path


def test_fetch_keeps_wheels_that_match_their_pins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    content = {f"{name}-3.8.0-py3-none-any.whl": name.encode() * 3 for name in model_wheels.ATTACHED}
    asked = _serve(monkeypatch, content)
    written = model_wheels.fetch(tmp_path / "out", _pins(tmp_path, content))
    assert [path.name for path in written] == list(content)
    assert all(path.read_bytes() == content[path.name] for path in written)
    assert [url.rsplit("/", 1)[1] for url in asked] == list(content)


def test_fetch_refuses_a_wheel_that_differs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    content = {f"{name}-3.8.0-py3-none-any.whl": name.encode() for name in model_wheels.ATTACHED}
    pins = _pins(tmp_path, content, {"es_core_news_sm": "0" * 64})
    _serve(monkeypatch, content)
    with pytest.raises(SystemExit, match=r"es_core_news_sm-3\.8\.0-py3-none-any\.whl: sha256 .*refusing it"):
        model_wheels.fetch(tmp_path / "out", pins)
    assert not (tmp_path / "out" / "es_core_news_sm-3.8.0-py3-none-any.whl").exists()


def test_a_file_without_a_hash_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "neural.txt"
    wheel = "fr_core_news_sm-3.8.0/fr_core_news_sm-3.8.0-py3-none-any.whl"
    path.write_text(f"fr_core_news_sm @ {EXPLOSION}{wheel}\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="not a pinned wheel"):
        model_wheels.read_pins(path)


def test_check_assets_wants_each_wheel_with_its_pinned_digest() -> None:
    assets = [{"name": pin.file_name, "digest": f"sha256:{pin.sha256}"} for pin in model_wheels.attached()]
    assets.append({"name": "SHA256SUMS", "digest": "sha256:" + "1" * 64})
    model_wheels.check_assets(assets)
    message = re.escape("es_core_news_sm-3.8.0-py3-none-any.whl: the release has nothing")
    with pytest.raises(SystemExit, match=message):
        model_wheels.check_assets(assets[:1])
    wrong = [dict(assets[0], digest="sha256:" + "2" * 64), assets[1]]
    message = re.escape("fr_core_news_sm-3.8.0-py3-none-any.whl: the release has sha256:2")
    with pytest.raises(SystemExit, match=message):
        model_wheels.check_assets(wrong)


def test_the_cli_release_attaches_the_checked_wheels_outside_pypi() -> None:
    workflow = _workflow("cli-release.yml")
    build = _job(workflow, "build")
    assert "pii/model-wheels" in build
    assert 'python release/model_wheels.py fetch --out "$RUNNER_TEMP/model-wheels"' in build
    assert "name: model-wheels" in build and "if-no-files-found: error" in build
    publish = _job(workflow, "publish")
    assert "packages-dir: dist/" in publish
    assert "name: model-wheels\n          path: model-wheels\n" in publish
    assert "files: |\n            dist/*\n            model-wheels/*.whl\n" in publish
    check = _job(workflow, "model-wheels")
    assert "needs: [publish]" in check
    assert "python3 release/model_wheels.py check-assets < assets.json" in check
    supply_chain = _job(workflow, "supply-chain")
    assert "files: |\n        fadenstack-*\n        faden-*\n      images:" in supply_chain


def test_the_checksums_cover_only_the_release_s_own_files() -> None:
    checksums = _job(_workflow("cli-release.yml"), "checksums")
    assert "--pattern 'fadenstack-*' --pattern 'faden-*'" in checksums

"""Step E5g: the build leaves CPython's ``_uuid`` out of the image (it statically links LGPL randutils.c of
libuuid 1.0.3), and ``uuid`` falls back to pure Python."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

MAC = Path(__file__).resolve().parents[1] / "mac"
UUID_SO = "lib/python3.12/lib-dynload/_uuid.cpython-312-darwin.so"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_uuid_e5g", MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


swaps = _load("native_swaps")
smoke = _load("smoke_inputs")


def _stage(tmp_path: Path) -> tuple[Path, Path]:
    python = tmp_path / "python" / "cpython-3.12.16-macos-aarch64-none"
    (python / "lib/python3.12/lib-dynload").mkdir(parents=True)
    (python / UUID_SO).write_bytes(b"uuid")
    (python / "lib/python3.12/lib-dynload/_ssl.cpython-312-darwin.so").write_bytes(b"ssl")
    site = tmp_path / "venv/lib/python3.12/site-packages"
    site.mkdir(parents=True)
    return site, python


def test_the_remove_list_names_the_uuid_extension_with_the_reason() -> None:
    entry = next(e for e in swaps.REMOVALS if e["library"] == "cpython-_uuid")
    assert entry["root"] == "python" and entry["paths"] == (UUID_SO,)
    assert entry["reason"] == ("statically links randutils.c of libuuid 1.0.3 (GNU Lesser General Public License); "
                               "uuid.py falls back to pure Python without it (uuid.py lines 580-588 in CPython 3.12.16)")


def test_the_remove_step_deletes_the_uuid_extension_from_a_fake_stage_and_records_it(tmp_path) -> None:
    site, python = _stage(tmp_path)
    results = {e["library"]: e for e in swaps.remove_unwanted(site, python)}
    assert not (python / UUID_SO).exists() and (python / "lib/python3.12/lib-dynload/_ssl.cpython-312-darwin.so").exists()
    record = results["cpython-_uuid"]
    assert record["action"] == "removed" and list(record["files"]) == [UUID_SO] and record["reason"].startswith("statically links randutils.c")


def test_the_remove_command_takes_the_interpreter_folder_and_writes_the_record(tmp_path, monkeypatch) -> None:
    site, python = _stage(tmp_path)
    report = tmp_path / "native-swaps.json"
    monkeypatch.setattr(sys, "argv", ["native_swaps.py", "remove", str(site), str(report), str(python)])
    swaps.main()
    assert not (python / UUID_SO).exists() and "cpython-_uuid" in report.read_text()


def test_without_an_interpreter_folder_the_site_removals_run_and_the_uuid_one_is_skipped(tmp_path) -> None:
    site, python = _stage(tmp_path)
    assert "cpython-_uuid" not in {e["library"] for e in swaps.remove_unwanted(site)}
    assert (python / UUID_SO).exists()


def test_the_build_script_passes_the_interpreter_folder_to_remove() -> None:
    text = (MAC / "build_mac_runtime.sh").read_text()
    assert 'remove "$SITE" "$OUT/native-swaps.json" "$RT/python/cpython-$PYTHON_VERSION-macos-aarch64-none"' in text


def test_uuid_works_when_the_extension_cannot_be_imported() -> None:
    code = ("import sys; sys.modules['_uuid'] = None\n"
            "import uuid\n"
            "assert uuid._uuid is None\n"
            "assert uuid.uuid1().version == 1 and uuid.uuid4().version == 4\n"
            "try:\n    import _uuid\nexcept ImportError:\n    print('ok')\n")
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr


def test_the_smoke_check_fails_when_the_extension_is_importable_and_passes_when_it_is_not(monkeypatch) -> None:
    assert any(label.startswith("_uuid is not importable") for label, _ in smoke.CHECKS)
    monkeypatch.setitem(sys.modules, "_uuid", None)
    assert smoke.uuid_fallback() == []
    fake = type(sys)("_uuid")
    monkeypatch.setitem(sys.modules, "_uuid", fake)
    assert any("import _uuid worked" in p for p in smoke.uuid_fallback())

"""A snapshot folder that brings code is refused at start (ASVS 5.0 V2.2.1), on a Mac, without a switch."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from faden_agent.native import NativeError
from faden_agent.native import worker as workers

REASON = "running a repository's own code is not offered on a Mac"


@pytest.fixture()
def store(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "models"
    snap = root / "hub" / "models--org--tiny" / "snapshots" / "abc"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text('{"model_type": "bert"}')
    return root, snap


def _refused(snap: Path, root: Path) -> NativeError:
    with pytest.raises(NativeError) as err:
        workers.check_snapshot(str(snap), root)
    assert err.value.error_code == "model_code"
    assert REASON in str(err.value)
    return err.value


def test_a_clean_snapshot_passes(store) -> None:
    root, snap = store
    (snap / "tokenizer_config.json").write_text('{"tokenizer_class": "BertTokenizer", "added": {"a": [1, 2]}}')
    (snap / "tokenizer.json").write_text('{"auto_map": "not a config file, not read"}')
    (snap / "model.safetensors").write_bytes(b"\0" * 16)
    (snap / "sub").mkdir()
    (snap / "sub" / "notes.txt").write_text("x.py")
    assert workers.check_snapshot(str(snap), root) == snap.resolve()


def test_a_python_file_at_the_top_level_is_refused_and_named(store) -> None:
    root, snap = store
    (snap / "modeling_x.py").write_text("print(1)\n")
    assert "modeling_x.py" in str(_refused(snap, root))


def test_a_nested_python_file_is_refused_and_named_relative_to_the_snapshot(store) -> None:
    root, snap = store
    (snap / "a" / "b").mkdir(parents=True)
    (snap / "a" / "b" / "tok.py").write_text("")
    assert "a/b/tok.py" in str(_refused(snap, root))
    assert str(snap) not in str(_refused(snap, root))


def test_a_link_named_x_py_is_refused_by_its_name_and_not_followed(store, tmp_path: Path) -> None:
    root, snap = store
    (snap / "x.py").symlink_to(tmp_path / "does-not-exist")
    assert "x.py" in str(_refused(snap, root))


def test_a_link_to_a_folder_named_x_py_is_refused_without_listing_the_folder(store, tmp_path: Path) -> None:
    root, snap = store
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (snap / "x.py").symlink_to(elsewhere)
    assert "x.py" in str(_refused(snap, root))


def test_a_pyc_file_is_refused(store) -> None:
    root, snap = store
    (snap / "__pycache__").mkdir()
    (snap / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\0")
    assert "__pycache__/m.cpython-312.pyc" in str(_refused(snap, root))


def test_the_extension_is_read_without_regard_to_case(store) -> None:
    root, snap = store
    (snap / "Tok.PY").write_text("")
    assert "Tok.PY" in str(_refused(snap, root))


@pytest.mark.parametrize(
    "name",
    ["config.json", "tokenizer_config.json", "processor_config.json", "preprocessor_config.json", "sub/config.json",
     "sub/deeper/generation_config.json"],
)
def test_auto_map_in_a_config_json_is_refused(store, name: str) -> None:
    root, snap = store
    path = snap / name
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"model_type": "bert", "auto_map": {"AutoConfig": "cfg.Config"}}
    path.write_text(json.dumps(document))
    err = _refused(snap, root)
    assert name in str(err) and "auto_map" in str(err)


def test_auto_map_anywhere_in_the_object_tree_is_refused(store) -> None:
    root, snap = store
    (snap / "config.json").write_text(json.dumps({"a": [{"b": {"auto_map": {}}}]}))
    assert "config.json" in str(_refused(snap, root))


def test_model_file_at_the_top_level_of_the_top_level_config_json_is_refused(store) -> None:
    root, snap = store
    (snap / "config.json").write_text(json.dumps({"model_type": "bert", "model_file": "my_model"}))
    err = _refused(snap, root)
    assert "config.json: model_file" in str(err)


@pytest.mark.skipif(
    sys.platform != "darwin", reason="macOS only (case-insensitive APFS names: CONFIG.JSON is found as config.json); runs in the Mac gate"
)
def test_model_file_is_found_whatever_the_case_of_the_file_name(store) -> None:
    # A Mac's file system finds config.json under any case, so the name is compared in lower case.
    root, snap = store
    (snap / "config.json").unlink()
    (snap / "CONFIG.JSON").write_text(json.dumps({"model_type": "bert", "model_file": "my_model"}))
    assert "CONFIG.JSON: model_file" in str(_refused(snap, root))


def test_model_file_is_refused_in_a_top_level_config_json_linked_inside_the_store(store) -> None:
    root, snap = store
    blob = snap.parent.parent / "blobs" / "h2"
    blob.parent.mkdir()
    blob.write_text('{"model_file": "m"}')
    (snap / "config.json").unlink()
    (snap / "config.json").symlink_to(Path("../../blobs/h2"))
    assert "config.json: model_file" in str(_refused(snap, root))


def test_model_file_in_a_config_json_linked_out_of_the_store_is_refused_as_a_link(store, tmp_path: Path) -> None:
    root, snap = store
    outside = tmp_path / "outside.json"
    outside.write_text('{"model_file": "m"}')
    (snap / "config.json").unlink()
    (snap / "config.json").symlink_to(outside)
    assert "a link out of the model store" in str(_refused(snap, root))


def test_a_top_level_config_json_too_large_to_check_is_refused(store, monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails closed: a model_file key in a skipped top-level config.json would be left to the engine.
    root, snap = store
    monkeypatch.setattr(workers, "MODEL_CODE_JSON_MAX_BYTES", 32)
    (snap / "config.json").write_text(json.dumps({"pad": "x" * 64}))
    assert "config.json is larger than 32 bytes" in str(_refused(snap, root))


@pytest.mark.parametrize(
    "name", ["generation_config.json", "tokenizer_config.json", "sub/config.json"],
)
def test_model_file_in_another_config_json_or_below_the_top_level_is_not_refused_by_this_rule(store, name: str) -> None:
    # The engine reads model_file from the top-level config.json only; a same-named key elsewhere is data.
    root, snap = store
    path = snap / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"model_file": "m"}))
    assert workers.check_snapshot(str(snap), root) == snap.resolve()


def test_model_file_nested_deeper_in_the_top_level_config_json_is_not_refused_by_this_rule(store) -> None:
    # The engine reads model_file as a top-level key of config.json; a nested key is data.
    root, snap = store
    (snap / "config.json").write_text(json.dumps({"model_type": "bert", "text_config": {"model_file": "m"}}))
    assert workers.check_snapshot(str(snap), root) == snap.resolve()


def test_a_config_json_that_is_linked_inside_the_store_is_read(store) -> None:
    root, snap = store
    blob = snap.parent.parent / "blobs" / "h1"
    blob.parent.mkdir()
    blob.write_text('{"auto_map": {}}')
    (snap / "tokenizer_config.json").symlink_to(Path("../../blobs/h1"))
    assert "tokenizer_config.json" in str(_refused(snap, root))


def test_a_config_json_linked_out_of_the_store_is_refused(store, tmp_path: Path) -> None:
    root, snap = store
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (snap / "tokenizer_config.json").symlink_to(outside)
    assert "tokenizer_config.json" in str(_refused(snap, root))


def test_a_config_json_over_the_size_limit_is_refused(store, monkeypatch: pytest.MonkeyPatch) -> None:
    root, snap = store
    monkeypatch.setattr(workers, "MODEL_CODE_JSON_MAX_BYTES", 32)
    (snap / "tokenizer_config.json").write_text(json.dumps({"pad": "x" * 64, "auto_map": {}}))
    assert "tokenizer_config.json is larger than 32 bytes" in str(_refused(snap, root))


def test_the_size_limit_is_four_mebibytes() -> None:
    assert workers.MODEL_CODE_JSON_MAX_BYTES == 4 << 20


def test_a_config_json_that_is_not_json_is_refused(store) -> None:
    root, snap = store
    (snap / "tokenizer_config.json").write_text("{not json")
    assert "(tokenizer_config.json is not valid JSON)" in str(_refused(snap, root))


def test_the_first_file_in_name_order_is_named(store) -> None:
    root, snap = store
    (snap / "b.py").write_text("")
    (snap / "a.py").write_text("")
    assert "a.py" in str(_refused(snap, root))


def test_parse_spec_refuses_a_snapshot_with_code(store) -> None:
    root, snap = store
    (snap / "tok.py").write_text("")
    payload = {
        "deployment_id": "d1", "generation": 1, "bundle_id": "b1", "model": {"name": "m", "snapshot_path": str(snap)},
        "served_model_name": "m", "port": 20000, "gpu_memory_utilization": 0.5,
    }
    with pytest.raises(NativeError) as err:
        workers.parse_spec(payload, model_root=root)
    assert err.value.error_code == "model_code"


def test_parse_spec_refuses_a_snapshot_whose_config_json_has_model_file(store) -> None:
    root, snap = store
    (snap / "config.json").write_text('{"model_type": "bert", "model_file": "my_model"}')
    payload = {
        "deployment_id": "d1", "generation": 1, "bundle_id": "b1", "model": {"name": "m", "snapshot_path": str(snap)},
        "served_model_name": "m", "port": 20000, "gpu_memory_utilization": 0.5,
    }
    with pytest.raises(NativeError, match="config.json: model_file") as err:
        workers.parse_spec(payload, model_root=root)
    assert err.value.error_code == "model_code"


@pytest.mark.parametrize(
    ("name", "document"),
    [
        ("config.json", {"model_type": "yolo11.convert"}),
        ("config.json", {"model_type": "bert", "text_config": {"model_type": "a/b"}}),
        ("config.json", {"model_type": "bert", "a": [{"b": {"speculators_model_type": "x.y"}}]}),
        ("config.json", {"model_type": ["qwen3"]}),
        ("config.json", {"model_type": None}),
        ("config.json", {"model_type": ""}),
        ("sub/config.json", {"model_type": "..\\x"}),
        ("tokenizer_config.json", {"tool_parser_type": "x.y"}),
        ("tokenizer_config.json", {"chat_template_type": "../x"}),
        ("tokenizer_config.json", {"tool_parser_type": 3}),
    ],
)
def test_a_type_name_that_is_not_a_plain_name_is_refused(store, name: str, document: dict) -> None:
    root, snap = store
    path = snap / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))
    err = _refused(snap, root)
    assert f"({name}: " in str(err) and "is not a plain name" in str(err)


def test_plain_type_names_and_files_without_them_pass(store) -> None:
    root, snap = store
    (snap / "config.json").write_text(
        json.dumps({"model_type": "qwen3_vl", "text_config": {"model_type": "qwen3"}, "v": {"model_type": "gemma-3n"}})
    )
    (snap / "tokenizer_config.json").write_text(
        json.dumps({"chat_template_type": "qwen3", "tool_parser_type": "json-tools", "tokenizer_class": "A.B"})
    )
    (snap / "generation_config.json").write_text(json.dumps({"temperature": 1.0}))
    (snap / "tokenizer.json").write_text(json.dumps({"model_type": "not.a.config"}))
    assert workers.check_snapshot(str(snap), root) == snap.resolve()


def _cannot_be_checked(snap: Path, root: Path, rel: str, why: str) -> None:
    err = str(_refused(snap, root))
    assert f"model files cannot be checked for code ({rel} {why})" in err


def test_an_oversized_top_level_tokenizer_config_json_is_refused(store, monkeypatch: pytest.MonkeyPatch) -> None:
    root, snap = store
    monkeypatch.setattr(workers, "MODEL_CODE_JSON_MAX_BYTES", 64)
    (snap / "tokenizer_config.json").write_text(json.dumps({"tool_parser_type": "x.y", "pad": "x" * 64}))
    _cannot_be_checked(snap, root, "tokenizer_config.json", "is larger than 64 bytes")


def test_an_oversized_nested_config_json_is_refused(store, monkeypatch: pytest.MonkeyPatch) -> None:
    root, snap = store
    monkeypatch.setattr(workers, "MODEL_CODE_JSON_MAX_BYTES", 64)
    (snap / "sub").mkdir()
    (snap / "sub" / "config.json").write_text(json.dumps({"model_type": "a.b", "pad": "x" * 64}))
    _cannot_be_checked(snap, root, "sub/config.json", "is larger than 64 bytes")


def test_a_top_level_tokenizer_config_json_that_is_not_json_is_refused(store) -> None:
    root, snap = store
    (snap / "tokenizer_config.json").write_text('{"tool_parser_type": "x.y",')
    _cannot_be_checked(snap, root, "tokenizer_config.json", "is not valid JSON")


def test_a_nested_config_json_with_invalid_utf8_is_refused(store) -> None:
    root, snap = store
    (snap / "a" / "b").mkdir(parents=True)
    (snap / "a" / "b" / "generation_config.json").write_bytes(b'{"x": "\xff\xfe"}')
    _cannot_be_checked(snap, root, "a/b/generation_config.json", "is not valid JSON")


def test_a_deeply_nested_config_json_is_refused(store) -> None:
    root, snap = store
    (snap / "config.json").write_text("[" * 100000 + "]" * 100000)
    _cannot_be_checked(snap, root, "config.json", "is not valid JSON")


def test_an_unreadable_config_json_is_refused(store) -> None:
    root, snap = store
    path = snap / "tokenizer_config.json"
    path.write_text("{}")
    path.chmod(0)
    try:
        err = str(_refused(snap, root))
    finally:
        path.chmod(0o600)
    assert "model files cannot be checked for code (tokenizer_config.json cannot be read: " in err


# --- every link in a model folder must stay inside the model store ---------------------------------------------

OUT = "a link out of the model store"
FOLDER = "is a link to a folder"
LOST = "is a link whose target cannot be found"


def _outside(tmp_path: Path, name: str = "f.bin", data: bytes = b"x") -> Path:
    other = tmp_path / "elsewhere"
    other.mkdir(exist_ok=True)
    (other / name).write_bytes(data)
    return other / name


@pytest.mark.parametrize("name", ["model.safetensors", "chat_template.jinja", "sub/tokenizer.json", "x"])
def test_a_link_to_a_file_outside_the_store_is_refused_whatever_its_name(store, tmp_path: Path, name: str) -> None:
    root, snap = store
    target = _outside(tmp_path)
    link = snap / name
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(target)
    message = str(_refused(snap, root))
    assert f"({name})" in message and OUT in message


def test_a_dangling_link_of_any_name_is_refused(store) -> None:
    root, snap = store
    (snap / "weights.bin").symlink_to(snap / "nowhere")
    message = str(_refused(snap, root))
    assert "weights.bin" in message and LOST in message


def test_a_link_loop_is_refused(store) -> None:
    root, snap = store
    (snap / "a.bin").symlink_to(snap / "b.bin")
    (snap / "b.bin").symlink_to(snap / "a.bin")
    assert LOST in str(_refused(snap, root))


def test_a_link_to_a_folder_inside_the_store_is_refused(store) -> None:
    root, snap = store
    (snap / "files").symlink_to(snap.parent)
    message = str(_refused(snap, root))
    assert "files" in message and FOLDER in message


def test_a_link_to_a_folder_outside_the_store_says_out_of_the_store(store, tmp_path: Path) -> None:
    # The outside test comes first: that is the more serious finding, and it is true whatever the target is.
    root, snap = store
    (tmp_path / "elsewhere").mkdir()
    (snap / "files").symlink_to(tmp_path / "elsewhere")
    message = str(_refused(snap, root))
    assert OUT in message and FOLDER not in message


def test_the_first_link_in_sorted_depth_first_order_is_named(store, tmp_path: Path) -> None:
    root, snap = store
    target = _outside(tmp_path)
    for folder in ("b", "a"):
        (snap / folder).mkdir()
        (snap / folder / "w.bin").symlink_to(target)
    assert "(a/w.bin)" in str(_refused(snap, root))


def test_a_link_to_a_file_inside_the_store_is_allowed(store) -> None:
    root, snap = store
    other = root / "hub" / "models--org--other" / "snapshots" / "d"
    other.mkdir(parents=True)
    (other / "w.safetensors").write_bytes(b"w")
    (snap / "model.safetensors").symlink_to(other / "w.safetensors")
    assert workers.check_snapshot(str(snap), root) == snap.resolve()


def test_the_hugging_face_layout_is_allowed(tmp_path: Path) -> None:
    root = tmp_path / "models"
    repo = root / "models--org--name"
    (repo / "blobs").mkdir(parents=True)
    snap = repo / "snapshots" / "rev"
    (snap / "sub").mkdir(parents=True)
    (repo / "blobs" / "h1").write_text('{"model_type": "bert"}')
    (repo / "blobs" / "h2").write_text('{"x": 1}')
    (snap / "config.json").symlink_to("../../blobs/h1")
    (snap / "sub" / "tokenizer_config.json").symlink_to("../../../blobs/h2")
    (snap / "model.safetensors").symlink_to("../../blobs/h2")
    assert workers.check_snapshot(str(snap), root) == snap.resolve()


def test_a_sibling_folder_whose_name_starts_with_the_stores_name_is_outside(tmp_path: Path) -> None:
    root = tmp_path / "models"
    snap = root / "s"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}")
    sibling = tmp_path / "models-x"
    sibling.mkdir()
    (sibling / "f.bin").write_bytes(b"x")
    (snap / "w.bin").symlink_to(sibling / "f.bin")
    with pytest.raises(NativeError) as err:
        workers.refuse_model_code(snap, root)
    assert OUT in str(err.value)


def test_the_store_reached_through_a_link_alias_compares_as_its_real_path(tmp_path: Path) -> None:
    real = tmp_path / "real_store"
    snap = real / "s"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}")
    (real / "inside.bin").write_bytes(b"i")
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    outside = _outside(tmp_path)
    for store_arg in (alias, real):
        for target in (real / "inside.bin", alias / "inside.bin"):
            link = snap / "ok.bin"
            link.unlink(missing_ok=True)
            link.symlink_to(target)
            workers.refuse_model_code(snap, store_arg)  # allowed
            assert workers.check_snapshot(str(snap), store_arg) == snap.resolve()
        link.unlink()
        link.symlink_to(outside)
        with pytest.raises(NativeError) as err:
            workers.refuse_model_code(snap, store_arg)
        assert OUT in str(err.value)
        link.unlink()

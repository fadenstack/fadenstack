"""Write ``RUNTIME-MANIFEST.json``, the built runtime's own description (what the agent reads).

``patches`` lists what the runtime changes on top of upstream packages; ``capabilities``
lists what it can do beyond plain serving. A capability comes only from a patch record
that ``vllm_metal_patch.py apply`` wrote after its anchor and result checks, and only
when the patched files in the tree still have the recorded sha256. Without such a
record the manifest names no capability: ``text_watermark`` is never set otherwise.

The input limit is named the same way: ``input_modalities`` comes from the records of the
"text and images only" sets (``vllm_metal_patch.py apply-inputs``), which the manifest
never writes without. A tree is checked against all records, in the order the build applies
them (the watermark set, then the inputs sets in record order): a file that a later set
changes again is checked only against that later set's sha256, and only if the later set
was made for the earlier one (``check_records``).

The transformers set (``vllm_metal_patch.py apply-code``) is named the same way, under ``patches``:
the manifest is never written without its record, and its file is checked against the tree.

Usage: python runtime_manifest.py <out.json> <smoke.json> <freeze.txt> <interpreter path> <min macOS>
                                  --site SITE --vllm-metal-patch RECORD --inputs-patch RECORDS --code-patch RECORDS
                                  [--build-host build-host.json --file-list-sha256 HEX]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vllm_metal_patch import CODE, CODE_PACKAGES, INPUT_PACKAGES, INPUTS, result_problems  # noqa: E402

#: What a patch record must carry for the manifest to name it.
RECORD_KEYS = ("name", "wheel", "wheel_sha256", "patch", "patch_sha256", "files", "capabilities")
#: The one value the transformers record claims.
REPOSITORY_CODE = "refused"
#: The one value the Mac preview ships for the input limit.
INPUT_MODALITIES = "text-and-images-only"
_ENTRY_KEYS = ("wheel", "wheel_sha256", "patch", "patch_sha256")


def _incomplete(record: object, what: str) -> None:
    missing = [k for k in RECORD_KEYS if not isinstance(record, dict) or not record.get(k)]
    if missing:
        raise SystemExit(f"the {what} is incomplete ({', '.join(missing)}); no manifest")


def check_records(
    site: Path | None,
    patch_record: dict | None,
    inputs_records: list | None,
    inputs_patches: Path = INPUTS,
    code_records: list | None = None,
    code_patches: Path = CODE,
) -> dict[str, str]:
    """Check the tree under *site* against every record; return the expected sha256 of each file.

    Order of the checks (the first failure ends the run with a message):

    1. there is a site and a watermark record, and it carries ``RECORD_KEYS``;
    2. there is a list of inputs records, none empty, each carrying ``RECORD_KEYS``, one each
       for vllm and vllm-metal in the order the build applies them;
    3. every inputs record claims ``capabilities.input_modalities == "text-and-images-only"``;
    4. every inputs record has its patch set under *inputs_patches*;
    5. the chain: for a file that an inputs record shares with an earlier record, the set's
       ``before`` is the earlier record's sha256 and its ``requires`` names the earlier set;
    6. there is a list of code records, one for each of ``CODE_PACKAGES``, each carrying ``RECORD_KEYS``, claiming
       ``capabilities.repository_code == "refused"``, with its patch set under *code_patches*;
    7. the files: each has the ``after`` of the last record that lists it.
    """
    if site is None:
        raise SystemExit("no site-packages folder to check the patch records against; no manifest")
    if patch_record is None:
        raise SystemExit("no vllm-metal patch record; no manifest")
    _incomplete(patch_record, "vllm-metal patch record")
    if not inputs_records:
        raise SystemExit("no inputs patch record (the Mac preview never ships an image without its inputs patch); no manifest")
    if not isinstance(inputs_records, list):
        raise SystemExit("the inputs patch record is not a list of records; no manifest")
    for record in inputs_records:
        _incomplete(record, f"inputs patch record {record.get('name') if isinstance(record, dict) else record!r}")
    packages = [record.get("package") for record in inputs_records]
    if packages != list(INPUT_PACKAGES):
        raise SystemExit(f"the inputs patch records are for {packages}, expected one each for {list(INPUT_PACKAGES)} in that order; no manifest")
    for record in inputs_records:
        got = record["capabilities"].get("input_modalities")
        if got != INPUT_MODALITIES:
            raise SystemExit(f"inputs patch record {record['name']} does not claim input_modalities {INPUT_MODALITIES!r} (it has {got!r}); no manifest")
    if not code_records:
        raise SystemExit("no transformers patch record (the Mac preview never ships a tree that loads a model's own code); no manifest")
    if not isinstance(code_records, list):
        raise SystemExit("the transformers patch record is not a list of records; no manifest")
    for record in code_records:
        _incomplete(record, f"transformers patch record {record.get('name') if isinstance(record, dict) else record!r}")
    if [record.get("package") for record in code_records] != list(CODE_PACKAGES):
        raise SystemExit(f"the code patch records are for {[r.get('package') for r in code_records]}, expected one each for {list(CODE_PACKAGES)}; no manifest")
    for record in code_records:
        got = record["capabilities"].get("repository_code")
        if got != REPOSITORY_CODE:
            raise SystemExit(f"code patch record {record['name']} does not claim repository_code {REPOSITORY_CODE!r} (it has {got!r}); no manifest")
        path = code_patches / f"{record['patch'].removesuffix('.patch')}.json"
        if not path.is_file():
            raise SystemExit(f"code patch record {record['name']}: its patch set {path.name} is not in {code_patches.name}/; no manifest")
        if json.loads(path.read_text(encoding="utf-8")).get("name") != record["name"]:
            raise SystemExit(f"{path.name} is not the set {record['name']!r}; no manifest")
    sets: dict[str, dict] = {}
    for record in inputs_records:
        path = inputs_patches / f"{record['patch'].removesuffix('.patch')}.json"
        if not path.is_file():
            raise SystemExit(f"inputs patch record {record['name']}: its patch set {path.name} is not in {inputs_patches.name}/; no manifest")
        sets[record["name"]] = json.loads(path.read_text(encoding="utf-8"))
        if sets[record["name"]].get("name") != record["name"]:
            raise SystemExit(f"{path.name} is the set {sets[record['name']].get('name')!r}, not {record['name']!r}; no manifest")
    expected: dict[str, str] = {}
    owner: dict[str, str] = {}
    for name, file in patch_record["files"].items():
        expected[name], owner[name] = file, patch_record["name"]
    for record in inputs_records:
        patch_set = sets[record["name"]]
        for name in record["files"]:
            if name not in owner:
                continue
            earlier = owner[name]
            before = (patch_set.get("files", {}).get(name) or {}).get("before")
            if earlier not in patch_set.get("requires", []):
                raise SystemExit(f"broken patch chain for {name}: {record['name']} changes it after {earlier} but does not require it; no manifest")
            if before != expected[name]:
                raise SystemExit(
                    f"broken patch chain for {name}: {record['name']} was made for sha256 {before}, "
                    f"but {earlier} leaves {expected[name]}; no manifest"
                )
        for name, file in record["files"].items():
            expected[name], owner[name] = file, record["name"]
    for record in code_records:
        for name, file in record["files"].items():
            if name in owner:
                raise SystemExit(f"{record['name']} and {owner[name]} both change {name}; no manifest")
            expected[name], owner[name] = file, record["name"]
    problems = result_problems(site, expected)
    if problems:
        raise SystemExit("the patched files changed after the patches were checked:\n  " + "\n  ".join(problems))
    return expected


def build(
    smoke: dict,
    freeze: str,
    interpreter_path: str,
    min_macos: str,
    *,
    site: Path | None = None,
    patch_record: dict | None = None,
    inputs_records: list | None = None,
    inputs_patches: Path = INPUTS,
    code_records: list | None = None,
    code_patches: Path = CODE,
    build_host: dict | None = None,
    file_list_sha256: str | None = None,
) -> dict:
    """The manifest for a built tree. With no record at all it names no patch and no capability
    (a plain runtime); with any of them, every record is required and checked against the files
    under *site* (``check_records``)."""
    patches: dict = {"mlx_lm_fd_cap_raise_only": True}
    capabilities: dict[str, str] = {}
    input_modalities: str | None = None
    if site is not None or patch_record is not None or inputs_records is not None:
        check_records(site, patch_record, inputs_records, inputs_patches, code_records, code_patches)
        for record in (patch_record, *inputs_records, *code_records):
            patches[record["name"]] = {k: record[k] for k in _ENTRY_KEYS}
        capabilities.update(patch_record["capabilities"])
        input_modalities = inputs_records[0]["capabilities"]["input_modalities"]
    manifest = {
        "schema_version": "1.0.0",
        "kind": "python-venv",
        "target": {
            "os": "darwin", "cpu": "arm64", "accelerator": "apple", "capabilities": ["metal"],
            "min_os_version": min_macos,
        },
        "interpreter": {"implementation": "cpython", "version": smoke["python"], "abi": "cp312", "path": interpreter_path},
        # pyvenv.cfg ``home`` is absolute; the agent rewrites it to <runtime_root>/<dirname(path)> after extracting.
        "pyvenv_home_rewrite": True,
        "venv": "venv",
        "entrypoint": ["venv/bin/vllm", "serve"],
        "engines": {k: smoke[k] for k in ("vllm", "vllm_metal", "mlx", "mlx_lm")},
        "stack": {k: smoke[k] for k in ("python", "torch", "transformers")},
        "patches": patches,
        "lock_sha256": hashlib.sha256(freeze.encode()).hexdigest(),
    }
    if capabilities:
        manifest["capabilities"] = capabilities
    if input_modalities is not None:
        manifest["input_modalities"] = input_modalities
    # A release build (``build_mac_runtime.sh --release``): where it was built and the SHA-256 of the list
    # of every file of the tree (release_record.py file-list; this manifest is not in that list).
    if build_host is not None or file_list_sha256 is not None:
        if build_host is None or file_list_sha256 is None:
            raise SystemExit("the build host record and the file list's SHA-256 come together; no manifest")
        manifest["build_host"] = build_host
        manifest["file_list_sha256"] = file_list_sha256
    return manifest


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("smoke", type=Path)
    parser.add_argument("freeze", type=Path)
    parser.add_argument("interpreter_path")
    parser.add_argument("min_macos")
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--vllm-metal-patch", dest="record", type=Path, required=True)
    parser.add_argument("--inputs-patch", dest="inputs", type=Path, required=True)
    parser.add_argument("--code-patch", dest="code", type=Path, required=True)
    parser.add_argument("--build-host", type=Path, default=None, help="build-host.json of a release build")
    parser.add_argument("--file-list-sha256", default=None, help="SHA-256 of the runtime file list of a release build")
    args = parser.parse_args(argv)
    manifest = build(
        json.loads(args.smoke.read_text(encoding="utf-8")),
        args.freeze.read_text(encoding="utf-8"),
        args.interpreter_path,
        args.min_macos,
        site=args.site,
        patch_record=json.loads(args.record.read_text(encoding="utf-8")),
        inputs_records=json.loads(args.inputs.read_text(encoding="utf-8")),
        code_records=json.loads(args.code.read_text(encoding="utf-8")),
        build_host=json.loads(args.build_host.read_text(encoding="utf-8")) if args.build_host else None,
        file_list_sha256=args.file_list_sha256,
    )
    args.out.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()

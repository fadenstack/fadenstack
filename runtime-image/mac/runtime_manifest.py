"""Write ``RUNTIME-MANIFEST.json``, the built runtime's own description (what the agent reads).

``patches`` lists what the runtime changes on top of upstream packages; ``capabilities``
lists what it can do beyond plain serving. A capability comes only from a patch record
that ``vllm_metal_patch.py apply`` wrote after its anchor and result checks, and only
when the patched files in the tree still have the recorded sha256. Without such a
record the manifest names no capability: ``text_watermark`` is never set otherwise.

Usage: python runtime_manifest.py <out.json> <smoke.json> <freeze.txt> <interpreter path> <min macOS>
                                  [--site SITE --vllm-metal-patch RECORD]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vllm_metal_patch import result_problems  # noqa: E402

#: What a patch record must carry for the manifest to name it.
RECORD_KEYS = ("name", "wheel", "wheel_sha256", "patch", "patch_sha256", "files", "capabilities")


def build(
    smoke: dict,
    freeze: str,
    interpreter_path: str,
    min_macos: str,
    *,
    site: Path | None = None,
    patch_record: dict | None = None,
) -> dict:
    """The manifest for a built tree; *patch_record* is checked against the files under *site*."""
    patches: dict = {"mlx_lm_fd_cap_raise_only": True}
    capabilities: dict[str, str] = {}
    if patch_record is not None:
        missing = [k for k in RECORD_KEYS if not patch_record.get(k)]
        if missing or site is None:
            raise SystemExit(f"the vllm-metal patch record is incomplete ({', '.join(missing) or 'no site'}); no capability")
        problems = result_problems(site, patch_record["files"])
        if problems:
            raise SystemExit("the patched vllm-metal files changed after the patch was checked:\n  " + "\n  ".join(problems))
        patches[patch_record["name"]] = {k: patch_record[k] for k in ("wheel", "wheel_sha256", "patch", "patch_sha256")}
        capabilities.update(patch_record["capabilities"])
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
        "entrypoint": ["venv/bin/python", "-m", "vllm.entrypoints.openai.api_server"],
        "engines": {k: smoke[k] for k in ("vllm", "vllm_metal", "mlx", "mlx_lm")},
        "stack": {k: smoke[k] for k in ("python", "torch", "transformers")},
        "patches": patches,
        "lock_sha256": hashlib.sha256(freeze.encode()).hexdigest(),
    }
    if capabilities:
        manifest["capabilities"] = capabilities
    return manifest


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("smoke", type=Path)
    parser.add_argument("freeze", type=Path)
    parser.add_argument("interpreter_path")
    parser.add_argument("min_macos")
    parser.add_argument("--site", type=Path, default=None)
    parser.add_argument("--vllm-metal-patch", dest="record", type=Path, default=None)
    args = parser.parse_args(argv)
    record = json.loads(args.record.read_text(encoding="utf-8")) if args.record else None
    manifest = build(
        json.loads(args.smoke.read_text(encoding="utf-8")),
        args.freeze.read_text(encoding="utf-8"),
        args.interpreter_path,
        args.min_macos,
        site=args.site,
        patch_record=record,
    )
    args.out.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()

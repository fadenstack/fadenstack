"""Remove the mlx command-line scripts from the venv's bin folder.

The agent runs only ``venv/bin/vllm`` and ``venv/bin/python``. The mlx packages install console scripts
(``mlx_lm.generate``, ``mlx_vlm.server``, ``mlx_audio.tts.generate``, ``mlx.launch`` ...) that nothing runs, and each one
is a way to start a model library with arguments. Exactly the files whose names match ``PATTERN`` are removed from the
bin folder. Packages and ``*.dist-info`` files (licence texts, RECORD, entry_points.txt) are not touched.

Usage: python -I remove_mlx_scripts.py <venv/bin> <record.json>
Exit 1, with the record not written, when ``vllm`` or ``python`` is missing afterwards or a name to remove is a folder.
Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

#: ``mlx.*`` (a dot after ``mlx``), ``mlx_lm``, ``mlx_lm.*``, ``mlx_vlm.*``, ``mlx_audio.*``.
PATTERN = re.compile(r"mlx\..+|mlx_lm|mlx_lm\..+|mlx_vlm\..+|mlx_audio\..+")
KEEP = ("vllm", "python")


def remove(bin_dir: Path) -> list[str]:
    """Remove the matching scripts (files or links, never a folder); return their names, sorted."""
    if not bin_dir.is_dir():
        raise SystemExit(f"{bin_dir}: not a folder")
    names = sorted(p.name for p in bin_dir.iterdir() if PATTERN.fullmatch(p.name))
    for name in names:
        path = bin_dir / name
        if path.is_dir() and not path.is_symlink():
            raise SystemExit(f"{path}: a folder, not a script; not removed")
    for name in names:
        (bin_dir / name).unlink()
    for name in KEEP:
        path = bin_dir / name
        if not (path.is_symlink() or path.is_file()):
            raise SystemExit(f"{path} is missing after the removal")
    return names


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: remove_mlx_scripts.py <venv/bin> <record.json>", file=sys.stderr)
        return 2
    names = remove(Path(argv[1]))
    Path(argv[2]).write_text(json.dumps({"bin": argv[1], "pattern": PATTERN.pattern, "removed": names}, indent=2) + "\n", encoding="utf-8")
    print(f"removed {len(names)} mlx scripts from {argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

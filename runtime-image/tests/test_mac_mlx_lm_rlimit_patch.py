"""The raise-only RLIMIT_NOFILE patch of mlx_lm/utils.py, run on a stand-in site-packages folder."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
sys.path.insert(0, str(MAC))

import patch_mlx_lm_rlimit as rlimit  # noqa: E402

UTILS = "import resource\n\n" + rlimit.ORIGINAL + "\ndef load():\n    pass\n"


def _site(tmp_path: Path, text: str = UTILS) -> Path:
    (tmp_path / "mlx_lm" / "__pycache__").mkdir(parents=True)
    (tmp_path / "mlx_lm" / "utils.py").write_text(text, encoding="utf-8")
    return tmp_path


def test_the_rewritten_line_carries_a_change_note(tmp_path: Path) -> None:
    site = _site(tmp_path)
    stale = site / "mlx_lm" / "__pycache__" / "utils.cpython-312.pyc"
    stale.write_bytes(b"stale")

    assert rlimit.patch(site) == "patched"
    text = (site / "mlx_lm" / "utils.py").read_text(encoding="utf-8")
    assert rlimit.ORIGINAL not in text
    assert text.startswith("import resource\n\n# Changed by Emagin8 UG (haftungsbeschränkt), 27 Nov 2026: ")
    assert not stale.exists()
    assert rlimit.patch(site) == "already"


@pytest.mark.parametrize("count", [0, 2])
def test_the_original_line_must_be_there_once(tmp_path: Path, count: int) -> None:
    site = _site(tmp_path, "import resource\n" + rlimit.ORIGINAL * count)

    with pytest.raises(SystemExit, match=f"found {count}"):
        rlimit.patch(site)

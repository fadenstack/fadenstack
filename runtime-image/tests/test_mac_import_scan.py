"""import_scan.py on fixture trees written as text: no fixture module is ever imported or run."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
sys.path.insert(0, str(MAC))

import import_scan as scan  # noqa: E402


def _site(tmp_path: Path, **files: str) -> Path:
    """A site-packages with every scanned folder; ``files`` maps 'folder/name.py' (folder index in FOLDERS) to text."""
    for folder in scan.FOLDERS:
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "ok.py").write_text("import json\n\nX = json.dumps({})\n")
    for rel, text in files.items():
        (tmp_path / rel).write_text(text)
    return tmp_path


def test_a_clean_tree_passes(tmp_path: Path) -> None:
    record = scan.scan(_site(tmp_path))
    assert record["ok"] and record["hits"] == [] and record["files"] == len(scan.FOLDERS)


@pytest.mark.parametrize(
    "text",
    [
        "import torch\ntorch.load('x')\n",
        "import pickle\nx = pickle.loads(b'')\n",
        "import importlib\nm = importlib.import_module('os')\n",
        "from importlib import import_module\nm = import_module('os')\n",
        "import os\nos.system('x')\n",
        "data = open('f').read()\n",
        "from huggingface_hub import hf_hub_download\nhf_hub_download('a', 'b')\n",
        "x = __import__('os')\n",
        "try:\n    eval('1')\nexcept Exception:\n    pass\n",
        "if True:\n    y = [Torch.LOAD(i) for i in range(2)]\n",
        "import torch\n\n@torch.load('x')\ndef f():\n    pass\n",
        "def f(a=open('x')):\n    pass\n",
        "import torch\n\nclass A:\n    x = torch.load('p')\n",
        "import torch\n\nclass A:\n    class B:\n        x = torch.load('p')\n",
        "import torch\n\n@torch.load('p')\nclass A:\n    pass\n",
        "import torch\n\nclass A(torch.load('p')):\n    pass\n",
        "import torch\n\nclass A(metaclass=torch.load('p')):\n    pass\n",
        "import torch\nif __name__ != '__main__':\n    torch.load('x')\n",
        "import torch\nif __name__.startswith('m'):\n    torch.load('x')\n",
        "import torch\nif __name__ in ('a', '__main__'):\n    torch.load('x')\n",
        "import torch\nif __name__ == '__main__':\n    pass\nelse:\n    torch.load('x')\n",
        "import torch\nif __name__ == '__main__':\n    pass\nelif True:\n    torch.load('x')\n",
        "import torch\nif __name__ == '__main__' or torch.load('x'):\n    pass\n",
    ],
)
def test_a_risky_call_at_module_level_fails(tmp_path: Path, text: str) -> None:
    site = _site(tmp_path, **{"mlx_lm/models/bad.py": text})
    record = scan.scan(site)
    assert not record["ok"]
    assert record["hits"] and record["hits"][0]["at"].startswith("mlx_lm/models/bad.py:")


@pytest.mark.parametrize(
    "text",
    [
        "import torch\n\ndef f():\n    return torch.load('x')\n",
        "import pickle\n\nasync def f():\n    return pickle.loads(b'')\n",
        "import importlib\n\nclass A:\n    def m(self):\n        return importlib.import_module('os')\n",
        "import torch\nif __name__ == '__main__':\n    torch.load('x')\n",
        "import torch\nif '__main__' == __name__:\n    torch.load('x')\n",
        "import torch\n\nclass A:\n    def m(self):\n        return torch.load('x')\n    class B:\n        @staticmethod\n        def n():\n            torch.load('x')\n",
        "import torch\nf = lambda: torch.load('x')\n",
        "import torch\nimport os\nfrom os import system\n",
        "x = 1  # open('f')\n'''open('f')'''\n",
    ],
)
def test_the_same_calls_in_code_that_does_not_run_at_import_pass(tmp_path: Path, text: str) -> None:
    record = scan.scan(_site(tmp_path, **{"mlx_vlm/models/fine.py": text}))
    assert record["ok"], record["hits"]


def test_a_missing_folder_fails(tmp_path: Path) -> None:
    site = _site(tmp_path)
    (site / "mlx_lm/tool_parsers/ok.py").unlink()
    (site / "mlx_lm/tool_parsers").rmdir()
    record = scan.scan(site)
    assert not record["ok"] and record["missing"] == ["mlx_lm/tool_parsers"]


def test_a_folder_without_python_files_fails(tmp_path: Path) -> None:
    site = _site(tmp_path)
    (site / "mlx_lm/chat_templates/ok.py").unlink()
    assert scan.scan(site)["missing"] == ["mlx_lm/chat_templates (no .py file)"]


def test_a_compiled_file_fails_and_a_syntax_error_fails(tmp_path: Path) -> None:
    site = _site(tmp_path, **{"mlx_lm/models/x.cpython-312-darwin.so": "", "mlx_vlm/models/broken.py": "def (:\n"})
    record = scan.scan(site)
    assert record["compiled"] == ["mlx_lm/models/x.cpython-312-darwin.so"]
    assert [e["file"] for e in record["errors"]] == ["mlx_vlm/models/broken.py"]
    assert not record["ok"]


def test_the_command_line_writes_the_record_and_sets_the_exit_code(tmp_path: Path) -> None:
    out = tmp_path / "out.json"
    site = _site(tmp_path / "site")
    run = lambda: subprocess.run([sys.executable, "-I", "-B", str(MAC / "import_scan.py"), str(site), str(out)], capture_output=True, text=True)
    assert run().returncode == 0 and json.loads(out.read_text())["ok"] is True
    (site / "mlx_lm/models/bad.py").write_text("import torch\ntorch.load('x')\n")
    done = run()
    assert done.returncode == 1 and "HIT mlx_lm/models/bad.py:2" in done.stderr
    assert json.loads(out.read_text())["hits"][0]["at"] == "mlx_lm/models/bad.py:2"
    assert subprocess.run([sys.executable, "-I", str(MAC / "import_scan.py")], capture_output=True).returncode == 2

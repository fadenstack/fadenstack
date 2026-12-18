"""third_party_notices.py: what the standalone binary may carry, and the texts its notices hold."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("third_party_notices", AGENT / "third_party_notices.py")
assert spec is not None and spec.loader is not None
notices = importlib.util.module_from_spec(spec)
sys.modules["third_party_notices"] = notices
spec.loader.exec_module(notices)

OWNERS = {
    "libssl.so.3": "libssl3",
    "libz.so.1": "zlib1g",
    "libuuid.so.1": "libuuid1",
    "libreadline.so.8": "libreadline8",
}


def test_the_spec_excludes_the_uuid_helper() -> None:
    text = (AGENT / "node_agent.spec").read_text(encoding="utf-8")
    excludes = re.search(r"excludes=\[(.*?)\]", text, re.S)
    assert excludes and '"_uuid"' in excludes.group(1)


def test_libuuid_and_readline_fail_the_check_even_with_a_copyright_file() -> None:
    names = ["libpython3.12.so.1.0", "libssl.so.3", "libz.so.1", "libuuid.so.1", "libreadline.so.8"]
    problems = notices.library_problems(names, owner=OWNERS.get)
    assert problems == [
        "libreadline.so.8 (from libreadline8: GPL or LGPL code, which must stay out)",
        "libuuid.so.1 (from libuuid1: GPL or LGPL code, which must stay out)",
    ]
    assert "libuuid1" not in notices.DEBIAN_PACKAGES


def test_a_library_from_an_unlisted_package_fails_and_vendored_ones_pass() -> None:
    names = ["libnew.so.2", "cryptography/hazmat/bindings/_rust.abi3.so"]
    problems = notices.library_problems(names, owner=lambda name: "libnew2")
    assert problems == ["libnew.so.2 (from libnew2)"]


def test_uuid1_and_uuid4_work_without_the_c_helper() -> None:
    # What the binary runs once _uuid is excluded: the module's own fallbacks.
    code = (
        "import sys\n"
        "sys.modules['_uuid'] = None\n"
        "import uuid\n"
        "assert uuid._uuid is None and uuid._generate_time_safe is None\n"
        "a, b = uuid.uuid1(), uuid.uuid4()\n"
        "assert (a.version, b.version) == (1, 4), (a, b)\n"
        "assert len({uuid.uuid4() for _ in range(1000)}) == 1000\n"
        "print(a, b)\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_common_licence_names_come_from_the_paths_a_copyright_file_names() -> None:
    text = (
        "On Debian systems, the complete text can be found in\n"
        " '/usr/share/common-licenses/GPL-2'.\n"
        " See /usr/share/common-licenses/LGPL-2.1.\n"
        " \u2018/usr/share/common-licenses/LGPL\u2019 and /usr/share/common-licenses/Apache-2.0\n"
    )
    assert notices.common_licences(text) == {"GPL-2", "LGPL-2.1", "LGPL", "Apache-2.0"}


def test_common_licence_texts_hold_each_text_once(tmp_path: Path) -> None:
    (tmp_path / "GPL-2").write_text("GNU GPL version 2\n", encoding="utf-8")
    (tmp_path / "LGPL-3").write_text("GNU LGPL version 3\n", encoding="utf-8")
    try:
        os.symlink(tmp_path / "LGPL-3", tmp_path / "LGPL")
    except OSError:
        pytest.skip("this machine cannot make a symbolic link")

    text = notices.common_licence_texts({"GPL-2", "LGPL", "LGPL-3"}, root=tmp_path)
    assert text.count("GNU LGPL version 3") == 1
    assert "--- LGPL, LGPL-3 (/usr/share/common-licenses) ---" in text
    assert "--- GPL-2 (/usr/share/common-licenses) ---\n\nGNU GPL version 2\n" in text


def test_the_build_python_has_its_list_of_incorporated_software() -> None:
    # The binary is built in python:<version>-slim-bookworm (build-binary.sh).
    script = (AGENT / "build-binary.sh").read_text(encoding="utf-8")
    versions = set(re.findall(r"python:(\d+\.\d+)-slim", script))
    assert versions, "build-binary.sh names no python image"
    for version in versions:
        text = notices.python_incorporated(version)
        assert "Licenses and Acknowledgements for Incorporated Software" in text
        assert "Copyright (c) 2008-2020 Stefan Krah" in text  # libmpdec, in _decimal


def test_the_incorporated_software_text_is_kept_with_its_source() -> None:
    sources = (notices.LICENSES / "SOURCES").read_text(encoding="utf-8").splitlines()
    for path in notices.LICENSES.glob("cpython-incorporated-*.txt"):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert f"{path.name}  sha256:{digest}" in sources, path.name


def test_hacl_which_pythons_list_leaves_out_has_its_notices() -> None:
    text = notices.python_hacl()
    assert "Copyright (c) 2022-2023 HACL* Contributors" in text  # MIT, Hacl_Hash_SHA2.c
    assert "Licensed under the Apache 2.0 License." in text  # KaRaMeL's headers
    assert "TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION" in text
    sources = (notices.LICENSES / "SOURCES").read_text(encoding="utf-8").splitlines()
    digest = hashlib.sha256((notices.LICENSES / "hacl-star.txt").read_bytes()).hexdigest()
    assert f"hacl-star.txt  sha256:{digest}" in sources


def test_notices_without_hacl_stop_the_build(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="hacl-star.txt"):
        notices.python_hacl(root=tmp_path)


def test_a_python_without_its_list_stops_the_build(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="cpython-incorporated-3.99.txt"):
        notices.python_incorporated("3.99", root=tmp_path)


def test_a_text_the_machine_lacks_stops_the_build(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="common-licenses/GPL-3"):
        notices.common_licence_texts({"GPL-3"}, root=tmp_path)

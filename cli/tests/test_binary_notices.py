"""release/binary_notices.py: the native libraries a standalone binary bundles, and their licences."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "release" / "binary_notices.py"
if not SCRIPT.exists():
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)

spec = importlib.util.spec_from_file_location("binary_notices", SCRIPT)
assert spec is not None and spec.loader is not None
binary_notices = importlib.util.module_from_spec(spec)
sys.modules["binary_notices"] = binary_notices
spec.loader.exec_module(binary_notices)

MACOS = [
    "Python",
    "libssl.3.dylib",
    "libcrypto.3.dylib",
    "libncursesw.6.dylib",
    "_lzma.cpython-313-darwin.so",
    "pyexpat.cpython-313-darwin.so",
    "cryptography/hazmat/bindings/_rust.abi3.so",
    "psutil/.dylibs/libsomething.dylib",
]
WINDOWS = [
    "python313.dll",
    "python3.dll",
    "libssl-3.dll",
    "libcrypto-3.dll",
    "libffi-8.dll",
    "VCRUNTIME140.dll",
    "api-ms-win-crt-runtime-l1-1-0.dll",
    "_bz2.pyd",
    "_decimal.pyd",
    "cryptography\\hazmat\\bindings\\_rust.pyd",
]
LINUX = [
    "libpython3.13.so.1.0",
    "libssl.so.3",
    "libcrypto.so.3",
    "libz.so.1",
    "python3.13/lib-dynload/_decimal.cpython-313-x86_64-linux-gnu.so",
    "psutil/_psutil_linux.abi3.so",
]
DEBIAN = {"libssl.so.3": "libssl3", "libcrypto.so.3": "libssl3", "libz.so.1": "zlib1g"}


def classify(names: list[str], owner=DEBIAN.get):
    return binary_notices.classify([name.replace("\\", "/") for name in names], owner=owner)


def test_macos_needs_openssl_ncurses_and_what_python_links_statically() -> None:
    found = classify(MACOS)
    assert found.platform == "darwin"
    assert set(found.licences) == {"openssl", "ncurses", "xz", "expat"}
    assert found.licences["openssl"] == ["libssl.3.dylib", "libcrypto.3.dylib"]
    assert not found.unmapped and not found.forbidden  # a package's own .dylibs are its business


def test_windows_needs_the_dlls_and_what_the_pyd_files_link() -> None:
    found = classify(WINDOWS)
    assert found.platform == "win32"
    assert set(found.licences) == {"openssl", "libffi", "microsoft-runtime", "bzip2", "libmpdec", "zlib"}
    assert not found.unmapped


def test_linux_takes_the_text_of_the_debian_package_that_owns_the_library() -> None:
    found = classify(LINUX)
    assert found.platform == "linux"
    assert found.packages == {"libssl3": ["libssl.so.3", "libcrypto.so.3"], "zlib1g": ["libz.so.1"]}
    assert set(found.licences) == {"libmpdec"}  # libpython is Python's own: part 2 of the notices


@pytest.mark.parametrize(
    ("names", "unknown"),
    [
        (["libssl-3.dll", "libnew-1.dll"], "libnew-1.dll"),
        (["libssl.3.dylib", "libnew.2.dylib"], "libnew.2.dylib"),
        (["libssl.so.3", "libnew.so.2"], "libnew.so.2"),
    ],
)
def test_a_library_nothing_maps_to_a_text_fails_the_build(names: list[str], unknown: str) -> None:
    found = classify(names)
    assert [item for item in found.unmapped if item.startswith(unknown)]
    with pytest.raises(SystemExit, match=re.escape(unknown)):
        binary_notices._fail_on_problems(found)


def test_readline_fails_even_though_debian_has_a_copyright_file_for_it() -> None:
    found = classify(["libreadline.so.8"], owner=lambda name: "libreadline8")
    assert found.forbidden
    with pytest.raises(SystemExit, match="must not be bundled"):
        binary_notices._fail_on_problems(found)


@pytest.mark.parametrize(("library", "package"), [("libuuid.so.1", "libuuid1"), ("libgdbm.so.6", "libgdbm6")])
def test_gpl_and_lgpl_libraries_fail_the_build(library: str, package: str) -> None:
    found = classify([library], owner=lambda name: package)
    assert found.forbidden == [f"{library} (from {package})"]
    with pytest.raises(SystemExit, match="must not be bundled"):
        binary_notices._fail_on_problems(found)


def test_a_package_nobody_reviewed_fails_the_build() -> None:
    found = classify(["libgnutls.so.30"], owner=lambda name: "libgnutls30t64")
    assert found.unreviewed == ["libgnutls.so.30 (from libgnutls30t64)"]
    with pytest.raises(SystemExit, match="not reviewed for GPL or LGPL code"):
        binary_notices._fail_on_problems(found)


def test_ubuntus_renamed_openssl_package_passes() -> None:
    found = classify(["libssl.so.3"], owner=lambda name: "libssl3t64")
    assert found.packages == {"libssl3t64": ["libssl.so.3"]}
    assert not found.unreviewed and not found.forbidden


def test_the_workflow_excludes_the_uuid_helper() -> None:
    workflow = SCRIPT.parents[1] / ".github" / "workflows" / "cli-release.yml"
    text = workflow.read_text(encoding="utf-8")
    command = text.split("pyinstaller --onefile", 1)[1].split('"$ENTRY"', 1)[0]
    assert "--exclude-module _uuid" in command


def test_common_licence_names_come_from_the_paths_a_copyright_file_names() -> None:
    text = (
        " '/usr/share/common-licenses/GPL-2'.\n"
        " See /usr/share/common-licenses/LGPL-2.1.\n"
        " \u2018/usr/share/common-licenses/LGPL\u2019 and /usr/share/common-licenses/Apache-2.0\n"
    )
    assert binary_notices.common_licences(text) == {"GPL-2", "LGPL-2.1", "LGPL", "Apache-2.0"}


def test_linux_notices_carry_the_texts_the_copyright_files_point_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = tmp_path / "doc"
    common = tmp_path / "common-licenses"
    (doc / "libssl3").mkdir(parents=True)
    (doc / "libssl3" / "copyright").write_text(
        "License: Apache-2.0\n On Debian systems, see /usr/share/common-licenses/Apache-2.0.\n",
        encoding="utf-8",
    )
    (doc / "zlib1g").mkdir()
    zlib_text = "License: Zlib\n The zlib text, quoted in full.\n"
    (doc / "zlib1g" / "copyright").write_text(zlib_text, encoding="utf-8")
    common.mkdir()
    (common / "Apache-2.0").write_text("Apache License, Version 2.0, the full text\n", encoding="utf-8")
    monkeypatch.setattr(binary_notices, "DEBIAN_DOC", doc)
    monkeypatch.setattr(binary_notices, "COMMON_ROOT", common)
    monkeypatch.setattr(binary_notices, "_debian_version", lambda package: "1.0")

    found = binary_notices.classify(LINUX, owner=DEBIAN.get)
    text = "".join(binary_notices.blocks(found))
    heading = "--- Apache-2.0 (/usr/share/common-licenses) ---\n\n"
    assert heading + "Apache License, Version 2.0, the full text" in text
    assert text.count("Apache License, Version 2.0, the full text") == 1

    (common / "Apache-2.0").unlink()
    with pytest.raises(SystemExit, match=re.escape("common-licenses/Apache-2.0")):
        binary_notices.blocks(found)


def test_every_text_a_rule_names_exists_and_says_where_it_is_from() -> None:
    wanted = {licence for _, licence in binary_notices._LIBRARY_LICENCES}
    wanted |= {licence for rules in binary_notices._STATIC.values() for _, licence in rules}
    for licence in wanted:
        text = (binary_notices.LICENSES / f"{licence}.txt").read_text(encoding="utf-8")
        assert text.startswith("Source: http"), licence
        assert len(text.splitlines()) > 5, licence



#: Debian's and Ubuntu's /usr/share/common-licenses texts that the copyright files of the libraries
#: in released binaries point to, kept for the Help's third-party page (the build itself reads the
#: build machine's copies).
COMMON_LICENCES = (
    "Apache-2.0", "Artistic", "GPL-1", "GPL-2", "GPL-3",
    "LGPL-2", "LGPL-2.1", "LGPL-3", "GFDL-1.2", "GFDL-1.3",
)


def test_the_common_licence_texts_are_kept_unchanged_with_their_source() -> None:
    folder = binary_notices.LICENSES / "common-licenses"
    assert sorted(p.stem for p in folder.glob("*.txt")) == sorted(COMMON_LICENCES)
    # The texts stay as Debian ships them (the GPL, LGPL and GFDL allow no changes);
    # SOURCES names each one's source and SHA-256.
    sources = (folder / "SOURCES").read_text(encoding="utf-8")
    for name in COMMON_LICENCES:
        data = (folder / f"{name}.txt").read_bytes()
        assert not data.startswith(b"Source:"), name
        digest = hashlib.sha256(data).hexdigest()
        source = f"https://sources.debian.org/src/base-files/12.4+deb12u15/licenses/{name}/"
        line = f"{name}.txt  sha256:{digest}  {source}"
        assert line in sources.splitlines(), name


def test_the_workflow_adds_pythons_list_of_incorporated_software() -> None:
    workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "cli-release.yml").read_text(encoding="utf-8")
    assert 'Path("release/licenses/cpython") / f"incorporated-{version}.txt"' in workflow
    folder = binary_notices.LICENSES / "cpython"
    sources = (folder / "SOURCES").read_text(encoding="utf-8").splitlines()
    # Every Python the release jobs set up has its text, kept with its SHA-256.
    for version in set(re.findall(r'python-version: "(\d+\.\d+)"', workflow)):
        path = folder / f"incorporated-{version}.txt"
        text = path.read_text(encoding="utf-8")
        assert "Copyright (c) 2008-2020 Stefan Krah" in text, version  # libmpdec, in _decimal
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert f"{path.name}  sha256:{digest}" in sources, version


def test_the_workflow_adds_hacl_which_pythons_list_leaves_out() -> None:
    workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "cli-release.yml").read_text(encoding="utf-8")
    assert 'Path("release/licenses/cpython") / "hacl-star.txt"' in workflow
    folder = binary_notices.LICENSES / "cpython"
    path = folder / "hacl-star.txt"
    assert "Copyright (c) 2022-2023 HACL* Contributors" in path.read_text(encoding="utf-8")
    sources = (folder / "SOURCES").read_text(encoding="utf-8").splitlines()
    assert f"hacl-star.txt  sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}" in sources
    # The agent keeps the same text for its own build.
    agent = binary_notices.LICENSES.parents[1] / "agent" / "licenses" / "hacl-star.txt"
    assert agent.read_bytes() == path.read_bytes()


def test_the_section_holds_each_text_and_check_notices_one_that_is_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(binary_notices, "archive_names", lambda binary: [n for n in MACOS])
    notices = tmp_path / "THIRD-PARTY-NOTICES.txt"
    notices.write_text("Existing notices\n", encoding="utf-8")

    binary_notices.append(Path("faden"), notices)
    text = notices.read_text(encoding="utf-8")
    assert "4. Native libraries" in text
    assert "--- openssl (libcrypto.3.dylib, libssl.3.dylib) ---" in text
    assert "Apache License" in text
    binary_notices.check(Path("faden"), notices)

    notices.write_text(text.replace("Apache License", "Pache License"), encoding="utf-8")
    with pytest.raises(SystemExit, match="--- openssl"):
        binary_notices.check(Path("faden"), notices)

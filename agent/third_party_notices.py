"""Write and check THIRD-PARTY-NOTICES.txt for the standalone agent binary.

The binary is more than the agent: it carries a Python, the packages uv.lock
pins, the system libraries Python's extension modules link against, and
PyInstaller's bootloader. Their licences ask for their text to travel with
them; LICENSE and NOTICE cover only our own code.

build-binary.sh runs this inside the build container:

    python third_party_notices.py write REQUIREMENTS OUT --pip-licenses PATH

        after the locked packages are installed and before PyInstaller runs,
        so the file goes into the binary (``faden-agent license
        --third-party``) and next to it on the release;

    python third_party_notices.py check BINARY REQUIREMENTS

        after PyInstaller: fails the build when the binary carries a system
        library from a Debian package, or a Python package, the notices do
        not cover. That is how libreadline (GPL-3.0-or-later) once got in --
        through the standard library's own imports, unasked -- and setuptools,
        from the build environment.

REQUIREMENTS is the agent's runtime requirements as ``uv export`` writes
them, and only those packages are listed: PyInstaller, uv and pip-licenses
build the binary but are not in it. pip-licenses runs from a venv of its own
and reads this interpreter's packages, so its own dependencies stay out too.

Linux (Debian): the system libraries come from dpkg's database. macOS has no
such database. There, the Python is python-build-standalone's (uv's), whose
extension modules -- and the libraries they need: OpenSSL, SQLite, xz, bzip2,
libffi, expat, libmpdec -- are linked statically into libpython. Their texts
come from release/licenses/ (the CLI's binaries use the same ones), chosen by
which of those modules this interpreter has built in. The rest it links --
libz, libncurses, libedit, the frameworks -- is macOS's own and not
distributed. ``check`` fails on any other dylib the binary carries.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import subprocess
import sys
import sysconfig
from importlib import metadata
from pathlib import Path

#: The texts for libraries linked into a macOS libpython, shared with the CLI's
#: binaries (release/binary_notices.py).
LICENCE_TEXTS = Path(__file__).resolve().parents[1] / "release" / "licenses"

# python-build-standalone builds these modules into libpython, each with the
# library it needs linked statically. {module: licence text in LICENCE_TEXTS}.
MAC_STATIC = {
    "_ssl": "openssl",
    "_hashlib": "openssl",
    "_sqlite3": "sqlite",
    "_lzma": "xz",
    "_bz2": "bzip2",
    "_ctypes": "libffi",
    "pyexpat": "expat",
    "_decimal": "libmpdec",
}

# The Debian packages whose libraries the binary carries. `check` keeps this
# honest: a library from any other package fails the build. libgcc-s1 is
# GPL-3.0-or-later with the GCC Runtime Library Exception, which permits
# shipping it with a program; the others are not GPL or LGPL.
DEBIAN_PACKAGES = (
    "libssl3",
    "zlib1g",
    "liblzma5",
    "libbz2-1.0",
    "libsqlite3-0",
    "libgcc-s1",
    "libffi8",
)

# Packages whose libraries hold GPL or LGPL code, which the binary must not
# carry: they would need their source offered with it. libreadline and
# libgdbm are GPL-3.0-or-later; Debian's libuuid carries util-linux's
# lib/randutils.c, which is LGPL (node_agent.spec excludes _uuid, its user).
MUST_STAY_OUT = re.compile(r"^(libreadline|libhistory|libgdbm|libuuid)")

# Debian's copyright files often name a licence and point to its full text in
# /usr/share/common-licenses instead of quoting it. A machine that is not
# Debian has no such folder, so the texts they point to go into the notices.
COMMON_LICENSES = "/usr/share/common-licenses"
_COMMON_LICENCE = re.compile(re.escape(COMMON_LICENSES) + r"/([A-Za-z0-9][A-Za-z0-9.+_-]*[A-Za-z0-9+])")

_LICENCE_FILE = re.compile(r"LICEN[CS]E|COPYING|NOTICE|AUTHORS", re.IGNORECASE)

_INTRO = """\
Third-party software in the faden-agent binary
==============================================

faden-agent itself is licensed under the Apache License, Version 2.0; its
LICENSE and NOTICE are printed by `faden-agent license`. The binary also
contains the software below, each part under its own licence:

  1. Python packages
  2. Python
  3. System libraries
  4. PyInstaller's bootloader
"""


# Python's LICENSE.txt covers Python itself. The software built into it
# (libmpdec in _decimal, expat, SipHash and others) has its licences in a
# section of Python's documentation, kept per Python version in licenses/
# (licenses/SOURCES says where each copy is from).
LICENSES = Path(__file__).resolve().parent / "licenses"


def python_incorporated(version: str, root: Path = LICENSES) -> str:
    """The licences of the software that Python ``version`` (major.minor) incorporates."""
    path = root / f"cpython-incorporated-{version}.txt"
    if not path.is_file():
        sys.exit(
            f"No list of the software Python {version} incorporates: add licenses/{path.name}"
            " (see licenses/SOURCES)"
        )
    return _read(path)


def python_hacl(root: Path = LICENSES) -> str:
    """The notices of HACL*, which Python's hashlib modules are built from and its list leaves out."""
    path = root / "hacl-star.txt"
    if not path.is_file():
        sys.exit(f"No notices for HACL*, which Python incorporates: add licenses/{path.name} (see licenses/SOURCES)")
    return _read(path)


def _heading(title: str) -> str:
    return f"\n\n{title}\n{'=' * len(title)}\n\n"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").rstrip() + "\n"


def common_licences(copyright_text: str) -> set[str]:
    """The names of the /usr/share/common-licenses texts a copyright file points to."""
    return set(_COMMON_LICENCE.findall(copyright_text))


def common_licence_texts(names: set[str], root: Path = Path(COMMON_LICENSES)) -> str:
    """Each text once, headed by the names that point to it (LGPL is a link to LGPL-3)."""
    by_file: dict[Path, set[str]] = {}
    for name in sorted(names):
        path = root / name
        if not path.is_file():
            sys.exit(
                f"A Debian copyright file points to {COMMON_LICENSES}/{name}, which this machine lacks"
            )
        by_file.setdefault(path.resolve(), set()).add(name)
    parts = []
    for target, aliases in sorted(by_file.items(), key=lambda item: min(item[1])):
        label = ", ".join(sorted(aliases | {target.name}))
        parts.append(f"\n--- {label} ({COMMON_LICENSES}) ---\n\n")
        parts.append(_read(target))
    return "".join(parts)


def _requirement_names(requirements: Path) -> list[str]:
    """The package names in a ``uv export`` file: ``name==version ; marker``."""
    names = []
    for line in requirements.read_text(encoding="utf-8").splitlines():
        match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)==", line)
        if match:
            names.append(match.group(1))
    return names


def _licence_files(dist: metadata.Distribution) -> list[Path]:
    return sorted(
        (
            Path(str(dist.locate_file(file)))
            for file in dist.files or ()
            if file.parts[0].endswith(".dist-info") and _LICENCE_FILE.search(file.name)
        ),
        key=lambda path: path.name,
    )


def write(requirements: Path, out: Path, pip_licenses: str) -> None:
    names = _requirement_names(requirements)
    if not names:
        sys.exit(f"No packages in {requirements}")

    listing = subprocess.run(
        [
            pip_licenses,
            f"--python={sys.executable}",
            "--from=mixed",
            "--with-license-file",
            "--with-notice-file",
            "--no-license-path",
            "--with-urls",
            "--format=plain-vertical",
            # Else it leaves out its own dependencies (wcwidth, prettytable)
            # and pip's, whoever else needs them: the list is ours already.
            "--with-system",
            "--packages",
            *names,
        ],
        check=True,
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    ).stdout.rstrip()
    parts = [_INTRO, _heading("1. Python packages"), listing + "\n"]

    # pip-licenses prints one licence file per package. A few ship several:
    # cryptography and packaging are "Apache-2.0 OR BSD", and the LICENSE it
    # picks only says to read the other two.
    for name in names:
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:  # a marker left it out here
            continue
        if f"\n{dist.metadata['Name']}\n{dist.version}\n" not in f"\n{listing}\n":
            sys.exit(f"pip-licenses left out {dist.metadata['Name']} {dist.version}")
        files = _licence_files(dist)
        if len(files) < 2:
            continue
        for path in files:
            parts.append(f"\n--- {dist.metadata['Name']} {dist.version}: {path.name} ---\n\n")
            parts.append(_read(path))

    parts.append(_heading(f"2. Python {platform.python_version()}"))
    parts.append("The interpreter and its standard library.\n\n")
    parts.append(_read(Path(sysconfig.get_path("stdlib")) / "LICENSE.txt"))
    parts.append("\n\n" + python_incorporated(f"{sys.version_info.major}.{sys.version_info.minor}"))
    parts.append("\n\n" + python_hacl())

    parts.append(_heading("3. System libraries"))
    if sys.platform == "darwin":
        parts.extend(_mac_libraries())
    else:
        parts.append(
            "Shared libraries from the Debian build environment, which Python's\n"
            "extension modules link against. Their Debian copyright files follow, then\n"
            f"the texts in {COMMON_LICENSES} that those files point to.\n"
        )
        referred: set[str] = set()
        for package in DEBIAN_PACKAGES:
            version = subprocess.run(
                ["dpkg-query", "--show", "--showformat=${Version}", package],
                check=True,
                capture_output=True,
                encoding="utf-8",
            ).stdout
            copyright_text = _read(Path("/usr/share/doc", package, "copyright"))
            parts.append(f"\n--- {package} {version} ---\n\n")
            parts.append(copyright_text)
            referred |= common_licences(copyright_text)
        parts.append(common_licence_texts(referred))

    pyinstaller = metadata.distribution("pyinstaller")
    parts.append(_heading("4. PyInstaller's bootloader"))
    parts.append(
        f"The binary starts through the bootloader of PyInstaller {pyinstaller.version},\n"
        "stock and unmodified. It is licensed under the GNU General Public License,\n"
        "version 2 or later, with the bootloader exception, which permits distributing\n"
        "it embedded in another program under that program's terms. PyInstaller's\n"
        "licence follows.\n\n"
    )
    for path in _licence_files(pyinstaller):
        parts.append(_read(path))

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(parts), encoding="utf-8")
    print(f"Wrote {out} ({len(names)} packages)")


def _mac_libraries() -> list[str]:
    """Part 3 on macOS: what libpython links in statically, and what it only links to."""
    builtin = set(sys.builtin_module_names)
    licences: dict[str, list[str]] = {}
    for module, licence in MAC_STATIC.items():
        if module in builtin:
            licences.setdefault(licence, []).append(module)
    parts = [
        "Python's native code comes from python-build-standalone, which links the\n"
        "libraries below statically into libpython, the one library this binary\n"
        "carries. Their licences follow.\n"
    ]
    for licence, modules in sorted(licences.items()):
        text = LICENCE_TEXTS / f"{licence}.txt"
        if not text.is_file():
            sys.exit(f"No licence text {text} for {', '.join(modules)}: build from a full checkout")
        parts.append(f"\n--- {licence} (in {', '.join(sorted(modules))}) ---\n\n")
        parts.append(_read(text))
    libpython = Path(sysconfig.get_config_var("LIBDIR") or "") / str(sysconfig.get_config_var("LDLIBRARY") or "")
    linked = _system_links(libpython) if libpython.is_file() else []
    if linked:
        parts.append(
            "\nLinked from macOS itself and not distributed with this binary:\n"
            + "".join(f"  {path}\n" for path in linked)
        )
    return parts


def _system_links(library: Path) -> list[str]:
    """The macOS libraries and frameworks *library* loads from the system."""
    listing = subprocess.run(["otool", "-L", str(library)], check=True, capture_output=True, encoding="utf-8")
    paths = [line.strip().split(" (")[0] for line in listing.stdout.splitlines()[1:]]
    return sorted(p for p in paths if p.startswith(("/usr/lib/", "/System/")))


def _debian_package(library: str) -> str | None:
    found = subprocess.run(
        ["dpkg", "--search", f"*/{library}"], capture_output=True, encoding="utf-8"
    )
    for line in found.stdout.splitlines():
        owner, _, path = line.partition(": ")
        if path.endswith(f"/{library}"):
            return owner.split(":")[0]
    return None


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def library_problems(names: list[str], owner=_debian_package) -> list[str]:
    """The system libraries in a binary's archive that the notices do not cover.

    They sit at the top level; extension modules and what wheels vendor sit
    under their package, covered by its licence. A Mac build carries libpython
    only (MAC_STATIC covers what is linked into it); any other dylib is a
    library the notices do not name.
    """
    problems = [
        f"{name} (a macOS library the notices do not cover)"
        for name in sorted(names)
        if "/" not in name and name.endswith(".dylib") and not name.startswith("libpython")
    ]
    for name in sorted(names):
        if "/" in name or not re.match(r"lib.+\.so(\.|$)", name):
            continue
        if name.startswith("libpython"):
            continue  # Python's own: part 2
        package = owner(name)
        if package and MUST_STAY_OUT.match(package):
            problems.append(f"{name} (from {package}: GPL or LGPL code, which must stay out)")
        elif package not in DEBIAN_PACKAGES:
            problems.append(f"{name} (from {package or 'no Debian package'})")
    return problems


def check(binary: Path, requirements: Path) -> None:
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(binary))
    uncovered = library_problems(list(archive.toc))

    # Python code: the standard library, the agent, PyInstaller's run-time
    # modules (part 4), or a package the notices list. Anything else got in
    # through the build environment, as setuptools once did.
    listed = {_normalise(name) for name in _requirement_names(requirements)}
    owners = metadata.packages_distributions()
    modules = set(archive.open_embedded_archive("PYZ.pyz").toc)
    modules |= {name.split(".")[0] for name in archive.toc if "/" not in name and ".cpython-" in name}
    for top in sorted({module.split(".")[0] for module in modules}):
        if (
            top in sys.stdlib_module_names
            or top.startswith(("_sysconfigdata", "pyimod", "_pyi_", "pyi_"))
            or top == "faden_agent"
        ):
            continue
        dists = owners.get(top, [])
        if not any(_normalise(dist) in listed for dist in dists):
            uncovered.append(f"Python package {top} (from {', '.join(dists) or 'no distribution'})")

    if uncovered:
        sys.exit(
            "The binary carries software its third-party notices do not cover:\n  "
            + "\n  ".join(uncovered)
            + "\nExclude the module that pulls it in (node_agent.spec), or add it to"
            "\nthe notices: a runtime dependency in pyproject.toml, or a Debian"
            "\npackage in DEBIAN_PACKAGES (third_party_notices.py)."
        )
    print(f"{binary}: everything bundled is covered by the notices")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_write = sub.add_parser("write", help="Write the notices")
    p_write.add_argument("requirements", type=Path)
    p_write.add_argument("out", type=Path)
    p_write.add_argument("--pip-licenses", default="pip-licenses")
    p_check = sub.add_parser("check", help="Check a built binary against the notices")
    p_check.add_argument("binary", type=Path)
    p_check.add_argument("requirements", type=Path)
    args = parser.parse_args()

    if args.command == "write":
        write(args.requirements, args.out, args.pip_licenses)
    else:
        check(args.binary, args.requirements)


if __name__ == "__main__":
    main()

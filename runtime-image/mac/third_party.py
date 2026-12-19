#!/usr/bin/env python3
"""The licence folder of the Mac runtime image: ``runtime/licenses/`` (``licenses/`` in the runtime tree).
Step E5c adds, per Rust crate of the proof list, ``built`` and ``built_proof`` (the output of ``cargo tree`` per
module and what it shows: ``proofs/<module>/``), a crate that is not built needs no text (kind ``not-built``), the objc2 group
and hf-hub 0.4.1 get their texts (options b and a), esaxx its three licence comment blocks.

From the repository, ``collect --proofs runtime-image/mac/third-party/proofs`` (with the fetch cache) rebuilds the folder: that
folder holds proofs.json and the cargo outputs, made by ``crate_proofs.py`` (cargo fetch and cargo tree, never a build).

It holds the licence texts that do not already ship in a Python package's ``*.dist-info`` directory: the Rust crates
compiled into the extension modules, the C libraries bundled inside ``-sys`` crates, the three native swaps and the
GPL texts that the LGPL and GPL rows need. The same bytes live in core at ``runtime-image/mac/third-party/``.

  collect --runtime TREE --out DIR --swaps-dir DIR --gcc-dir DIR [--proofs DIR] [--upstream FILE] [--cache DIR]
                                                   network, run once: reads the crate list of the tree
                                                   (supply_chain.collect_crates), fetches every crate, checks its
                                                   cksum, copies the licence files byte for byte, writes index.json
  check DIR                                        offline: every file of the index exists with its sha256 and no
                                                   file is there that the index does not name
  cover --runtime TREE [--upstream FILE] DIR       offline: every registry crate version of the tree and every swap
                                                   has an entry; AND expressions have all their texts; an OR with a
                                                   GPL-family option has its chosen licence; the C libraries bundled
                                                   in -sys crates (with their own version) and the GPL texts are
                                                   present; the upstream texts and the compiled-in list per wheel
  copies DIR COPIES                                offline: the licence copies of the native swaps (native_swaps.py
                                                   writes them next to the build) are the files of the index
  report DIR                                       offline: counts per licence expression and the lists a reviewer
                                                   needs (copyleft, no text in the archive)

Step E5e: ``upstream-texts.json`` (beside deps.json) lists the licence texts of the parts compiled into three wheels (grpcio,
sentencepiece, opencv-python) and, per wheel, which parts are compiled in; the texts are read at a pinned commit (kind
``upstream``). A module without a Cargo.lock (tiktoken) has the crates its cargo tree lists in the index too (``listed_by``).
Every crate or library whose expression is an OR with a GPL, LGPL or AGPL option carries ``chosen`` (or ``option``); each
``bundled-c`` entry carries ``c_version`` and ``c_version_from``.

Step E5f: every upstream text has a full 40-character commit as ``pin``; no null pin. The Rust standard library: ``proofs/rust-std.json``
(made by ``crate_proofs.py rust-std``: per toolchain of the tree, the std crates of the library workspace that are built for
aarch64-apple-darwin = the candidates of ``cargo tree -p std --all-features`` whose rlib is in the signed manifest's rust-std
component) gives every kept registry crate its texts (``listed_by`` "in the target's rust-std component", ``toolchains`` with the
component's url and sha256), Rust's own texts at each commit (kind ``rust-text``) and the kept path crates (kind ``rust-std``)
that point to them; cover checks every Rust module's toolchain, the ``/rust/deps`` strings of the bytes and the proofs.

Step E5g: the upstream texts of every part compiled into the Mac runtime that had none. A part of CPython's own folder (not a wheel) is an
entry of ``runtime_part`` {name, version} (cover checks the folder ``python/cpython-<version>-macos-aarch64-none``). A source without git has
``pin_kind`` "tarball": ``pin`` is the archive's sha256, ``tarball`` the archive, and ``no_git_reason`` says why; collect fetches the archive,
checks its sha256 and reads the member (a tarball or a zip). A text that is part of a file has ``cut`` {from_line, to_line, file_sha256,
file_size}: collect fetches the file, checks it and keeps those lines (``sed -n 'from,top'``). An MPL-2.0 entry has ``mpl_source_form`` and
``notice_table``; an OR with a GPL-family option has ``chosen``. compiler_builtins has the two texts of its repository, read from each
toolchain's rust-src tarball, with Compliance's words in ``link_caveat``. In ``compiled_in``, a list is for one binary (a file, or a folder
whose every file is a part, open or ``empty`` with its why); its owner is the wheel (its key, or ``wheel``) or a ``runtime_part``; a part's
text is ``upstream``, ``wheel:<path>`` with ``named_as``, or ``none`` with ``why``.

Network, only through ``fetch``: static.crates.io, index.crates.io, raw.githubusercontent.com, static.rust-lang.org (the rust-std proofs and the
rust-src tarballs), xorg.freedesktop.org (the libXdmcp and libX11 release tarballs), www.bytereef.org (mpdecimal), sourceware.org (bzip2),
mpg123.org (mpg123), developer.apple.com (the metal-cpp zip) and downloads.sourceforge.net (Tcl, Tk, LAME, libuuid; its one redirect, to a
``*.dl.sourceforge.net`` mirror, is the only redirect followed, and the sha256 is checked after it), with the User-Agent ``osv-triage`` and
nothing else. Downloaded archives are untrusted data: they are read with tarfile or zipfile, member by member, and never extracted.
"""

import argparse
import hashlib
import io
import json
import re
import sys
import tarfile
import time
import tomllib
import zipfile
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import supply_chain  # noqa: E402  (the crate list of a runtime tree)

THIRD_PARTY = HERE / "third-party"
DEPS = HERE / "deps.json"
USER_AGENT = "osv-triage"
ALLOWED_HOSTS = ("static.crates.io", "index.crates.io", "raw.githubusercontent.com", "xorg.freedesktop.org", "static.rust-lang.org",
                 "www.bytereef.org", "sourceware.org", "mpg123.org", "developer.apple.com", "downloads.sourceforge.net")
#: The one host that may redirect, and only to a mirror of its own (https, no port, no user information).
REDIRECT_HOST = "downloads.sourceforge.net"
MIRROR_SUFFIX = ".dl.sourceforge.net"
UPSTREAM = HERE / "upstream-texts.json"
INDEX = "index.json"
MAX_FOLDER = 20_000_000
MAX_TEXT = 1_000_000
MAX_ARCHIVE = 400_000_000
SHA256 = re.compile(r"[0-9a-f]{64}")
GCC_ARCHIVE = "gcc-13.4.0.tar.xz"
GCC_ROOT = "gcc-13.4.0"
#: Where the tree keeps the Python-side users of the GPL texts, relative to the runtime root (Compliance's list).
GPL_USERS = {
    "GPL-3.0": ["setuptools/_vendor/autocommand-2.2.2.dist-info/LICENSE", "lark/__pyinstaller/hook-lark.py",
                "tvm_ffi/3rdparty/libbacktrace"],
    "GPL-2.0": ["lark/__pyinstaller/hook-lark.py", "tvm_ffi/3rdparty/libbacktrace"],
}
GPL_FILES = {"GPL-2.0": "COPYING", "GPL-3.0": "COPYING3"}
#: The native swaps of deps.json ``sources``: key -> (component, member names of the licence files, licence).
SWAPS = {
    "openssl": ("openssl", ("LICENSE.txt",), "Apache-2.0"),
    "brotli": ("brotli", ("LICENSE",), "MIT"),
    "libjpeg_turbo": ("libjpeg-turbo", ("LICENSE.md", "README.ijg"), "IJG AND BSD-3-Clause"),
}
#: -sys crates whose bundled C library the index must carry, whatever a crate's data says.
REQUIRED_BUNDLED = {"zstd-sys": "zstd", "onig_sys": "oniguruma", "aws-lc-sys": "aws-lc"}
#: What is known about the library inside a -sys crate. ``licence`` None: the crate's own expression.
#: ``header``: the member of the -sys crate's archive that states the C library's own version. ``pins``: a library
#: that states no release (oniguruma): per -sys crate version, the commit of the crate (``.cargo_vcs_info.json``) and
#: the commit of the library's submodule below it, which is what the crate bundles.
BUNDLED = {
    "zstd-sys": {"licence": "BSD-3-Clause OR GPL-2.0-only", "option": "BSD-3-Clause", "header": "zstd/lib/zstd.h",
                 "number_macros": ("ZSTD_VERSION_MAJOR", "ZSTD_VERSION_MINOR", "ZSTD_VERSION_RELEASE")},
    "onig_sys": {
        "licence": "BSD-2-Clause", "repository": "https://github.com/rust-onig/rust-onig",
        "crate_repositories": ("https://github.com/iwillspeak/rust-onig", "https://github.com/rust-onig/rust-onig"), "submodule": "onig_sys/oniguruma",
        "pins": {
            "69.9.1": {"crate_commit": "ed05d7ac1a1a138c6d9c46b451b9d9bea0fbe0b1",
                       "c_version": "commit 94877ac5901c30cc7022f4f464da393b04cd3375"},
            "69.9.3": {"crate_commit": "3572dd210e9bbfbf056c12f3a65bfcc9fede7866",
                       "c_version": "commit 94877ac5901c30cc7022f4f464da393b04cd3375"},
        },
    },
    "aws-lc-sys": {"licence": None, "header": "aws-lc/include/openssl/base.h", "string_macro": "AWSLC_VERSION_NUMBER_STRING"},
}
#: A crate whose expression is an OR with a GPL-family option: the licence taken (the crate ships that text).
CHOSEN = {"self_cell": "Apache-2.0"}
#: A module without a cargo tree proof (cryptography's ``_rust.abi3.so``) counts as built; said in its own fields.
TREATED_AS_BUILT_WHY = "no cargo tree proof for this module"
GPL_FAMILY = re.compile(r"(A|L)?GPL(-|$)")
COMMIT = re.compile(r"[0-9a-f]{40}")
#: Directories of a crate whose C files are not a bundled library.
NOT_LIBRARY_DIRS = {".", "src", "tests", "test", "examples", "benches", "bench", "build", "builder", "fuzz"}
ORIGIN_REQUIRED = {"esaxx-rs"}
COPYLEFT = re.compile(r"(?i)(^|[^A-Z])(A?L?GPL|MPL|EPL|CDDL|EUPL|OSL|SSPL|CC-BY-SA)")
LICENCE_FILE = re.compile(r"(?i)^(licen[cs]e|copying|unlicen[cs]e|notice)([-_. ].*)?$")
NOT_A_TEXT = (".rs", ".toml", ".json", ".py", ".c", ".h", ".cc", ".cpp", ".hpp", ".hxx", ".sh", ".yml", ".yaml", ".in",
              ".lock", ".cmake", ".am", ".ac", ".m4", ".txt.in", ".js", ".ts", ".o", ".a")
C_SUFFIXES = (".c", ".cc", ".cpp", ".cxx")
REQUIRED_KEYS = {
    "path": str, "component": str, "version": str, "kind": str, "licence": str, "sha256": str,
    "inside": list, "source": dict, "text_of": list,
}
KINDS = {"crate", "bundled-c", "native-swap", "text", "proof", "not-built", "upstream", "rust-text", "rust-std"}
#: Kinds whose paths mean something by themselves (a proof folder per module): never merged with equal bytes.
KEEP_PATH_KINDS = {"proof", "not-built"}

# -- built or not (Rule A), the objc2 group (Rule B), esaxx (Rule D) ------------------------------------------------------
PROOFS_JSON = "proofs.json"
REASONS = ("target", "feature", "build-dependency only", "dev-dependency only", "other workspace member")
UNEXPLAINED = "not in the resolved graph of this module"
TREE_FILES = {"aarch64": "tree-aarch64-apple-darwin.txt", "control": "tree-all.txt", "all_features": "tree-all-features.txt"}
#: A module whose proof says ``lists_all_crates`` (tiktoken: no Cargo.lock in the sdist, the lock is made by crate_proofs.py)
#: has every crate that its tree lists in the index, not only those the binary names.
GRAPH_FILE = "tree-aarch64-apple-darwin-graph.txt"
LISTED_BINARY = "binary"
LISTED_TREE = "cargo resolution, not seen in the binary"
OBJC2_GROUP = {"objc2", "block2", "dispatch2", "objc2-encode", "objc2-core-foundation", "objc2-foundation", "objc2-io-kit",
               "objc2-metal", "objc2-open-directory", "objc2-system-configuration"}
OBJC2_REPOSITORY = "https://github.com/madsmtm/objc2"
OVERVIEW_SHA256 = "7f976f7e9cb2d87df7230606feb932c3f21ac0e664045a775b600046ff850c54"
OVERVIEW_BYTES = 1339
SPDX_TAG = "v3.29.0"
SPDX_MIT_URL = f"https://raw.githubusercontent.com/spdx/license-list-data/{SPDX_TAG}/text/MIT.txt"
NO_COPYRIGHT = "no copyright line in the crate"
APPLE_SDK_CAVEAT = {
    "line 9": "the crates are (usually automatically) derived from Apple SDKs",
    "line 20": "These crates are derived from Apple SDKs shipped with Xcode.",
}
CAVEAT_NOTE = "the overview's caveat names no crate, so it is taken to cover this crate too."
COPYRIGHT_LINE = re.compile(r"(?i)copyright\s*(?:\(c\)|\u00a9)\s*[0-9]{4}|copyright\s+[0-9]{4}|\u00a9\s*[0-9]{4}")
HF_HUB_OLD = ("hf-hub", "0.4.1")
HF_HUB_TEXT_FROM = ("hf-hub", "0.4.3")
HF_HUB_REPOSITORY = "https://github.com/huggingface/hf-hub"
HF_HUB_TEXT_COMMIT = "fda205e21db9be05bc0de80c73f82eca75d620a2"
NOTICE_NAMES = ("NOTICE", "NOTICE.md", "NOTICE.txt")
ESAXX_STATEMENT = ("esaxx by Daisuke Okanohara, with sais by Yuta Mori, vendored in esaxx-rs 0.1.10; the crate says it comes "
                   "from sentencepiece and gives no version.")
ESAXX_FILES = ("src/esa.hxx", "src/esaxx.cpp", "src/sais.hxx")


class ThirdPartyError(Exception):
    """A refusal; the message names the thing."""


Fetch = Callable[[str], "bytes | None"]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- network ----------------------------------------------------------------------------------------------------

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect could leave the three hosts
        return None


class _MirrorRedirect(_NoRedirect):
    """Follows one redirect: from downloads.sourceforge.net to an https ``*.dl.sourceforge.net`` mirror. Any other redirect, and a
    redirect of the mirror itself, is refused (the opener then raises HTTPError)."""

    def redirect_request(self, req=None, fp=None, code=None, msg=None, headers=None, newurl=None):
        if req is None or newurl is None:
            return None
        here, there = urlsplit(req.full_url), urlsplit(newurl)
        if (here.hostname == REDIRECT_HOST and there.scheme == "https" and there.hostname
                and there.hostname.endswith(MIRROR_SUFFIX) and there.hostname != MIRROR_SUFFIX[1:]
                and "@" not in there.netloc and ":" not in there.netloc and code in (301, 302, 303, 307, 308)):
            return Request(newurl, headers={"User-Agent": USER_AGENT})
        return None


def http_fetch(url: str) -> "bytes | None":
    """GET *url* (https, one of the hosts of ALLOWED_HOSTS, the User-Agent and nothing else). None for a 404. Only
    downloads.sourceforge.net may redirect (to its own mirror); the answer's sha256 is checked by the caller."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS or "@" in parts.netloc or ":" in parts.netloc:
        raise ThirdPartyError(f"{url}: only https://{', https://'.join(ALLOWED_HOSTS)} may be read")
    opener = build_opener(_MirrorRedirect if parts.hostname == REDIRECT_HOST else _NoRedirect)
    last = None
    for attempt in range(4):
        try:
            with opener.open(Request(url, headers={"User-Agent": USER_AGENT}), timeout=90) as response:
                data = response.read(MAX_ARCHIVE + 1)
            if len(data) > MAX_ARCHIVE:
                raise ThirdPartyError(f"{url}: larger than {MAX_ARCHIVE} bytes")
            return data
        except HTTPError as error:
            if error.code == 404:
                return None
            last = error
        except OSError as error:
            last = error
        time.sleep(2 * (attempt + 1))
    raise ThirdPartyError(f"{url}: {last}")


SEGMENT = re.compile(r"[A-Za-z0-9._+-]+")


def safe_relative(value: object, what: str, *, empty_ok: bool = False) -> str:
    """*value* as a relative path of plain segments, or a ThirdPartyError. Values read from a crate archive or a
    URL are data: no absolute path, no empty, ``.`` or ``..`` segment, no character outside [A-Za-z0-9._+-]."""
    if not isinstance(value, str) or (not value and not empty_ok):
        raise ThirdPartyError(f"{what}: {value!r} is not a relative path")
    if value == "":
        return value
    for segment in value.split("/"):
        if segment in (".", "..") or not SEGMENT.fullmatch(segment):
            raise ThirdPartyError(f"{what}: {value!r} is not a relative path of plain segments")
    return value


def inside(root: Path, target: Path, what: str) -> Path:
    """*target* resolved, refused unless it lies under *root* (resolved)."""
    resolved = target.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ThirdPartyError(f"{what}: {target} lies outside {root}")
    return resolved


def cached(fetch: Fetch, cache: Path) -> Fetch:
    """Keep each answer below *cache*, named by its URL, so a second run needs no network."""
    def get(url: str) -> "bytes | None":
        parts = urlsplit(url)
        path = parts.path
        if not parts.hostname or "@" in parts.netloc or ":" in parts.netloc:
            raise ThirdPartyError(f"{url}: no plain host name")
        if "\\" in path or re.search(r"(?i)%2[ef]", path) or not path.startswith("/"):
            raise ThirdPartyError(f"{url}: the path has a backslash or an encoded dot or slash")
        if any(segment in ("", ".", "..") for segment in path[1:].split("/")):
            raise ThirdPartyError(f"{url}: the path has an empty, . or .. segment")
        target = inside(cache, cache / parts.hostname / path[1:], url)
        if target.is_file():
            return target.read_bytes()
        if target.with_name(target.name + ".404").is_file():
            return None
        data = fetch(url)
        target.parent.mkdir(parents=True, exist_ok=True)
        if data is None:
            target.with_name(target.name + ".404").write_bytes(b"")
        else:
            target.write_bytes(data)
        return data
    return get


def index_url(name: str) -> str:
    low = name.lower()
    if len(low) == 1:
        path = f"1/{low}"
    elif len(low) == 2:
        path = f"2/{low}"
    elif len(low) == 3:
        path = f"3/{low[0]}/{low}"
    else:
        path = f"{low[:2]}/{low[2:4]}/{low}"
    return f"https://index.crates.io/{path}"


def crate_url(name: str, version: str) -> str:
    return f"https://static.crates.io/crates/{name}/{name}-{version}.crate"


def index_cksum(fetch: Fetch, name: str, version: str) -> str:
    """The sha256 the sparse index records for one crate version."""
    data = fetch(index_url(name))
    if data is None:
        raise ThirdPartyError(f"{name}: not in the sparse index")
    for line in data.decode("utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("name") == name and record.get("vers") == version:
            cksum = record.get("cksum")
            if not isinstance(cksum, str) or not SHA256.fullmatch(cksum):
                raise ThirdPartyError(f"{name} {version}: the index has no usable cksum")
            return cksum
    raise ThirdPartyError(f"{name} {version}: not in the sparse index")


def fetch_crate(fetch: Fetch, name: str, version: str) -> tuple[bytes, str]:
    """The .crate archive and its sha256, refused unless that equals the index's cksum."""
    want = index_cksum(fetch, name, version)
    data = fetch(crate_url(name, version))
    if data is None:
        raise ThirdPartyError(f"{name} {version}: the archive is not on static.crates.io")
    got = sha256_bytes(data)
    if got != want:
        raise ThirdPartyError(f"{name} {version}: the archive's sha256 {got} is not the index's cksum {want}")
    return data, got


# -- reading an untrusted archive ---------------------------------------------------------------------------------

def _members(tar: tarfile.TarFile, root: str) -> dict[str, tarfile.TarInfo]:
    """The regular files of an archive by path relative to its one root folder; a path outside it is refused."""
    found: dict[str, tarfile.TarInfo] = {}
    for member in tar.getmembers():
        parts = member.name.split("/")
        if member.name.startswith("/") or ".." in parts or "\\" in member.name or parts[0] != root.rstrip("/"):
            if member.name.rstrip("/") in ("", ".", "pax_global_header"):
                continue
            raise ThirdPartyError(f"archive member {member.name!r} is outside {root}")
        if member.isfile():
            found["/".join(parts[1:])] = member
    return found


def _read(tar: tarfile.TarFile, member: tarfile.TarInfo, label: str) -> bytes:
    if member.size > MAX_TEXT:
        raise ThirdPartyError(f"{label}: {member.name} is {member.size} bytes, more than a licence text")
    handle = tar.extractfile(member)
    return handle.read() if handle else b""


def is_licence_name(relative: str) -> bool:
    name = relative.rsplit("/", 1)[-1]
    return bool(LICENCE_FILE.match(name)) and not name.lower().endswith(NOT_A_TEXT)


def read_crate(data: bytes, name: str, version: str, scan_copyright: bool = False, headers: tuple[str, ...] = ()) -> dict:
    """What the index needs of one crate archive, read without extracting: ``toml`` (Cargo.toml), ``vcs``
    (.cargo_vcs_info.json or None), ``texts`` (root licence files and the license-file: path -> bytes),
    ``c_dirs`` ({dir: {path: bytes}} for the directories with C or C++ sources of a -sys crate) and ``c_files`` (the
    paths of every C or C++ file), ``members`` (every file path) and, with *scan_copyright*, ``copyright_lines``
    ([path, line] of every copyright line of any file) and ``headers`` ({path: bytes} of the members named in *headers*,
    each of which must exist)."""
    root = f"{name}-{version}"
    label = root
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = _members(tar, root)
        if "Cargo.toml" not in members:
            raise ThirdPartyError(f"{label}: the archive has no Cargo.toml")
        manifest = tomllib.loads(_read(tar, members["Cargo.toml"], label).decode("utf-8"))
        package = manifest.get("package", {})
        vcs = None
        if ".cargo_vcs_info.json" in members:
            vcs = json.loads(_read(tar, members[".cargo_vcs_info.json"], label).decode("utf-8"))
            if not isinstance(vcs, dict):
                raise ThirdPartyError(f"{label}: .cargo_vcs_info.json is not an object")
            if "git" in vcs:
                git = vcs["git"]
                if not isinstance(git, dict):
                    raise ThirdPartyError(f"{label}: .cargo_vcs_info.json git is {git!r}, not an object")
                sha1 = git.get("sha1")
                if not isinstance(sha1, str) or not re.fullmatch(r"[0-9a-f]{40}", sha1):
                    raise ThirdPartyError(f"{label}: .cargo_vcs_info.json git.sha1 {sha1!r} is not 40 lowercase hexadecimal characters")
            safe_relative(vcs.get("path_in_vcs", ""), f"{label}: path_in_vcs", empty_ok=True)
        wanted = {path for path in members if "/" not in path and is_licence_name(path)}
        license_file = package.get("license-file")
        if license_file:
            normal = safe_relative(license_file, f"{label}: license-file")
            if normal not in members:
                raise ThirdPartyError(f"{label}: license-file {license_file} is not in the archive")
            wanted.add(normal)
        for path in wanted:
            safe_relative(path, f"{label}: member {path}")
        texts = {path: _read(tar, members[path], label) for path in sorted(wanted)}
        c_files = sorted(path for path in members if path.endswith(C_SUFFIXES))
        c_dirs: dict[str, dict[str, bytes]] = {}
        if re.search(r"[-_]sys$", name):
            for path in c_files:
                top = path.split("/")[0] if "/" in path else "."
                if top not in NOT_LIBRARY_DIRS:
                    c_dirs.setdefault(top, {})
            for top in c_dirs:
                for path in sorted(members):
                    if path.startswith(top + "/") and is_licence_name(path):
                        safe_relative(path, f"{label}: member {path}")
                        c_dirs[top][path] = _read(tar, members[path], label)
        copyright_lines: list[list[str]] = []
        if scan_copyright:
            for path in sorted(members):
                if members[path].size <= 2_000_000:
                    handle = tar.extractfile(members[path])
                    text = (handle.read() if handle else b"").decode("utf-8", "replace")
                    copyright_lines += [[path, line.strip()] for line in text.splitlines() if COPYRIGHT_LINE.search(line)]
        header_data: dict[str, bytes] = {}
        for path in headers:
            if path not in members:
                raise ThirdPartyError(f"{label}: {path} is not in the archive (it states the C library's version)")
            header_data[path] = _read(tar, members[path], label)
        extra = {}
        if name in ORIGIN_REQUIRED:
            for path in members:
                if path in ("README.md", "Cargo.toml") or path.endswith((".cpp", ".hxx", ".hpp", ".h")):
                    extra[path] = _read(tar, members[path], label) if members[path].size <= 4_000_000 else b""
    return {"toml": manifest, "vcs": vcs, "texts": texts, "c_dirs": c_dirs, "c_files": c_files, "extra": extra,
            "members": sorted(members), "copyright_lines": copyright_lines, "headers": header_data}


def read_member(path: Path, root: str, names: tuple[str, ...]) -> dict[str, bytes]:
    """The named members of a source archive (tar.gz, tar.xz), read in place; each must exist."""
    found: dict[str, bytes] = {}
    with tarfile.open(path, "r:*") as tar:
        for member in tar:
            parts = member.name.split("/")
            if member.name.startswith("/") or ".." in parts:
                raise ThirdPartyError(f"{path.name}: archive member {member.name!r} is unsafe")
            if member.isfile() and parts[0] == root and "/".join(parts[1:]) in names:
                found["/".join(parts[1:])] = _read(tar, member, path.name)
                if len(found) == len(names):
                    break
    missing = [name for name in names if name not in found]
    if missing:
        raise ThirdPartyError(f"{path.name}: has no {', '.join(missing)} under {root}/")
    return found


# -- SPDX expressions and text identification ----------------------------------------------------------------------

def parse_expression(expression: str):
    """('id', x) | ('and', [..]) | ('or', [..]); ``/`` is the old spelling of OR; ``X WITH Y`` is one id."""
    text = re.sub(r"\s*/\s*", " OR ", expression.strip())
    tokens = re.findall(r"\(|\)|[^\s()]+", text)
    position = 0

    def peek():
        return tokens[position] if position < len(tokens) else None

    def take():
        nonlocal position
        position += 1
        return tokens[position - 1]

    def parse_or():
        items = [parse_and()]
        while peek() is not None and peek().upper() == "OR":
            take()
            items.append(parse_and())
        return items[0] if len(items) == 1 else ("or", items)

    def parse_and():
        items = [parse_atom()]
        while peek() is not None and peek().upper() == "AND":
            take()
            items.append(parse_atom())
        return items[0] if len(items) == 1 else ("and", items)

    def parse_atom():
        token = peek()
        if token is None:
            raise ThirdPartyError(f"{expression!r}: ends early")
        if token == "(":
            take()
            node = parse_or()
            if peek() != ")":
                raise ThirdPartyError(f"{expression!r}: missing )")
            take()
            return node
        if token in (")",) or token.upper() in ("AND", "OR", "WITH"):
            raise ThirdPartyError(f"{expression!r}: unexpected {token}")
        take()
        if peek() is not None and peek().upper() == "WITH":
            take()
            if peek() is None:
                raise ThirdPartyError(f"{expression!r}: WITH without an exception")
            return ("id", f"{token} WITH {take()}")
        return ("id", token)

    node = parse_or()
    if position != len(tokens):
        raise ThirdPartyError(f"{expression!r}: unexpected {tokens[position]}")
    return node


def base_id(identifier: str) -> str:
    """The licence an id names, as a text identifier would: no WITH exception, no +, -only, -or-later."""
    base = identifier.split(" WITH ")[0].rstrip("+")
    return re.sub(r"-(only|or-later)$", "", base)


def expression_ids(expression: str) -> list[str]:
    found: list[str] = []

    def walk(node):
        if node[0] == "id":
            if base_id(node[1]) not in found:
                found.append(base_id(node[1]))
        else:
            for child in node[1]:
                walk(child)
    walk(parse_expression(expression))
    return found


def satisfied(node, have: set[str], loose: bool) -> bool:
    """Whether the texts *have* (identified ids) cover the expression. AND: every part. OR: one part. A text
    that is not identified (``loose``) stands for any one licence of an OR or of a lone id, never for an AND part."""
    kind = node[0]
    if kind == "id":
        return base_id(node[1]) in have
    if kind == "and":
        return all(satisfied(child, have, False) for child in node[1])
    return any(satisfied(child, have, False) for child in node[1]) or loose


def covered(expression: str, have: set[str], loose: bool) -> bool:
    node = parse_expression(expression)
    return satisfied(node, have, loose) or (node[0] == "id" and loose)


def missing_ids(expression: str, have: set[str]) -> list[str]:
    """The ids of an AND expression that no text names (for the message)."""
    return [identifier for identifier in expression_ids(expression) if identifier not in have]


def gpl_options(expression: str) -> list[list[str]]:
    """For each OR of the expression that has a GPL, LGPL or AGPL option: the ids (without ``-only`` and ``+``) of all its
    options. ``Apache-2.0 OR GPL-2.0-only`` gives [["Apache-2.0", "GPL-2.0"]]; ``MIT AND Zlib`` gives []."""
    found: list[list[str]] = []

    def walk(node) -> None:
        if node[0] == "id":
            return
        if node[0] == "or":
            options = [base_id(child[1]) if child[0] == "id" else None for child in node[1]]
            if any(option and GPL_FAMILY.match(option) for option in options):
                found.append([option if option else " + ".join(expression_ids_of(child)) for option, child in zip(options, node[1])])
        for child in node[1]:
            walk(child)
    walk(parse_expression(expression))
    return found


def expression_ids_of(node) -> list[str]:
    if node[0] == "id":
        return [base_id(node[1])]
    return [identifier for child in node[1] for identifier in expression_ids_of(child)]


def choice_problems(label: str, expression: str, entries: list[dict], have: set[str]) -> list[str]:
    """An expression with a GPL-family option needs ``chosen`` (or ``option``) on every entry: one of the options of that
    OR, whose text the entries ship."""
    nodes = gpl_options(expression)
    if not nodes:
        return []
    values = {entry.get("chosen") or entry.get("option") for entry in entries}
    if len(values) != 1 or not isinstance(next(iter(values)), str):
        return [f"{label}: {expression!r} has a GPL-family option and the entries name no single chosen licence"]
    chosen = next(iter(values))
    problems = []
    for options in nodes:
        if base_id(chosen) not in options:
            problems.append(f"{label}: the chosen licence {chosen!r} is not an option of {expression!r}")
    if not problems and base_id(chosen) not in have:
        problems.append(f"{label}: ships no text of the chosen licence {chosen}")
    return problems


def c_version_of(name: str, version: str, info: dict, package: dict) -> tuple[str, str]:
    """The C library's own version of a -sys crate (``c_version``) and where it was read (``c_version_from``). aws-lc and
    zstd: the header of the crate archive. oniguruma states no release: the commit of its submodule, pinned in BUNDLED
    per crate version, and only for the crate commit that the pin names. Anything else stops collect."""
    known = BUNDLED.get(name)
    if known is None:
        raise ThirdPartyError(f"{name} {version}: bundles C sources and BUNDLED does not say where their version is stated")
    if "string_macro" in known:
        text = info["headers"][known["header"]].decode("utf-8", "replace")
        macro = known["string_macro"]
        found = re.search(rf'^[ \t]*#[ \t]*define[ \t]+{macro}[ \t]+"([0-9]+\.[0-9]+\.[0-9]+)"', text, re.M)
        if not found:
            raise ThirdPartyError(f"{name} {version}: {known['header']} has no {macro}")
        return found[1], f"{name}-{version}.crate {known['header']} {macro}"
    if "number_macros" in known:
        text = info["headers"][known["header"]].decode("utf-8", "replace")
        parts = []
        for macro in known["number_macros"]:
            found = re.search(rf"^[ \t]*#[ \t]*define[ \t]+{macro}[ \t]+([0-9]+)[ \t]*$", text, re.M)
            if not found:
                raise ThirdPartyError(f"{name} {version}: {known['header']} has no {macro}")
            parts.append(found[1])
        return ".".join(parts), f"{name}-{version}.crate {known['header']} {', '.join(known['number_macros'])}"
    pin = known.get("pins", {}).get(version)
    if pin is None:
        raise ThirdPartyError(f"{name} {version}: no submodule commit of its C library is pinned in BUNDLED for this version")
    commit = ((info["vcs"] or {}).get("git") or {}).get("sha1")
    if commit != pin["crate_commit"] or package.get("repository") not in known["crate_repositories"]:
        raise ThirdPartyError(f"{name} {version}: the crate's commit {commit!r} and repository {package.get('repository')!r} are not "
                              f"{pin['crate_commit']} in {' or '.join(known['crate_repositories'])}, which the pinned submodule commit belongs to")
    return pin["c_version"], (f"the rust-onig repository {known['repository']} (Cargo.toml: {package.get('repository')}, the same repository under its old or new owner), the crate's "
                              f"VCS commit {commit} (.cargo_vcs_info.json), submodule {known['submodule']}; the crate states no release")


def c_version_problems(name: str, version: str, texts: list[dict]) -> list[str]:
    problems = []
    for entry in texts:
        label = f"{name} {version}: {entry.get('path')}"
        value, source = entry.get("c_version"), entry.get("c_version_from")
        if not isinstance(value, str) or not value or not isinstance(source, str) or not source:
            problems.append(f"{label}: c_version and c_version_from are both required")
            continue
        known = BUNDLED.get(name, {})
        if "pins" in known:
            pin = known["pins"].get(version)
            if pin is None or value != pin["c_version"]:
                problems.append(f"{label}: c_version {value!r} is not the pinned submodule commit {(pin or {}).get('c_version')!r} "
                                f"(a release number such as the header's is not used: the crates state none)")
        elif not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
            problems.append(f"{label}: c_version {value!r} is not a release number")
        elif name == "zstd-sys" and not version.endswith(f"+zstd.{value}"):
            problems.append(f"{label}: c_version {value!r} is not the +zstd.<version> of the crate version")
    return problems


def commit_problems(label: str, value: object) -> list[str]:
    """Every ``commit`` and ``pin`` anywhere in an entry holds a full 40-character commit (or is absent), and a
    ``c_version`` of the form ``commit <sha>`` too."""
    problems: list[str] = []

    def walk(item: object, path: str) -> None:
        if isinstance(item, dict):
            for key, inner in item.items():
                if key == "pin" and item.get("pin_kind") == "tarball":
                    continue  # the archive's sha256; pin_problems checks it
                if key in ("commit", "pin", "sha1") and isinstance(inner, str) and not COMMIT.fullmatch(inner):
                    problems.append(f"{label}: {path}{key} is {inner!r}, not a full 40-character commit")
                if key == "c_version" and isinstance(inner, str) and inner.startswith("commit ") and not COMMIT.fullmatch(inner[7:]):
                    problems.append(f"{label}: {path}{key} is {inner!r}, not a full 40-character commit")
                walk(inner, f"{path}{key}.")
        elif isinstance(item, list):
            for number, inner in enumerate(item):
                walk(inner, f"{path}{number}.")
    walk(value, "")
    return problems


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


#: id -> (phrases that must all appear, phrases that must not), over text squashed to lower case and single spaces.
FINGERPRINTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Apache-2.0": (("apache license version 2 0", "terms and conditions for use reproduction and distribution"), ()),
    "MIT": (("permission is hereby granted free of charge to any person obtaining a copy of this software and "
             "associated documentation files", "the above copyright notice and this permission notice"), ()),
    "MIT-0": (("permission is hereby granted free of charge to any person obtaining a copy of this software and "
               "associated documentation files",), ("the above copyright notice and this permission notice",)),
    "ISC": ((r"permission to use copy modify (and or |and )?distribute this software for any purpose with or without "
             "fee",), ()),
    "BSD-3-Clause": (("redistribution and use in source and binary forms", "neither the name"), ()),
    "BSD-2-Clause": (("redistribution and use in source and binary forms",), ("neither the name",)),
    "Unlicense": (("this is free and unencumbered software released into the public domain",), ()),
    "Zlib": (("this software is provided as is without any express or implied warranty",
              "altered source versions must be plainly marked"), ()),
    "MPL-2.0": (("mozilla public license version 2 0",), ()),
    "BSL-1.0": (("boost software license version 1 0",), ()),
    "CC0-1.0": (("cc0 1 0 universal",), ()),
    "Unicode-3.0": (("unicode license v3",), ()),
    "Unicode-DFS-2016": (("unicode inc license agreement data files and software",), ()),
    "CDLA-Permissive-2.0": (("community data license agreement permissive version 2 0",), ()),
    "OpenSSL": (("openssl license", "original ssleay license"), ()),
    "IJG": (("independent jpeg group",), ()),
    "LGPL-2.0": (("gnu library general public license version 2 june 1991",), ()),
    "bzip2-1.0.6": (("this program bzip2 the associated library libbzip2", "the origin of this software must not be misrepresented"), ()),
    "libpng-2.0": (("png reference library license version 2",), ()),
    "TCL": (("the authors hereby grant permission to use copy modify distribute and license this software and its documentation for any purpose",), ()),
    "MIT-open-group": (("shall not be used in advertising or otherwise to promote the sale", "the open group"), ()),
    "GPL-2.0": (("gnu general public license version 2 june 1991",), ()),
    "GPL-3.0": (("gnu general public license version 3 29 june 2007",), ()),
    "LGPL-2.1": (("gnu lesser general public license version 2 1 february 1999",), ()),
    "LGPL-3.0": (("gnu lesser general public license version 3 29 june 2007",), ()),
}


def identify(text: bytes) -> list[str]:
    """The licences a text is a copy of, by its words (a file with several texts names several)."""
    squashed = _squash(text.decode("utf-8", "replace"))
    found = []
    for identifier, (needed, forbidden) in FINGERPRINTS.items():
        if all(re.search(phrase, squashed) for phrase in needed) and not any(re.search(p, squashed) for p in forbidden):
            found.append(identifier)
    return found


# -- the index ------------------------------------------------------------------------------------------------------

def canonical_paths(entries: list[dict]) -> None:
    """Identical bytes are stored once: every entry with the same sha256 points to the least path of them."""
    least: dict[str, str] = {}
    entries = [entry for entry in entries if entry["kind"] not in KEEP_PATH_KINDS]
    for entry in entries:
        if entry["sha256"] not in least or entry["path"] < least[entry["sha256"]]:
            least[entry["sha256"]] = entry["path"]
    for entry in entries:
        entry["path"] = least[entry["sha256"]]


def sort_entries(entries: list[dict]) -> list[dict]:
    return sorted(entries, key=lambda entry: (entry["path"], entry["component"], entry["version"], entry["kind"],
                                              entry["source"].get("member", "")))


def render_index(entries: list[dict]) -> bytes:
    return (json.dumps(sort_entries(entries), indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def read_index(folder: Path) -> list[dict]:
    path = folder / INDEX
    if not path.is_file():
        raise ThirdPartyError(f"{folder.name}: has no {INDEX}")
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ThirdPartyError(f"{INDEX}: {error}") from error
    if not isinstance(entries, list):
        raise ThirdPartyError(f"{INDEX}: must be a JSON array")
    return entries


def check(folder: Path) -> list[str]:
    """Why *folder* is not what its index says (empty: it is). Every file exists with its sha256; no file is there that
    no entry names; the array is sorted by path. Files of equal bytes are stored once, at the first path in sort
    order, so an entry's ``path`` may be shared by several entries; each entry's ``source`` stays its own."""
    try:
        entries = read_index(folder)
    except ThirdPartyError as error:
        return [str(error)]
    problems: list[str] = []
    named: dict[str, str] = {}
    last = ""
    for number, entry in enumerate(entries):
        where = f"{INDEX}[{number}]"
        if not isinstance(entry, dict):
            problems.append(f"{where}: must be an object")
            continue
        bad = [key for key, kind in REQUIRED_KEYS.items() if not isinstance(entry.get(key), kind)]
        if bad:
            problems.append(f"{where}: {', '.join(bad)} missing or of the wrong type")
            continue
        path = entry["path"]
        parts = path.split("/")
        if path.startswith("/") or ".." in parts or "" in parts or path == INDEX:
            problems.append(f"{where}: unsafe path {path!r}")
            continue
        if entry["kind"] not in KINDS:
            problems.append(f"{where}: unknown kind {entry['kind']!r}")
        if not SHA256.fullmatch(entry["sha256"]):
            problems.append(f"{where}: sha256 of {path} is not 64 lowercase hexadecimal characters")
            continue
        if path < last:
            problems.append(f"{where}: {path} is not in path order")
        last = path
        if named.setdefault(path, entry["sha256"]) != entry["sha256"]:
            problems.append(f"{path}: two entries name different sha256 values")
    for path, digest in sorted(named.items()):
        target = folder / path
        if not target.resolve().is_relative_to(folder.resolve()):
            problems.append(f"{path}: lies outside {folder.name}")
        elif target.is_symlink() or not target.is_file():
            problems.append(f"{path}: named in {INDEX} but is not a file in {folder.name}")
        elif sha256_bytes(target.read_bytes()) != digest:
            problems.append(f"{path}: sha256 differs from {INDEX}")
    for target in sorted(folder.rglob("*")):
        relative = target.relative_to(folder).as_posix()
        if target.is_symlink():
            problems.append(f"{relative}: a symbolic link")
        elif target.is_file() and relative != INDEX and relative not in named:
            problems.append(f"{relative}: in {folder.name} but not named in {INDEX}")
    return problems


def _runtime_site(runtime: Path) -> str:
    sites = sorted(runtime.glob("venv/lib/python*/site-packages"))
    if len(sites) != 1:
        raise ThirdPartyError(f"{runtime.name}: expected one venv/lib/python*/site-packages folder")
    return sites[0].relative_to(runtime).as_posix()


def tree_crates(runtime: Path, rust_crates: Path | None = None) -> dict[tuple[str, str], dict]:
    """(name, version) -> {"files": [...], "origin": "registry"|"git"|"path", "ref": ...} for each crate version of the
    runtime tree that is not a path crate. A crate with a registry source anywhere counts as registry."""
    found: dict[tuple[str, str], dict] = {}
    for (file, name, version), sources in supply_chain.collect_crate_sources(runtime, rust_crates).items():
        origins = {source["origin"] for source in sources}
        if origins == {"path"}:
            continue
        entry = found.setdefault((name, version), {"files": set(), "origin": "registry", "ref": None})
        entry["files"].add(file)
        if "registry" not in origins:
            entry["origin"] = "git"
            entry["ref"] = next(source["ref"] for source in sources if source["origin"] == "git")
    for entry in found.values():
        entry["files"] = sorted(entry["files"])
    return found



# -- proofs: is a crate built for aarch64-apple-darwin --------------------------------------------------------------

def tree_lists(text: str, name: str, version: str) -> bool:
    """Whether a ``cargo tree --prefix none --format {p}`` output lists the crate version."""
    return re.search(rf"^{re.escape(name)} v{re.escape(version)}( |$)", text, re.M) is not None


def module_of(file: str) -> str:
    """The Python package a runtime file belongs to (the first folder below site-packages)."""
    if "site-packages/" not in file:
        raise ThirdPartyError(f"{file}: not below a site-packages folder")
    return file.split("site-packages/", 1)[1].split("/", 1)[0]


_TREE_LINE = re.compile(r"((?:\u2502   |    )*)(?:(?:\u251c|\u2514)\u2500\u2500 )?(.*)")
_MARKER = re.compile(r"\[(build|dev)-dependencies\]")


def why_paths(text: str, name: str, version: str, cwd: str) -> "set[frozenset[str]] | None":
    """What an inverted ``cargo tree -i name@version`` file shows about the paths from the module's own crate (the
    node ``<some name> v<version> (<cwd>)``) to the crate: the set of {the kinds of dependency edge a path passes}
    (``build``, ``dev``; an edge of the normal kind adds nothing). The empty set: no path reaches the module's crate.
    None: the file does not start with the crate (it shows nothing to reason from).

    ``cargo tree -i X`` always prints X on its first line, so that line proves nothing; what counts is a path from X
    to a root, and the ``[build-dependencies]`` / ``[dev-dependencies]`` line above the group of dependents an edge
    belongs to. A node marked ``(*)`` repeats a node printed in full elsewhere, so its dependents are taken from there."""
    lines = text.splitlines()
    if not lines or not re.fullmatch(rf"{re.escape(name)} v{re.escape(version)}( .*)?", lines[0]):
        return None
    graph: dict[str, set[tuple[str, "str | None"]]] = {}
    stack: dict[int, str] = {}
    kinds: dict[int, "str | None"] = {}
    for line in lines:
        match = _TREE_LINE.fullmatch(line)
        if match is None:
            continue
        prefix, rest = match.groups()
        marker = _MARKER.fullmatch(rest)
        connector = line[len(prefix):] != rest
        depth = len(prefix) // 4 + 1 if (connector or marker) else 0
        if marker:
            kinds[depth] = marker[1]
            continue
        key = rest[:-4] if rest.endswith(" (*)") else rest
        for level in [level for level in kinds if level > depth]:
            del kinds[level]
        stack[depth] = key
        graph.setdefault(key, set())
        if depth > 0 and depth - 1 in stack:
            graph[stack[depth - 1]].add((key, kinds.get(depth)))
    suffix = f"({cwd})"
    bound = {key for key in graph if re.fullmatch(rf"\S+ v\S+ {re.escape(suffix)}", key)}
    paths: dict[str, set[frozenset[str]]] = {key: ({frozenset()} if key in bound else set()) for key in graph}
    changed = True
    while changed:  # dependents are children: a path ends at the module's crate; kinds are those of the edges on the way
        changed = False
        for parent, edges in graph.items():
            for child, kind in edges:
                for known in list(paths[child]):
                    grown = known | {kind} if kind else known
                    if grown not in paths[parent]:
                        paths[parent].add(grown)
                        changed = True
    return paths[lines[0]]


def proof_reason(listed: bool, control: bool, all_features: bool, why_text: "str | None", name: str, version: str,
                 cwd: str) -> "str | None":
    """Why a crate is in a module's lock but not in its aarch64 tree (None: it is listed, or not explained).
    target: in tree-all; feature: only in tree-all-features; else from the why-file: every path from the module's
    crate passes a build-dependency edge, or a dev-dependency edge, or no path reaches the module's crate."""
    if listed:
        return None
    if control:
        return "target"
    if all_features:
        return "feature"
    paths = why_paths(why_text, name, version, cwd) if why_text is not None else None
    if paths is None:
        return None
    if not paths:
        return "other workspace member"
    if all("build" in path for path in paths):
        return "build-dependency only"
    if all("dev" in path for path in paths):
        return "dev-dependency only"
    return None


def graph_reach(text: str) -> tuple[dict[tuple[str, str], str], list[str]]:
    """The crates that a ``cargo tree --format {p}`` output (default indentation, ``-e normal``) reaches from its first line
    without passing a proc-macro crate: {(name, version): label}, and the ``name version`` of the other crates of the file
    (proc-macro crates and the crates only they need: they run in the compiler and are not linked in), sorted."""
    lines = text.splitlines()
    graph: dict[str, set[str]] = {}
    stack: dict[int, str] = {}
    root = None
    for line in lines:
        match = _TREE_LINE.fullmatch(line)
        if match is None or not line.strip():
            continue
        prefix, rest = match.groups()
        depth = len(prefix) // 4 + 1 if line[len(prefix):] != rest else 0
        key = rest[:-4] if rest.endswith(" (*)") else rest
        root = root or key
        stack[depth] = key
        graph.setdefault(key, set())
        if depth > 0 and depth - 1 in stack:
            graph[stack[depth - 1]].add(key)
    if root is None:
        raise ThirdPartyError("the graph file is empty")
    reached: set[str] = set()
    todo = [root]
    while todo:
        node = todo.pop()
        for child in sorted(graph.get(node, ())):
            if child not in reached and "(proc-macro)" not in child:
                reached.add(child)
                todo.append(child)

    def pair(label: str) -> tuple[str, str]:
        found = re.match(r"(\S+) v(\S+)", label)
        if not found:
            raise ThirdPartyError(f"{label!r}: not a crate line of cargo tree")
        return found[1], found[2]
    reach = {pair(label): label for label in reached}
    others = sorted(" ".join(pair(label)) for label in graph if label != root and label not in reached
                    and pair(label) not in reach)
    return reach, others


def listed_modules(document: dict, crates: dict[tuple[str, str], dict]) -> dict[str, dict]:
    """Per module of the proofs with ``lists_all_crates``: its ``dist``, ``files`` (the runtime files of the module that
    name a crate), ``seen`` (the crate versions its binary names), ``added`` (the other crates its aarch64 tree reaches
    that are linked in) and ``proc_macro_only``. A crate the binary names that the tree does not list, a Cargo.lock that is
    not the file the record hashes, or a seen version that the lock lacks stops with a ThirdPartyError."""
    found: dict[str, dict] = {}
    for key, module in sorted(document["modules"].items()):
        if not module.get("lists_all_crates"):
            continue
        dist = module["dist"]
        lock = module["cargo_lock"]
        data = module["data"]
        if not isinstance(lock.get("made_by"), str) or lock.get("file") != "Cargo.lock" or "Cargo.lock" not in data \
                or sha256_bytes(data["Cargo.lock"]) != lock.get("sha256") or lock.get("used_sha256") != lock.get("sha256"):
            raise ThirdPartyError(f"{key}: the record must say how Cargo.lock was made and its sha256 must be that of the file")
        if GRAPH_FILE not in data:
            raise ThirdPartyError(f"{key}: has no {GRAPH_FILE}")
        features = module["features"]
        if module["commands"].get(GRAPH_FILE) != proof_graph_command(features):
            raise ThirdPartyError(f"{key}: the command of {GRAPH_FILE} is {module['commands'].get(GRAPH_FILE)!r}, not {proof_graph_command(features)!r}")
        files = sorted({file for where in crates.values() for file in where["files"] if module_of(file) == dist})
        seen = {pair for pair, where in crates.items() if any(module_of(file) == dist for file in where["files"])}
        reach, others = graph_reach(data[GRAPH_FILE].decode("utf-8"))
        lost = sorted(seen - set(reach))
        if lost:
            raise ThirdPartyError(f"{key}: the binary names {lost}, which the aarch64 cargo tree of the module does not list")
        packages = tomllib.loads(data["Cargo.lock"].decode("utf-8"))["package"]
        versions: dict[str, set[str]] = {}
        for package in packages:
            versions.setdefault(package["name"], set()).add(package["version"])
        for name, version in sorted(seen):
            if version not in versions.get(name, ()):
                raise ThirdPartyError(f"{key}: the binary names {name} {version}, the Cargo.lock has {sorted(versions.get(name, ()))}")
        if module.get("proc_macro_only") != others:
            raise ThirdPartyError(f"{key}: proc_macro_only is {module.get('proc_macro_only')!r}, the graph file says {others!r}")
        found[key] = {"dist": dist, "files": files, "seen": seen, "added": set(reach) - seen, "proc_macro_only": others}
    return found


def add_listed_crates(document: dict, crates: dict[tuple[str, str], dict]) -> dict[tuple[str, str], str]:
    """Add the crates that the aarch64 tree of a ``lists_all_crates`` module reaches and its binary does not name to
    *crates* (their ``files`` are the module's runtime files; a crate of another module gets the files added). Returns
    {(name, version): listed_by} for the crates of those modules."""
    listed: dict[tuple[str, str], str] = {}
    for info in listed_modules(document, crates).values():
        for pair in info["seen"]:
            listed[pair] = LISTED_BINARY
        for pair in info["added"]:
            entry = crates.setdefault(pair, {"files": [], "origin": "registry", "ref": None})
            entry["files"] = sorted(set(entry["files"]) | set(info["files"]))
            listed[pair] = LISTED_TREE
    return listed


def normal_cwd(cwd: object) -> str:
    """``<sdist>/.`` and ``<sdist>`` are the same place."""
    return re.sub(r"(/\.)+$", "", cwd) if isinstance(cwd, str) else ""


def proof_commands(features: list, name: str, version: str) -> dict[str, str]:
    """The exact command of each proof file (rule A4 of the E5c brief). cargo tree prints the crate itself, the
    features of the module are those of its build."""
    flags = f" --features {','.join(features)}" if features else ""
    tail = " --prefix none --format {p}"
    return {"aarch64": f"cargo tree --locked --offline --target aarch64-apple-darwin -e normal{flags}{tail}",
            "control": f"cargo tree --locked --offline --target all -e normal{flags}{tail}",
            "all_features": f"cargo tree --locked --offline --target all -e normal --all-features{tail}",
            "why": f"cargo tree --locked --offline --workspace --all-features --target all -e all -i {name}@{version}"}


def proof_graph_command(features: list) -> str:
    flags = f" --features {','.join(features)}" if features else ""
    return f"cargo tree --locked --offline --target aarch64-apple-darwin -e normal{flags} --format {{p}}"


def load_proofs(proofs: Path) -> dict:
    """proofs.json of a proof folder (made by running cargo fetch and cargo tree on each module's sdist) with every
    file named in it read and hashed: ``modules[key]["data"]`` = {file name: bytes}."""
    try:
        raw = (proofs / PROOFS_JSON).read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as error:
        raise ThirdPartyError(f"{proofs}/{PROOFS_JSON}: {error}") from error
    if not isinstance(document, dict) or not isinstance(document.get("modules"), dict):
        raise ThirdPartyError(f"{proofs}/{PROOFS_JSON}: no modules")
    document["raw"] = raw
    for key, module in document["modules"].items():
        safe_relative(key, "proof module")
        module["data"] = {}
        for name in module["files"]:
            safe_relative(name, f"{key}: proof file")
            module["data"][name] = inside(proofs, proofs / key / name, name).read_bytes()
    return document


def build_proofs(document: dict, crates: dict[tuple[str, str], dict]) -> dict[tuple[str, str], dict]:
    """(name, version) -> {"built", "built_proof": [item per module]} for each crate of the proof list that the tree
    has. Stops (ThirdPartyError) when a module's Cargo.lock does not have the version of the index, or a why-file does
    not name a crate that is not built."""
    by_dist = {module["dist"]: key for key, module in document["modules"].items()}
    wanted = {tuple(pair) for pair in document["crates"]}
    result: dict[tuple[str, str], dict] = {}
    for (name, version), where in sorted(crates.items()):
        if (name, version) not in wanted:
            continue
        items = []
        for dist in sorted({module_of(file) for file in where["files"]}):
            if dist not in by_dist:
                raise ThirdPartyError(f"{name} {version}: listed by {dist}, which has no proof module")
            key = by_dist[dist]
            module = document["modules"][key]
            if version not in module["lock_versions"].get(name, []):
                raise ThirdPartyError(f"{name} {version}: {key}'s Cargo.lock has {module['lock_versions'].get(name)}, "
                                      f"not the version of the index")
            data = module["data"]
            texts = {role: data[file].decode("utf-8") for role, file in TREE_FILES.items()}
            listed = tree_lists(texts["aarch64"], name, version)
            control = tree_lists(texts["control"], name, version)
            all_features = tree_lists(texts["all_features"], name, version)
            why = module["why"].get(f"{name} {version}")
            why_text = data[why["file"]].decode("utf-8") if why else None
            reason = proof_reason(listed, control, all_features, why_text, name, version, normal_cwd(module["cwd"]))
            files = {role: {"path": f"proofs/{key}/{file}", "sha256": sha256_bytes(data[file])} for role, file in TREE_FILES.items()}
            if why:
                files["why"] = {"path": f"proofs/{key}/{why['file']}", "sha256": sha256_bytes(data[why["file"]])}
            if module["cargo_lock"].get("pruned"):
                files["lock_pruned"] = {"path": f"proofs/{key}/{module['cargo_lock']['pruned']['file']}",
                                        "sha256": sha256_bytes(data[module["cargo_lock"]["pruned"]["file"]])}
            item = {"module": key, "dist": dist, "version": module["version"], "sdist": module["sdist"],
                    "cargo_lock": module["cargo_lock"], "lock_version": version, "features": module["features"],
                    "no_default_features": module["no_default_features"], "features_from": module["features_from"],
                    "cargo_version": module["cargo_version"], "cargo_config": module["cargo_config"], "cwd": module["cwd"],
                    "command": module["commands"][TREE_FILES["aarch64"]], "control_command": module["commands"][TREE_FILES["control"]],
                    "all_features_command": module["commands"][TREE_FILES["all_features"]],
                    "why_command": why["command"] if why else None, "files": files,
                    "listed": listed, "control_listed": control, "all_features_listed": all_features,
                    "reason": reason, "path_note": module["path_note"]}
            if reason == "feature":
                names = module.get("feature_names", {}).get(f"{name} {version}")
                if not isinstance(names, str):
                    raise ThirdPartyError(f"{name} {version}: {key}: a reason of 'feature' needs the feature's name")
                item["feature"] = names
            if not listed and reason is None:
                item["note"] = UNEXPLAINED
            items.append(item)
        result[(name, version)] = {"built": any(item["listed"] for item in items), "built_proof": items}
    for (name, version), proof in result.items():
        if not proof["built"]:
            for item in proof["built_proof"]:
                if item["reason"] is None:
                    raise ThirdPartyError(f"{name} {version}: not built, and the why-file of {item['module']} does not name it: "
                                          f"the lock entry is unexplained")
    return result


def proof_entries(document: dict) -> list[tuple[dict, bytes]]:
    """One index entry per proof file."""
    out = []
    for key, module in sorted(document["modules"].items()):
        for name, data in sorted(module["data"].items()):
            command = module["commands"].get(name) or next((w["command"] for w in module["why"].values() if w["file"] == name), None)
            if name == "Cargo.lock":
                command = module["cargo_lock"].get("made_by")
            entry = {"path": f"proofs/{key}/{name}", "component": module["dist"], "version": module["version"], "kind": "proof",
                     "licence": "none: output of cargo", "sha256": sha256_bytes(data), "inside": [],
                     "source": {"kind": "cargo-output", "module": key, "sdist_sha256": module["sdist"]["sha256"],
                                "cargo_version": module["cargo_version"], "command": command},
                     "text_of": []}
            out.append((entry, data))
    record = {"path": f"proofs/{PROOFS_JSON}", "component": "crate_proofs", "version": "1", "kind": "proof",
              "licence": "none: the record of the cargo runs", "sha256": sha256_bytes(document["raw"]), "inside": [],
              "source": {"kind": "proofs-record", "runner": "runtime-image/mac/crate_proofs.py"}, "text_of": []}
    out.append((record, document["raw"]))
    return out


# -- the Rust standard library per toolchain (step E5f) -----------------------------------------------------------------------
RUST_STD = "rust-std.json"
RUST_TEXT_FILES = {"COPYRIGHT": "MIT OR Apache-2.0", "LICENSE-MIT": "MIT", "LICENSE-APACHE": "Apache-2.0"}
RUST_REPOSITORY = "https://github.com/rust-lang/rust"
STD_TARGET = "aarch64-apple-darwin"
STD_REASON = "all features of std, limited to the crates whose rlib ships in the rust-std component"
STD_TREE_COMMAND = (f"cargo tree --locked --offline -p std --target {STD_TARGET} -e normal --all-features --prefix none --format {{p}}")
STD_FETCH_COMMAND = "cargo fetch --locked"
LLVM_REASON = "LLVM exception: no notice duty for object form"
#: compiler_builtins' licence is ``MIT AND Apache-2.0 WITH LLVM-exception AND (MIT OR Apache-2.0)``. The exception covers only the
#: compiler-rt part, which has no text in the folder; the MIT and (MIT OR Apache-2.0) parts ship their texts. The reason sits in
#: ``llvm_exception_part`` of the three Rust text entries and never in ``no_text_reason`` of a text that ships.
LLVM_EXCEPTION_PART = {"part": "compiler-rt", "licence": "Apache-2.0 WITH LLVM-exception", "no_text_reason": LLVM_REASON}
LLVM_WHOLE = "Apache-2.0 WITH LLVM-exception"


def llvm_fields(crate: str, licence: str) -> dict:
    """The LLVM-exception fields of a Rust text entry: a crate whose whole licence is the exception needs no text of it; in a
    longer expression only the part under the exception does, and only compiler_builtins' part is known (compiler-rt)."""
    if "WITH LLVM-exception" not in licence:
        return {}
    if licence.strip() == LLVM_WHOLE:
        return {"no_text_reason": LLVM_REASON, "llvm_exception_part": LLVM_WHOLE}
    if crate != COMPILER_BUILTINS:
        raise ThirdPartyError(f"{crate}: {licence!r} has an LLVM exception on one part; which part has no text is not known")
    return {"llvm_exception_part": dict(LLVM_EXCEPTION_PART)}
#: compiler_builtins also has the texts of its own repository (library/compiler-builtins/), read from each toolchain's rust-src tarball.
COMPILER_BUILTINS = "compiler_builtins"
COMPILER_BUILTINS_TEXTS = ("library/compiler-builtins/LICENSE.txt", "library/compiler-builtins/libm/LICENSE.txt")
LINK_CAVEAT = "may be linked; not provable in stripped modules"
RUST_SRC_MEMBER = "rust-src-{version}/rust-src/lib/rustlib/src/rust/{relative}"
RUST_DEPS = re.compile(rb"/rust/deps/([A-Za-z0-9_.+-]+)")
STD_RLIB = re.compile(r"/lib/rustlib/aarch64-apple-darwin/lib/lib([A-Za-z0-9_]+)-[0-9a-f]{16}\.rlib$")


def _version_key(version: str) -> tuple:
    return tuple(int(part) for part in version.split("."))


def load_rust_std(proofs: Path) -> "dict | None":
    """``rust-std.json`` of a proof folder with each version's files read (``versions[v]["data"]``); None when absent."""
    path = proofs / RUST_STD
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
        document["raw"] = raw
        for version, item in document["versions"].items():
            safe_relative(version, "rust-std version")
            item["data"] = {name: inside(proofs, proofs / f"rust-std-{version}" / safe_relative(name, f"rust-std {version}: file"),
                                         name).read_bytes() for name in item["files"]}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ThirdPartyError(f"proofs/{RUST_STD}: {error}") from error
    return document


def _std_lines(data: bytes) -> list[str]:
    return [line for line in data.decode("utf-8").splitlines() if line and not line.startswith("#")]


def rust_std_problems(document: dict) -> list[str]:
    """Whether the std proofs hold together: the recorded commands and environment, a cargo of the toolchain's own version, the rlib
    list read from the tarball whose sha256 is the signed manifest's, candidates and kept crates as the files say, and ``kept`` = the
    candidates whose rlib is in the list."""
    problems: list[str] = []
    if document.get("target") != STD_TARGET or document.get("reason") != STD_REASON:
        problems.append(f"{RUST_STD}: target or reason is not the expected one")
    commands = document.get("commands") or {}
    if commands.get("tree") != STD_TREE_COMMAND or commands.get("fetch") != STD_FETCH_COMMAND:
        problems.append(f"{RUST_STD}: the commands are not {STD_FETCH_COMMAND!r} and {STD_TREE_COMMAND!r}")
    versions = document.get("versions")
    if not isinstance(versions, dict) or not versions:
        return problems + [f"{RUST_STD}: no versions"]
    for version, item in sorted(versions.items()):
        label = f"{RUST_STD} {version}"
        if not (isinstance(item.get("commit"), str) and COMMIT.fullmatch(item["commit"])):
            problems.append(f"{label}: commit is not a full 40-character commit")
        env = item.get("environment") or {}
        if env.get("RUSTC_BOOTSTRAP") != "1" or not env.get("why"):
            problems.append(f"{label}: the environment must record RUSTC_BOOTSTRAP=1 and why")
        cargo = item.get("cargo") or {}
        if not str(cargo.get("version", "")).startswith(f"cargo {version} (") or not SHA256.fullmatch(str(cargo.get("sha256"))) \
                or not str(cargo.get("url", "")).endswith(f"/cargo-{version}-{STD_TARGET}.tar.xz"):
            problems.append(f"{label}: the cargo is not the cargo {version} of the toolchain's own tarball")
        manifest = item.get("manifest") or {}
        if not (SHA256.fullmatch(str(manifest.get("sha256"))) and SHA256.fullmatch(str(manifest.get("asc_sha256")))):
            problems.append(f"{label}: manifest needs sha256 and asc_sha256")
        std = item.get("rust_std") or {}
        if not SHA256.fullmatch(str(std.get("sha256"))) or std.get("sha256") != std.get("xz_hash") \
                or not str(std.get("url", "")).startswith("https://static.rust-lang.org/dist/") \
                or not str(std.get("url", "")).endswith(f"rust-std-{version}-{STD_TARGET}.tar.xz"):
            problems.append(f"{label}: rust_std must name its url and a sha256 equal to the xz_hash of the signed manifest")
        data = item.get("data") or {}
        for name in ("tree.txt", "candidates.txt", "rlibs.txt", "kept.txt"):
            if name not in data:
                problems.append(f"{label}: has no {name}")
        if problems and any(name not in data for name in ("rlibs.txt", "kept.txt", "candidates.txt")):
            continue
        header = data["rlibs.txt"].decode("utf-8").splitlines()
        if f"# sha256 {std.get('sha256')}" not in header[:3]:
            problems.append(f"{label}: rlibs.txt was not read from the tarball with sha256 {std.get('sha256')}")
        if _std_lines(data["rlibs.txt"]) != item.get("rlibs"):
            problems.append(f"{label}: rlibs.txt is not the rlib list of the record")
        names: dict[str, list[str]] = {}
        for member in item.get("rlibs", []):
            found = STD_RLIB.search("/" + member)
            if found is None:
                problems.append(f"{label}: {member} is not an rlib of the target's lib folder")
            else:
                names.setdefault(found[1], []).append(member)
        candidates = item.get("candidates", [])
        if _std_lines(data["candidates.txt"]) != [f"{c['name']} {c['version']} {c['origin']}" for c in candidates]:
            problems.append(f"{label}: candidates.txt is not the candidate list of the record")
        expected = [c for c in candidates if c["name"].replace("-", "_") in names]
        kept = item.get("kept", [])
        if [(k["name"], k["version"], k["origin"]) for k in kept] != [(c["name"], c["version"], c["origin"]) for c in expected]:
            problems.append(f"{label}: kept is not the candidates whose rlib is in the component")
        for k in kept:
            if names.get(k["name"].replace("-", "_")) != [k.get("rlib")]:
                problems.append(f"{label}: the rlib of {k['name']} is not one of the list")
            if k["origin"] == "registry" and not SHA256.fullmatch(str(k.get("cksum"))):
                problems.append(f"{label}: {k['name']} {k['version']} has no cksum of library/Cargo.lock")
            if k["origin"] == "path" and not isinstance(k.get("licence"), str):
                problems.append(f"{label}: {k['name']} has no licence in its Cargo.toml")
            if k["origin"] == "git":
                problems.append(f"{label}: {k['name']} is a git crate")
        if _std_lines(data["kept.txt"]) != [f"{k['name']} {k['version']} {k['origin']} {k['rlib']}" for k in kept]:
            problems.append(f"{label}: kept.txt is not the kept list of the record")
        if len({(k["name"]) for k in kept}) != len(kept):
            problems.append(f"{label}: a crate is kept in two versions")
    return problems


def rust_commits_of_tree(runtime: Path) -> dict[str, list[str]]:
    """{rustc commit: [files]} for every Mach-O of the tree with a /rustc/<commit>/library/ string."""
    found: dict[str, list[str]] = {}
    for file, commit in supply_chain.collect_rust_commits(runtime):
        found.setdefault(commit, []).append(file)
    return found


def std_toolchains(document: dict, runtime: Path) -> list[tuple[str, str, list[str]]]:
    """(version, commit, files) of each toolchain of the tree, by version. A commit with no std proof stops with the modules."""
    by_commit = {item["commit"]: version for version, item in document["versions"].items()}
    found = rust_commits_of_tree(runtime)
    lost = sorted((commit, files) for commit, files in found.items() if commit not in by_commit)
    if lost:
        raise ThirdPartyError("no std proof for the toolchain of " + "; ".join(f"{commit} ({', '.join(files)})" for commit, files in lost))
    return sorted(((by_commit[commit], commit, sorted(files)) for commit, files in found.items()), key=lambda item: _version_key(item[0]))


def std_listed_by(versions: list[str]) -> str:
    return f"in the target's rust-std component (rust-std {', '.join(sorted(versions, key=_version_key))}, {STD_TARGET})"


def add_std_crates(document: dict, runtime: Path, crates: dict[tuple[str, str], dict], listed: dict[tuple[str, str], str]) -> tuple[dict, dict]:
    """Add the kept registry crates of each toolchain of the tree to *crates* (their ``files`` are the modules of those toolchains)
    and to *listed* (``listed_by``). Returns ({(name, version): info} for the registry crates, {(name, version, licence): info}
    for the path crates); info has ``toolchains`` ([{version, commit, rust_std_component}]), ``files`` and, for registry crates, ``cksum``."""
    registry: dict = {}
    paths: dict = {}
    for version, commit, files in std_toolchains(document, runtime):
        item = document["versions"][version]
        component = {"url": item["rust_std"]["url"], "sha256": item["rust_std"]["sha256"]}
        for kept in item["kept"]:
            if kept["origin"] == "registry":
                info = registry.setdefault((kept["name"], kept["version"]), {"toolchains": [], "files": set(), "cksum": kept["cksum"]})
                if info["cksum"] != kept["cksum"]:
                    raise ThirdPartyError(f"{kept['name']} {kept['version']}: two cksum values in the std proofs")
            else:
                info = paths.setdefault((kept["name"], kept["version"], kept["licence"]), {"toolchains": [], "files": set()})
            info["toolchains"].append({"version": version, "commit": commit, "rust_std_component": component})
            info["files"] |= set(files)
    for pair, info in registry.items():
        there = crates.setdefault(pair, {"files": [], "origin": "registry", "ref": None})
        there["files"] = sorted(set(there["files"]) | info["files"])
        text = std_listed_by([t["version"] for t in info["toolchains"]])
        listed[pair] = f"{listed[pair]}; {text}" if pair in listed else text
    return registry, paths


def rust_deps_problems(runtime: Path, document: dict) -> list[str]:
    """Every ``/rust/deps/<crate>-<version>`` string in a module's bytes is a kept registry crate of that module's toolchain, same
    version."""
    problems: list[str] = []
    by_commit = {item["commit"]: version for version, item in document["versions"].items()}
    for path, relative in supply_chain._mach_o_files(runtime):
        data = path.read_bytes()
        commits = {match[1].decode("ascii") for match in supply_chain.RUSTC_PATH.finditer(data)}
        seen = {m[1].decode("ascii") for m in RUST_DEPS.finditer(data)}
        for text in sorted(seen):
            directory = supply_chain._CRATE_DIRECTORY.fullmatch(text)
            if directory is None:
                problems.append(f"{relative}: /rust/deps/{text} is not a crate directory")
                continue
            for commit in sorted(commits):
                version = by_commit.get(commit)
                kept = document["versions"][version]["kept"] if version else []
                if not any(k["origin"] == "registry" and (k["name"], k["version"]) == (directory[1], directory[2]) for k in kept):
                    problems.append(f"{relative}: /rust/deps/{text} is not a kept crate of the toolchain {version or commit}")
            if not commits:
                problems.append(f"{relative}: /rust/deps/{text} and no /rustc/<commit>/library/ string: no toolchain")
    return problems


def std_proof_entries(document: dict) -> list[tuple[dict, bytes]]:
    out = []
    for version, item in sorted(document["versions"].items(), key=lambda pair: _version_key(pair[0])):
        for name, data in sorted(item["data"].items()):
            out.append(({"path": f"proofs/rust-std-{version}/{name}", "component": "rust-std", "version": version, "kind": "proof",
                         "licence": "none: output of cargo", "sha256": sha256_bytes(data), "inside": [],
                         "source": {"kind": "cargo-output", "module": f"rust-std-{version}", "rust_src_sha256": item["rust_src"]["sha256"],
                                    "cargo_version": item["cargo"]["version"],
                                    "command": STD_TREE_COMMAND if name != "rlibs.txt" else f"tar tf the rust-std component (sha256 {item['rust_std']['sha256']})"},
                         "text_of": []}, data))
    out.append(({"path": f"proofs/{RUST_STD}", "component": "crate_proofs", "version": "rust-std", "kind": "proof",
                 "licence": "none: the record of the cargo runs", "sha256": sha256_bytes(document["raw"]), "inside": [],
                 "source": {"kind": "proofs-record", "runner": "runtime-image/mac/crate_proofs.py rust-std"}, "text_of": []}, document["raw"]))
    return out


def _collect_rust_texts(fetch: Fetch, document: dict, runtime: Path, paths: dict, add) -> None:
    """Rust's own texts at each commit (one file per distinct sha256, its entry names every commit and version) and the entries
    of the kept path crates (core, alloc, std, ...) that point to them."""
    texts: dict[tuple[str, str], dict] = {}
    by_version: dict[str, dict[str, str]] = {}
    for version, commit, files in std_toolchains(document, runtime):
        for name, licence in RUST_TEXT_FILES.items():
            url = f"https://raw.githubusercontent.com/rust-lang/rust/{commit}/{name}"
            data = fetch(url)
            if data is None:
                raise ThirdPartyError(f"{url}: is not there")
            if name != "COPYRIGHT" and base_id(licence) not in identify(data):
                raise ThirdPartyError(f"{url}: the words of the text are {identify(data)}, not {licence}")
            digest = sha256_bytes(data)
            item = texts.setdefault((name, digest), {"data": data, "licence": licence, "toolchains": [], "files": set(), "urls": []})
            item["toolchains"].append({"version": version, "commit": commit})
            item["files"] |= set(files)
            item["urls"].append(url)
            by_version.setdefault(version, {})[name] = digest
    for (name, digest), item in sorted(texts.items()):
        source = {"kind": "repository", "repository": RUST_REPOSITORY, "urls": item["urls"]}
        add(_entry(f"rust/{name}.{digest[:12]}", "rust", ", ".join(t["version"] for t in item["toolchains"]), "rust-text", item["licence"],
                   item["data"], sorted(item["files"]), source, file=name, toolchains=item["toolchains"]), item["data"])
    for (crate, crate_version, licence), info in sorted(paths.items()):
        for (name, digest), item in sorted(texts.items()):
            have = [t for t in info["toolchains"] if by_version[t["version"]][name] == digest]
            if not have:
                continue
            extra = llvm_fields(crate, licence)
            files = sorted({f for t in have for v, c, fs in std_toolchains(document, runtime) if v == t["version"] for f in fs})
            add(_entry(f"rust/{name}.{digest[:12]}", crate, crate_version, "rust-std", licence, item["data"], files,
                       {"kind": "repository", "repository": RUST_REPOSITORY, "urls": [u for u in item["urls"] if any(t["commit"] in u for t in have)]},
                       file=name, toolchains=have, listed_by=std_listed_by([t["version"] for t in have]), **extra), item["data"])


def _collect_compiler_builtins(fetch: Fetch, document: dict, runtime: Path, paths: dict, add) -> None:
    """The two licence texts of compiler-builtins' repository (library/compiler-builtins/LICENSE.txt and libm/LICENSE.txt), read member
    by member from each toolchain's rust-src tarball (url and xz_hash of the signed channel manifest; nothing is extracted). On Apple
    targets compiler-builtins compiles some libm functions, and for a stripped module it cannot be shown whether that code survives
    linking: the entries say so in ``link_caveat``."""
    files_of = {version: files for version, _, files in std_toolchains(document, runtime)}
    for (crate, crate_version, licence), info in sorted(paths.items()):
        if crate != COMPILER_BUILTINS:
            continue
        found: dict[tuple[str, str], dict] = {}
        for toolchain in info["toolchains"]:
            version = toolchain["version"]
            source = document["versions"][version]["rust_src"]
            archive = fetch(source["url"])
            if archive is None:
                raise ThirdPartyError(f"{source['url']}: is not there")
            if sha256_bytes(archive) != source["xz_hash"] or len(archive) != source["size"]:
                raise ThirdPartyError(f"{source['url']}: is not the tarball of the signed manifest (sha256 {sha256_bytes(archive)}, {len(archive)} bytes)")
            for relative in COMPILER_BUILTINS_TEXTS:
                member = RUST_SRC_MEMBER.format(version=version, relative=relative)
                data = read_tar_member(archive, member, f"rust-src {version}")
                item = found.setdefault((relative, sha256_bytes(data)), {"data": data, "toolchains": [], "files": set(), "tarballs": []})
                item["toolchains"].append(toolchain)
                item["files"] |= set(files_of[version])
                item["tarballs"].append({"version": version, "url": source["url"], "xz_hash": source["xz_hash"], "member": member})
        for (relative, digest), item in sorted(found.items()):
            name = relative.removeprefix("library/").replace("/", "-")
            toolchains = sorted(item["toolchains"], key=lambda t: _version_key(t["version"]))
            add(_entry(f"rust/{name}.{digest[:12]}", crate, crate_version, "rust-std", licence, item["data"], sorted(item["files"]),
                       {"kind": "rust-src-tarball", "repository": RUST_REPOSITORY, "tarballs": sorted(item["tarballs"], key=lambda t: _version_key(t["version"]))},
                       file=relative, toolchains=toolchains, listed_by=std_listed_by([t["version"] for t in toolchains]),
                       link_caveat=LINK_CAVEAT), item["data"])


def _compiler_builtins_problems(entries: list[dict], document: dict, paths: dict) -> list[str]:
    """Every toolchain that keeps compiler_builtins has both texts of its repository, each with the words of Compliance and the
    tarball (url, xz_hash) of that toolchain's signed manifest."""
    problems: list[str] = []
    for (crate, crate_version, _), info in sorted(paths.items()):
        if crate != COMPILER_BUILTINS:
            continue
        for toolchain in info["toolchains"]:
            version = toolchain["version"]
            source = document["versions"][version]["rust_src"]
            for relative in COMPILER_BUILTINS_TEXTS:
                mine = [e for e in entries if e.get("kind") == "rust-std" and (e.get("component"), e.get("version"), e.get("file")) == (crate, crate_version, relative)
                        and any(t.get("version") == version for t in e.get("toolchains") or [])]
                if len(mine) != 1:
                    problems.append(f"{crate} {crate_version}: {len(mine)} rust-std entries for {relative} in the toolchain {version}, not one")
                    continue
                entry = mine[0]
                if entry.get("link_caveat") != LINK_CAVEAT:
                    problems.append(f"{crate} {crate_version}: the entry of {relative} needs link_caveat {LINK_CAVEAT!r}")
                if "no_text_reason" in entry or "llvm_exception_part" in entry:
                    problems.append(f"{crate} {crate_version}: the text {relative} ships; it carries no no_text_reason or llvm_exception_part")
                if entry.get("listed_by") != std_listed_by([t["version"] for t in entry["toolchains"]]):
                    problems.append(f"{crate} {crate_version}: listed_by of {relative} is not 'in the target's rust-std component (...)'")
                if {"version": version, "url": source["url"], "xz_hash": source["xz_hash"],
                    "member": RUST_SRC_MEMBER.format(version=version, relative=relative)} not in (entry.get("source") or {}).get("tarballs", []):
                    problems.append(f"{crate} {crate_version}: the entry of {relative} does not name the rust-src tarball of {version} (url, xz_hash)")
    return problems


def rust_std_cover_problems(runtime: Path, folder: Path, entries: list[dict], document: dict) -> list[str]:
    """The index against the std proofs: Rust's texts per commit, the path crates, the registry crates' toolchains, the proof
    files, and the ``/rust/deps`` strings of the modules."""
    problems = rust_std_problems(document)
    try:
        tool = std_toolchains(document, runtime)
        registry, paths = add_std_crates(document, runtime, {}, {})
    except ThirdPartyError as error:
        return problems + [str(error)]
    texts = [e for e in entries if e.get("kind") == "rust-text"]
    for version, commit, files in tool:
        for name in RUST_TEXT_FILES:
            mine = [e for e in texts if e.get("file") == name and {"version": version, "commit": commit} in (e.get("toolchains") or [])]
            if len(mine) != 1:
                problems.append(f"rust {version}: {len(mine)} entries for {name} name the toolchain {version} ({commit}), not one")
            elif not set(files) <= set(mine[0]["inside"]):
                problems.append(f"rust {version}: the entry of {name} does not list the modules {sorted(set(files) - set(mine[0]['inside']))}")
    for (crate, crate_version, licence), info in sorted(paths.items()):
        for version, commit, _ in tool:
            if not any(t["version"] == version for t in info["toolchains"]):
                continue
            for name in RUST_TEXT_FILES:
                mine = [e for e in entries if e.get("kind") == "rust-std" and (e.get("component"), e.get("version"), e.get("file")) == (crate, crate_version, name)
                        and any(t.get("version") == version for t in e.get("toolchains") or [])]
                if len(mine) != 1:
                    problems.append(f"{crate} {crate_version}: {len(mine)} rust-std entries for {name} in the toolchain {version}, not one")
                    continue
                text = next((t for t in texts if t.get("file") == name and {"version": version, "commit": commit} in (t.get("toolchains") or [])), None)
                if text is not None and mine[0]["sha256"] != text["sha256"]:
                    problems.append(f"{crate} {crate_version}: the text {name} of toolchain {version} is not Rust's text at its commit")
                if "WITH LLVM-exception" in licence:
                    want = llvm_fields(crate, licence)
                    if (mine[0].get("no_text_reason"), mine[0].get("llvm_exception_part")) != (want.get("no_text_reason"), want["llvm_exception_part"]):
                        where = "no_text_reason on the part under the exception only (llvm_exception_part)" if "no_text_reason" not in want else f"no_text_reason {LLVM_REASON!r}"
                        problems.append(f"{crate} {crate_version}: {name} of {licence!r} needs {where}, not on a text that ships")
    problems += _compiler_builtins_problems(entries, document, paths)
    for (name, version), info in sorted(registry.items()):
        mine = [e for e in entries if e.get("kind") == "crate" and (e.get("component"), e.get("version")) == (name, version)]
        for entry in mine:
            if sorted((t["version"], t["commit"], t["rust_std_component"]["url"], t["rust_std_component"]["sha256"]) for t in entry.get("toolchains") or []) \
                    != sorted((t["version"], t["commit"], t["rust_std_component"]["url"], t["rust_std_component"]["sha256"]) for t in info["toolchains"]):
                problems.append(f"{name} {version}: its toolchains and rust-std components are not those of the std proofs")
                break
    expected = {entry["path"]: entry["sha256"] for entry, _ in std_proof_entries(document)}
    have = {e["path"]: e["sha256"] for e in entries if e.get("kind") == "proof" and str(e.get("path", "")).startswith("proofs/rust-std")}
    if have != expected:
        problems.append("the proof files of the rust-std runs in the index are not those of rust-std.json")
    return problems + rust_deps_problems(runtime, document)


# -- collect ----------------------------------------------------------------------------------------------------------

def _candidate_names(identifier: str) -> list[str]:
    stem = {"MIT": "MIT", "Apache-2.0": "APACHE", "Zlib": "ZLIB", "Unlicense": "UNLICENSE", "ISC": "ISC",
            "BSD-3-Clause": "BSD", "BSD-2-Clause": "BSD", "MPL-2.0": "MPL", "MIT-0": "MIT-0", "BSL-1.0": "BSL"}.get(identifier, identifier)
    names = [f"LICENSE-{stem}", f"LICENSE-{stem}.md", f"LICENSE-{stem}.txt", "LICENSE", "LICENSE.md", "LICENSE.txt",
             "COPYING", f"LICENCE-{stem}", "LICENCE", "UNLICENSE", f"LICENSE_{stem}", f"LICENSE.{stem}"]
    return names


def raw_url(repository: str, commit: str, path: str) -> str:
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(\.git)?/?", repository)
    if not match:
        raise ThirdPartyError(f"{repository}: only github.com repositories can be read at a commit")
    return f"https://raw.githubusercontent.com/{match[1]}/{match[2]}/{commit}/{path.lstrip('/')}"


def fetch_repository_texts(fetch: Fetch, repository: str, commit: str, directory: str, expression: str,
                           skip: set[str] = frozenset()) -> list[dict]:
    """The licence files of a repository at a commit for each licence of the expression: ``{name, url, data, ids}``.
    The crate's own directory first, then the root; a file counts when its words are that licence's."""
    if not COMMIT.fullmatch(commit):
        raise ThirdPartyError(f"{commit}: not a full 40-character commit")
    found: list[dict] = []
    seen: set[str] = set()
    directories = [directory.strip("/")] if directory.strip("/") else []
    directories.append("")
    for identifier in expression_ids(expression):
        if identifier in skip or any(identifier in item["ids"] for item in found):
            continue
        for place in directories:
            hit = None
            for name in _candidate_names(identifier):
                path = f"{place}/{name}" if place else name
                url = raw_url(repository, commit, path)
                if url in seen:
                    continue
                seen.add(url)
                data = fetch(url)
                if data is not None and identifier in identify(data):
                    hit = {"name": name, "path": path, "url": url, "data": data, "ids": identify(data)}
                    break
            if hit:
                found.append(hit)
                break
    return found


def _entry(path: str, component: str, version: str, kind: str, licence: str, data: bytes, inside: list[str],
           source: dict, **extra) -> dict:
    entry = {"path": path, "component": component, "version": version, "kind": kind, "licence": licence,
             "sha256": sha256_bytes(data), "inside": inside, "source": source, "text_of": identify(data)}
    entry.update({key: value for key, value in extra.items() if value is not None})
    return entry


def _esaxx_origin(extra: dict[str, bytes], manifest: dict) -> dict:
    """The upstream of the C++ code bundled in esaxx-rs, as its own files name it."""
    readme = extra.get("README.md", b"").decode("utf-8", "replace")
    found = re.search(r"taken from\s+!?\[?sentencepiece\]?\((https://[^)\s]+)\)", readme)
    if not found:
        raise ThirdPartyError("esaxx-rs: its README no longer names where the C++ code is taken from")
    notices = {}
    for path, data in sorted(extra.items()):
        for line in data.decode("utf-8", "replace").splitlines():
            match = re.search(r"Copyright \(c\) ([0-9]{4}(?:-[0-9]{4})?) ([A-Z][A-Za-z ]+?)(?: All Rights Reserved\.?)?\s*$", line)
            if match and path.startswith("src/"):
                notices.setdefault(f"{match[2].strip()} {match[1]}", []).append(path)
    return {
        "repository": found[1], "commit": None, "version": None,
        "named_by": "esaxx-rs-0.1.10/README.md: 'This code is taken from sentencepiece'; the crate names no commit and no version",
        "statement": ESAXX_STATEMENT,
        "crate_repository": manifest["package"].get("repository"),
        "copyright_in_sources": {key: sorted(set(value)) for key, value in sorted(notices.items())},
    }



def _not_built_entry(name: str, version: str, expression: str, where: dict, proof: dict, archive: dict) -> dict:
    """The index entry of a crate that is not built and has no text: it names the aarch64 tree of its first module (a
    file of the proof folder) and carries the proof."""
    first = proof["built_proof"][0]["files"]["aarch64"]
    return {"path": first["path"], "component": name, "version": version, "kind": "not-built", "licence": expression,
            "sha256": first["sha256"], "inside": where["files"], "source": dict(archive), "text_of": [],
            "built": proof["built"], "built_proof": proof["built_proof"]}


def _authors(package: dict) -> list[str]:
    """The Cargo.toml authors as names only (no e-mail address)."""
    return [re.sub(r"\s*<[^>]*>", "", str(author)).strip() for author in package.get("authors", [])]


def _objc2_texts(fetch: Fetch, name: str, version: str, info: dict, package: dict, archive: dict, expression: str,
                 where: dict) -> list[tuple[dict, bytes]]:
    """Option (b) for a crate of the objc2 group: the MIT text of the SPDX list (its copyright line only from a line
    found in the crate or in the repository's overview), and the repository's LICENSE.md overview, byte for byte."""
    vcs, repository = info["vcs"] or {}, package.get("repository")
    commit = vcs.get("git", {}).get("sha1")
    if repository != OBJC2_REPOSITORY or not commit:
        raise ThirdPartyError(f"{name} {version}: expected {OBJC2_REPOSITORY} and a commit in .cargo_vcs_info.json")
    overview_url = raw_url(repository, commit, "LICENSE.md")
    overview = fetch(overview_url)
    if overview is None:
        raise ThirdPartyError(f"{name} {version}: {overview_url} is missing")
    if sha256_bytes(overview) != OVERVIEW_SHA256 or len(overview) != OVERVIEW_BYTES:
        raise ThirdPartyError(f"{name} {version}: LICENSE.md at {commit} is not the overview Compliance read (sha256 {OVERVIEW_SHA256})")
    spdx = fetch(SPDX_MIT_URL)
    if spdx is None:
        raise ThirdPartyError(f"{SPDX_MIT_URL} is missing")
    spdx_sha = sha256_bytes(spdx)
    found = [[path, line] for path, line in info["copyright_lines"]]
    found += [["LICENSE.md (repository)", line.strip()] for line in overview.decode("utf-8").splitlines() if COPYRIGHT_LINE.search(line)]
    authors = _authors(package)
    placeholder = b"Copyright (c) <year> <copyright holders>"
    if found:
        lines = sorted({line for _, line in found})
        if len(lines) != 1 or placeholder not in spdx:
            raise ThirdPartyError(f"{name} {version}: copyright lines {lines} found: decide by hand")
        text = spdx.replace(placeholder, lines[0].encode("utf-8"))
        copyright_value: str = lines[0]
    else:
        header = (f"No copyright line in {name} {version} or in its repository at {commit[:8]} (LICENSE.md); "
                  f"Cargo.toml authors: {', '.join(authors) if authors else 'none named'}. The SPDX MIT text follows unchanged.")
        text = header.encode("utf-8") + b"\n\n" + spdx
        copyright_value = NO_COPYRIGHT
    statement = f"LICENSE.md at {commit} + SPDX MIT"
    text_source = {"kind": "repository overview + SPDX", "statement": statement,
                   "overview": {"url": overview_url, "commit": commit, "path": "LICENSE.md", "sha256": OVERVIEW_SHA256},
                   "spdx": {"url": SPDX_MIT_URL, "tag": SPDX_TAG, "path": "text/MIT.txt", "sha256": spdx_sha}}
    extra = {"chosen": "MIT", "copyright": copyright_value, "authors": authors, "apple_sdk_caveat": APPLE_SDK_CAVEAT,
             "caveat_note": CAVEAT_NOTE, "text_source": text_source,
             "copyright_search": {"crate_files": len(info["members"]), "found": found, "repository_files": ["LICENSE.md"]}}
    mit = _entry(f"crates/{name}-{version}/LICENSE-MIT", name, version, "crate", expression, text, where["files"],
                 {"kind": "spdx", "url": SPDX_MIT_URL, "tag": SPDX_TAG, "path": "text/MIT.txt", "sha256": spdx_sha,
                  "crate_url": archive["url"], "crate_sha256": archive["sha256"], "member": f"{name}-{version}/Cargo.toml"},
                 role="licence-text", **extra)
    over = _entry(f"crates/{name}-{version}/LICENSE.md", name, version, "crate", expression, overview, where["files"],
                  {"kind": "repository", "url": overview_url, "commit": commit, "repository": repository, "path": "LICENSE.md",
                   "crate_url": archive["url"], "crate_sha256": archive["sha256"]},
                  role="overview", **extra)
    return [(mit, text), (over, overview)]


def _hf_hub_old_texts(fetch: Fetch, info: dict, package: dict, archive: dict, expression: str, where: dict) -> list[tuple[dict, bytes]]:
    """Option (a) for hf-hub 0.4.1: the Apache-2.0 text of the hf-hub 0.4.3 crate, checked byte for byte against the
    repository at the commit of the hf-hub 1.1.0 text; and the NOTICE check (crate archive and repository at the
    commit of 0.4.1), 404s included."""
    name, version = HF_HUB_OLD
    other_name, other_version = HF_HUB_TEXT_FROM
    other_data, other_digest = fetch_crate(fetch, other_name, other_version)
    other = read_crate(other_data, other_name, other_version)
    candidates = [path for path, text in other["texts"].items() if "Apache-2.0" in identify(text)]
    if not candidates:
        raise ThirdPartyError(f"{other_name} {other_version}: has no Apache-2.0 text")
    member = sorted(candidates)[0]
    text = other["texts"][member]
    repository = package.get("repository")
    if repository != HF_HUB_REPOSITORY:
        raise ThirdPartyError(f"{name} {version}: repository {repository!r} is not {HF_HUB_REPOSITORY}")
    same_at = None
    for place in ("LICENSE", "hf-hub/LICENSE"):
        url = raw_url(repository, HF_HUB_TEXT_COMMIT, place)
        data = fetch(url)
        if data is not None:
            if data != text:
                raise ThirdPartyError(f"{url}: differs from {other_name} {other_version}'s {member}")
            same_at = {"url": url, "commit": HF_HUB_TEXT_COMMIT, "path": place, "sha256": sha256_bytes(data)}
            break
    if same_at is None:
        raise ThirdPartyError(f"{repository} at {HF_HUB_TEXT_COMMIT}: no LICENSE to compare the text with")
    commit = (info["vcs"] or {}).get("git", {}).get("sha1")
    if not commit:
        raise ThirdPartyError(f"{name} {version}: no commit in .cargo_vcs_info.json")
    in_archive = [path for path in info["members"] if path.rsplit("/", 1)[-1] in NOTICE_NAMES]
    in_repository = []
    for notice in NOTICE_NAMES:
        url = raw_url(repository, commit, notice)
        data = fetch(url)
        in_repository.append({"name": notice, "url": url, "status": 404 if data is None else 200,
                              "sha256": None if data is None else sha256_bytes(data)})
    notice_check = {"archive": {"names": list(NOTICE_NAMES), "found": in_archive},
                    "repository": {"repository": repository, "commit": commit, "checked": in_repository}}
    results = []
    text_source = {"kind": "crate + repository", "crate": f"{other_name} {other_version}", "crate_url": crate_url(other_name, other_version),
                   "crate_sha256": other_digest, "member": f"{other_name}-{other_version}/{member}", "sha256": sha256_bytes(text),
                   "identical_at": same_at, "option": "a"}
    results.append((_entry(f"crates/{name}-{version}/{member}", name, version, "crate", expression, text, where["files"],
                           {"kind": "other-version", "url": crate_url(other_name, other_version), "sha256": other_digest,
                            "member": f"{other_name}-{other_version}/{member}", "crate_url": archive["url"], "crate_sha256": archive["sha256"]},
                           text_source=text_source, notice_check=notice_check, role="licence-text"), text))
    for path in in_archive:
        if path in info["texts"]:
            data = info["texts"][path]
            results.append((_entry(f"crates/{name}-{version}/{path}", name, version, "crate", expression, data, where["files"],
                                   {**archive, "member": f"{name}-{version}/{path}"}, role="notice", notice_check=notice_check), data))
        else:
            raise ThirdPartyError(f"{name} {version}: {path} is a NOTICE below the crate's root: ship it by hand")
    for notice in in_repository:
        if notice["status"] == 200:
            data = fetch(notice["url"])
            results.append((_entry(f"crates/{name}-{version}/{notice['name']}", name, version, "crate", expression, data, where["files"],
                                   {"kind": "repository", "url": notice["url"], "commit": commit, "repository": repository,
                                    "crate_url": archive["url"], "crate_sha256": archive["sha256"], "member": notice["name"]},
                                   role="notice", notice_check=notice_check), data))
    return results


def _esaxx_blocks(extra: dict[str, bytes]) -> tuple[list[tuple[str, int, int, bytes]], list[str]]:
    """The licence comment blocks of the C++ files of esaxx-rs, byte for byte: for each copyright line the lines from
    the nearest ``/*`` above it to the nearest ``*/`` below it. ([(path, first line, last line, bytes)], what is
    missing), lines 1-based."""
    blocks: list[tuple[str, int, int, bytes]] = []
    missing: list[str] = []
    for path in ESAXX_FILES:
        if path not in extra:
            missing.append(f"esaxx-rs: {path} is not in the archive")
            continue
        lines = extra[path].splitlines(True)
        seen: set[tuple[int, int]] = set()
        for number, line in enumerate(lines):
            if b"Copyright (c)" not in line:
                continue
            start = next((i for i in range(number, -1, -1) if b"/*" in lines[i]), None)
            end = next((i for i in range(number, len(lines)) if b"*/" in lines[i]), None)
            if start is None or end is None:
                missing.append(f"esaxx-rs {path}: the copyright line {number + 1} is not inside a comment block")
            elif (start, end) not in seen:
                seen.add((start, end))
                blocks.append((path, start + 1, end + 1, b"".join(lines[start:end + 1])))
        if not any(block[0] == path for block in blocks):
            missing.append(f"esaxx-rs {path}: no licence comment block")
    return blocks, missing


def collect(runtime: Path, out: Path, fetch: Fetch, *, rust_crates: Path | None = None, deps: Path = DEPS,
            swaps_dir: Path | None = None, gcc_dir: Path | None = None,
            proofs: Path | None = None, upstream: Path | None = None) -> tuple[list[dict], list[str]]:
    """Fetch and write the licence folder. Returns the entries and the crates that no text was found for. *proofs*:
    the folder of cargo outputs per module (proofs.json); it decides which crates are built for aarch64-apple-darwin,
    and a crate that is not built needs no text."""
    crates = tree_crates(runtime, rust_crates)
    site = _runtime_site(runtime)
    entries: list[dict] = []
    files: dict[str, bytes] = {}
    unresolved: list[str] = []
    document = load_proofs(proofs) if proofs else None
    listed = add_listed_crates(document, crates) if document else {}
    built = build_proofs(document, crates) if document else {}
    std_document = load_rust_std(proofs) if proofs else None
    std_registry, std_paths = add_std_crates(std_document, runtime, crates, listed) if std_document else ({}, {})

    def add(entry: dict, data: bytes) -> None:
        entries.append(entry)
        files.setdefault(entry["sha256"], data)

    for (name, version), where in sorted(crates.items()):
        safe_relative(name, "crate name")
        safe_relative(version, f"{name}: crate version")
        if where["origin"] == "git":
            _collect_git_crate(fetch, name, version, where, add, unresolved)
            continue
        data, digest = fetch_crate(fetch, name, version)
        if (name, version) in std_registry and std_registry[(name, version)]["cksum"] != digest:
            raise ThirdPartyError(f"{name} {version}: the cksum of library/Cargo.lock is not that of the archive ({digest})")
        info = read_crate(data, name, version, scan_copyright=(name in OBJC2_GROUP),
                          headers=(BUNDLED[name]["header"],) if "header" in BUNDLED.get(name, {}) else ())
        package = info["toml"]["package"]
        expression = package.get("license")
        if not expression:
            raise ThirdPartyError(f"{name} {version}: Cargo.toml declares no license (license-file only): decide by hand")
        archive = {"kind": "crate", "url": crate_url(name, version), "sha256": digest}
        origin = _esaxx_origin(info["extra"], info["toml"]) if name in ORIGIN_REQUIRED else None
        bundles = sorted(info["c_dirs"])
        proof = built.get((name, version))
        common = {"bundles_c": bundles or None, "origin": origin, "listed_by": listed.get((name, version)),
                  "toolchains": std_registry[(name, version)]["toolchains"] if (name, version) in std_registry else None}
        if proof:
            common.update({"built": proof["built"], "built_proof": proof["built_proof"]})
        if gpl_options(expression) and not (proof and not proof["built"]):
            if name not in CHOSEN:
                unresolved.append(f"{name} {version}: {expression!r} has a GPL-family option and CHOSEN names no licence")
            else:
                common["chosen"] = CHOSEN[name]
                if not proof:
                    common.update({"treated_as_built": True, "why": TREATED_AS_BUILT_WHY})
        if name in ORIGIN_REQUIRED:
            blocks, missing = _esaxx_blocks(info["extra"])
            unresolved += [f"{name} {version}: {line}" for line in missing]
            for path, first, last, block in blocks:
                add(_entry(f"crates/{name}-{version}/{path}.licence-lines-{first}-{last}.txt", name, version, "crate", expression, block,
                           where["files"], {**archive, "member": f"{name}-{version}/{path}", "lines": [first, last]},
                           role="embedded-notice", **common), block)
        if proof and proof["built"] and name in OBJC2_GROUP:
            for entry, text in _objc2_texts(fetch, name, version, info, package, archive, expression, where):
                entry.update({key: value for key, value in common.items() if value is not None})
                add(entry, text)
            continue
        if proof and proof["built"] and (name, version) == HF_HUB_OLD:
            for entry, text in _hf_hub_old_texts(fetch, info, package, archive, expression, where):
                entry.update({key: value for key, value in common.items() if value is not None})
                add(entry, text)
            continue
        for path, text in info["texts"].items():
            add(_entry(f"crates/{name}-{version}/{path}", name, version, "crate", expression, text, where["files"],
                       {**archive, "member": f"{name}-{version}/{path}"}, **common), text)
        have = {identifier for text in info["texts"].values() for identifier in identify(text)}
        if not covered(expression, have, False):
            # No text of the archive (or none that is the licence's own words): the repository at the commit of
            # .cargo_vcs_info.json. A text that is only a pointer ("../LICENSE") does not count.
            vcs, repository = info["vcs"], package.get("repository")
            commit = (vcs or {}).get("git", {}).get("sha1")
            if proof and not proof["built"] and not info["texts"]:
                entries.append(_not_built_entry(name, version, expression, where, proof, archive))
                continue
            if not commit or not repository:
                if not info["texts"]:
                    unresolved.append(f"{name} {version}: no licence file in the archive and no .cargo_vcs_info.json")
                    continue
            else:
                texts = fetch_repository_texts(fetch, repository, commit, vcs.get("path_in_vcs", ""), expression,
                                               skip=have)
                for item in texts:
                    source = {"kind": "repository", "url": item["url"], "commit": commit, "repository": repository,
                              "no_text_in_archive": True, "crate_url": archive["url"], "crate_sha256": digest,
                              "member": f"{name}-{version}/{item['name']}"}
                    # A file of the archive with the same name (a pointer such as "../LICENSE") keeps its place.
                    folder = "repository/" if item["name"] in info["texts"] else ""
                    add(_entry(f"crates/{name}-{version}/{folder}{item['name']}", name, version, "crate", expression,
                               item["data"], where["files"], source, **common), item["data"])
                have |= {identifier for item in texts for identifier in item["ids"]}
                if not texts and not info["texts"]:
                    if proof and not proof["built"]:
                        entries.append(_not_built_entry(name, version, expression, where, proof, archive))
                        continue
                    unresolved.append(f"{name} {version}: no licence file in the archive or in {repository} at {commit}")
                    continue
        mine = [entry for entry in entries if entry["kind"] == "crate" and (entry["component"], entry["version"]) == (name, version)]
        have = {identifier for entry in mine for identifier in entry["text_of"]}
        if not covered(expression, have, any(not entry["text_of"] for entry in mine if entry.get("role") != "overview")):
            unresolved.append(f"{name} {version}: {expression!r} names {', '.join(missing_ids(expression, have))}, no text of which was found")
        for directory, texts in sorted(info["c_dirs"].items()):
            known = BUNDLED.get(name, {})
            if not texts:
                unresolved.append(f"{name} {version}: C sources in {directory}/ but no licence file beside them")
                continue
            c_version = c_version_of(name, version, info, package)
            identified = [i for text in texts.values() for i in identify(text)]
            derived = " AND ".join(dict.fromkeys(identified)) or expression
            licence = known["licence"] or expression if "licence" in known else derived
            for path, text in texts.items():
                add(_entry(f"crates/{name}-{version}/{path}", directory, version, "bundled-c", licence, text,
                           where["files"], {**archive, "member": f"{name}-{version}/{path}"},
                           bundled_in=f"{name} {version}", option=known.get("option"), c_version=c_version[0],
                           c_version_from=c_version[1]), text)
    _collect_swaps(runtime, site, deps, swaps_dir, add)
    _collect_gpl(runtime, site, gcc_dir, add)
    if upstream:
        _collect_upstream(fetch, upstream, add, unresolved)
    if document:
        for entry, data in proof_entries(document):
            add(entry, data)
    if std_document:
        _collect_rust_texts(fetch, std_document, runtime, std_paths, add)
        _collect_compiler_builtins(fetch, std_document, runtime, std_paths, add)
        for entry, data in std_proof_entries(std_document):
            add(entry, data)
    canonical_paths(entries)
    stored = {entry["path"]: files[entry["sha256"]] for entry in entries}
    size = sum(len(data) for data in stored.values())
    if size > MAX_FOLDER:
        raise ThirdPartyError(f"the licence folder would be {size} bytes, more than {MAX_FOLDER}")
    if out.exists() and any(out.iterdir()):
        raise ThirdPartyError(f"{out}: is not empty")
    for path, data in stored.items():
        safe_relative(path, "licence path")
        target = inside(out, out / path, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        inside(out, target.parent, path)
        target.write_bytes(data)
    (out / INDEX).write_bytes(render_index(entries))
    return entries, unresolved


def _collect_git_crate(fetch: Fetch, name: str, version: str, where: dict, add, unresolved: list[str]) -> None:
    match = re.fullmatch(r"git\+(https://github\.com/[^/?#]+/[^/?#]+)\?rev=([0-9a-f]{40})#.*", where["ref"] or "")
    if not match:
        unresolved.append(f"{name} {version}: git source {where['ref']!r} is not a github rev")
        return
    repository, commit = match[1], match[2]
    expression = None
    for directory in (name, ""):
        path = f"{directory}/Cargo.toml" if directory else "Cargo.toml"
        data = fetch(raw_url(repository, commit, path))
        if data is None:
            continue
        package = tomllib.loads(data.decode("utf-8")).get("package", {})
        if package.get("name") == name and package.get("license"):
            expression = package["license"]
            manifest_url = raw_url(repository, commit, path)
            break
    if not expression:
        unresolved.append(f"{name} {version}: no Cargo.toml with a license at {repository} {commit}")
        return
    texts = fetch_repository_texts(fetch, repository, commit, name, expression)
    if not texts:
        unresolved.append(f"{name} {version}: no licence file at {repository} {commit}")
    for item in texts:
        source = {"kind": "repository", "url": item["url"], "commit": commit, "repository": repository,
                  "expression_from": manifest_url, "member": item["path"]}
        add(_entry(f"crates/{name}-{version}/{item['name']}", name, version, "crate", expression, item["data"],
                   where["files"], source), item["data"])


def _collect_swaps(runtime: Path, site: str, deps: Path, swaps_dir: Path | None, add) -> None:
    pins = json.loads(deps.read_text(encoding="utf-8"))["sources"]
    if swaps_dir is None:
        raise ThirdPartyError("collect needs --swaps-dir: the folder of the pinned source archives of the native swaps")
    directory = swaps_dir
    for key, (component, names, licence) in SWAPS.items():
        pin = pins[key]
        archive = directory / pin["file"]
        if not archive.is_file():
            raise ThirdPartyError(f"{archive}: the pinned archive of {component} is missing")
        digest = sha256_bytes(archive.read_bytes())
        if digest != pin["sha256"]:
            raise ThirdPartyError(f"{archive.name}: sha256 {digest} is not the deps.json pin {pin['sha256']}")
        root = f"{component}-{pin['version']}"
        found = read_member(archive, root, names)
        inside = [f"{site}/{target}" for target in sorted(pin["targets"])]
        for name in names:
            source = {"kind": "source-archive", "file": pin["file"], "sha256": digest, "url": pin["url"],
                      "member": f"{root}/{name}"}
            add(_entry(f"native/{root}/{name}", component, pin["version"], "native-swap", licence, found[name], inside,
                       source), found[name])


def _collect_gpl(runtime: Path, site: str, gcc_dir: Path | None, add) -> None:
    if gcc_dir is None:
        raise ThirdPartyError("collect needs --gcc-dir: the folder with gcc-13.4.0.tar.xz and its sha512.sum")
    directory = gcc_dir
    archive = directory / GCC_ARCHIVE
    sums = {}
    for line in (directory / "sha512.sum").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1]] = parts[0]
    if GCC_ARCHIVE not in sums:
        raise ThirdPartyError(f"sha512.sum has no line for {GCC_ARCHIVE}")
    sha512 = hashlib.sha512(archive.read_bytes()).hexdigest()
    if sha512 != sums[GCC_ARCHIVE]:
        raise ThirdPartyError(f"{GCC_ARCHIVE}: sha512 {sha512} is not the line of sha512.sum")
    found = read_member(archive, GCC_ROOT, tuple(GPL_FILES.values()))
    digest = sha256_bytes(archive.read_bytes())
    for identifier, member in GPL_FILES.items():
        users = [f"{site}/{path}" for path in GPL_USERS[identifier]]
        for user in users:
            if not (runtime / user).exists():
                raise ThirdPartyError(f"{user}: named as a user of {identifier} but not in the tree")
        source = {"kind": "source-archive", "file": GCC_ARCHIVE, "sha256": digest, "sha512": sha512,
                  "member": f"{GCC_ROOT}/{member}"}
        add(_entry(f"texts/{identifier}", identifier, identifier.split("-")[1], "text", identifier, found[member], users,
                   source), found[member])


# -- upstream texts of parts compiled into three wheels (step E5e) ----------------------------------------------------------
UPSTREAM_PIN_KEYS = ("licence_form", "pin", "pin_tag", "pin_tag_object", "pin_tree", "pin_path", "note", "explains",
                     "vendored", "same_bytes_as_tarball_member", "read_from", "version_from", "notice", "size", "file", "wheel",
                     "runtime_part", "pin_kind", "no_git_reason", "downloaded", "cut", "mpl_source_form", "notice_table", "chosen",
                     "same_text_at")
UPSTREAM_REQUIRED = {"inside": list, "component": str, "version": str, "version_from": str, "licence": str,
                     "file": str, "url": str, "size": int, "sha256": str, "notice": bool}
#: Parts of the runtime tree that are not wheels: name -> (folder below the tree root, the folder's name with the version).
RUNTIME_PARTS = {"cpython": ("python", "cpython-{version}-macos-aarch64-none")}
MPL_TABLE = "MPL"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9.+]+", "-", text.lower()).strip("-")


def load_upstream(path: Path) -> dict:
    """upstream-texts.json: ``texts`` (one object per text) and ``compiled_in`` (per wheel), checked for shape."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ThirdPartyError(f"{path.name}: {error}") from error
    if not isinstance(document, dict) or not isinstance(document.get("texts"), list) or not isinstance(document.get("compiled_in"), dict):
        raise ThirdPartyError(f"{path.name}: needs texts (a list) and compiled_in (an object)")
    for number, text in enumerate(document["texts"]):
        where = f"{path.name} texts[{number}]"
        if not isinstance(text, dict):
            raise ThirdPartyError(f"{where}: not an object")
        bad = [key for key, kind in UPSTREAM_REQUIRED.items() if not isinstance(text.get(key), kind)]
        if bad:
            raise ThirdPartyError(f"{where}: {', '.join(bad)} missing or of the wrong type")
        if (owner_of(text) is None) or (isinstance(text.get("wheel"), str) and "runtime_part" in text):
            raise ThirdPartyError(f"{where}: needs a wheel or a runtime_part (name and version), not both")
        if not SHA256.fullmatch(text["sha256"]) or not all(isinstance(item, str) for item in text["inside"]):
            raise ThirdPartyError(f"{where}: sha256 or inside is not usable")
        problems = pin_problems(where, text)
        if problems:
            raise ThirdPartyError("; ".join(problems))
        safe_relative(text["file"], f"{where}: file")
        tarball = text.get("tarball")
        if tarball is not None and not (isinstance(tarball, dict) and SHA256.fullmatch(str(tarball.get("sha256"))) and tarball.get("url")
                                        and isinstance(tarball.get("member"), str)):
            raise ThirdPartyError(f"{where}: tarball needs url, sha256 and member")
        if text.get("read_from") == "tarball" and (tarball is None or not isinstance(tarball.get("size"), int)):
            raise ThirdPartyError(f"{where}: a text read from a tarball names the tarball with its size")
        if text.get("pin_kind") == "tarball" and text.get("read_from") != "tarball":
            raise ThirdPartyError(f"{where}: a tarball pin means the text is read from the tarball")
        problems = cut_problems(where, text.get("cut"))
        if problems:
            raise ThirdPartyError("; ".join(problems))
    for key, item in document["compiled_in"].items():
        if not isinstance(item, dict) or owner_of(item or {}) is None and " " not in key:
            raise ThirdPartyError(f"{path.name} compiled_in[{key!r}]: an object, named as a wheel ('name version') or with a wheel or runtime_part")
    return document


def owner_of(item: dict) -> "tuple[str, str] | None":
    """The wheel (``("wheel", "name version")``) or the runtime part (``("runtime_part", "name version")``) an upstream text or a
    compiled-in list belongs to; None when it names neither."""
    if isinstance(item.get("wheel"), str) and " " in item["wheel"]:
        return ("wheel", item["wheel"])
    part = item.get("runtime_part")
    if isinstance(part, dict) and isinstance(part.get("name"), str) and isinstance(part.get("version"), str) and part["name"] and part["version"]:
        return ("runtime_part", f"{part['name']} {part['version']}")
    return None


def cut_problems(label: str, cut: object) -> list[str]:
    """``cut`` is {from_line, to_line, file_sha256, file_size}: lines from..to (1-based, both included, as ``sed -n 'from,top'``) of
    a file that has that sha256 and size."""
    if cut is None:
        return []
    if not (isinstance(cut, dict) and set(cut) == {"from_line", "to_line", "file_sha256", "file_size"}
            and all(isinstance(cut[key], int) and not isinstance(cut[key], bool) for key in ("from_line", "to_line", "file_size"))
            and isinstance(cut["file_sha256"], str) and SHA256.fullmatch(cut["file_sha256"])
            and 1 <= cut["from_line"] <= cut["to_line"] and cut["file_size"] > 0):
        return [f"{label}: cut needs from_line <= to_line, file_sha256 and file_size"]
    return []


def sed_lines(data: bytes) -> list[bytes]:
    """The lines of *data* as ``sed`` counts them: each ends with its newline, the last one may have none."""
    parts = data.split(b"\n")
    last = parts.pop()
    return [part + b"\n" for part in parts] + ([last] if last else [])


def apply_cut(data: bytes, cut: dict, label: str) -> bytes:
    """Lines ``from_line``..``to_line`` of *data*, which must be the file the cut names (size and sha256)."""
    if len(data) != cut["file_size"] or sha256_bytes(data) != cut["file_sha256"]:
        raise ThirdPartyError(f"{label}: the file is not the one of the cut (size {len(data)}, sha256 {sha256_bytes(data)})")
    lines = sed_lines(data)
    if cut["to_line"] > len(lines):
        raise ThirdPartyError(f"{label}: the cut ends at line {cut['to_line']}, the file has {len(lines)} lines")
    return b"".join(lines[cut["from_line"] - 1:cut["to_line"]])


def pin_problems(label: str, item: dict) -> list[str]:
    """``pin`` is a full 40-character commit; no null, no tag-only entry. A source without git has ``pin_kind`` "tarball": ``pin`` is
    then the archive's sha256 (the ``tarball`` has it too) and ``no_git_reason`` says why there is no commit. ``pin_tree``, when
    there, is a full 40-character git tree."""
    problems: list[str] = []
    pin = item.get("pin")
    if item.get("pin_kind") is not None:
        tarball = item.get("tarball") or (item.get("source") or {}).get("tarball")
        if item["pin_kind"] != "tarball":
            problems.append(f"{label}: pin_kind {item['pin_kind']!r} is not 'tarball'")
        elif not (isinstance(pin, str) and SHA256.fullmatch(pin) and isinstance(tarball, dict) and tarball.get("sha256") == pin):
            problems.append(f"{label}: pin {pin!r} of a tarball pin is not the sha256 of the tarball")
        if not (isinstance(item.get("no_git_reason"), str) and item["no_git_reason"]):
            problems.append(f"{label}: a tarball pin needs no_git_reason")
    elif not (isinstance(pin, str) and COMMIT.fullmatch(pin)):
        problems.append(f"{label}: pin {pin!r} is not a full 40-character commit")
    if item.get("pin_tree") is not None and not COMMIT.fullmatch(str(item["pin_tree"])):
        problems.append(f"{label}: pin_tree {item.get('pin_tree')!r} is not a full 40-character git tree")
    return problems


#: A text that is the licence's notice header and not its full text (``licence_form`` "notice"): the words it must have.
NOTICE_FORM_WORDS = {"Apache-2.0": ("licensed under the apache license version 2 0", "www apache org licenses license 2 0")}


def upstream_text_of(data: bytes) -> list[str]:
    """``identify`` for an upstream text, which also knows 0BSD: the ISC words without the condition that the copyright and
    permission notice appear in all copies (the words of 0BSD, which an ISC text has in addition)."""
    found = identify(data)
    if "ISC" in found and "provided that the above copyright notice" not in _squash(data.decode("utf-8", "replace")):
        return ["0BSD" if identifier == "ISC" else identifier for identifier in found]
    return found


def upstream_words_ok(item: dict, data: bytes) -> bool:
    """Whether the words of an upstream text are its licence's: an explaining file or a NOTICE need not be; a notice
    header (``licence_form`` "notice") has the licence's notice words; any other text is identified as the licence."""
    if item.get("explains") or item.get("notice"):
        return True
    if str(item.get("licence", "")).startswith("LicenseRef-"):  # a file that collects many notices: shipped whole, said in its note
        return isinstance(item.get("note"), str) and bool(item["note"])
    if item.get("chosen"):  # an expression with a GPL-family option: the text is the chosen licence's
        return base_id(item["chosen"]) in upstream_text_of(data)
    if item.get("licence_form") == "notice":
        squashed = _squash(data.decode("utf-8", "replace"))
        return all(word in squashed for word in NOTICE_FORM_WORDS.get(base_id(item["licence"]), ("\0",)))
    return base_id(item["licence"]) in upstream_text_of(data)


def read_tar_member(data: bytes, member: str, label: str) -> bytes:
    """One member of a downloaded tarball, read in place (never extracted)."""
    wanted = member.split("/")
    safe_relative(member, f"{label}: member")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for info in tar:
            parts = info.name.split("/")
            if info.name.startswith("/") or ".." in parts or "\\" in info.name:
                raise ThirdPartyError(f"{label}: archive member {info.name!r} is unsafe")
            if info.isfile() and parts == wanted:
                return _read(tar, info, label)
    raise ThirdPartyError(f"{label}: has no member {member}")


def read_zip_member(data: bytes, member: str, label: str) -> bytes:
    """One member of a downloaded zip archive, read in place (never extracted)."""
    safe_relative(member, f"{label}: member")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                parts = info.filename.split("/")
                if info.filename.startswith("/") or ".." in parts or "\\" in info.filename:
                    raise ThirdPartyError(f"{label}: archive member {info.filename!r} is unsafe")
            try:
                info = archive.getinfo(member)
            except KeyError:
                raise ThirdPartyError(f"{label}: has no member {member}") from None
            if info.is_dir():
                raise ThirdPartyError(f"{label}: {member} is a folder")
            if info.file_size > MAX_TEXT:
                raise ThirdPartyError(f"{label}: {member} is {info.file_size} bytes, more than a licence text")
            return archive.read(info)
    except zipfile.BadZipFile as error:
        raise ThirdPartyError(f"{label}: not a zip archive: {error}") from error


def read_archive_member(data: bytes, url: str, member: str, label: str) -> bytes:
    """A member of a tarball, or of a zip when the url ends in .zip; read in place, never extracted."""
    if urlsplit(url).path.endswith(".zip"):
        return read_zip_member(data, member, label)
    return read_tar_member(data, member, label)


IGNORED_SEGMENTS = ("dist", "build")  # .gitignore keeps such folders out of a commit, so a text from one is stored flat


def stored_name(file: str) -> str:
    """The path of an upstream text below its folder: the upstream name, flat when a segment of it is one git ignores."""
    return file.replace("/", "-") if any(part in IGNORED_SEGMENTS for part in file.split("/")) else file


def _collect_upstream(fetch: Fetch, upstream: Path, add, unresolved: list[str]) -> None:
    document = load_upstream(upstream)
    for text in document["texts"]:
        label = f"{text['component']} {text['file']}"
        tarball = text.get("tarball")
        if text.get("read_from") == "tarball":
            archive = fetch(tarball["url"])
            if archive is None:
                raise ThirdPartyError(f"{label}: {tarball['url']} is not there")
            if len(archive) != tarball["size"] or sha256_bytes(archive) != tarball["sha256"]:
                raise ThirdPartyError(f"{label}: the tarball is not the one of upstream-texts.json (size {len(archive)}, sha256 {sha256_bytes(archive)})")
            data = read_archive_member(archive, tarball["url"], tarball["member"], label)
        else:
            data = fetch(text["url"])
            if data is None:
                raise ThirdPartyError(f"{label}: {text['url']} is not there")
        if text.get("cut") is not None:
            data = apply_cut(data, text["cut"], label)
        if len(data) != text["size"] or sha256_bytes(data) != text["sha256"]:
            raise ThirdPartyError(f"{label}: size {len(data)} and sha256 {sha256_bytes(data)} are not those of upstream-texts.json "
                                  f"({text['size']}, {text['sha256']})")
        if not upstream_words_ok(text, data):
            raise ThirdPartyError(f"{label}: the words of the text are {upstream_text_of(data)}, not {text['licence']}")
        source = {"kind": "upstream", "url": text["url"], "sha256": text["sha256"]}
        if tarball is not None:
            source["tarball"] = tarball
        extra = {key: text[key] for key in UPSTREAM_PIN_KEYS if key in text and key != "licence"}
        path = f"upstream/{slug(text['component'])}-{slug(text['version'])}/{stored_name(text['file'])}"
        entry = _entry(path, text["component"], text["version"], "upstream", text["licence"], data, list(text["inside"]), source, **extra)
        entry["text_of"] = upstream_text_of(data)
        add(entry, data)
    for wheel, item in sorted(document["compiled_in"].items()):
        for open_item in item.get("open", []):
            unresolved.append(f"{wheel}: {open_item['part']} is not covered: {open_item['reason']}")


# -- cover --------------------------------------------------------------------------------------------------------------


def _proof_text(ref: object, folder: Path, proof_files: dict[str, str], problems: list[str], where: str,
                expected: str, command: "str | None" = None, commands: "dict[str, object] | None" = None) -> "str | None":
    """The text of one proof file named by a built_proof item, refused unless its path is *expected* (the file of the
    item's own module and crate), the index names it with that sha256, and the file in the folder has it. With
    *command*, the proof entry of the index must name that command."""
    if not isinstance(ref, dict) or not isinstance(ref.get("path"), str) or not isinstance(ref.get("sha256"), str):
        problems.append(f"{where}: names no file")
        return None
    path, digest = ref["path"], ref["sha256"]
    if path != expected:
        problems.append(f"{where}: {path} is not {expected} (a proof file of another module or crate)")
        return None
    if proof_files.get(path) != digest:
        problems.append(f"{where}: {path} is not a proof file of the index with sha256 {digest}")
        return None
    if command is not None and (commands or {}).get(path) != command:
        problems.append(f"{where}: the index gives {(commands or {}).get(path)!r} as the command of {path}, not {command!r}")
        return None
    target = folder / path
    if not target.resolve().is_relative_to(folder.resolve()) or not target.is_file():
        problems.append(f"{where}: {path} is not in the folder")
        return None
    data = target.read_bytes()
    if sha256_bytes(data) != digest:
        problems.append(f"{where}: {path} differs from its sha256")
        return None
    return data.decode("utf-8", "replace")


def built_proof_problems(name: str, version: str, mine: list[dict], where: dict, folder: Path,
                         proof_files: dict[str, str], proof_commands_of: "dict[str, object] | None" = None) -> list[str]:
    """Whether the ``built`` and ``built_proof`` of the entries of one crate version hold: every file named with its
    sha256 and at ``proofs/<module>-<version>/<its fixed name>`` (the why-file ``why-<name>-<version>.txt``) of the
    item's own module, the exact cargo command of each file, ``listed`` as the aarch64 tree says, the reason derived
    from the files, the lock version the index's."""
    label = f"{name} {version}"
    problems: list[str] = []
    first = mine[0]
    built, items = first.get("built"), first.get("built_proof")
    if any(entry.get("built") != built or entry.get("built_proof") != items for entry in mine[1:]):
        problems.append(f"{label}: its entries disagree about built and built_proof")
    if not isinstance(built, bool) or not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        return problems + [f"{label}: built is not true or false, or built_proof is not a list of items"]
    modules = {module_of(file) for file in where["files"]}
    named = [item.get("dist") for item in items]
    if sorted(named) != sorted(modules):
        problems.append(f"{label}: built_proof has the modules {sorted(map(str, named))}, the tree has {sorted(modules)}")
    any_listed = False
    for item in items:
        here = f"{label}: {item.get('module')}"
        if item.get("lock_version") != version:
            problems.append(f"{here}: the Cargo.lock version {item.get('lock_version')!r} is not {version}")
        key = f"{item.get('dist')}-{item.get('version')}"
        if item.get("module") != key:
            problems.append(f"{here}: the module is not {key}")
            continue
        features = item.get("features")
        if not (isinstance(features, list) and all(isinstance(feature, str) and feature for feature in features)):
            problems.append(f"{here}: features is not a list of names")
            continue
        wanted = proof_commands(features, name, version)
        for field, role in (("command", "aarch64"), ("control_command", "control"), ("all_features_command", "all_features"),
                            ("why_command", "why")):
            if role == "why" and "why" not in (item.get("files") or {}):
                continue
            if item.get(field) != wanted[role]:
                problems.append(f"{here}: {field} is {item.get(field)!r}, not {wanted[role]!r}")
        files = item.get("files") if isinstance(item.get("files"), dict) else {}
        texts = {role: _proof_text(files.get(role), folder, proof_files, problems, f"{here} {role}",
                                   f"proofs/{key}/{TREE_FILES[role]}", wanted[role], proof_commands_of) for role in TREE_FILES}
        if any(text is None for text in texts.values()):
            continue
        listed = tree_lists(texts["aarch64"], name, version)
        control = tree_lists(texts["control"], name, version)
        all_features = tree_lists(texts["all_features"], name, version)
        any_listed = any_listed or listed
        for field, value in (("listed", listed), ("control_listed", control), ("all_features_listed", all_features)):
            if item.get(field) is not value:
                problems.append(f"{here}: {field} is {item.get(field)!r}, the file says {value}")
        why_text = None
        if "why" in files:
            why_text = _proof_text(files["why"], folder, proof_files, problems, f"{here} why",
                                   f"proofs/{key}/why-{name}-{version}.txt", wanted["why"], proof_commands_of)
        derived = proof_reason(listed, control, all_features, why_text, name, version, normal_cwd(item.get("cwd")))
        reason = item.get("reason")
        if reason != derived:
            problems.append(f"{here}: reason {reason!r} is not what the files say ({derived!r})")
        if not built and not listed:
            if reason not in REASONS:
                problems.append(f"{here}: not built, and the reason {reason!r} is none of {', '.join(REASONS)}")
            if why_text is None or why_paths(why_text, name, version, normal_cwd(item.get("cwd"))) is None:
                problems.append(f"{here}: the why-file does not name {label}")
        if reason == "feature" and not item.get("feature"):
            problems.append(f"{here}: a reason of 'feature' needs the feature's name")
        sdist, lock = item.get("sdist"), item.get("cargo_lock")
        if not (isinstance(sdist, dict) and SHA256.fullmatch(str(sdist.get("sha256"))) and str(sdist.get("url", "")).startswith("https://files.pythonhosted.org/")):
            problems.append(f"{here}: no sdist url and sha256")
        if not (isinstance(lock, dict) and SHA256.fullmatch(str(lock.get("sha256")))):
            problems.append(f"{here}: no Cargo.lock sha256")
        elif lock.get("pruned"):
            pruned = _proof_text(files.get("lock_pruned"), folder, proof_files, problems, f"{here} lock_pruned",
                                 f"proofs/{key}/lock-pruned.txt")
            if lock["pruned"].get("added_or_changed") != 0 or pruned is None:
                problems.append(f"{here}: the pruned Cargo.lock must come with lock-pruned.txt and no added or changed entry")
        if not (isinstance(item.get("no_default_features"), bool) and item.get("features_from")
                and str(item.get("cargo_version", "")).startswith("cargo ")):
            problems.append(f"{here}: features_from or cargo --version is missing")
    if built is not any_listed and not problems:
        problems.append(f"{label}: built is {built}, the aarch64 trees say {any_listed}")
    return problems


def _objc2_problems(name: str, version: str, mine: list[dict], folder: Path) -> list[str]:
    label = f"{name} {version}"
    problems = []
    texts = [entry for entry in mine if entry.get("role") == "licence-text"]
    overviews = [entry for entry in mine if entry.get("role") == "overview"]
    if not overviews or any(entry.get("sha256") != OVERVIEW_SHA256 for entry in overviews):
        problems.append(f"{label}: the repository's LICENSE.md overview is missing, or is not the one of sha256 {OVERVIEW_SHA256}")
    if not texts:
        return problems + [f"{label}: no MIT text (option b)"]
    for entry in texts:
        if entry.get("chosen") != "MIT" or "MIT" not in entry.get("text_of", []):
            problems.append(f"{label}: the chosen licence is not MIT, or the file is not the MIT text")
        if entry.get("apple_sdk_caveat") != APPLE_SDK_CAVEAT:
            problems.append(f"{label}: apple_sdk_caveat is not the overview's lines 9 and 20")
        if entry.get("caveat_note") != CAVEAT_NOTE:
            problems.append(f"{label}: caveat_note is not the ruled sentence")
        if not isinstance(entry.get("authors"), list):
            problems.append(f"{label}: authors is missing")
        source = entry.get("text_source") if isinstance(entry.get("text_source"), dict) else {}
        commit = (source.get("overview") or {}).get("commit")
        if source.get("statement") != f"LICENSE.md at {commit} + SPDX MIT" or not commit or not (source.get("spdx") or {}).get("tag"):
            problems.append(f"{label}: text_source is not 'LICENSE.md at <commit> + SPDX MIT' with the SPDX tag")
        data = (folder / entry["path"]).read_bytes() if (folder / entry["path"]).is_file() else b""
        search = entry.get("copyright_search") if isinstance(entry.get("copyright_search"), dict) else {}
        found = [line for _, line in search.get("found", [])]
        if entry.get("copyright") == NO_COPYRIGHT:
            head, _, rest = data.partition(b"\n\n")
            if found or not head.startswith(b"No copyright line in ") or sha256_bytes(rest) != (source.get("spdx") or {}).get("sha256") \
                    or b"<year> <copyright holders>" not in rest:
                problems.append(f"{label}: 'no copyright line' but the file or the search says otherwise")
        elif entry.get("copyright") not in found or entry["copyright"].encode("utf-8") not in data:
            problems.append(f"{label}: the copyright line {entry.get('copyright')!r} was not found in the crate or its repository")
    return problems


def _hf_hub_problems(mine: list[dict]) -> list[str]:
    problems = []
    check = mine[0].get("notice_check")
    if not isinstance(check, dict):
        return ["hf-hub 0.4.1: the NOTICE check is not recorded"]
    archive, repository = check.get("archive") or {}, check.get("repository") or {}
    if archive.get("names") != list(NOTICE_NAMES) or not isinstance(archive.get("found"), list):
        problems.append("hf-hub 0.4.1: the NOTICE check of the crate archive does not name NOTICE, NOTICE.md and NOTICE.txt")
    checked = repository.get("checked")
    if not (isinstance(checked, list) and [item.get("name") for item in checked] == list(NOTICE_NAMES)
            and all(item.get("status") in (200, 404) for item in checked) and repository.get("commit")):
        problems.append("hf-hub 0.4.1: the NOTICE check of the repository does not name the three files with their status at a commit")
    else:
        shipped = {entry["source"].get("member") for entry in mine if entry.get("role") == "notice"}
        for item in checked:
            if item["status"] == 200 and item["name"] not in shipped:
                problems.append(f"hf-hub 0.4.1: {item['name']} exists in the repository and does not ship")
        for found in archive.get("found", []):
            if found.rsplit("/", 1)[-1] not in {entry["path"].rsplit("/", 1)[-1] for entry in mine if entry.get("role") == "notice"}:
                problems.append(f"hf-hub 0.4.1: the crate archive has {found}, which must ship")
    source = mine[0].get("text_source") if isinstance(mine[0].get("text_source"), dict) else {}
    if not (source.get("identical_at") or {}).get("commit") or not source.get("crate_sha256"):
        problems.append("hf-hub 0.4.1: text_source does not name the crate text and the repository commit it was compared with")
    return problems


def wheel_version_problem(runtime: Path, wheel: str) -> "str | None":
    """None when the dist-info of the wheel (``name version``) is in the tree with that version; else the sentence."""
    name, _, version = wheel.partition(" ")
    site = runtime / _runtime_site(runtime)
    normal = re.sub(r"[-_.]+", "_", name).lower()
    found = sorted(path.name[: -len(".dist-info")].split("-", 1)[1] for path in site.glob("*.dist-info")
                   if re.sub(r"[-_.]+", "_", path.name.split("-", 1)[0]).lower() == normal and "-" in path.name)
    if version in found:
        return None
    if found:
        return f"upstream texts are for {wheel}, the tree has {name} {', '.join(found)}"
    return f"upstream texts are for {wheel}, the tree has no dist-info of {name}"


def owner_problem(runtime: Path, owner: "tuple[str, str]") -> "str | None":
    """None when the tree has the wheel (its dist-info) or the runtime part (its folder) of *owner* at that version; else the sentence."""
    kind, label = owner
    if kind == "wheel":
        return wheel_version_problem(runtime, label)
    name, _, version = label.partition(" ")
    if name not in RUNTIME_PARTS:
        return f"upstream texts are for the runtime part {label}, which is not a known part"
    folder, pattern = RUNTIME_PARTS[name]
    if (runtime / folder / pattern.format(version=version)).is_dir():
        return None
    there = sorted(path.name for path in (runtime / folder).glob(pattern.format(version="*")) if path.is_dir()) if (runtime / folder).is_dir() else []
    if there:
        return f"upstream texts are for {label}, the tree has {', '.join(there)}"
    return f"upstream texts are for {label}, the tree has no {folder}/{pattern.format(version=version)} folder"


def _under(target: str, places: list) -> bool:
    """Whether *target* is one of *places* or lies in a folder of them (a place that ends in / names a folder)."""
    return any(isinstance(place, str) and (target == place.rstrip("/") or target.startswith(place.rstrip("/") + "/")) for place in places)


def upstream_entry_problems(label: str, entry: dict, text: dict, target: Path) -> list[str]:
    """What the rules for one upstream entry say: its fields against the input's, its cut, its licence rules."""
    problems = pin_problems(label, entry)
    if entry.get("cut") != text.get("cut"):
        problems.append(f"{label}: the cut of the index is {entry.get('cut')!r}, upstream-texts.json has {text.get('cut')!r}")
    data = target.read_bytes() if target.is_file() else None
    if entry.get("cut") is not None and data is not None:
        wanted = entry["cut"]["to_line"] - entry["cut"]["from_line"] + 1
        if len(sed_lines(data)) != wanted:
            problems.append(f"{label}: the cut is lines {entry['cut']['from_line']}-{entry['cut']['to_line']} ({wanted} lines), the stored text has {len(sed_lines(data))}")
    if data is not None and not upstream_words_ok(entry, data):
        problems.append(f"{label}: the words of the text are {entry.get('text_of')}, not {entry.get('licence')}")
    licence = entry.get("licence")
    if isinstance(licence, str) and not licence.startswith("LicenseRef-"):
        try:
            if MPL_ID in expression_ids(licence):
                if not (isinstance(entry.get("mpl_source_form"), str) and entry["mpl_source_form"]) or entry.get("notice_table") != MPL_TABLE:
                    problems.append(f"{label}: {licence} needs mpl_source_form (where the source form is) and notice_table {MPL_TABLE!r}")
            problems += choice_problems(label, licence, [entry], set(entry.get("text_of") or []))
        except ThirdPartyError as error:
            problems.append(f"{label}: {error}")
    return problems


MPL_ID = "MPL-2.0"


def upstream_problems(runtime: Path, folder: Path, entries: list[dict], upstream: Path) -> list[str]:
    """The upstream texts of the index against upstream-texts.json and the tree: every text of the input is in the index
    (url, file, sha256, cut), every entry's ``inside`` exists in the tree, the wheel's dist-info has the version named in
    ``wheel`` (a runtime part has its folder at its version), the pin is a full commit (or, without git, the archive's sha256),
    the words of the text are its licence, a cut has its lines; every part of ``compiled_in`` has its text (an upstream entry of
    that component inside that binary, or a file of the wheel that contains the name, or ``none`` and why), a file of a directory
    binary is a part, open or empty."""
    try:
        document = load_upstream(upstream)
    except ThirdPartyError as error:
        return [str(error)]
    problems: list[str] = []
    mine = [entry for entry in entries if entry.get("kind") == "upstream"]
    wanted = {}
    for text in document["texts"]:
        found = [entry for entry in mine if entry.get("url", entry.get("source", {}).get("url")) == text["url"] and entry.get("file") == text["file"]
                 and entry.get("component") == text["component"] and entry.get("sha256") == text["sha256"]]
        if not found:
            problems.append(f"{text['component']} {text['file']}: upstream-texts.json has it and the index has no such entry")
        wanted[id(found[0]) if found else None] = text
    owners = set()
    for entry in mine:
        label = f"{entry.get('component')} {entry.get('file')}"
        owner = owner_of(entry)
        owners.add(owner)
        for path in entry.get("inside", []):
            if not (runtime / path).exists():
                problems.append(f"{label}: {path} is not in the tree")
        if owner is None:
            problems.append(f"{label}: no wheel and no runtime_part")
        else:
            sentence = owner_problem(runtime, owner)
            if sentence:
                problems.append(f"{label}: {sentence}")
        text = wanted.get(id(entry)) or {}
        problems += upstream_entry_problems(label, entry, text, folder / str(entry.get("path")))
    for owner in sorted(o for o in owners if o is not None):
        if not any((owner_of(item) or ("wheel", key)) == owner for key, item in document["compiled_in"].items()):
            problems.append(f"{owner[1]}: has upstream texts and no compiled_in list")
    for key, item in sorted(document["compiled_in"].items()):
        owner = owner_of(item) or ("wheel", key)
        where = f"{key} compiled_in"
        sentence = owner_problem(runtime, owner)
        if sentence:
            problems.append(f"{where}: {sentence}")
            continue
        binary = item.get("binary")
        if not isinstance(binary, str) or not (runtime / binary).exists():
            problems.append(f"{where}: the binary {binary!r} is not in the tree")
            continue
        site = runtime / _runtime_site(runtime)
        for part in item.get("parts", []):
            label = f"{where}: {part.get('part')}"
            target = part.get("binary", binary)
            if not isinstance(target, str) or not (runtime / target).exists():
                problems.append(f"{label}: the binary {target!r} is not in the tree")
            how = part.get("text")
            if how == "upstream":
                found = [entry for entry in mine if entry.get("component") == part.get("component") and owner_of(entry) == owner
                         and _under(target, entry.get("inside", [])) and (part.get("file") is None or entry.get("file") == part["file"])]
                if not found:
                    problems.append(f"{label}: a text of the part is 'upstream' and the index has no upstream entry of "
                                    f"{part.get('component')!r}{' ' + part['file'] if part.get('file') else ''} inside {target}")
                elif isinstance(part.get("named_as"), str) and not any(_squash(part["named_as"]) in _squash(str(entry.get("component"))) for entry in found):
                    problems.append(f"{label}: named_as {part['named_as']!r} is not in the name of the entry {part.get('component')!r}")
            elif how == "none":
                if not (isinstance(part.get("why"), str) and part["why"]):
                    problems.append(f"{label}: text is 'none' and says no why")
            elif isinstance(how, str) and how.startswith("wheel:"):
                relative = how[len("wheel:"):]
                try:
                    safe_relative(relative, label)
                    named = part.get("named_as")
                    text = (site / relative).read_text(encoding="utf-8", errors="replace") if (site / relative).is_file() else None
                except ThirdPartyError as error:
                    problems.append(str(error))
                    continue
                if text is None:
                    problems.append(f"{label}: {relative} is not in the tree")
                elif not isinstance(named, str) or not named or named not in text:
                    problems.append(f"{label}: {relative} does not contain {named!r}")
            else:
                problems.append(f"{label}: text is {how!r}, neither 'upstream', 'none' nor 'wheel:<path>'")
            if not part.get("checked_by"):
                problems.append(f"{label}: no checked_by (how it is known to be compiled in)")
        for part in item.get("not_compiled_in", []):
            if not part.get("part") or not part.get("checked_by"):
                problems.append(f"{where}: a not_compiled_in part needs part and checked_by")
        for part in item.get("empty", []):
            target = part.get("binary")
            if not (isinstance(target, str) and (runtime / target).exists() and isinstance(part.get("why"), str) and part["why"]):
                problems.append(f"{where}: an empty part needs a binary of the tree and why")
        if (runtime / binary).is_dir():
            named = ({part.get("binary") for part in item.get("parts", [])} | {part.get("binary") for part in item.get("open", [])}
                     | {part.get("binary") for part in item.get("empty", [])})
            for file in sorted((runtime / binary).iterdir()):
                relative = file.relative_to(runtime).as_posix()
                if file.is_file() and relative not in named:
                    problems.append(f"{where}: {relative} is neither a part nor open")
    return problems


def cover(runtime: Path, folder: Path, rust_crates: Path | None = None, deps: Path = DEPS, upstream: Path | None = None) -> list[str]:
    """Why the index does not cover *runtime* (empty: it does)."""
    try:
        entries = read_index(folder)
        crates = tree_crates(runtime, rust_crates)
    except (ThirdPartyError, ValueError, OSError) as error:
        return [str(error)]
    entries = [entry for entry in entries if isinstance(entry, dict)]
    problems: list[str] = []
    listed: dict[tuple[str, str], str] = {}
    if (folder / "proofs" / PROOFS_JSON).is_file():
        try:  # the crates that a module's cargo tree adds to those its binary names
            listed = add_listed_crates(load_proofs(folder / "proofs"), crates)
        except (ThirdPartyError, KeyError, ValueError, OSError) as error:
            problems.append(f"proofs/{PROOFS_JSON}: {error}")
    std_document = None
    try:
        std_document = load_rust_std(folder / "proofs")
        if std_document is not None:
            add_std_crates(std_document, runtime, crates, listed)
        elif rust_commits_of_tree(runtime):
            problems.append(f"proofs/{RUST_STD}: the tree has Rust modules and the folder has no std proofs")
    except (ThirdPartyError, KeyError, ValueError, OSError) as error:
        problems.append(f"proofs/{RUST_STD}: {error}")
    by_crate: dict[tuple[str, str], list[dict]] = {}
    bundled: dict[tuple[str, str], list[dict]] = {}
    not_built: dict[tuple[str, str], list[dict]] = {}
    proof_files = {entry["path"]: entry["sha256"] for entry in entries if entry.get("kind") == "proof"}
    proof_commands_of = {entry["path"]: (entry.get("source") or {}).get("command") for entry in entries if entry.get("kind") == "proof"}
    for entry in entries:
        if entry.get("kind") == "not-built":
            not_built.setdefault((entry.get("component"), entry.get("version")), []).append(entry)
        if entry.get("kind") == "crate":
            by_crate.setdefault((entry.get("component"), entry.get("version")), []).append(entry)
        elif entry.get("kind") == "bundled-c":
            bundled.setdefault(tuple(str(entry.get("bundled_in")).split(" ", 1)), []).append(entry)
    for (name, version), where in sorted(crates.items()):
        mine = by_crate.get((name, version), [])
        if not mine:
            exempt = not_built.get((name, version), [])
            if exempt and all(entry.get("built") is False for entry in exempt):
                problems += built_proof_problems(name, version, exempt, where, folder, proof_files, proof_commands_of)
                if exempt[0]["inside"] != where["files"]:
                    problems.append(f"{name} {version}: the index says it is in {exempt[0]['inside']}, the tree says {where['files']}")
            else:
                problems.append(f"{name} {version}: no licence text in the index (in {', '.join(where['files'])})")
            continue
        if any("built" in entry or "built_proof" in entry for entry in mine):
            problems += built_proof_problems(name, version, mine, where, folder, proof_files, proof_commands_of)
        elif name in OBJC2_GROUP or (name, version) == HF_HUB_OLD:
            problems.append(f"{name} {version}: no built and built_proof: the crate has to be shown built or not built")
        if mine[0].get("built") is True and name in OBJC2_GROUP:
            problems += _objc2_problems(name, version, mine, folder)
        if mine[0].get("built") is True and (name, version) == HF_HUB_OLD:
            problems += _hf_hub_problems(mine)
        for entry in mine:
            if entry["inside"] != where["files"]:
                problems.append(f"{name} {version}: the index says it is in {entry['inside']}, the tree says {where['files']}")
                break
        if any(entry.get("listed_by") != listed.get((name, version)) for entry in mine):
            problems.append(f"{name} {version}: listed_by is {mine[0].get('listed_by')!r}, the proofs say {listed.get((name, version))!r}")
        expression = mine[0]["licence"]
        have = {identifier for entry in mine for identifier in entry["text_of"]}
        loose = any(not entry["text_of"] for entry in mine if entry.get("role") != "overview")
        try:
            if not covered(expression, have, loose):
                problems.append(f"{name} {version}: {expression!r} names {', '.join(missing_ids(expression, have))}, "
                                f"which no text of the index is")
        except ThirdPartyError as error:
            problems.append(f"{name} {version}: {error}")
        if mine[0].get("built") is not False:
            problems += choice_problems(f"{name} {version}", expression, mine, have)
            if gpl_options(expression) and "built" not in mine[0] and not all(
                    entry.get("treated_as_built") is True and isinstance(entry.get("why"), str) and entry["why"] for entry in mine):
                problems.append(f"{name} {version}: has no cargo tree proof, so it needs treated_as_built and why")
        libraries = set(mine[0].get("bundles_c") or [])
        if name in REQUIRED_BUNDLED:
            libraries.add(REQUIRED_BUNDLED[name])
        for library in sorted(libraries):
            texts = [entry for entry in bundled.get((name, version), []) if entry.get("component") == library]
            if not texts:
                problems.append(f"{name} {version}: bundles the C library {library}, and the index has no licence text of it")
                continue
            if name == "zstd-sys" and not all(entry.get("option") == "BSD-3-Clause" for entry in texts):
                problems.append(f"{name} {version}: the zstd entry does not name the option BSD-3-Clause")
            licence = texts[0]["licence"]
            have_c = {identifier for entry in texts for identifier in entry["text_of"]}
            problems += choice_problems(f"{name} {version} {library}", licence, texts, have_c)
            problems += c_version_problems(name, version, texts)
            if not covered(licence, have_c, any(not entry["text_of"] for entry in texts)):
                problems.append(f"{name} {version}: {library} is {licence!r}; its texts name {sorted(have_c)}")
        if name in ORIGIN_REQUIRED and not all(
                isinstance(entry.get("origin"), dict) and entry["origin"].get("repository") for entry in mine):
            problems.append(f"{name} {version}: the entry does not record where the bundled C++ code comes from (origin)")
        if name in ORIGIN_REQUIRED:
            if not all(isinstance(entry.get("origin"), dict) and entry["origin"].get("statement") == ESAXX_STATEMENT for entry in mine):
                problems.append(f"{name} {version}: origin.statement is not Compliance's sentence")
            blocks = [entry for entry in mine if entry.get("role") == "embedded-notice"]
            for path in ESAXX_FILES:
                if not any(entry["source"].get("member", "").endswith("/" + path) and "MIT" in entry["text_of"] for entry in blocks):
                    problems.append(f"{name} {version}: the MIT licence comment block of {path} is not in the index")
        for entry in mine:
            source = entry["source"]
            if source.get("no_text_in_archive") and not (source.get("commit") and source.get("url") and entry["sha256"]):
                problems.append(f"{name} {version}: a text taken from a repository must name url and commit")
    for entry in entries:
        problems += commit_problems(str(entry.get("path")), entry)
    if std_document is not None:
        problems += rust_std_cover_problems(runtime, folder, entries, std_document)
    if upstream:
        problems += upstream_problems(runtime, folder, entries, upstream)
    pins = json.loads(deps.read_text(encoding="utf-8"))["sources"]
    for key, (component, names, licence) in SWAPS.items():
        pin = pins[key]
        mine = [entry for entry in entries if entry.get("kind") == "native-swap" and entry.get("component") == component
                and entry.get("version") == pin["version"]]
        if not mine:
            problems.append(f"{component} {pin['version']}: the native swap has no entry in the index")
            continue
        for member in names:
            if not any(entry["source"].get("member", "").endswith("/" + member) for entry in mine):
                problems.append(f"{component} {pin['version']}: the text {member} is not in the index")
        have = {identifier for entry in mine for identifier in entry["text_of"]}
        if not covered(licence, have, False):
            problems.append(f"{component} {pin['version']}: {licence!r} names {', '.join(missing_ids(licence, have))}, which no text of the index is")
        for entry in mine:
            if entry["source"].get("sha256") != pin["sha256"]:
                problems.append(f"{component} {pin['version']}: {entry['path']} was read from an archive that is not the deps.json pin")
    for identifier in GPL_FILES:
        mine = [entry for entry in entries if entry.get("kind") == "text" and entry.get("component") == identifier]
        if not mine or identifier not in mine[0].get("text_of", []):
            problems.append(f"{identifier}: the licence text is not in the index")
    return problems


def swap_copy_problems(folder: Path, copies: Path) -> list[str]:
    """The licence copies of the native swaps (``COPIES/<library>-<version>/<file>``) against the index."""
    try:
        entries = read_index(folder)
    except ThirdPartyError as error:
        return [str(error)]
    problems: list[str] = []
    if not copies.is_dir():
        return [f"{copies}: the licence copies of the native swaps are missing"]
    wanted: dict[str, str] = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("kind") == "native-swap":
            wanted[f"{entry['component']}-{entry['version']}/{entry['source']['member'].split('/', 1)[1]}"] = entry["sha256"]
    present = {}
    for target in sorted(copies.rglob("*")):
        if target.is_file():
            present[target.relative_to(copies).as_posix()] = sha256_bytes(target.read_bytes())
    for relative, digest in sorted(present.items()):
        if relative not in wanted:
            problems.append(f"{relative}: a licence copy of a swap that the index does not name")
        elif wanted[relative] != digest:
            problems.append(f"{relative}: differs from the file of the index (sha256 {digest}, index {wanted[relative]})")
    libraries = {relative.split("/")[0] for relative in present}
    for relative in sorted(wanted):
        if relative.split("/")[0] in libraries and relative not in present:
            problems.append(f"{relative}: in the index but not among the licence copies")
    if not libraries:
        problems.append(f"{copies}: holds no licence copy of a native swap")
    return problems


def report(folder: Path) -> str:
    entries = read_index(folder)
    lines = []
    components: dict[tuple[str, str, str], dict] = {}
    for entry in entries:
        key = (entry["kind"], entry["component"], entry["version"])
        components.setdefault(key, {"licence": entry["licence"], "no_text": False, "paths": set()})
        components[key]["paths"].add(entry["path"])
        components[key]["no_text"] = components[key]["no_text"] or bool(entry["source"].get("no_text_in_archive"))
    crates = {key: value for key, value in components.items() if key[0] == "crate"}
    counts: dict[str, int] = {}
    for value in crates.values():
        counts[value["licence"]] = counts.get(value["licence"], 0) + 1
    lines.append(f"{len(entries)} entries, {len({e['path'] for e in entries})} files, {len(crates)} crate versions")
    lines.append("crate versions per licence expression:")
    for expression, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"  {count:4d}  {expression}")
    lines.append("copyleft in the expression:")
    for (kind, name, version), value in sorted(components.items()):
        if COPYLEFT.search(value["licence"]):
            lines.append(f"  {kind} {name} {version}: {value['licence']}")
    lines.append("no text in the archive (taken from the repository at the commit):")
    for (kind, name, version), value in sorted(components.items()):
        if value["no_text"]:
            lines.append(f"  {name} {version}")
    return "\n".join(lines)


# -- command line ---------------------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    gather = commands.add_parser("collect")
    gather.add_argument("--runtime", type=Path, required=True)
    gather.add_argument("--out", type=Path, required=True)
    gather.add_argument("--cache", type=Path, help="keep every answer here, so a second run needs no network")
    gather.add_argument("--rust-crates", type=Path)
    gather.add_argument("--swaps-dir", type=Path, required=True, help="the pinned source archives of the native swaps")
    gather.add_argument("--gcc-dir", type=Path, required=True, help="gcc-13.4.0.tar.xz and its sha512.sum")
    gather.add_argument("--proofs", type=Path, help="the folder of cargo outputs per module (proofs.json): which crates are built")
    gather.add_argument("--upstream", type=Path, default=UPSTREAM, help="upstream-texts.json: the upstream texts of parts compiled into wheels")
    verify = commands.add_parser("check")
    verify.add_argument("folder", type=Path)
    covers = commands.add_parser("cover")
    covers.add_argument("--runtime", type=Path, required=True)
    covers.add_argument("--rust-crates", type=Path)
    covers.add_argument("--upstream", type=Path, default=UPSTREAM)
    covers.add_argument("folder", type=Path)
    copies = commands.add_parser("copies")
    copies.add_argument("folder", type=Path)
    copies.add_argument("copies", type=Path)
    summary = commands.add_parser("report")
    summary.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "collect":
            fetch = cached(http_fetch, args.cache) if args.cache else http_fetch
            entries, unresolved = collect(args.runtime, args.out, fetch, rust_crates=args.rust_crates,
                                          swaps_dir=args.swaps_dir, gcc_dir=args.gcc_dir, proofs=args.proofs, upstream=args.upstream)
            print(f"{len(entries)} entries written to {args.out}")
            for line in unresolved:
                print(f"UNRESOLVED {line}", file=sys.stderr)
            return 3 if unresolved else 0
        if args.command == "report":
            print(report(args.folder))
            return 0
        if args.command == "check":
            problems = check(args.folder)
        elif args.command == "cover":
            problems = check(args.folder) + cover(args.runtime, args.folder, args.rust_crates, upstream=args.upstream)
        else:
            problems = swap_copy_problems(args.folder, args.copies)
    except ThirdPartyError as error:
        print(f"third_party.py: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"third_party.py {args.command}: {problem}", file=sys.stderr)
    if not problems:
        print(f"third_party.py {args.command}: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

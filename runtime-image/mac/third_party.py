#!/usr/bin/env python3
"""The licence folder of the Mac runtime image: ``runtime/licenses/`` (``licenses/`` in the runtime tree).

It holds the licence texts that do not already ship in a Python package's ``*.dist-info`` directory: the Rust crates
compiled into the extension modules, the C libraries bundled inside ``-sys`` crates, the three native swaps and the
GPL texts that the LGPL and GPL rows need. The same bytes live in core at ``runtime-image/mac/third-party/``.

  collect --runtime TREE --out DIR --swaps-dir DIR --gcc-dir DIR [--cache DIR]
                                                   network, run once: reads the crate list of the tree
                                                   (supply_chain.collect_crates), fetches every crate, checks its
                                                   cksum, copies the licence files byte for byte, writes index.json
  check DIR                                        offline: every file of the index exists with its sha256 and no
                                                   file is there that the index does not name
  cover --runtime TREE DIR                         offline: every registry crate version of the tree and every swap
                                                   has an entry; AND expressions have all their texts; the C
                                                   libraries bundled in -sys crates and the GPL texts are present
  copies DIR COPIES                                offline: the licence copies of the native swaps (native_swaps.py
                                                   writes them next to the build) are the files of the index
  report DIR                                       offline: counts per licence expression and the lists a reviewer
                                                   needs (copyleft, no text in the archive)

Network, only through ``fetch``: static.crates.io, index.crates.io and raw.githubusercontent.com, with the User-Agent
``osv-triage`` and nothing else. Downloaded archives are untrusted data: they are read with tarfile, member by member,
and never extracted.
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
ALLOWED_HOSTS = ("static.crates.io", "index.crates.io", "raw.githubusercontent.com")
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
BUNDLED = {
    "zstd-sys": {"licence": "BSD-3-Clause OR GPL-2.0-only", "option": "BSD-3-Clause"},
    "onig_sys": {"licence": "BSD-2-Clause"},
    "aws-lc-sys": {"licence": None},
}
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
KINDS = {"crate", "bundled-c", "native-swap", "text"}


class ThirdPartyError(Exception):
    """A refusal; the message names the thing."""


Fetch = Callable[[str], "bytes | None"]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- network ----------------------------------------------------------------------------------------------------

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect could leave the three hosts
        return None


def http_fetch(url: str) -> "bytes | None":
    """GET *url* (https, one of the three hosts, the User-Agent and nothing else). None for a 404."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        raise ThirdPartyError(f"{url}: only https://{', https://'.join(ALLOWED_HOSTS)} may be read")
    opener = build_opener(_NoRedirect)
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


def read_crate(data: bytes, name: str, version: str) -> dict:
    """What the index needs of one crate archive, read without extracting: ``toml`` (Cargo.toml), ``vcs``
    (.cargo_vcs_info.json or None), ``texts`` (root licence files and the license-file: path -> bytes),
    ``c_dirs`` ({dir: {path: bytes}} for the directories with C or C++ sources of a -sys crate) and ``c_files`` (the
    paths of every C or C++ file)."""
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
            git = vcs.get("git")
            if git is not None:
                sha1 = git.get("sha1") if isinstance(git, dict) else None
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
        extra = {}
        if name in ORIGIN_REQUIRED:
            for path in members:
                if path in ("README.md", "Cargo.toml") or path.endswith((".cpp", ".hxx", ".hpp", ".h")):
                    extra[path] = _read(tar, members[path], label) if members[path].size <= 4_000_000 else b""
    return {"toml": manifest, "vcs": vcs, "texts": texts, "c_dirs": c_dirs, "c_files": c_files, "extra": extra}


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
    no entry names; the array is sorted by path."""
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
    if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        raise ThirdPartyError(f"{commit}: not a commit")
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
        "crate_repository": manifest["package"].get("repository"),
        "copyright_in_sources": {key: sorted(set(value)) for key, value in sorted(notices.items())},
    }


def collect(runtime: Path, out: Path, fetch: Fetch, *, rust_crates: Path | None = None, deps: Path = DEPS,
            swaps_dir: Path | None = None, gcc_dir: Path | None = None) -> tuple[list[dict], list[str]]:
    """Fetch and write the licence folder. Returns the entries and the crates that no text was found for."""
    crates = tree_crates(runtime, rust_crates)
    site = _runtime_site(runtime)
    entries: list[dict] = []
    files: dict[str, bytes] = {}
    unresolved: list[str] = []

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
        info = read_crate(data, name, version)
        package = info["toml"]["package"]
        expression = package.get("license")
        if not expression:
            raise ThirdPartyError(f"{name} {version}: Cargo.toml declares no license (license-file only): decide by hand")
        archive = {"kind": "crate", "url": crate_url(name, version), "sha256": digest}
        origin = _esaxx_origin(info["extra"], info["toml"]) if name in ORIGIN_REQUIRED else None
        bundles = sorted(info["c_dirs"])
        common = {"bundles_c": bundles or None, "origin": origin}
        for path, text in info["texts"].items():
            add(_entry(f"crates/{name}-{version}/{path}", name, version, "crate", expression, text, where["files"],
                       {**archive, "member": f"{name}-{version}/{path}"}, **common), text)
        have = {identifier for text in info["texts"].values() for identifier in identify(text)}
        if not covered(expression, have, False):
            # No text of the archive (or none that is the licence's own words): the repository at the commit of
            # .cargo_vcs_info.json. A text that is only a pointer ("../LICENSE") does not count.
            vcs, repository = info["vcs"], package.get("repository")
            commit = (vcs or {}).get("git", {}).get("sha1")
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
                    unresolved.append(f"{name} {version}: no licence file in the archive or in {repository} at {commit}")
                    continue
        mine = [entry for entry in entries if entry["kind"] == "crate" and (entry["component"], entry["version"]) == (name, version)]
        have = {identifier for entry in mine for identifier in entry["text_of"]}
        if not covered(expression, have, any(not entry["text_of"] for entry in mine)):
            unresolved.append(f"{name} {version}: {expression!r} names {', '.join(missing_ids(expression, have))}, no text of which was found")
        for directory, texts in sorted(info["c_dirs"].items()):
            known = BUNDLED.get(name, {})
            if not texts:
                unresolved.append(f"{name} {version}: C sources in {directory}/ but no licence file beside them")
                continue
            identified = [i for text in texts.values() for i in identify(text)]
            derived = " AND ".join(dict.fromkeys(identified)) or expression
            licence = known["licence"] or expression if "licence" in known else derived
            for path, text in texts.items():
                add(_entry(f"crates/{name}-{version}/{path}", directory, version, "bundled-c", licence, text,
                           where["files"], {**archive, "member": f"{name}-{version}/{path}"},
                           bundled_in=f"{name} {version}", option=known.get("option")), text)
    _collect_swaps(runtime, site, deps, swaps_dir, add)
    _collect_gpl(runtime, site, gcc_dir, add)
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


# -- cover --------------------------------------------------------------------------------------------------------------

def cover(runtime: Path, folder: Path, rust_crates: Path | None = None, deps: Path = DEPS) -> list[str]:
    """Why the index does not cover *runtime* (empty: it does)."""
    try:
        entries = read_index(folder)
        crates = tree_crates(runtime, rust_crates)
    except (ThirdPartyError, ValueError, OSError) as error:
        return [str(error)]
    entries = [entry for entry in entries if isinstance(entry, dict)]
    problems: list[str] = []
    by_crate: dict[tuple[str, str], list[dict]] = {}
    bundled: dict[tuple[str, str], list[dict]] = {}
    for entry in entries:
        if entry.get("kind") == "crate":
            by_crate.setdefault((entry.get("component"), entry.get("version")), []).append(entry)
        elif entry.get("kind") == "bundled-c":
            bundled.setdefault(tuple(str(entry.get("bundled_in")).split(" ", 1)), []).append(entry)
    for (name, version), where in sorted(crates.items()):
        mine = by_crate.get((name, version), [])
        if not mine:
            problems.append(f"{name} {version}: no licence text in the index (in {', '.join(where['files'])})")
            continue
        for entry in mine:
            if entry["inside"] != where["files"]:
                problems.append(f"{name} {version}: the index says it is in {entry['inside']}, the tree says {where['files']}")
                break
        expression = mine[0]["licence"]
        have = {identifier for entry in mine for identifier in entry["text_of"]}
        loose = any(not entry["text_of"] for entry in mine)
        try:
            if not covered(expression, have, loose):
                problems.append(f"{name} {version}: {expression!r} names {', '.join(missing_ids(expression, have))}, "
                                f"which no text of the index is")
        except ThirdPartyError as error:
            problems.append(f"{name} {version}: {error}")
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
            if not covered(licence, have_c, any(not entry["text_of"] for entry in texts)):
                problems.append(f"{name} {version}: {library} is {licence!r}; its texts name {sorted(have_c)}")
        if name in ORIGIN_REQUIRED and not all(
                isinstance(entry.get("origin"), dict) and entry["origin"].get("repository") for entry in mine):
            problems.append(f"{name} {version}: the entry does not record where the bundled C++ code comes from (origin)")
        for entry in mine:
            source = entry["source"]
            if source.get("no_text_in_archive") and not (source.get("commit") and source.get("url") and entry["sha256"]):
                problems.append(f"{name} {version}: a text taken from a repository must name url and commit")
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
    verify = commands.add_parser("check")
    verify.add_argument("folder", type=Path)
    covers = commands.add_parser("cover")
    covers.add_argument("--runtime", type=Path, required=True)
    covers.add_argument("--rust-crates", type=Path)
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
                                          swaps_dir=args.swaps_dir, gcc_dir=args.gcc_dir)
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
            problems = check(args.folder) + cover(args.runtime, args.folder, args.rust_crates)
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

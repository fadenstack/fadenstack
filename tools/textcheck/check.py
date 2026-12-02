#!/usr/bin/env python3
"""The text check: wording that must not ship, wording to check against the code, and release-only markers.

The patterns come from `patterns.toml` beside this file (schema 1, described in its head; the contents are
the maintainers'). More pattern files can be added with --extra-patterns: each keeps its own [sets]. A repository's
allow-list (`tools/textcheck/allow.toml`, kept by hand) records the hits a person checked, each with its reason:

    [[allow]]
    rule = "absolute-words"            # the rule's id (required)
    path = "docs/chat-panel.md"        # a glob relative to the repository root (required)
    text = "never leaves the device"   # optional: only hits on a line that contains this text
    pattern = '\\bnever\\b'              # optional: only hits of this pattern, as written in the pattern file
    reason = "Checked against ApprovalFloor.cs (destructiveOrUnclassified)."   # required

Which files are read: the files of a git checkout (tracked, plus untracked ones git does not ignore), or every file of
a folder that is not a checkout; --rev reads a commit instead of the working tree, --since only the files changed since
a commit, --files only the files named. --review-since reports review prompts only on lines changed since a commit
(a release tag, say), so they follow new text; fail hits are always reported in full.

Exit codes, for CI and hooks:
    0  nothing open
    1  a fail hit (or a release hit with --release, or a release note without its sections)
    2  a usage error or a pattern or allow file that cannot be read
    3  review prompts are open, and nothing failed
With --warn-only every hit is reported as a warning and the exit code is 0 (2 stays 2).

Standard library only; Python 3.11 or newer (tomllib).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info < (3, 11):  # pragma: no cover - checked before anything else runs
    sys.stderr.write("textcheck needs Python 3.11 or newer (tomllib).\n")
    sys.exit(2)

import tomllib

SCHEMA = 1
LEVELS = ("fail", "review", "release")
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_REVIEW = 0, 1, 2, 3
MAX_BYTES = 10 * 1024 * 1024
RULE_KEYS = {"id", "level", "patterns", "case", "files", "exempt", "markdown_outside_code", "message"}
TOP_KEYS = {"schema", "sets", "rule", "release_notes"}
ALLOW_KEYS = {"rule", "path", "text", "pattern", "reason"}
MARKDOWN_SUFFIXES = (".md", ".markdown")
# The release notes' sections and links (blocks/release.md); a [release_notes] table in a pattern file replaces them.
DEFAULT_SECTIONS = ["Security fixes", "New", "Fixed", "Known limitations"]
DEFAULT_MUST_CONTAIN = ["security@fadenstack.com", "fadenstack.com/support/"]


class ConfigError(Exception):
    """A pattern file, an allow-list or an option that cannot be used."""


def glob_regex(glob: str) -> re.Pattern[str]:
    """A glob relative to the repository root: `**/` spans any number of folders (also none), `*` and `?` one name."""
    out: list[str] = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:[^/]*/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.DOTALL)


@dataclass
class FileSet:
    name: str
    globs: list[re.Pattern[str]]

    def matches(self, path: str) -> bool:
        return any(g.match(path) for g in self.globs)


@dataclass
class Rule:
    id: str
    level: str
    message: str
    patterns: list[tuple[str, re.Pattern[str]]]
    files: list[FileSet]
    exempt: list[FileSet]
    markdown_outside_code: bool
    origin: str
    prefilter: re.Pattern[str] = field(init=False)

    def __post_init__(self) -> None:
        # One search over the whole file first: a file without any of the patterns is skipped line by line. It can
        # only let more through than the line-by-line match (\s may span lines), never less.
        flags = self.patterns[0][1].flags
        self.prefilter = re.compile("|".join(f"(?:{src})" for src, _ in self.patterns), flags)

    def applies(self, path: str, release: bool) -> bool:
        if self.level == "release" and not release:
            return False
        return any(s.matches(path) for s in self.files) and not any(s.matches(path) for s in self.exempt)


@dataclass
class PatternFile:
    path: Path
    rules: list[Rule]
    sections: list[str] | None = None
    must_contain: list[str] | None = None


@dataclass
class Hit:
    path: str
    line_no: int
    col: int
    rule: Rule
    pattern: str
    found: str
    line: str
    allowed_by: "AllowEntry | None" = None

    @property
    def fails(self) -> bool:
        return self.rule.level in ("fail", "release")


@dataclass
class AllowEntry:
    index: int
    rule: str
    path: re.Pattern[str]
    path_text: str
    text: str | None
    pattern: str | None
    reason: str
    used: int = 0

    def allows(self, hit: Hit) -> bool:
        return (hit.rule.id == self.rule and bool(self.path.match(hit.path))
                and (self.text is None or self.text in hit.line)
                and (self.pattern is None or self.pattern == hit.pattern))


def _strings(value: object, what: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{what} must be a non-empty list of strings")
    return value


def load_patterns(path: Path, seen_ids: set[str] | None = None) -> PatternFile:
    """Reads one pattern file (schema 1). Unknown keys are refused, so a misspelt field never goes unnoticed."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    if data.get("schema") != SCHEMA:
        raise ConfigError(f"{path}: schema = {SCHEMA} is required")
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise ConfigError(f"{path}: unknown keys {sorted(unknown)}")
    sets: dict[str, FileSet] = {}
    raw_sets = data.get("sets", {})
    if not isinstance(raw_sets, dict):
        raise ConfigError(f"{path}: [sets] must be a table")
    for name, table in raw_sets.items():
        if not isinstance(table, dict) or set(table) != {"files"}:
            raise ConfigError(f"{path}: [sets.{name}] must hold only files = [...]")
        sets[name] = FileSet(name, [glob_regex(g) for g in _strings(table["files"], f"{path}: [sets.{name}] files")])
    seen = seen_ids if seen_ids is not None else set()
    rules: list[Rule] = []
    raw_rules = data.get("rule", [])
    if not isinstance(raw_rules, list):
        raise ConfigError(f"{path}: rules are written as [[rule]] tables")
    for number, raw in enumerate(raw_rules, 1):
        where = f"{path}: rule {number}"
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}: not a table")
        unknown = set(raw) - RULE_KEYS
        if unknown:
            raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
        rule_id = raw.get("id")
        if not isinstance(rule_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", rule_id):
            raise ConfigError(f"{where}: id must be kebab-case")
        where = f"{path}: rule {rule_id}"
        if rule_id in seen:
            raise ConfigError(f"{where}: the id is used twice")
        seen.add(rule_id)
        level = raw.get("level")
        if level not in LEVELS:
            raise ConfigError(f"{where}: level must be one of {', '.join(LEVELS)}")
        case = raw.get("case", False)
        outside = raw.get("markdown_outside_code", False)
        if not isinstance(case, bool) or not isinstance(outside, bool):
            raise ConfigError(f"{where}: case and markdown_outside_code are true or false")
        message = raw.get("message", "")
        if not isinstance(message, str):
            raise ConfigError(f"{where}: message must be a string")
        flags = 0 if case else re.IGNORECASE
        compiled = []
        for source in _strings(raw.get("patterns"), f"{where}: patterns"):
            try:
                compiled.append((source, re.compile(source, flags)))
            except re.error as e:
                raise ConfigError(f"{where}: pattern {source!r}: {e}") from e

        def resolve(key: str, default: list[str]) -> list[FileSet]:
            names = _strings(raw.get(key, default), f"{where}: {key}") if key in raw or default else []
            missing = [n for n in names if n not in sets]
            if missing:
                raise ConfigError(f"{where}: {key} names unknown sets {missing}")
            return [sets[n] for n in names]

        rules.append(Rule(rule_id, level, message, compiled, resolve("files", ["text"]), resolve("exempt", []),
                          outside, str(path)))
    notes = data.get("release_notes")
    sections = must = None
    if notes is not None:
        if not isinstance(notes, dict) or not set(notes) <= {"sections", "must_contain"}:
            raise ConfigError(f"{path}: [release_notes] holds sections and must_contain")
        sections = _strings(notes.get("sections", DEFAULT_SECTIONS), f"{path}: release_notes.sections")
        must = _strings(notes.get("must_contain", DEFAULT_MUST_CONTAIN), f"{path}: release_notes.must_contain")
    return PatternFile(path, rules, sections, must)


def load_allow(path: Path) -> list[AllowEntry]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    unknown = set(data) - {"allow"}
    if unknown:
        raise ConfigError(f"{path}: unknown keys {sorted(unknown)}; entries are [[allow]] tables")
    entries = []
    for number, raw in enumerate(data.get("allow", []), 1):
        where = f"{path}: entry {number}"
        if not isinstance(raw, dict) or set(raw) - ALLOW_KEYS:
            raise ConfigError(f"{where}: allowed keys are {sorted(ALLOW_KEYS)}")
        for key in ("rule", "path", "reason"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise ConfigError(f"{where}: {key} is required")
        for key in ("text", "pattern"):
            if key in raw and (not isinstance(raw[key], str) or not raw[key]):
                raise ConfigError(f"{where}: {key} must be a non-empty string")
        entries.append(AllowEntry(number, raw["rule"], glob_regex(raw["path"]), raw["path"], raw.get("text"),
                                  raw.get("pattern"), raw["reason"]))
    return entries


# ------------------------------------------------------------------------------------------------- reading files ----

def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode != 0:
        raise ConfigError(f"git {' '.join(args)}: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout


def _is_checkout(root: Path) -> bool:
    try:
        return _git(root, "rev-parse", "--is-inside-work-tree").strip() == b"true"
    except (ConfigError, OSError):
        return False


def _split_z(data: bytes) -> list[str]:
    return [p.decode("utf-8", "surrogateescape") for p in data.split(b"\0") if p]


def list_files(root: Path, rev: str | None, since: str | None) -> list[str]:
    """The paths to read, relative to `root`, with forward slashes."""
    if rev or since:
        if not _is_checkout(root):
            raise ConfigError("--rev and --since need a git checkout")
        if since:
            args = ["diff", "--name-only", "-z", "--no-renames", "--diff-filter=ACMRT", since]
            return _split_z(_git(root, *args, *([rev] if rev else [])))
        return _split_z(_git(root, "ls-tree", "-r", "-z", "--name-only", rev or "HEAD"))
    if _is_checkout(root):
        return sorted(set(_split_z(_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))))
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            found.append(Path(folder, name).relative_to(root).as_posix())
    return sorted(found)


class RevReader:
    """Reads files as they are in one commit (`git cat-file --batch`), one at a time."""

    def __init__(self, root: Path, rev: str) -> None:
        self.rev = rev
        self.proc = subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE)

    def read(self, path: str) -> bytes | None:
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(f"{self.rev}:{path}\n".encode("utf-8", "surrogateescape"))
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().split()
        if len(header) != 3:
            return None  # "<name> missing": a deleted file or a submodule
        data = self.proc.stdout.read(int(header[2]))
        self.proc.stdout.read(1)
        return data if header[1] == b"blob" else None

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait()
        if self.proc.stdout:
            self.proc.stdout.close()


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def changed_lines(root: Path, base: str, rev: str | None) -> tuple[dict[str, set[int]], set[str]]:
    """The lines added or changed since `base` (in `rev`, or in the working tree), and the untracked files, which are
    new as a whole."""
    if not _is_checkout(root):
        raise ConfigError("--review-since needs a git checkout")
    out = _git(root, "-c", "core.quotepath=false", "diff", "-U0", "--no-color", "--no-renames", "--no-ext-diff",
               base, *([rev] if rev else []))
    changed: dict[str, set[int]] = {}
    current: str | None = None
    in_header = False
    for line in out.decode("utf-8", "surrogateescape").splitlines():
        if line.startswith("diff --git "):
            in_header, current = True, None
        elif in_header and line.startswith("+++ "):
            name = line[4:]
            current = name[2:] if name.startswith("b/") else None  # "+++ /dev/null": a deleted file
        elif line.startswith("@@"):
            in_header = False
            m = _HUNK.match(line)
            if m and current is not None:
                start, count = int(m.group(1)), int(m.group(2) or "1")
                changed.setdefault(current, set()).update(range(start, start + count))
    new_files = set() if rev else set(_split_z(_git(root, "ls-files", "-z", "--others", "--exclude-standard")))
    return changed, new_files


def decode(data: bytes) -> str | None:
    """The file's text, or None for a binary file (a NUL byte in its first 8 KiB)."""
    if b"\0" in data[:8192]:
        return None
    text = data.decode("utf-8", "replace")
    return text[1:] if text.startswith("\ufeff") else text


def split_lines(text: str) -> list[str]:
    """Lines as an editor numbers them: only \\n ends a line, a trailing \\r is dropped."""
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


# ------------------------------------------------------------------------------------------------------ matching ----

_FENCE = re.compile(r"( *)(`{3,}|~{3,})(.*)")
_LIST_ITEM = re.compile(r"( *)([-*+]|\d{1,9}[.)])( {1,4})(?=\S)")


def _blank_code_spans(line: str) -> str:
    """Blanks `code spans` and backslash-escaped characters, keeping every column where it was."""
    chars = list(line)
    i = 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line) and not line[i + 1].isalnum() and not line[i + 1].isspace():
            chars[i] = chars[i + 1] = " "
            i += 2
            continue
        if c == "`":
            run = len(line[i:]) - len(line[i:].lstrip("`"))
            closing = re.compile(r"(?<!`)" + "`" * run + r"(?!`)").search(line, i + run)
            if closing:
                for k in range(i, closing.end()):
                    chars[k] = " "
                i = closing.end()
                continue
            i += run
            continue
        i += 1
    return "".join(chars)


def markdown_outside_code(lines: list[str]) -> list[str]:
    """The lines with fenced code blocks emptied and code spans blanked (CommonMark fences: ``` or ~~~).

    A fence opens at up to 3 spaces of indent, or inside a list item at up to 3 spaces past the item's content indent
    ("4. Step" then a fence indented 4 spaces, as the Help writes them). A line at the left margin that is no list item
    ends the lists. Tabs count as 4 spaces."""
    out: list[str] = []
    fence: str | None = None
    lists: list[int] = []  # the content indents of the list items still open, innermost last
    for raw in lines:
        line = raw.expandtabs(4)
        m = _FENCE.match(line)
        if fence is not None:
            if m and m.group(2)[0] == fence[0] and len(m.group(2)) >= len(fence) and not m.group(3).strip():
                fence = None
            out.append("")
            continue
        item = _LIST_ITEM.match(line)
        if item:
            content = len(item.group(1)) + len(item.group(2)) + len(item.group(3))
            lists = [c for c in lists if c < content] + [content]
        elif line.strip() and not line[0].isspace():
            lists = []
        if m and not (m.group(2)[0] == "`" and "`" in m.group(3)):
            indent = len(m.group(1))
            if indent <= 3 or any(0 <= indent - c <= 3 for c in lists):
                fence = m.group(2)
                out.append("")
                continue
        out.append(_blank_code_spans(raw))
    return out


def scan_text(path: str, text: str, rules: list[Rule], release: bool = False) -> list[Hit]:
    """The hits of `rules` in one file's text; `path` is relative to the repository root, with forward slashes."""
    hits: list[Hit] = []
    lines: list[str] | None = None
    md_lines: list[str] | None = None
    is_markdown = path.lower().endswith(MARKDOWN_SUFFIXES)
    for rule in rules:
        if not rule.applies(path, release) or not rule.prefilter.search(text):
            continue
        if lines is None:
            lines = split_lines(text)
        scanned = lines
        if rule.markdown_outside_code and is_markdown:
            if md_lines is None:
                md_lines = markdown_outside_code(lines)
            scanned = md_lines
        seen: set[tuple[int, int]] = set()
        for number, line in enumerate(scanned, 1):
            if not line:
                continue
            for source, regex in rule.patterns:
                for m in regex.finditer(line):
                    if (number, m.start()) in seen:
                        continue
                    seen.add((number, m.start()))
                    hits.append(Hit(path, number, m.start() + 1, rule, source, m.group(0), lines[number - 1]))
    return hits


_HEADING = re.compile(r" {0,3}#{1,6}\s+(.*?)\s*#*\s*$")


def check_release_notes(path: str, text: str, sections: list[str], must_contain: list[str]) -> list[str]:
    """What a release note lacks: its sections in order (blocks/release.md) and the security and support links."""
    titles = []
    for line in split_lines(text):
        m = _HEADING.fullmatch(line)
        if m:
            titles.append(re.sub(r"[*_`]", "", m.group(1)).strip().rstrip(":").strip().casefold())
    problems = []
    position = -1
    for section in sections:
        wanted = section.casefold()
        if wanted not in titles:
            problems.append(f'no "{section}" section')
            continue
        index = titles.index(wanted)
        if index < position:
            problems.append(f'"{section}" is out of order (the order is {", ".join(sections)})')
        position = max(position, index)
    lowered = text.casefold()
    problems += [f"no {link}" for link in must_contain if link.casefold() not in lowered]
    return problems


# ------------------------------------------------------------------------------------------------------- running ----

@dataclass
class Result:
    hits: list[Hit]
    notes_problems: list[tuple[str, str]]
    stale: list[AllowEntry]
    files_read: int
    skipped: list[str]

    @property
    def failed(self) -> list[Hit]:
        return [h for h in self.hits if h.fails and h.allowed_by is None]

    @property
    def open_reviews(self) -> list[Hit]:
        return [h for h in self.hits if not h.fails and h.allowed_by is None]

    def exit_code(self) -> int:
        if self.failed or self.notes_problems:
            return EXIT_FAIL
        return EXIT_REVIEW if self.open_reviews else EXIT_OK


def run(root: Path, pattern_files: list[PatternFile], allow: list[AllowEntry], *, release: bool = False,
        rev: str | None = None, since: str | None = None, files: list[str] | None = None,
        release_notes: list[str] | None = None, skip: set[Path] | None = None,
        review_since: str | None = None) -> Result:
    rules = [r for pf in pattern_files for r in pf.rules]
    paths = [Path(f).as_posix() for f in files] if files else list_files(root, rev, since)
    skip_resolved = {p.resolve() for p in (skip or set())}
    reader = RevReader(root, rev) if rev else None
    hits: list[Hit] = []
    read = 0
    skipped: list[str] = []
    try:
        for rel in paths:
            if rel.startswith("../") or rel.startswith("/"):
                raise ConfigError(f"{rel}: outside the repository")
            if not any(r.applies(rel, release) for r in rules):
                continue
            if (root / rel).resolve() in skip_resolved:
                continue  # the pattern and allow files themselves
            if reader:
                data = reader.read(rel)
            else:
                full = root / rel
                if not full.is_file():
                    continue
                if full.stat().st_size > MAX_BYTES:
                    skipped.append(f"{rel} (larger than {MAX_BYTES // (1024 * 1024)} MiB)")
                    continue
                data = full.read_bytes()
            if data is None:
                continue
            text = decode(data)
            if text is None:
                continue
            read += 1
            hits += scan_text(rel, text, rules, release)
    finally:
        if reader:
            reader.close()
    for hit in hits:
        for entry in allow:
            if entry.allows(hit):
                hit.allowed_by = entry
                entry.used += 1
                break
    if review_since:
        changed, new_files = changed_lines(root, review_since, rev)
        hits = [h for h in hits if h.fails or h.path in new_files or h.line_no in changed.get(h.path, ())]
    notes_problems: list[tuple[str, str]] = []
    if release_notes:
        sections = next((pf.sections for pf in pattern_files if pf.sections), DEFAULT_SECTIONS)
        must = next((pf.must_contain for pf in pattern_files if pf.must_contain), DEFAULT_MUST_CONTAIN)
        for note in release_notes:
            note_path = Path(note) if Path(note).is_absolute() else root / note
            try:
                text = note_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                raise ConfigError(f"{note}: {e}") from e
            notes_problems += [(note, p) for p in check_release_notes(note, text, sections, must)]
    return Result(hits, notes_problems, [e for e in allow if e.used == 0], read, skipped)


def _gh_escape(value: str, property_value: bool = False) -> str:
    value = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return value.replace(":", "%3A").replace(",", "%2C") if property_value else value


def report(result: Result, fmt: str, warn_only: bool, quiet: bool, out=sys.stdout) -> None:
    for hit in result.hits:
        if hit.allowed_by is not None:
            continue
        level = "warning" if warn_only or not hit.fails else "error"
        word = {"fail": "fail", "release": "fail (release)", "review": "review"}[hit.rule.level]
        found = hit.found if len(hit.found) <= 80 else hit.found[:77] + "..."
        if fmt == "github":
            props = (f"file={_gh_escape(hit.path, True)},line={hit.line_no},col={hit.col},"
                     f"title={_gh_escape('textcheck ' + hit.rule.id, True)}")
            out.write(f"::{level} {props}::{_gh_escape(hit.rule.message)} (found: {_gh_escape(found)})\n")
        else:
            out.write(f"{hit.path}:{hit.line_no}:{hit.col}: {word} [{hit.rule.id}] {hit.rule.message} "
                      f"(found: \"{found}\")\n")
    for note, problem in result.notes_problems:
        level = "warning" if warn_only else "error"
        if fmt == "github":
            out.write(f"::{level} file={_gh_escape(note, True)},title=textcheck release-notes::{_gh_escape(problem)}\n")
        else:
            out.write(f"{note}: fail [release-notes] {problem}\n")
    if not quiet:
        for entry in result.stale:
            out.write(f"note: allow entry {entry.index} (rule {entry.rule}, path {entry.path_text}) matched nothing; "
                      "remove it if the text is gone\n")
        for item in result.skipped:
            out.write(f"note: not read: {item}\n")
        allowed = sum(1 for h in result.hits if h.allowed_by is not None)
        out.write(f"textcheck: {len(result.failed) + len(result.notes_problems)} fail, {len(result.open_reviews)} "
                  f"review open, {allowed} allowed, {result.files_read} files read\n")


def _utf8_output() -> None:
    """Hits quote the texts (ü, „, 中文): write UTF-8 whatever the console's code page, also when redirected."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="The Fadenstack text check (exit 0 clean, 1 fail, 2 usage error, "
                                                 "3 review prompts open).")
    parser.add_argument("root", nargs="?", default=".", help="the repository or folder to check (default: here)")
    parser.add_argument("--patterns", type=Path, default=here / "patterns.toml", help="the public pattern file")
    parser.add_argument("--extra-patterns", type=Path, action="append", default=[],
                        help="another pattern file, such as the private one kept outside the repositories")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--allow", type=Path, help="the allow-list (default: ROOT/tools/textcheck/allow.toml)")
    group.add_argument("--no-allow", action="store_true", help="ignore the allow-list")
    parser.add_argument("--release", action="store_true", help="a release build: release rules fail too")
    parser.add_argument("--release-notes", action="append", default=[], metavar="FILE",
                        help="a release note that must have its four sections and links")
    parser.add_argument("--rev", help="read the files as they are in this commit")
    parser.add_argument("--since", help="only the files changed since this commit")
    parser.add_argument("--files", nargs="+", help="only these files (relative to ROOT)")
    parser.add_argument("--review-since", metavar="REV",
                        help="review prompts only on lines changed since this commit; fail hits stay in full")
    parser.add_argument("--format", choices=("text", "github"), default="text")
    parser.add_argument("--warn-only", action="store_true", help="report hits as warnings and exit 0 (pull requests)")
    parser.add_argument("--quiet", action="store_true", help="hits only, no notes and no summary")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        if not root.is_dir():
            raise ConfigError(f"{args.root}: not a folder")
        seen: set[str] = set()
        pattern_files = [load_patterns(p, seen) for p in [args.patterns, *args.extra_patterns]]
        allow_path = None if args.no_allow else (args.allow or root / "tools" / "textcheck" / "allow.toml")
        allow = load_allow(allow_path) if allow_path is not None and (args.allow or allow_path.is_file()) else []
        skip = {pf.path for pf in pattern_files} | ({allow_path} if allow_path else set())
        result = run(root, pattern_files, allow, release=args.release, rev=args.rev, since=args.since,
                     files=args.files, release_notes=args.release_notes, skip=skip, review_since=args.review_since)
    except ConfigError as e:
        sys.stderr.write(f"textcheck: {e}\n")
        return EXIT_USAGE
    report(result, args.format, args.warn_only, args.quiet)
    return EXIT_OK if args.warn_only else result.exit_code()


if __name__ == "__main__":
    sys.exit(main())

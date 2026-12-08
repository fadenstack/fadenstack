#!/usr/bin/env python3
"""Installs (or removes) the text check as a local git pre-push hook, for repositories that run it locally.

The hook checks the files a push changes, as they are in the pushed commit (a new branch: every file). A fail hit
stops the push; review prompts are listed and do not. It runs the `check.py` beside this file: from the repository's
own copy (tools/textcheck/) when this installer is that copy.

    python tools/textcheck/install_hook.py                 # install in the repository around this folder
    python tools/textcheck/install_hook.py --repo PATH     # install in another checkout
    python tools/textcheck/install_hook.py --extra-patterns PATH   # also the private patterns (from outside the repo)
    python tools/textcheck/install_hook.py --uninstall

It never replaces a pre-push hook it did not write. Standard library only.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

MARKER = "# fadenstack textcheck pre-push hook"

HOOK = """#!/bin/sh
{marker}: installed by install_hook.py; remove it with install_hook.py --uninstall.
# A fail hit in the pushed commits stops the push; review prompts are listed and do not.
top=$(git rev-parse --show-toplevel) || exit 1
py=
for candidate in python3 python py; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "import tomllib" >/dev/null 2>&1; then
    py=$candidate
    break
  fi
done
if [ -z "$py" ]; then
  echo "textcheck: no Python 3.11 or newer found; the push is not checked. Install Python or remove the hook." >&2
  exit 1
fi
status=0
while read -r local_ref local_sha remote_ref remote_sha; do
  case "$local_sha" in *[!0]*) ;; *) continue ;; esac
  set -- --rev "$local_sha"
  case "$remote_sha" in
    *[!0]*) if git cat-file -e "$remote_sha^{{commit}}" 2>/dev/null; then set -- "$@" --since "$remote_sha"; fi ;;
  esac
  "$py" {check} "$top" "$@"{extra}
  code=$?
  if [ "$code" -eq 3 ]; then code=0; fi
  if [ "$code" -ne 0 ]; then status=$code; fi
done
exit $status
"""


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"install_hook: git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


def _quote(value: str) -> str:
    """A POSIX shell single-quoted word."""
    return "'" + value.replace("'", "'\"'\"'") + "'"


def hooks_dir(repo: Path) -> Path:
    top = Path(_git(repo, "rev-parse", "--show-toplevel"))
    configured = subprocess.run(["git", "-C", str(repo), "config", "--get", "core.hooksPath"], capture_output=True,
                                text=True).stdout.strip()
    if configured:
        path = Path(configured).expanduser()
        return path if path.is_absolute() else top / path
    return Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))


def hook_text(repo: Path, check: Path, extra: list[Path]) -> str:
    top = Path(_git(repo, "rev-parse", "--show-toplevel")).resolve()
    check = check.resolve()
    try:
        check_word = '"$top"/' + _quote(check.relative_to(top).as_posix())
    except ValueError:
        check_word = _quote(check.as_posix())
    extra_words = "".join(f" --extra-patterns {_quote(p.resolve().as_posix())}" for p in extra)
    return HOOK.format(marker=MARKER, check=check_word, extra=extra_words)


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Install the text check as a git pre-push hook.")
    parser.add_argument("--repo", type=Path, default=here, help="a folder in the checkout (default: this one's)")
    parser.add_argument("--extra-patterns", type=Path, action="append", default=[],
                        help="another pattern file the hook passes on (kept outside the repository)")
    parser.add_argument("--uninstall", action="store_true", help="remove the hook this tool installed")
    args = parser.parse_args(argv)
    hook = hooks_dir(args.repo) / "pre-push"
    ours = hook.is_file() and MARKER in hook.read_text(encoding="utf-8", errors="replace")
    if args.uninstall:
        if not hook.exists():
            print(f"No pre-push hook in {hook.parent}.")
            return 0
        if not ours:
            print(f"{hook} was not installed by this tool; left as it is.", file=sys.stderr)
            return 1
        hook.unlink()
        print(f"Removed {hook}.")
        return 0
    if hook.exists() and not ours:
        print(f"{hook} exists and was not installed by this tool. Add this line to it instead:\n"
              f"  python {here / 'check.py'} \"$(git rev-parse --show-toplevel)\"", file=sys.stderr)
        return 1
    for path in args.extra_patterns:
        if not path.is_file():
            print(f"{path}: no such file.", file=sys.stderr)
            return 2
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_bytes(hook_text(args.repo, here / "check.py", args.extra_patterns).encode("utf-8"))
    hook.chmod(0o755)
    print(f"Installed {hook}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

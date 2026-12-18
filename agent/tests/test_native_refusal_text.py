"""last_error() keeps the engine's refusal sentence, whole, whatever follows it in the log."""

from __future__ import annotations

from pathlib import Path

from faden_agent.native.worker import last_error

SENTENCE = "Running a model repository's own code is not offered on a Mac."
REFUSAL = f"transformers.utils.RepositoryCodeRefused: {SENTENCE}"
TRACE = [
    "Traceback (most recent call last):",
    '  File "loader.py", line 10, in load',
    REFUSAL,
]
ENGINE = [
    "Engine core initialization failed. See root cause above.",
    "something else",
    "RuntimeError: worker exited",
]


def _log(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "worker.log"
    path.write_text("\n".join(lines) + "\n")
    return path


def test_refusal_then_engine_lines(tmp_path):
    out = last_error(_log(tmp_path, TRACE + ENGINE))
    assert SENTENCE in out


def test_refusal_followed_by_25_matching_lines(tmp_path):
    noise = [f"ERROR line {i}" for i in range(25)]
    out = last_error(_log(tmp_path, TRACE + noise))
    assert REFUSAL in out
    assert out.endswith(REFUSAL)


def test_refusal_followed_by_over_4000_chars(tmp_path):
    noise = [f"Error {i} " + "x" * 200 for i in range(40)]
    assert sum(len(n) for n in noise) > 4000
    out = last_error(_log(tmp_path, TRACE + noise))
    assert REFUSAL in out
    assert len(out) <= 4000


def test_refusal_followed_by_200_plain_lines(tmp_path):
    out = last_error(_log(tmp_path, TRACE + [f"plain {i}" for i in range(300)]))
    assert REFUSAL in out


def _old_last_error(lines: list[str]) -> str | None:
    import re

    rx = re.compile(r"(error|exception|traceback|raise |failed|killed|out of memory)", re.IGNORECASE)
    lines = lines[-200:]
    picked = [x for x in lines if rx.search(x)][-20:] or lines[-5:]
    return "\n".join(picked).strip()[-4000:] or None


def test_logs_without_refusal_unchanged(tmp_path):
    cases = [
        ["starting", "ready", "Traceback (most recent call last):", "ValueError: boom", "bye"],
        [f"line {i}" for i in range(30)],
        [f"Error {i} " + "y" * 300 for i in range(50)],
    ]
    for lines in cases:
        assert last_error(_log(tmp_path, lines)) == _old_last_error(lines)

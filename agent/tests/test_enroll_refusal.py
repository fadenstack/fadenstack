"""An enrollment the server refuses for the machine's address says so, not that the token was used up."""

from __future__ import annotations

from typing import Any

import pytest

from faden_agent import service


class _Answer:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.mark.parametrize(("body", "said"), [
    ({"detail": "The address is this server's own host. Report this machine's own address."},
     "The address is this server's own host. Report this machine's own address."),
    ({"detail": "x\x1b[31mred\x07" + "y" * 400}, "x[31mred" + "y" * 292),
    ({"detail": ["not", "text"]}, ""), ({}, ""), (ValueError("no JSON"), ""), (["a list"], ""),
])
def test_the_servers_reason_is_told_as_plain_text(body: Any, said: str) -> None:
    assert service._server_reason(_Answer(body)) == said

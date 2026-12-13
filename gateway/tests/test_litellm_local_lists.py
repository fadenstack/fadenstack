"""LiteLLM uses the lists it ships, so the gateway fetches nothing from GitHub for them.

LiteLLM fetches two lists from raw.githubusercontent.com unless it is told to use its own copy: the model price list,
when it is imported, and the list of Anthropic beta headers, when a request to an Anthropic or Bedrock Claude model
first needs it. The image sets both switches; main() sets them for a gateway run from a checkout.
"""

from __future__ import annotations

import http.server
import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import litellm
import pytest
from litellm import anthropic_beta_headers_manager as beta_headers

from faden_gateway import __main__ as gateway_main

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
SWITCHES = ("LITELLM_LOCAL_MODEL_COST_MAP", "LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS")


class _AnthropicApi(http.server.BaseHTTPRequestHandler):
    """Answers /v1/messages as Anthropic's API does, with one short reply."""

    def do_POST(self) -> None:  # noqa: N802 (the name http.server calls)
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps(
            {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-test",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def anthropic_api() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AnthropicApi)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every URL LiteLLM tries to fetch the beta header list from. The list is loaded afresh for the test."""
    seen: list[str] = []

    def fetch(url: str, timeout: int = 5) -> dict[str, Any]:
        seen.append(url)
        raise OSError("this test has no network")

    monkeypatch.setattr(
        beta_headers.GetAnthropicBetaHeadersConfig,
        "fetch_remote_beta_headers_config",
        staticmethod(fetch),
    )
    monkeypatch.setattr(beta_headers, "_BETA_HEADERS_CONFIG", None)
    return seen


def _without_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SWITCHES:
        monkeypatch.setenv(name, "")  # records the value before, so the test leaves the environment as it was
        monkeypatch.delenv(name)


def _run_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """main() up to uvicorn.run, in an environment without the switches: a checkout, not the image."""
    _without_switches(monkeypatch)
    monkeypatch.setattr(gateway_main.uvicorn, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gateway_main, "set_multiproc_dir", lambda: None)
    monkeypatch.setattr(gateway_main, "_build_uvicorn_ssl_kwargs", dict)
    monkeypatch.setattr("faden_gateway.published_secrets.refuse_published_secrets", lambda _settings: None)
    gateway_main.main()


async def _ask_claude(api_base: str) -> str:
    response = await litellm.acompletion(
        model="anthropic/claude-sonnet-4-5",
        api_base=api_base,
        api_key="test-key",
        messages=[{"role": "user", "content": "Hello"}],
        # A beta header makes LiteLLM check it against the list.
        extra_headers={"anthropic-beta": "context-1m-2025-08-07"},
        max_tokens=5,
    )
    return response.choices[0].message.content


def test_main_switches_litellm_to_its_own_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    _run_main(monkeypatch)
    for name in SWITCHES:
        assert os.environ[name] == "True"


@pytest.mark.anyio
async def test_a_request_to_an_anthropic_model_fetches_nothing_from_github(
    monkeypatch: pytest.MonkeyPatch,
    anthropic_api: str,
    fetches: list[str],
) -> None:
    _run_main(monkeypatch)
    assert await _ask_claude(anthropic_api) == "ok"
    assert fetches == []


@pytest.mark.anyio
async def test_without_the_switch_the_same_request_would_fetch_the_list(
    monkeypatch: pytest.MonkeyPatch,
    anthropic_api: str,
    fetches: list[str],
) -> None:
    # The control for the test above: the request reaches the code that fetches.
    _without_switches(monkeypatch)
    assert await _ask_claude(anthropic_api) == "ok"
    assert fetches
    assert all(url.startswith("https://raw.githubusercontent.com/") for url in fetches)


def test_the_image_sets_both_switches() -> None:
    prod_stage = DOCKERFILE.read_text(encoding="utf-8").split("FROM prod AS dev")[0]
    for name in SWITCHES:
        assert f"ENV {name}=True" in prod_stage

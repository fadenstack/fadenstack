"""Where a runtime publishes the engine's port: only where a caller cannot reach it without a credential.

The engines Fadenstack starts here (vLLM) ask no credential of a caller: vLLM's
``--api-key`` guards the ``/v1`` paths alone, and its other routes answer
anyone. A port published on every address served the model to the whole
network. A runtime is now published on the loopback address
(:data:`LOOPBACK_BIND`), which is the address its endpoint names already
(``LLMService._extract_endpoint``). ASVS 5.0 V13.2.1.

A container made before keeps the port it was made with until it is made
again. Starting it as it is would open the network port again, so a start or a
restart of such a container is refused (:class:`RuntimePortRefused`), and a save
of the runtime makes it anew.

On a joined machine the engine listens on the loopback address and the
machine's model-TLS proxy serves the published port with mutual TLS. Where the
proxy cannot be used -- model traffic TLS switched off, or an agent that cannot
run it -- a deploy, start, restart or save is refused
(:class:`MachineTlsRequired`, ``LLMService._required_model_tls``) instead of
publishing the engine on every address. ASVS 5.0 V12.3.1.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from faden_backend.services.llm.runtime_guard import RuntimeStartRefused

#: The address a runtime on this server's Docker publishes its port on.
LOOPBACK_BIND = "127.0.0.1"

_LOOPBACK_NAMES = frozenset({"::1", "localhost"})


def _loopback(address: str) -> bool:
    return address.startswith("127.") or address in _LOOPBACK_NAMES


def open_bindings(container: Mapping[str, Any] | None) -> list[str]:
    """The ports a container publishes beyond this machine, as ``address:port`` (``*`` for every address).

    Read from what the container was made with (``HostConfig.PortBindings``),
    which a start applies, not from what it publishes now: a stopped container
    publishes nothing.
    """
    host = (container or {}).get("HostConfig") or {}
    found: list[str] = []
    for port, entries in (host.get("PortBindings") or {}).items():
        for entry in entries or []:
            address = str((entry or {}).get("HostIp") or "")
            if _loopback(address):
                continue
            host_port = str((entry or {}).get("HostPort") or "") or str(port).split("/", 1)[0]
            shown = f"[{address}]" if ":" in address else address or "*"
            found.append(f"{shown}:{host_port}")
    return found


class RuntimePortRefused(RuntimeStartRefused):
    """A start would publish the engine's port on the network; the message says what to do."""

    def __init__(self, ports: list[str]) -> None:
        self.reasons = ports
        Exception.__init__(
            self,
            "This runtime's container publishes the model's port on the network (" + ", ".join(ports)
            + "), and the engine asks no credential there. Save the runtime once: that makes its container"
            " again, on this machine's loopback address.",
        )


class RuntimePortUnchecked(RuntimeStartRefused):
    """Docker could not say what the container publishes, so it is not started (ASVS 5.0 V16.5.3)."""

    def __init__(self) -> None:
        self.reasons = ["unchecked"]
        Exception.__init__(
            self,
            "This runtime's container could not be checked before its start, so it was not started."
            " Try again once Docker answers.",
        )


class MachineTlsRequired(RuntimeStartRefused):
    """An engine on a machine would serve without the model-TLS proxy; the message says why."""

    #: Why the proxy cannot be used.
    REASONS = MappingProxyType({
        "switched_off": (
            "Model traffic TLS is switched off on this server (FADEN_BACKEND_MACHINE_TLS_ENABLED=false)."
        ),
        "agent": "This machine's agent does not run the model-TLS proxy. Update the agent first.",
        "no_machine": "The runtime has no machine.",
        "plain": (
            "This runtime's engine was made without the proxy and serves on the machine's network. Save the"
            " runtime once: that makes it again, behind the proxy."
        ),
    })

    def __init__(self, reason: str) -> None:
        self.reasons = [reason]
        Exception.__init__(
            self,
            "A model on a machine runs only behind the machine's model-TLS proxy, as the engine asks no"
            " credential of a caller. " + self.REASONS.get(reason, reason),
        )

"""The text watermark the model runtimes put into answers (vLLM's ``watermark_config``).

vLLM 0.30 and later watermark the text a model generates when the engine is started with a key: each token
is chosen with a pseudorandom function of the key and the tokens before it (Gumbel-max), which leaves the
output's distribution as it was and lets whoever holds the key find the mark in a long enough text. The CLI
makes the keys (``FADEN_PROVENANCE_WATERMARK_KEYS``, ``<version>:<whole number>``, every version kept); with
the provenance module on, the backend gives the current one to the chat deployments it starts on a runtime
that has the watermark, and publishes which version and how (``published``), never the key, so the gateway's
receipt for an answer names them and the provenance engine checks a text with the same key later.

- Only chat models: an embedding, scoring or picture model generates no text.
- Speculative decoding (MTP, EAGLE, n-gram) is left out of a watermarking chat model: with it the watermark
  was found in a third of long answers at best. Only a method in ``SPECULATIVE_MEASURED`` (none yet) is kept,
  with ``dual_key_gumbel`` and probabilistic draft sampling as vLLM needs.
- A deployment keeps the key version it was started with until it is applied again for another reason
  (``RayDeploymentManager``): a new version from ``faden secrets rotate`` restarts no model by itself.
- ``engine.config`` may switch the watermark off for one deployment (``watermark_config: false``), a
  superuser setting (``engine_guard``); the receipts of its answers say so. A key in the spec is never used.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

#: The first vLLM with the watermark.
MIN_VLLM = (0, 30)
#: Tokens before each one the pseudorandom function reads (vLLM's default).
CONTEXT_WIDTH = 4
#: The speculative methods a watermarking chat model may keep (dual-key Gumbel): only those whose watermark
#: passed the Phase 3 rerun (fadenstack-dev provenance-eval), at 200 to 1000 tokens. None has yet: MTP 3 on the
#: 27B gave 0/0/17/33 % at 100/200/400/1000 tokens (2026-10-20). Every other speculative decoding is left out.
SPECULATIVE_MEASURED: frozenset[str] = frozenset()
#: vLLM 0.31's short forms of ``speculative_config``, with the key each stands for. vLLM folds them into it
#: (``EngineArgs.create_speculative_config``), so the rule below reads them as part of it.
_SPECULATIVE_SHORT_FORMS = {
    "spec_method": "method", "spec_model": "model", "spec_tokens": "num_speculative_tokens",
}
#: What an operator may set of it besides switching it off: how it reads the context, never its key.
_OPERATOR_FIELDS = ("context_width", "deduplicate_contexts", "deduplicate_contexts_max_history")
_OFF = frozenset({"false", "off", "none", "no", "0"})
_VERSION = re.compile(r"\s*v?(\d+)\.(\d+)")


class WatermarkKeyError(ValueError):
    """``FADEN_BACKEND_PROVENANCE_WATERMARK_KEYS`` does not read; the message never holds a key."""


@dataclass(frozen=True)
class WatermarkKeys:
    """The installation's watermark keys, by version."""

    versions: dict[int, int]

    @property
    def current(self) -> int | None:
        """The version new deployments are started with: the highest."""
        return max(self.versions) if self.versions else None

    def pick(self, pinned: int | None) -> tuple[int, int] | None:
        """(version, key): *pinned* while it is still kept, else the current one; ``None`` without keys."""
        version = pinned if pinned in self.versions else self.current
        return (version, self.versions[version]) if version is not None else None


def parse_keys(value: str) -> WatermarkKeys:
    """``"1:<whole number>,2:<whole number>"``, as the CLI writes it."""
    versions: dict[int, int] = {}
    for part in (p.strip() for p in (value or "").split(",") if p.strip()):
        number, _, key = part.partition(":")
        number, key = number.strip(), key.strip()
        if not number.isdigit() or not key.isdigit() or not 0 < int(key) < 2**64:
            raise WatermarkKeyError(
                "FADEN_BACKEND_PROVENANCE_WATERMARK_KEYS is not of the form <version>:<whole number>,..."
            )
        versions[int(number)] = int(key)
    return WatermarkKeys(versions)


def installed_keys() -> WatermarkKeys | None:
    """The keys the backend was given, with the provenance module on; else, or unreadable, ``None``."""
    from faden_backend.settings import settings  # noqa: PLC0415

    if not settings.provenance_enabled or not settings.provenance_watermark_keys.strip():
        return None
    try:
        keys = parse_keys(settings.provenance_watermark_keys)
    except WatermarkKeyError as exc:
        log.warning("%s Models start without the text watermark.", exc)
        return None
    return keys if keys.versions else None


def runtime_has_it(vllm_version: str | None) -> bool:
    """Whether a runtime of this vLLM version can watermark (0.30 and later; ``None``: not known, no)."""
    found = _VERSION.match(vllm_version or "")
    if found is None:
        return False
    return (int(found.group(1)), int(found.group(2))) >= MIN_VLLM


def switched_off(value: Any) -> bool:
    """Whether a spec's ``watermark_config`` switches the watermark off for its deployment."""
    return value is False or (isinstance(value, str) and value.strip().lower() in _OFF)


def _speculative(kwargs: dict[str, Any]) -> dict[str, Any] | None:
    value = kwargs.get("speculative_config")
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else None
        except ValueError:
            return None
    return dict(value) if isinstance(value, dict) and value else None


def _fold_short_forms(kwargs: dict[str, Any]) -> None:
    """Fold ``spec_method``, ``spec_model`` and ``spec_tokens`` into ``speculative_config``, as vLLM does.

    A key given both ways is refused, as vLLM refuses it.
    """
    given = {key: kwargs.pop(name) for name, key in _SPECULATIVE_SHORT_FORMS.items() if name in kwargs}
    given = {key: value for key, value in given.items() if value is not None}
    if not given:
        return
    speculative = _speculative(kwargs) or {}
    twice = sorted(set(given) & set(speculative))
    if twice:
        raise ValueError(
            "engine settings speculative_config and its short form both set " + ", ".join(twice)
        )
    kwargs["speculative_config"] = {**speculative, **given}


def apply(kwargs: dict[str, Any], key: tuple[int, int]) -> dict[str, Any] | None:
    """Start the engine of *kwargs* with the watermark key *key* (version, key), in place; what to publish.

    Returns ``{"algorithm", "key_version", "context_width"}``, or ``None`` when the deployment starts
    without the watermark: switched off in its spec, or a speculative decoding vLLM does not watermark.
    """
    asked = kwargs.pop("watermark_config", None)
    if switched_off(asked):
        return None
    if isinstance(asked, str):
        try:
            asked = json.loads(asked) if asked.strip() else None
        except ValueError:
            asked = None
    config: dict[str, Any] = {"algorithm": "gumbel", "context_width": CONTEXT_WIDTH}
    if isinstance(asked, dict):
        config.update({field: asked[field] for field in _OPERATOR_FIELDS if field in asked})
    _fold_short_forms(kwargs)
    speculative = _speculative(kwargs)
    if speculative is not None:
        method = str(speculative.get("method") or "").lower()
        if method in SPECULATIVE_MEASURED and not speculative.get("parallel_drafting"):
            # Draft tokens carry the watermark of one key, the rest of the other; vLLM accepts no other way.
            config["algorithm"] = "dual_key_gumbel"
            speculative["draft_sample_method"] = "probabilistic"
            speculative["rejection_sample_method"] = "standard"
            kwargs["speculative_config"] = speculative
        else:
            # The watermark comes first (D19): with speculative decoding it was found in a third of long
            # answers at best, so a watermarking chat model starts without it.
            kwargs.pop("speculative_config", None)
            log.info(
                "Speculative decoding (%s) is left out: the text watermark does not hold with it.", method or "?",
            )
    version, secret = key
    kwargs["watermark_config"] = {**config, "key": secret}
    return {
        "algorithm": config["algorithm"],
        "key_version": version,
        "context_width": int(config["context_width"]),
    }


def split(kwargs: dict, key: tuple[int, int]) -> tuple[dict | None, dict | None]:
    """Apply the watermark to a copy and return the setting without the key, plus the record."""
    engine = kwargs.copy()
    record = apply(engine, key)
    if record is None:
        return None, None
    setting = engine["watermark_config"]
    del setting["key"]
    return setting, record


def payload_field(setting: dict, key: tuple[int, int]) -> dict:
    """Build the watermark field for the command sent to the machine."""
    version, secret = key
    return {"watermark_config": {**setting, "key": secret, "key_version": version, "enforce": True}}


def leave_out(kwargs: dict[str, Any]) -> None:
    """Without the watermark: a spec's own ``watermark_config`` never reaches the engine (it holds a key)."""
    kwargs.pop("watermark_config", None)


def published(
    llm_serving_args: dict[str, Any], keys: WatermarkKeys | None, tokenizer: str | None = None,
) -> dict[str, Any] | None:
    """How a compiled deployment watermarks (algorithm, key version, context width; never the key).

    *tokenizer* is the model repository whose tokenizer it generates with: the provenance engine checks a
    text with it (the name the gateway routes by can be an alias).
    """
    for config in llm_serving_args.get("llm_configs") or []:
        engine = (config.get("engine_kwargs") if isinstance(config, dict) else None) or {}
        mark = engine.get("watermark_config") if isinstance(engine, dict) else None
        if not isinstance(mark, dict) or "key" not in mark:
            continue
        version = next((v for v, k in (keys.versions.items() if keys else ()) if k == mark["key"]), None)
        found: dict[str, Any] = {
            "algorithm": str(mark.get("algorithm") or "gumbel"),
            "key_version": version,
            "context_width": int(mark.get("context_width") or CONTEXT_WIDTH),
        }
        if tokenizer:
            found["tokenizer"] = tokenizer
        return found
    return None

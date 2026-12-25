"""One prompt cache per person, or per team, on the gateway's own model engines.

vLLM keeps the start of earlier requests in its prefix cache and reuses it for a later request that starts
the same way. The answer then starts sooner, so the time to the first token can show whether someone sent
that start before (vLLM's security guide; CVE-2025-46570). The cache hands out no text. Since vLLM 0.9 a
request may carry ``cache_salt``: cached blocks are reused only between requests with the same salt (it
joins the hash of the first block, vLLM 0.31.0 ``v1/core/kv_cache_utils.py``).

The gateway sets the salt on every chat, embedding and rerank it sends to its own engines
(``ProviderType.VLLM``: Ray Serve LLM, a vLLM container, a Mac), in ``llm_adapter``. An embedding or
reranking model on vLLM caches too: decoder models with last-token pooling (Qwen3-Embedding,
Qwen3-Reranker) have prefix caching on by default (vLLM 0.31.0 ``ModelConfig.is_prefix_caching_supported``).
Ray Serve LLM 2.58 parses chat and embedding requests with vLLM's own models and hands them to vLLM
unchanged, so the field reaches the engine there too. A client's own ``cache_salt`` never leaves the
gateway: it is not among the fields passed on (``llm_adapter._OPENAI_PARAMS``).

Scope, ``FADEN_GATEWAY_PROMPT_CACHE_SCOPE``:

* ``person`` (the default): one cache per person in a tenant.
* ``team``: one cache per usage group (``usage_group.py``), shared by its members. A person in no team, or
  whose team could not be looked up, gets a cache of their own: a failed lookup narrows, never widens.

The salt is an HMAC-SHA256 of the scope and the ids, under a key derived from the settings master key. It
says nothing about the person, and nobody who reaches an engine past the gateway can work out another
person's. vLLM takes at most 128 characters and none of ``@``, ``/``, a backslash or NUL
(``validate_cache_salt``); the 64 hex digits fit. A new master key (``faden secrets rotate``) gives new
salts: each cache starts empty once. Data of one person stays apart from another's (ASVS 5.0 V8.2.2).

Not covered: a remote server added as ``remote_custom`` or ``remote_openai`` gets no salt, even when it runs
vLLM. Older vLLM cannot keep caches apart: before 0.9 it ignores the field, and 0.9 and 0.10 refuse it on
their V0 engine, which they run on a GPU below compute capability 8.0; the request then goes again without it
(``llm_adapter._salt_refused``, which takes only vLLM's own sentence, for a request that does not name the
field itself). Embedding and rerank requests take the field from vLLM 0.16 (``PoolingBasicRequestMixin``);
older versions ignore it, and none refuses it, so these are never sent again without it. Such an engine shares
its prefix cache if that is on. Local Docker's image for GPUs below compute capability 8.0, vLLM 0.6.6, has it
off unless the engine arguments switch it on. The console's own calls straight to an engine (RAG Lite:
searches, and documents as they are read in) carry no salt; they meet only other unsalted requests. Ray's
prefix-aware router (``replica_routing.strategy: prefix_affinity``) still picks a copy by the prompt alone;
the copy it picks has no cached blocks under another person's salt.
"""

from __future__ import annotations

import hashlib
import hmac
from functools import lru_cache

from faden_gateway.db.crypto import derive_key
from faden_gateway.settings import settings

#: The HKDF purpose of the salt key: no other key is derived for it.
_PURPOSE = "prompt-cache-salt/v1"
PERSON = "person"
TEAM = "team"


@lru_cache(maxsize=4)
def _key(master_key: str) -> bytes:
    return derive_key(master_key, _PURPOSE)


def salt(*, tenant_id: str, user_id: str, group_id: str | None, scope: str | None = None) -> str:
    """The prompt-cache salt for a request of *user_id* in *tenant_id*, in its team *group_id* if any.

    *scope* defaults to the setting. ``team`` without a team is ``person``.
    """
    chosen = scope or settings.prompt_cache_scope
    if chosen == TEAM and group_id:
        message = f"{TEAM}\x00{tenant_id}\x00{group_id}"
    else:
        message = f"{PERSON}\x00{tenant_id}\x00{user_id}"
    return hmac.new(_key(settings.settings_master_key), message.encode("utf-8"), hashlib.sha256).hexdigest()

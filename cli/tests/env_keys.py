"""The keys that seal stored data, as every ``.env`` since release 0.4.2 holds them, for tests that write a short one."""

from __future__ import annotations

DATA_KEYS: dict[str, str] = {
    "FADEN_BACKEND_SETTINGS_MASTER_KEY": "this-installs-own-master-key",
    "FADEN_GATEWAY_ENCRYPTION_KEY": "this-installs-own-chat-key",
    "FADEN_MCP_ENCRYPTION_KEY": "this-installs-own-mcp-key",
    "LANGFUSE_SALT": "this-installs-own-salt",
    "LANGFUSE_ENCRYPTION_KEY": "ab" * 32,
}
#: The same as the lines of the file.
DATA_KEY_LINES = "".join(f"{key}={value}\n" for key, value in DATA_KEYS.items())

"""Column-level encryption for sensitive MCP configuration data.

Provides EncryptedText and EncryptedJSON TypeDecorators that encrypt
values at rest using Fernet with HKDF-derived per-purpose subkeys.

Mirrors the pattern from faden_gateway.db.crypto.

A stored value that no key opens (a ciphertext under another key, or with
no key set) or that is damaged (it opens, but into no UTF-8 or no JSON) reads
as :class:`Unreadable`, never as the stored text or None: whatever uses it
(connecting, listing its names, merging a change into it) gets
:class:`UnreadableValueError`, and it is never written back. A query of many
rows still loads, so one such server does not hide the others. Plain values
from before encryption read as before.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator

logger = logging.getLogger(__name__)

_key_provider: Callable[[str], bytes] | None = None
# The key from before `faden secrets rotate`, while a rotation is unfinished.
_previous_provider: Callable[[str], bytes] | None = None
_FERNET_PREFIX = b"gAAAAA"


class UnreadableValueError(RuntimeError):
    """A stored value that no key in ``.env`` opens, or that is damaged, was used."""

    MESSAGE = (
        "A stored value of this MCP server does not open with the keys in .env. "
        "Put back the .env it was saved with, or run faden secrets clear-unreadable "
        "and enter the server's headers or environment again "
        "(Help: Backups, The key record)."
    )
    #: It opens, but into no UTF-8 or no JSON. The key check does not count it,
    #: so clear-unreadable would not clear it.
    DAMAGED = (
        "A stored value of this MCP server (headers or environment) is damaged "
        "and cannot be read. Delete the server and add it again."
    )

    def __init__(self, purpose: str, *, damaged: bool = False) -> None:
        self.message = self.DAMAGED if damaged else self.MESSAGE
        super().__init__(self.message)
        self.purpose = purpose
        self.damaged = damaged


class Unreadable:
    """In place of a stored value that cannot be read: any use raises."""

    __slots__ = ("damaged", "purpose")

    def __init__(self, purpose: str, *, damaged: bool = False) -> None:
        self.purpose = purpose
        self.damaged = damaged

    def _refuse(self, *_args: object, **_kwargs: object) -> Any:
        raise UnreadableValueError(self.purpose, damaged=self.damaged)

    __bool__ = __len__ = __iter__ = __getitem__ = __contains__ = _refuse
    keys = values = items = get = encode = _refuse

    def __repr__(self) -> str:
        return f"<unreadable {self.purpose}>"


def is_unreadable(value: object) -> bool:
    """Whether *value* is a stored value that could not be read."""
    return isinstance(value, Unreadable)


def unreadable_message(*values: object) -> str | None:
    """What to do about the unreadable ones of *values*; None when all read.

    A damaged one comes first: deleting and adding the server again also
    clears a value no key opens.
    """
    found = [value for value in values if isinstance(value, Unreadable)]
    if not found:
        return None
    if any(value.damaged for value in found):
        return UnreadableValueError.DAMAGED
    return UnreadableValueError.MESSAGE


def derive_key(master_key: str, purpose: str) -> bytes:
    """The 32 bytes of key material HKDF-SHA256 derives from *master_key* for *purpose*."""
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=purpose.encode("utf-8"),
    ).derive(master_key.encode("utf-8"))


def derive_fernet(master_key: str, purpose: str) -> Fernet:
    """The Fernet for *purpose* under *master_key*."""
    return Fernet(base64.urlsafe_b64encode(derive_key(master_key, purpose)))


def configure(master_key: str, previous_key: str = "") -> None:
    """Derive per-purpose encryption keys from *master_key* via HKDF.

    *previous_key* is the key from before a rotation (``faden secrets rotate``): what it sealed still
    opens, and everything new is sealed with *master_key*.
    """
    if not master_key:
        logger.warning(
            "ENCRYPTION_KEY is not set — MCP secrets stored in plaintext. "
            "Set FADEN_MCP_ENCRYPTION_KEY in production.",
        )
        return

    previous = previous_key if previous_key and previous_key != master_key else ""
    set_key_provider(
        lambda purpose: derive_key(master_key, purpose),
        previous=(lambda purpose: derive_key(previous, purpose)) if previous else None,
    )


def set_key_provider(provider: Callable[[str], bytes], previous: Callable[[str], bytes] | None = None) -> None:
    """Replace the key provider."""
    global _key_provider, _previous_provider  # noqa: PLW0603
    _key_provider = provider
    _previous_provider = previous


def _fernet_for(purpose: str) -> Fernet | MultiFernet | None:
    if _key_provider is None:
        return None
    current = Fernet(base64.urlsafe_b64encode(_key_provider(purpose)))
    if _previous_provider is None:
        return current
    return MultiFernet([current, Fernet(base64.urlsafe_b64encode(_previous_provider(purpose)))])


def _is_ciphertext(value: str) -> bool:
    try:
        return value.encode("ascii")[:6] == _FERNET_PREFIX
    except (UnicodeEncodeError, AttributeError):
        return False


class EncryptedText(TypeDecorator):
    """A Text column whose value is Fernet-encrypted at rest."""

    impl = Text
    cache_ok = True

    def __init__(self, purpose: str = "default") -> None:
        super().__init__()
        self._purpose = purpose

    def process_bind_param(self, value: str | None, dialect: Any) -> str | None:
        if value is None:
            return None
        if is_unreadable(value):
            raise UnreadableValueError(self._purpose)
        f = _fernet_for(self._purpose)
        if f is None:
            return value
        return f.encrypt(value.encode("utf-8")).decode("ascii")

    def process_result_value(
        self, value: str | None, dialect: Any,
    ) -> str | Unreadable | None:
        if value is None:
            return None
        if not _is_ciphertext(value):
            return value  # plain, from before encryption
        f = _fernet_for(self._purpose)
        if f is None:
            logger.warning("An EncryptedText value is sealed, and no key is set")
            return Unreadable(self._purpose)
        try:
            opened = f.decrypt(value.encode("ascii"))
        except InvalidToken:
            logger.warning("An EncryptedText value opens with no key in .env")
            return Unreadable(self._purpose)
        try:
            return opened.decode("utf-8")
        except UnicodeDecodeError:
            logger.warning("An EncryptedText value opens, and is no UTF-8")
            return Unreadable(self._purpose, damaged=True)


class EncryptedJSON(TypeDecorator):
    """A Text column storing JSON encrypted at rest."""

    impl = Text
    cache_ok = True

    def __init__(self, purpose: str = "default") -> None:
        super().__init__()
        self._purpose = purpose

    def process_bind_param(
        self,
        value: dict[str, Any] | list[Any] | None,
        dialect: Any,
    ) -> str | None:
        if value is None:
            return None
        if is_unreadable(value):
            raise UnreadableValueError(self._purpose)
        raw = json.dumps(value, separators=(",", ":"), sort_keys=True)
        f = _fernet_for(self._purpose)
        if f is None:
            return raw
        return f.encrypt(raw.encode("utf-8")).decode("ascii")

    def process_result_value(
        self,
        value: str | None,
        dialect: Any,
    ) -> dict[str, Any] | list[Any] | Unreadable | None:
        if value is None:
            return None
        if _is_ciphertext(value):
            f = _fernet_for(self._purpose)
            if f is None:
                logger.warning("An EncryptedJSON value is sealed, and no key is set")
                return Unreadable(self._purpose)
            try:
                opened = f.decrypt(value.encode("ascii"))
            except InvalidToken:
                logger.warning("An EncryptedJSON value opens with no key in .env")
                return Unreadable(self._purpose)
            try:
                value = opened.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("An EncryptedJSON value opens, and is no UTF-8")
                return Unreadable(self._purpose, damaged=True)
        try:
            return json.loads(value)  # type: ignore[no-any-return]
        except json.JSONDecodeError:
            logger.warning("An EncryptedJSON value is no JSON")
            return Unreadable(self._purpose, damaged=True)

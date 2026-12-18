"""What a Hugging Face model repository id may look like: ``owner/name``.

A download takes the id from a request and hands it to the Hub client, and the
model store files it under a folder named after it. Only the Hub's own shape
is accepted (positive validation, ASVS 5.0 V2.2.1): two parts of letters,
digits, ``_``, ``-`` and ``.``, each at most 96 characters, starting and ending
with a letter, digit or ``_``. No ``--`` or ``..``, and no ``.git`` at the end,
as the Hub itself refuses them. An address, a path or a bare name is refused.
"""

from __future__ import annotations

import re

_PART = r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,94}[A-Za-z0-9_])?"
_REPO_ID = re.compile(rf"{_PART}/{_PART}", re.ASCII)

#: The message a caller shows when it refuses an id.
REFUSED = "Not a Hugging Face repository id: expected owner/name, as on huggingface.co."


def is_hub_repo_id(value: object) -> bool:
    """Whether *value* is a Hub repository id of the form ``owner/name``."""
    if not isinstance(value, str) or _REPO_ID.fullmatch(value) is None:
        return False
    return "--" not in value and ".." not in value and not value.lower().endswith(".git")

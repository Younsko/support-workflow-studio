"""Read bounded deployment-injected secrets without exposing source details."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

MAX_SECRET_BYTES = 16 * 1024
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_GENERIC_ERROR = "Secret source is unavailable or invalid."


class SecretSourceError(ValueError):
    """A secret source could not be read or is configured ambiguously."""

    def __init__(self) -> None:
        super().__init__(_GENERIC_ERROR)


def read_secret_from_env(name: str) -> str:
    """Read ``NAME`` or ``NAME_FILE``; never return both or disclose source data.

    File input is a UTF-8 regular file capped at ``MAX_SECRET_BYTES``. Leading
    and trailing whitespace is removed to support common mounted-secret
    newline conventions. An unset source returns the empty string.
    """
    if not _ENV_NAME.fullmatch(name) or name.endswith("_FILE"):
        raise SecretSourceError()

    value = os.environ.get(name, "").strip()
    file_path = os.environ.get(f"{name}_FILE", "").strip()
    if value and file_path:
        raise SecretSourceError()
    if value:
        try:
            encoded_size = len(value.encode("utf-8"))
        except UnicodeError:
            raise SecretSourceError() from None
        if encoded_size > MAX_SECRET_BYTES:
            raise SecretSourceError()
        return value
    if not file_path:
        return ""

    try:
        with Path(file_path).open("rb") as secret_file:
            if not stat.S_ISREG(os.fstat(secret_file.fileno()).st_mode):
                raise SecretSourceError()
            contents = secret_file.read(MAX_SECRET_BYTES + 1)
        if len(contents) > MAX_SECRET_BYTES:
            raise SecretSourceError()
        return contents.decode("utf-8").strip()
    except SecretSourceError:
        raise
    except (OSError, UnicodeError, ValueError):
        raise SecretSourceError() from None


def secret_source_kind(name: str) -> str:
    """Describe a configured secret source without exposing its path or value."""
    if not _ENV_NAME.fullmatch(name) or name.endswith("_FILE"):
        raise SecretSourceError()
    value = os.environ.get(name, "").strip()
    file_path = os.environ.get(f"{name}_FILE", "").strip()
    if value and file_path:
        return "conflict"
    if file_path:
        return "file"
    if value:
        return "environment"
    return "unset"

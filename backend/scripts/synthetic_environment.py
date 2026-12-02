"""Remove credential-like environment entries from synthetic test runs."""

from __future__ import annotations

import re
from collections.abc import MutableMapping

_SECRET_NAME = re.compile(
    r"(?:^|_)(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|PRIVATE_KEY|ACCESS_KEY|"
    r"HASH_KEY|SIGNING_KEY|DATABASE_URL|POSTGRES_TEST_URL|DB_URL)(?:_[A-Z0-9]+)*(?:_FILE)?$"
)
_EXACT_SECRET_NAMES = {
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AZURE_CLIENT_SECRET",
    "GITHUB_TOKEN",
    "GH_TOKEN",
}


def remove_secret_environment(environment: MutableMapping[str, str]) -> dict[str, str]:
    """Remove likely credentials and mounted-secret paths, returning what was removed.

    The returned values are for exact in-process restoration only. Callers must
    never log or serialize them. Database URLs are removed too. A test that
    needs one must reintroduce only its explicitly selected test database URL
    after this function returns.
    """
    removed: dict[str, str] = {}
    for name in tuple(environment):
        normalized = name.upper()
        if normalized in _EXACT_SECRET_NAMES or _SECRET_NAME.search(normalized):
            removed[name] = environment.pop(name)
    return removed

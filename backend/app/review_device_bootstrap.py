"""Issue a short-lived, one-use token for the runner's first Owner device."""

from __future__ import annotations

import json
import secrets
import sys
from datetime import UTC, datetime, timedelta

from .runner_identity import RunnerIdentity
from .store import configured_store


def main() -> int:
    try:
        identity = RunnerIdentity.from_env()
        if identity is None:
            raise RuntimeError(
                "Set SUPPORT_WORKSPACE_ID and SUPPORT_RUNNER_ID before bootstrapping a review device."
            )
        store = configured_store()
        store.bind_runner_identity(identity.workspace_id, identity.runner_id)
        now = datetime.now(UTC)
        expires_at = now + timedelta(minutes=10)
        token = secrets.token_urlsafe(48)
        store.create_review_device_bootstrap_token(
            runner_id=identity.runner_id,
            token=token,
            created_at=now,
            expires_at=expires_at,
        )
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # This is the only time the raw token is rendered. The runner store persists
    # only its SHA-256 hash; operators must paste it into the authenticated setup UI.
    print(json.dumps({"token": token, "expires_at": expires_at.isoformat()}))
    print("Use this token once in the runner's authenticated Owner setup.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

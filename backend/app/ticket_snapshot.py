from __future__ import annotations

import hashlib
import json


def jira_ticket_fingerprint(
    summary: str,
    description: str,
    status: str,
    priority: str = "",
    category: str = "",
    requester: str = "",
) -> str:
    """Fingerprint every source field used in review before display truncation."""
    payload = json.dumps(
        [summary, description, status, priority, category, requester],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

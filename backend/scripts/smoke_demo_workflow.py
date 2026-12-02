"""Exercise the packaged runner's synthetic workflow and human gates over HTTP."""

from __future__ import annotations

import argparse
import json
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

_LOCAL_HTTP = build_opener(ProxyHandler({}))


def request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: object | None = None,
    expected: int = 200,
) -> object:
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request = Request(
        f"{base_url.rstrip('/')}{path}",
        data=payload,
        headers={"Content-Type": "application/json"} if payload is not None else {},
        method=method,
    )
    try:
        with _LOCAL_HTTP.open(request, timeout=15) as response:
            if response.status != expected:
                raise RuntimeError(
                    f"{method} {path} returned HTTP {response.status}; expected {expected}."
                )
            return json.load(response)
    except HTTPError as exc:
        if exc.code != expected:
            raise RuntimeError(
                f"{method} {path} returned HTTP {exc.code}; expected {expected}."
            ) from None
        return json.load(exc)
    except URLError as exc:
        raise RuntimeError(f"Could not reach the runner endpoint {path}.") from exc


def workflow_definition(workflow_id: str) -> dict[str, object]:
    node_data = [
        (
            "ticket",
            "ticket.trigger",
            "Ticket received",
            {"connection_ref": "synthetic-ticket-source"},
        ),
        ("triage", "support.triage", "Normalize and triage", {}),
        (
            "knowledge",
            "knowledge.search",
            "Search approved knowledge",
            {"source_ref": "synthetic-approved-knowledge"},
        ),
        (
            "agent",
            "ai.agent",
            "Draft support response",
            {
                "role": "Support analyst",
                "instructions": "Draft a concise response grounded in approved evidence and state unknowns clearly.",
                "provider": "demo",
                "model_ref": "demo:Synthetic workflow model",
                "allowed_tools": ["knowledge.search"],
            },
        ),
        ("verify", "review.verify", "Independent verification", {}),
        (
            "approval",
            "review.human_approval",
            "Human approval",
            {"required_role": "Approver"},
        ),
        (
            "publish",
            "itsm.publish",
            "Separate publication action",
            {"connection_ref": "synthetic-ticket-source", "operation": "simulate_only"},
        ),
    ]
    return {
        "schema_version": 1,
        "id": workflow_id,
        "name": "CI synthetic support workflow",
        "version": 1,
        "status": "draft",
        "trigger_node_id": "ticket",
        "nodes": [
            {"id": node_id, "type": node_type, "name": name, "config": config}
            for node_id, node_type, name, config in node_data
        ],
        "connections": [
            {
                "id": f"edge-{index}",
                "source": node_data[index][0],
                "target": node_data[index + 1][0],
            }
            for index in range(len(node_data) - 1)
        ],
    }


def run_smoke(base_url: str) -> None:
    workflow_id = f"ci-demo-{uuid4().hex[:12]}"
    ticket = request_json(
        base_url,
        "/api/cases",
        method="POST",
        body={
            "title": "Synthetic password reset question",
            "requester": "Support Workflow Studio smoke test",
            "body": "How do I reset my password? I can still sign in and do not see an error.",
            "impact": "One synthetic test account; no current access interruption.",
        },
        expected=201,
    )
    created = request_json(
        base_url,
        "/api/v1/workflows",
        method="POST",
        body={"definition": workflow_definition(workflow_id)},
        expected=201,
    )
    saved = created["definition"]
    validation = request_json(
        base_url,
        f"/api/v1/workflows/{workflow_id}/validate",
        method="POST",
        body=saved,
    )
    if validation.get("valid") is not True:
        raise RuntimeError("The runner rejected the synthetic workflow definition.")

    published = request_json(
        base_url,
        f"/api/v1/workflows/{workflow_id}/publish",
        method="POST",
        body={"definition": saved, "expected_revision": created["revision"]},
    )
    content_hash = published["content_hash"]
    run = request_json(
        base_url,
        f"/api/v1/workflows/{workflow_id}/runs",
        method="POST",
        body={
            "case_id": ticket["id"],
            "workflow_version": 1,
            "workflow_content_hash": content_hash,
            "idempotency_key": f"ci-demo-run-{uuid4().hex}",
            "execution_mode": "synthetic_test",
            "candidate_count": 1,
        },
        expected=201,
    )
    if run.get("status") != "awaiting_human" or run.get("score", 0) < 9:
        raise RuntimeError(
            "The synthetic workflow did not reach a reviewable, passing draft."
        )

    run_id = run["id"]
    request_json(
        base_url,
        f"/api/workflows/{run_id}/simulate-publication",
        method="POST",
        body={},
        expected=409,
    )
    approved = request_json(
        base_url,
        f"/api/v1/runs/{run_id}/decision",
        method="POST",
        body={"decision": "approve", "expected_version": run["approval_version"]},
    )
    if (
        approved.get("status") != "approved"
        or approved.get("ticket_comment_published") is not False
    ):
        raise RuntimeError(
            "Human approval changed an external ticket or did not complete."
        )

    simulated = request_json(
        base_url,
        f"/api/workflows/{run_id}/simulate-publication",
        method="POST",
        body={},
    )
    if (
        simulated.get("simulated") is not True
        or simulated.get("external_write") is not False
    ):
        raise RuntimeError(
            "The synthetic final action was not recorded as non-external."
        )

    events = request_json(base_url, f"/api/v1/runs/{run_id}/events")
    event_types = [event.get("event_type") for event in events]
    if event_types != ["workflow.started", "decision.approved", "publish.simulated"]:
        raise RuntimeError(
            "The synthetic run event history did not preserve the human gate."
        )
    print(
        "Packaged runner smoke passed: synthetic run, approval gate, and non-external final action."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    run_smoke(args.base_url)


if __name__ == "__main__":
    main()

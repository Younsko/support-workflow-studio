from __future__ import annotations

import hashlib
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, Mock

import pytest
from app.control_plane import store as control_store_module
from app.control_plane.auth import Principal
from app.control_plane.store import (
    InvitationInvalid,
    MembershipDenied,
    PostgresControlPlaneStore,
    RateLimitExceeded,
    RunnerCredentialInvalid,
    RunnerHandoffInvalid,
    WorkspaceConflict,
    WorkspaceNotFound,
)

TEST_AUDIT_HASH_KEY = b"control-plane-test-audit-key-32-bytes!!"


@pytest.fixture
def store() -> PostgresControlPlaneStore:
    dsn = os.getenv("POSTGRES_TEST_URL", "").strip()
    if not dsn:
        pytest.skip("Control-plane Postgres tests require POSTGRES_TEST_URL.")
    pytest.importorskip("psycopg")
    value = PostgresControlPlaneStore(dsn, audit_hash_key=TEST_AUDIT_HASH_KEY)
    with value._connect() as connection:
        connection.execute(
            "TRUNCATE TABLE cp_audit_events, cp_invitations, cp_memberships, cp_workspaces CASCADE"
        )
    return value


@pytest.fixture
def owner() -> Principal:
    return Principal(subject="oidc|owner", email="owner@example.test")


def test_runner_credential_match_enforces_overlap_expiry_revocation_and_runner_expiry() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    runner = {
        "token_hash": "current-hash",
        "previous_token_hash": "previous-hash",
        "previous_token_expires_at": now + timedelta(minutes=15),
        "expires_at": now + timedelta(days=1),
        "revoked_at": None,
    }

    assert control_store_module._runner_credential_matches(
        runner, "current-hash", now=now
    )
    assert control_store_module._runner_credential_matches(
        runner, "previous-hash", now=now
    )
    assert not control_store_module._runner_credential_matches(
        runner,
        "previous-hash",
        now=now + timedelta(minutes=15),
    )
    assert not control_store_module._runner_credential_matches(
        {**runner, "revoked_at": now}, "current-hash", now=now
    )
    assert not control_store_module._runner_credential_matches(
        {**runner, "expires_at": now}, "current-hash", now=now
    )


def test_workspace_memberships_are_isolated_and_create_owner_audit(
    store, owner
) -> None:
    first = store.create_workspace(owner, name="Support Team", slug="support-team")
    second = store.create_workspace(
        Principal(subject="oidc|other", email="other@example.test"),
        name="Other Team",
        slug="other-team",
    )
    assert store.get_workspace(str(first["id"]), owner.subject)["role"] == "Owner"
    assert store.get_workspace(str(second["id"]), owner.subject) is None
    assert [item["id"] for item in store.list_workspaces(owner.subject)] == [
        first["id"]
    ]
    with pytest.raises(WorkspaceNotFound):
        store.list_members(str(second["id"]), owner.subject)
    assert (
        store.list_audit_events(str(first["id"]), owner.subject)[0]["event_type"]
        == "workspace.created"
    )


def test_audit_writer_and_legacy_scrubber_hash_subject_fields() -> None:
    store = PostgresControlPlaneStore.__new__(PostgresControlPlaneStore)
    store.audit_hash_key = TEST_AUDIT_HASH_KEY
    now = datetime.now(UTC)
    connection = Mock()
    store._audit(
        connection,
        workspace_id="a" * 32,
        actor_subject="oidc|actor@example.test",
        event_type="membership.removed",
        target_type="membership",
        target_id="oidc|removed@example.test",
        now=now,
    )
    inserted = connection.execute.call_args.args[1]
    assert inserted[2] == store.audit_subject_reference("oidc|actor@example.test")
    assert inserted[5] == store.audit_subject_reference("oidc|removed@example.test")

    legacy_connection = Mock()
    legacy_connection.execute.return_value.fetchall.return_value = [
        {
            "id": "legacy-membership-event",
            "actor_subject": "oidc|actor@example.test",
            "target_type": "membership",
            "target_id": "oidc|removed@example.test",
        },
        {
            "id": "legacy-workspace-event",
            "actor_subject": "oidc|actor@example.test",
            "target_type": "workspace",
            "target_id": "a" * 32,
        },
    ]
    store._pseudonymize_legacy_audit_events(legacy_connection)
    updates = [call.args[1] for call in legacy_connection.execute.call_args_list[1:]]
    assert updates == [
        (
            store.audit_subject_reference("oidc|actor@example.test"),
            store.audit_subject_reference("oidc|removed@example.test"),
            "legacy-membership-event",
        ),
        (
            store.audit_subject_reference("oidc|actor@example.test"),
            "a" * 32,
            "legacy-workspace-event",
        ),
    ]


def test_member_alias_is_returned_only_by_member_listing() -> None:
    store = PostgresControlPlaneStore.__new__(PostgresControlPlaneStore)
    store.audit_hash_key = TEST_AUDIT_HASH_KEY
    now = datetime.now(UTC)
    workspace_row = {
        "id": "a" * 32,
        "name": "Support",
        "slug": "support",
        "role": "Owner",
        "created_at": now,
    }
    workspace_connection = Mock()
    workspace_connection.execute.return_value.fetchall.return_value = [workspace_row]
    workspace_context = MagicMock()
    workspace_context.__enter__.return_value = workspace_connection
    workspace_context.__exit__.return_value = False
    store._connect = Mock(return_value=workspace_context)
    workspaces = store.list_workspaces("oidc|owner")
    assert workspaces == [{**workspace_row, "created_at": now.isoformat()}]

    member_row = {
        "subject": "oidc|owner",
        "email": "owner@example.test",
        "role": "Owner",
        "created_at": now,
    }
    member_connection = Mock()
    member_connection.execute.side_effect = [
        Mock(fetchone=Mock(return_value={"role": "Owner"})),
        Mock(fetchall=Mock(return_value=[member_row])),
    ]
    member_context = MagicMock()
    member_context.__enter__.return_value = member_connection
    member_context.__exit__.return_value = False
    store._connect = Mock(return_value=member_context)
    members = store.list_members("a" * 32, "oidc|owner")
    assert members == [
        {
            **member_row,
            "audit_subject_id": store.audit_subject_reference("oidc|owner"),
            "created_at": now.isoformat(),
        }
    ]

def test_audit_events_and_upgrade_scrub_raw_membership_subjects(store, owner) -> None:
    workspace = store.create_workspace(
        owner, name="Audit privacy team", slug="audit-privacy-team"
    )
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    builder = Principal(subject="oidc|private-builder-subject", email="builder@example.test")
    invitation_token = secrets.token_urlsafe(32)
    invitation = store.create_invitation(
        workspace_id,
        owner,
        email=builder.email,
        role="Builder",
        token=invitation_token,
        expires_at=now + timedelta(hours=1),
        now=now,
    )
    store.redeem_invitation(str(invitation["id"]), invitation_token, builder)
    store.change_member_role(
        workspace_id, builder.subject, owner, role="Operator", now=now
    )
    members = store.list_members(workspace_id, owner.subject)
    builder_member = next(member for member in members if member["subject"] == builder.subject)
    assert builder_member["audit_subject_id"] == store.audit_subject_reference(builder.subject)

    store.remove_member(workspace_id, builder.subject, owner, now=now)
    events = store.list_audit_events(workspace_id, owner.subject, limit=100)
    membership_events = [event for event in events if event["target_type"] == "membership"]
    assert membership_events
    assert all(event["actor_subject"] == store.audit_subject_reference(owner.subject) for event in membership_events)
    assert all(event["target_id"] == store.audit_subject_reference(builder.subject) for event in membership_events)
    assert builder.subject not in str(membership_events)

    legacy_id = secrets.token_hex(16)
    with store._connect() as connection:
        connection.execute(
            """INSERT INTO cp_audit_events(
                id, workspace_id, actor_subject, event_type, target_type, target_id, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (legacy_id, workspace_id, owner.subject, "membership.removed", "membership", builder.subject, now),
        )
        connection.execute("DELETE FROM control_plane_schema_migrations WHERE version=14")

    upgraded = PostgresControlPlaneStore(store.dsn, audit_hash_key=store.audit_hash_key)
    with upgraded._connect() as connection:
        legacy = connection.execute(
            "SELECT actor_subject, target_id FROM cp_audit_events WHERE id=%s",
            (legacy_id,),
        ).fetchone()
    assert legacy == {
        "actor_subject": upgraded.audit_subject_reference(owner.subject),
        "target_id": upgraded.audit_subject_reference(builder.subject),
    }


def test_workspace_creation_is_rate_limited_per_verified_subject(store, owner) -> None:
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    for index in range(control_store_module._WORKSPACE_CREATE_RATE_LIMIT):
        store.create_workspace(
            owner,
            name=f"Support Team {index}",
            slug=f"support-team-{index}",
            now=now,
        )

    with pytest.raises(RateLimitExceeded) as blocked:
        store.create_workspace(
            owner, name="Extra Workspace", slug="extra-workspace", now=now
        )

    assert blocked.value.retry_after_seconds == 24 * 60 * 60
    another_subject = Principal(
        subject="oidc|other", email="other@example.test"
    )
    assert store.create_workspace(
        another_subject, name="Other Team", slug="other-team", now=now
    )["role"] == "Owner"


def test_invitation_is_hashed_one_time_email_bound_and_creates_assigned_role(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    invitation = store.create_invitation(
        workspace_id,
        owner,
        email="builder@example.test",
        role="Builder",
        token=token,
        expires_at=now + timedelta(hours=4),
        now=now,
    )
    invitation_id = str(invitation["id"])

    with pytest.raises(InvitationInvalid):
        store.redeem_invitation(
            invitation_id,
            token,
            Principal(subject="oidc|wrong-email", email="wrong@example.test"),
            now=now + timedelta(seconds=1),
        )

    result = store.redeem_invitation(
        invitation_id,
        token,
        Principal(subject="oidc|builder", email="builder@example.test"),
        now=now + timedelta(seconds=1),
    )
    assert result == {"workspace_id": workspace_id, "role": "Builder"}
    with pytest.raises(InvitationInvalid):
        store.redeem_invitation(
            invitation_id,
            token,
            Principal(subject="oidc|builder", email="builder@example.test"),
            now=now + timedelta(seconds=2),
        )
    assert {
        item["subject"] for item in store.list_members(workspace_id, owner.subject)
    } == {
        owner.subject,
        "oidc|builder",
    }


def test_replacing_invitation_audits_superseded_token_and_revokes_it(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    first_token = secrets.token_urlsafe(32)
    first = store.create_invitation(
        workspace_id,
        owner,
        email="builder@example.test",
        role="Builder",
        token=first_token,
        expires_at=now + timedelta(hours=4),
        now=now,
    )
    replacement = store.create_invitation(
        workspace_id,
        owner,
        email="builder@example.test",
        role="Approver",
        token=secrets.token_urlsafe(32),
        expires_at=now + timedelta(hours=4),
        now=now + timedelta(minutes=1),
    )

    with pytest.raises(InvitationInvalid):
        store.redeem_invitation(
            str(first["id"]),
            first_token,
            Principal(subject="oidc|builder", email="builder@example.test"),
            now=now + timedelta(minutes=2),
        )

    events = store.list_audit_events(workspace_id, owner.subject)
    invitation_events = [
        (event["event_type"], event["target_id"])
        for event in events
        if event["target_type"] == "invitation"
    ]
    assert set(invitation_events) == {
        ("invitation.created", str(replacement["id"])),
        ("invitation.superseded", str(first["id"])),
        ("invitation.created", str(first["id"])),
    }


def test_admin_provisioning_actions_are_rate_limited_per_actor_and_action(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime(2026, 1, 1, tzinfo=UTC)

    admin_token = secrets.token_urlsafe(32)
    admin_invitation = store.create_invitation(
        workspace_id,
        owner,
        email="admin@example.test",
        role="Admin",
        token=admin_token,
        expires_at=now + timedelta(hours=2),
        now=now,
    )
    admin = Principal(subject="oidc|admin", email="admin@example.test")
    store.redeem_invitation(str(admin_invitation["id"]), admin_token, admin, now=now)

    for index in range(9):
        store.create_invitation(
            workspace_id,
            owner,
            email=f"builder-{index}@example.test",
            role="Builder",
            token=secrets.token_urlsafe(32),
            expires_at=now + timedelta(hours=2),
            now=now,
        )
    with pytest.raises(RateLimitExceeded) as blocked_invitation:
        store.create_invitation(
            workspace_id,
            owner,
            email="blocked@example.test",
            role="Builder",
            token=secrets.token_urlsafe(32),
            expires_at=now + timedelta(hours=2),
            now=now,
        )
    assert blocked_invitation.value.retry_after_seconds == 3600

    # A distinct authorized administrator and a different provision action
    # retain independent quotas within this workspace.
    admin_runner = store.create_runner_enrollment(
        workspace_id,
        admin,
        name="Admin runner",
        token=secrets.token_urlsafe(32),
        now=now,
    )
    assert admin_runner["name"] == "Admin runner"

    for index in range(5):
        store.create_runner_enrollment(
            workspace_id,
            owner,
            name=f"Runner {index}",
            token=secrets.token_urlsafe(32),
            now=now,
        )
    with pytest.raises(RateLimitExceeded):
        store.create_runner_enrollment(
            workspace_id,
            owner,
            name="Blocked runner",
            token=secrets.token_urlsafe(32),
            now=now,
        )


def test_invitation_expiry_revocation_and_admin_owner_grant_policy(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    expired_token = secrets.token_urlsafe(32)
    expired = store.create_invitation(
        workspace_id,
        owner,
        email="expired@example.test",
        role="Viewer",
        token=expired_token,
        expires_at=now - timedelta(seconds=1),
        now=now - timedelta(hours=1),
    )
    with pytest.raises(InvitationInvalid):
        store.redeem_invitation(
            str(expired["id"]),
            expired_token,
            Principal(subject="oidc|expired", email="expired@example.test"),
            now=now,
        )

    admin_token = secrets.token_urlsafe(32)
    admin_invite = store.create_invitation(
        workspace_id,
        owner,
        email="admin@example.test",
        role="Admin",
        token=admin_token,
        expires_at=now + timedelta(hours=1),
        now=now,
    )
    admin = Principal(subject="oidc|admin", email="admin@example.test")
    store.redeem_invitation(str(admin_invite["id"]), admin_token, admin, now=now)
    with pytest.raises(MembershipDenied):
        store.create_invitation(
            workspace_id,
            admin,
            email="future-owner@example.test",
            role="Owner",
            token=secrets.token_urlsafe(32),
            expires_at=now + timedelta(hours=1),
            now=now,
        )

    with pytest.raises(MembershipDenied):
        store.create_invitation(
            workspace_id,
            admin,
            email="second-future-owner@example.test",
            role="Owner",
            token=secrets.token_urlsafe(32),
            expires_at=now + timedelta(hours=1),
            now=now,
        )

    revoke_token = secrets.token_urlsafe(32)
    revoke = store.create_invitation(
        workspace_id,
        owner,
        email="revoke@example.test",
        role="Viewer",
        token=revoke_token,
        expires_at=now + timedelta(hours=1),
        now=now,
    )
    store.revoke_invitation(workspace_id, str(revoke["id"]), owner, now=now)
    with pytest.raises(InvitationInvalid):
        store.redeem_invitation(
            str(revoke["id"]),
            revoke_token,
            Principal(subject="oidc|revoke", email="revoke@example.test"),
            now=now + timedelta(seconds=1),
        )


def test_only_owner_can_grant_owner_and_last_owner_cannot_be_removed(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    admin = Principal(subject="oidc|admin", email="admin@example.test")
    invite_token = secrets.token_urlsafe(32)
    invitation = store.create_invitation(
        workspace_id,
        owner,
        email=admin.email,
        role="Admin",
        token=invite_token,
        expires_at=now + timedelta(hours=2),
        now=now,
    )
    store.redeem_invitation(str(invitation["id"]), invite_token, admin, now=now)
    with pytest.raises(MembershipDenied):
        store.change_member_role(
            workspace_id, admin.subject, admin, role="Owner", now=now
        )
    with pytest.raises(MembershipDenied):
        store.create_invitation(
            workspace_id,
            admin,
            email="second-admin@example.test",
            role="Admin",
            token=secrets.token_urlsafe(32),
            expires_at=now + timedelta(hours=1),
            now=now,
        )
    with pytest.raises(WorkspaceConflict):
        store.remove_member(workspace_id, owner.subject, owner, now=now)

    store.change_member_role(workspace_id, admin.subject, owner, role="Owner", now=now)
    store.remove_member(workspace_id, owner.subject, admin, now=now)
    assert [
        item["subject"] for item in store.list_members(workspace_id, admin.subject)
    ] == [admin.subject]


def test_runner_enrollment_keeps_only_token_hash_and_revocation_stops_heartbeats(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)

    runner = store.create_runner_enrollment(
        workspace_id, owner, name="Private runner", token=token, now=now
    )
    runner_id = str(runner["id"])
    listed = store.list_runners(workspace_id, owner.subject)
    assert listed[0]["id"] == runner_id
    assert "token" not in listed[0]
    assert token not in repr(listed)

    with pytest.raises(RunnerCredentialInvalid):
        store.record_runner_heartbeat(
            runner_id, secrets.token_urlsafe(32), now=now + timedelta(seconds=5)
        )

    heartbeat = store.record_runner_heartbeat(
        runner_id, token, now=now + timedelta(seconds=10)
    )
    assert heartbeat["runner_id"] == runner_id
    assert listed[0]["last_heartbeat_at"] is None
    store.revoke_runner(
        workspace_id, runner_id, owner, now=now + timedelta(seconds=20)
    )
    with pytest.raises(RunnerCredentialInvalid):
        store.record_runner_heartbeat(
            runner_id, token, now=now + timedelta(seconds=30)
        )
    audit = store.list_audit_events(workspace_id, owner.subject)
    assert [item["event_type"] for item in audit[:2]] == [
        "runner.revoked",
        "runner.enrollment_created",
    ]


def test_runner_credential_rotation_overlaps_then_expires_previous_secret(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    old_token = secrets.token_urlsafe(32)
    new_token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id, owner, name="Rotating runner", token=old_token, now=now
    )
    runner_id = str(runner["id"])

    rotated = store.rotate_runner_credential(
        workspace_id, runner_id, owner, token=new_token, now=now
    )

    assert rotated["id"] == runner_id
    assert datetime.fromisoformat(str(rotated["previous_credential_expires_at"])) == now + timedelta(minutes=15)
    assert old_token not in repr(rotated)
    assert new_token not in repr(rotated)
    with store._connect() as connection:
        hashes = connection.execute(
            "SELECT token_hash, previous_token_hash FROM cp_runners WHERE id=%s",
            (runner_id,),
        ).fetchone()
    assert hashes["token_hash"] == hashlib.sha256(new_token.encode()).hexdigest()
    assert hashes["previous_token_hash"] == hashlib.sha256(old_token.encode()).hexdigest()
    assert store.record_runner_heartbeat(
        runner_id, old_token, now=now + timedelta(seconds=1)
    )["runner_id"] == runner_id
    old_token_event = {
        "sequence": 1,
        "event_id": "a" * 32,
        "run_id": "rotation-run-1",
        "case_id": "SUP-ROTATE-1",
        "event_type": "workflow.started",
        "occurred_at": (now + timedelta(seconds=2)).isoformat(),
    }
    assert store.record_runner_events(
        runner_id, old_token, [old_token_event], now=now + timedelta(seconds=2)
    ) == [old_token_event["event_id"]]
    assert store.record_runner_heartbeat(
        runner_id, new_token, now=now + timedelta(seconds=16)
    )["runner_id"] == runner_id

    with pytest.raises(RunnerCredentialInvalid):
        store.record_runner_heartbeat(
            runner_id, old_token, now=now + timedelta(minutes=16)
        )
    expired_old_event = {
        **old_token_event,
        "sequence": 2,
        "event_id": "b" * 32,
        "run_id": "rotation-run-2",
        "occurred_at": (now + timedelta(minutes=16)).isoformat(),
    }
    with pytest.raises(RunnerCredentialInvalid):
        store.record_runner_events(
            runner_id, old_token, [expired_old_event], now=now + timedelta(minutes=16)
        )
    assert store.record_runner_heartbeat(
        runner_id, new_token, now=now + timedelta(minutes=16)
    )["runner_id"] == runner_id
    audit = store.list_audit_events(workspace_id, owner.subject)
    runner_credential_events = [
        event["event_type"]
        for event in audit
        if event["event_type"].startswith("runner.credential_")
        or event["event_type"] == "runner.enrollment_created"
    ]
    assert set(runner_credential_events) == {
        "runner.credential_rotated",
        "runner.enrollment_created",
    }


def test_runner_application_url_is_workspace_scoped_and_audited(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="EU runner",
        token=secrets.token_urlsafe(32),
        app_url="https://support.example.test/",
    )

    assert runner["app_url"] == "https://support.example.test"
    updated = store.set_runner_app_url(
        workspace_id, str(runner["id"]), owner, "http://localhost:3000/"
    )
    listed = store.list_runners(workspace_id, owner.subject)
    audit = store.list_audit_events(workspace_id, owner.subject)

    assert updated == {"id": runner["id"], "app_url": "http://localhost:3000"}
    assert listed[0]["app_url"] == "http://localhost:3000"
    assert audit[0]["event_type"] == "runner.application_url_changed"


def test_runner_heartbeat_is_throttled_without_losing_the_last_success(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id, owner, name="Rate-limited runner", token=token, now=now
    )
    runner_id = str(runner["id"])

    first = store.record_runner_heartbeat(runner_id, token, now=now)
    with pytest.raises(RateLimitExceeded) as blocked:
        store.record_runner_heartbeat(runner_id, token, now=now)
    assert blocked.value.retry_after_seconds == 15
    assert store.list_runners(workspace_id, owner.subject)[0]["last_heartbeat_at"] == first[
        "last_heartbeat_at"
    ]

    next_heartbeat = store.record_runner_heartbeat(
        runner_id, token, now=now + timedelta(seconds=15)
    )
    assert next_heartbeat["last_heartbeat_at"] != first["last_heartbeat_at"]


def test_runner_run_events_are_metadata_only_idempotent_and_workspace_scoped(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Support runner",
        token=token,
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    runner_id = str(runner["id"])
    event = {
        "sequence": 1,
        "event_id": "e" * 32,
        "run_id": "run-1",
        "case_id": "SUP-1",
        "event_type": "decision.approved",
        "occurred_at": "2026-11-26T12:00:00+00:00",
        "from_status": "awaiting_human",
        "to_status": "approved",
        "decision_version": 3,
        "actor_id": "f" * 64,
        "actor_role": "Approver",
    }

    assert store.record_runner_events(runner_id, token, [event]) == [event["event_id"]]
    assert store.record_runner_events(runner_id, token, [event]) == [event["event_id"]]
    with pytest.raises(WorkspaceConflict, match="reused with different metadata"):
        store.record_runner_events(
            runner_id, token, [{**event, "to_status": "rejected"}]
        )

    audit = store.list_audit_events(workspace_id, owner.subject)
    delivered = next(item for item in audit if item.get("event_id") == event["event_id"])
    assert delivered["source"] == "runner"
    assert delivered["runner_id"] == runner_id
    assert delivered["target_id"] == "run-1"
    assert delivered["case_id"] == "SUP-1"
    assert delivered["actor_role"] == "Approver"
    assert "ticket_body" not in delivered
    with pytest.raises(RunnerCredentialInvalid):
        store.record_runner_events(runner_id, "x" * 43, [event])


def test_runner_event_ingestion_rate_limit_preserves_idempotent_retries(
    store, owner, monkeypatch
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Support runner",
        token=token,
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    runner_id = str(runner["id"])
    now = datetime.now(UTC)
    monkeypatch.setattr(control_store_module, "_RUNNER_EVENT_RATE_LIMIT", 1)
    first_event = {
        "sequence": 1,
        "event_id": "a" * 32,
        "run_id": "run-1",
        "case_id": "SUP-1",
        "event_type": "workflow.started",
        "occurred_at": now.isoformat(),
    }

    assert store.record_runner_events(runner_id, token, [first_event], now=now) == [
        first_event["event_id"]
    ]
    assert store.record_runner_events(runner_id, token, [first_event], now=now) == [
        first_event["event_id"]
    ]
    with pytest.raises(RateLimitExceeded) as blocked:
        store.record_runner_events(
            runner_id,
            token,
            [
                {
                    **first_event,
                    "sequence": 2,
                    "event_id": "b" * 32,
                    "run_id": "run-2",
                }
            ],
            now=now,
        )
    assert blocked.value.retry_after_seconds == 3600


def test_runner_enrollment_requires_workspace_admin(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    builder = Principal(subject="oidc|builder", email="builder@example.test")
    token = secrets.token_urlsafe(32)
    invite = store.create_invitation(
        workspace_id,
        owner,
        email=builder.email,
        role="Builder",
        token=token,
        expires_at=now + timedelta(hours=1),
        now=now,
    )
    store.redeem_invitation(str(invite["id"]), token, builder, now=now)

    runner_token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Admin-owned runner",
        token=runner_token,
        now=now,
    )

    with pytest.raises(MembershipDenied):
        store.create_runner_enrollment(
            workspace_id,
            builder,
            name="Unauthorized runner",
            token=secrets.token_urlsafe(32),
            now=now,
        )
    with pytest.raises(MembershipDenied):
        store.rotate_runner_credential(
            workspace_id,
            str(runner["id"]),
            builder,
            token=secrets.token_urlsafe(32),
            now=now + timedelta(seconds=1),
        )


def test_runner_credential_expiry_rejects_late_heartbeats(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Short-lived runner",
        token=token,
        expires_at=now + timedelta(days=1),
        now=now,
    )

    with pytest.raises(RunnerCredentialInvalid):
        store.record_runner_heartbeat(
            str(runner["id"]), token, now=now + timedelta(days=1)
        )


def test_runner_expiry_migration_backfills_existing_v2_rows(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    created_at = datetime(2025, 1, 1, tzinfo=UTC)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Existing v2 runner",
        token=secrets.token_urlsafe(32),
        now=created_at,
    )

    with store._connect() as connection:
        connection.execute(
            "UPDATE cp_runners SET created_at=%s WHERE id=%s",
            (created_at, runner["id"]),
        )
        connection.execute("ALTER TABLE cp_runners DROP COLUMN expires_at")
        connection.execute(
            "DELETE FROM control_plane_schema_migrations WHERE version=3"
        )

    upgraded = PostgresControlPlaneStore(store.dsn, audit_hash_key=store.audit_hash_key)
    listed = upgraded.list_runners(workspace_id, owner.subject)

    assert listed[0]["expires_at"] == (created_at + timedelta(days=90)).isoformat()


def test_rate_limit_migrations_apply_to_pre_rate_limit_database(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    with store._connect() as connection:
        connection.execute("DROP TABLE cp_admin_rate_limits")
        connection.execute("DROP TABLE cp_runner_session_rate_limits")
        connection.execute(
            "DELETE FROM control_plane_schema_migrations WHERE version IN (4, 5, 12)"
        )

    upgraded = PostgresControlPlaneStore(store.dsn, audit_hash_key=store.audit_hash_key)
    invitation = upgraded.create_invitation(
        workspace_id,
        owner,
        email="builder@example.test",
        role="Builder",
        token=secrets.token_urlsafe(32),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    runner = upgraded.create_runner_enrollment(
        workspace_id,
        owner,
        name="Workspace runner",
        token=secrets.token_urlsafe(32),
    )
    grant = upgraded.authorize_runner_session(
        workspace_id, str(runner["id"]), owner.subject
    )

    assert invitation["email"] == "builder@example.test"
    assert grant.role == "Owner"
    assert grant.membership_generation


def test_runner_credential_overlap_migration_applies_to_v11_database(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    old_token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id, owner, name="Existing runner", token=old_token, now=now
    )
    with store._connect() as connection:
        connection.execute("ALTER TABLE cp_runners DROP COLUMN previous_token_expires_at")
        connection.execute("ALTER TABLE cp_runners DROP COLUMN previous_token_hash")
        connection.execute(
            "ALTER TABLE cp_admin_rate_limits DROP CONSTRAINT cp_admin_rate_limits_action_check"
        )
        connection.execute(
            """ALTER TABLE cp_admin_rate_limits ADD CONSTRAINT cp_admin_rate_limits_action_check
            CHECK(action IN ('invitation.create','runner.enrollment.create'))"""
        )
        connection.execute(
            "DELETE FROM control_plane_schema_migrations WHERE version=12"
        )

    upgraded = PostgresControlPlaneStore(store.dsn, audit_hash_key=store.audit_hash_key)
    new_token = secrets.token_urlsafe(32)
    rotated = upgraded.rotate_runner_credential(
        workspace_id, str(runner["id"]), owner, token=new_token, now=now
    )

    assert rotated["id"] == runner["id"]
    assert upgraded.record_runner_heartbeat(
        str(runner["id"]), old_token, now=now + timedelta(seconds=1)
    )["runner_id"] == runner["id"]


def test_runner_credential_rotation_is_rate_limited_per_admin_and_workspace(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Rate-limited runner",
        token=secrets.token_urlsafe(32),
        now=now,
    )
    for offset in range(control_store_module._RUNNER_CREDENTIAL_ROTATION_RATE_LIMIT):
        store.rotate_runner_credential(
            workspace_id,
            str(runner["id"]),
            owner,
            token=secrets.token_urlsafe(32),
            now=now + timedelta(seconds=offset),
        )

    with pytest.raises(RateLimitExceeded):
        store.rotate_runner_credential(
            workspace_id,
            str(runner["id"]),
            owner,
            token=secrets.token_urlsafe(32),
            now=now + timedelta(seconds=10),
        )


def test_simulated_publication_event_migration_expands_existing_v10_check(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Demo runner",
        token=token,
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )

    # Recreate the v10 event constraint so this exercises an in-place upgrade,
    # including installations that already ran every migration through v10.
    with store._connect() as connection:
        connection.execute(
            "ALTER TABLE cp_runner_events DROP CONSTRAINT cp_runner_events_event_type_check"
        )
        connection.execute(
            """ALTER TABLE cp_runner_events ADD CONSTRAINT cp_runner_events_event_type_check
            CHECK(event_type IN (
                'workflow.started','draft.edited','model.review_failed',
                'model.review_unknown','decision.approved','decision.rejected',
                'publish.attempted','publish.succeeded','publish.failed','publish.unknown'
            ))"""
        )
        connection.execute(
            "DELETE FROM control_plane_schema_migrations WHERE version=11"
        )

    upgraded = PostgresControlPlaneStore(store.dsn, audit_hash_key=store.audit_hash_key)
    event = {
        "sequence": 1,
        "event_id": "a" * 32,
        "run_id": "demo-run-1",
        "case_id": "SUP-DEMO-1",
        "event_type": "publish.simulated",
        "occurred_at": datetime.now(UTC).isoformat(),
        "outcome": "simulated",
    }

    assert upgraded.record_runner_events(str(runner["id"]), token, [event]) == [
        event["event_id"]
    ]
    delivered = next(
        item
        for item in upgraded.list_audit_events(workspace_id, owner.subject)
        if item.get("event_id") == event["event_id"]
    )
    assert delivered["event_type"] == "publish.simulated"
    assert delivered["outcome"] == "simulated"


def test_runner_session_uses_current_workspace_role_and_rejects_revoked_runner(
    store, owner
) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    viewer = Principal(subject="oidc|viewer", email="viewer@example.test")
    invitation_token = secrets.token_urlsafe(32)
    invitation = store.create_invitation(
        workspace_id,
        owner,
        email=viewer.email,
        role="Viewer",
        token=invitation_token,
        expires_at=now + timedelta(hours=1),
        now=now,
    )
    store.redeem_invitation(str(invitation["id"]), invitation_token, viewer, now=now)
    runner_token = secrets.token_urlsafe(32)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Workspace runner",
        token=runner_token,
        expires_at=now + timedelta(days=1),
        now=now,
    )
    runner_id = str(runner["id"])

    viewer_grant = store.authorize_runner_session(
        workspace_id, runner_id, viewer.subject, now=now + timedelta(seconds=1)
    )
    assert viewer_grant.role == "Viewer"
    assert store.authorize_runner_action(
        workspace_id, runner_id, viewer.subject, "read_support_data",
        membership_generation=viewer_grant.membership_generation, now=now
    ) == "Viewer"
    with pytest.raises(MembershipDenied):
        store.authorize_runner_action(
            workspace_id, runner_id, viewer.subject, "operate_ticket",
            membership_generation=viewer_grant.membership_generation, now=now
        )
    store.change_member_role(
        workspace_id, viewer.subject, owner, role="Operator", now=now
    )
    with pytest.raises(WorkspaceNotFound):
        store.authorize_runner_action(
            workspace_id, runner_id, viewer.subject, "read_support_data",
            membership_generation=viewer_grant.membership_generation, now=now
        )
    operator_grant = store.authorize_runner_session(
        workspace_id, runner_id, viewer.subject, now=now
    )
    assert store.authorize_runner_action(
        workspace_id, runner_id, viewer.subject, "operate_ticket",
        membership_generation=operator_grant.membership_generation, now=now
    ) == "Operator"
    with pytest.raises(MembershipDenied):
        store.authorize_runner_action(
            workspace_id, runner_id, viewer.subject, "approve_draft",
            membership_generation=operator_grant.membership_generation, now=now
        )
    store.revoke_runner(workspace_id, runner_id, owner, now=now + timedelta(seconds=2))
    with pytest.raises(WorkspaceNotFound):
        store.authorize_runner_session(
            workspace_id, runner_id, viewer.subject, now=now + timedelta(seconds=3)
        )
    with pytest.raises(WorkspaceNotFound):
        store.authorize_runner_action(
            workspace_id, runner_id, viewer.subject, "operate_ticket",
            membership_generation=operator_grant.membership_generation, now=now
        )

    active_runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Replacement runner",
        token=secrets.token_urlsafe(32),
        expires_at=now + timedelta(days=1),
        now=now,
    )
    active_runner_id = str(active_runner["id"])
    store.remove_member(workspace_id, viewer.subject, owner, now=now)
    with pytest.raises(WorkspaceNotFound):
        store.authorize_runner_action(
            workspace_id, active_runner_id, viewer.subject, "read_support_data",
            membership_generation=operator_grant.membership_generation, now=now
        )
    assert any(
        event["event_type"] == "runner.session_issued"
        for event in store.list_audit_events(workspace_id, owner.subject)
    )


def test_runner_session_issuance_is_limited_per_member_and_runner(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Primary runner",
        token=secrets.token_urlsafe(32),
        now=now,
    )
    runner_id = str(runner["id"])
    other_runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Secondary runner",
        token=secrets.token_urlsafe(32),
        now=now,
    )

    for _ in range(30):
        assert store.authorize_runner_session(
            workspace_id, runner_id, owner.subject, now=now
        ).role == "Owner"

    with pytest.raises(RateLimitExceeded) as blocked:
        store.authorize_runner_session(
            workspace_id, runner_id, owner.subject, now=now
        )
    assert blocked.value.retry_after_seconds == 60

    assert store.authorize_runner_session(
        workspace_id,
        str(other_runner["id"]),
        owner.subject,
        now=now,
    ).role == "Owner"
    assert store.authorize_runner_session(
        workspace_id,
        runner_id,
        owner.subject,
        now=now + timedelta(seconds=60),
    ).role == "Owner"


def test_runner_handoff_is_single_use_short_lived_and_bound_to_active_runner(
    store, owner
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    principal = Principal(
        subject=owner.subject,
        email=owner.email,
        expires_at=int((now + timedelta(hours=1)).timestamp()),
    )
    workspace = store.create_workspace(principal, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    runner = store.create_runner_enrollment(
        workspace_id,
        principal,
        name="Handoff runner",
        token=secrets.token_urlsafe(32),
        now=now,
    )
    runner_id = str(runner["id"])
    code = secrets.token_urlsafe(32)
    expires_at = store.create_runner_session_handoff(
        workspace_id, runner_id, principal, code=code, now=now
    )

    assert expires_at <= now + timedelta(seconds=60)
    assert expires_at > now + timedelta(seconds=30)
    with store._connect() as connection:
        saved = connection.execute(
            "SELECT token_hash FROM cp_runner_session_handoffs WHERE workspace_id=%s",
            (workspace_id,),
        ).fetchone()
    assert saved["token_hash"] == hashlib.sha256(code.encode()).hexdigest()
    assert saved["token_hash"] != code

    with pytest.raises(RunnerHandoffInvalid):
        store.redeem_runner_session_handoff(
            code,
            workspace_id=workspace_id,
            runner_id="f" * 32,
            now=now + timedelta(seconds=1),
        )

    with pytest.raises(RunnerHandoffInvalid):
        store.redeem_runner_session_handoff(
            code,
            workspace_id=workspace_id,
            runner_id=runner_id,
            now=expires_at + timedelta(seconds=1),
        )

    def redeem():
        return store.redeem_runner_session_handoff(
            code,
            workspace_id=workspace_id,
            runner_id=runner_id,
            now=now + timedelta(seconds=1),
        )

    def redeem_or_error():
        try:
            return redeem()
        except RunnerHandoffInvalid as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: redeem_or_error(), range(2)))
    successful = [result for result in results if not isinstance(result, Exception)]
    rejected = [result for result in results if isinstance(result, RunnerHandoffInvalid)]
    assert len(successful) == 1
    assert len(rejected) == 1
    grant = successful[0]
    assert grant.subject == principal.subject
    assert grant.email == principal.email
    assert grant.role == "Owner"
    assert grant.workspace_id == workspace_id
    assert grant.runner_id == runner_id

    events = store.list_audit_events(workspace_id, principal.subject)
    handoff_events = [
        event["event_type"]
        for event in events
        if event["event_type"].startswith("runner.session_handoff_")
    ]
    assert handoff_events[:2] == [
        "runner.session_handoff_redeemed",
        "runner.session_handoff_issued",
    ]


def test_runner_handoff_expires_and_is_revoked_by_membership_generation_change(
    store, owner
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Handoff runner",
        token=secrets.token_urlsafe(32),
        now=now,
    )
    runner_id = str(runner["id"])
    expired_principal = Principal(
        subject=owner.subject,
        email=owner.email,
        expires_at=int((now + timedelta(seconds=50)).timestamp()),
    )
    with pytest.raises(RunnerHandoffInvalid):
        store.create_runner_session_handoff(
            workspace_id,
            runner_id,
            expired_principal,
            code=secrets.token_urlsafe(32),
            now=now,
        )

    viewer = Principal(
        subject="oidc|handoff-viewer",
        email="handoff-viewer@example.test",
        expires_at=int((now + timedelta(hours=1)).timestamp()),
    )
    invitation_token = secrets.token_urlsafe(32)
    invitation = store.create_invitation(
        workspace_id,
        owner,
        email=viewer.email,
        role="Viewer",
        token=invitation_token,
        expires_at=now + timedelta(hours=1),
        now=now,
    )
    store.redeem_invitation(str(invitation["id"]), invitation_token, viewer, now=now)
    code = secrets.token_urlsafe(32)
    store.create_runner_session_handoff(
        workspace_id, runner_id, viewer, code=code, now=now + timedelta(seconds=1)
    )
    store.change_member_role(
        workspace_id, viewer.subject, owner, role="Operator", now=now + timedelta(seconds=2)
    )
    with pytest.raises(RunnerHandoffInvalid):
        store.redeem_runner_session_handoff(
            code,
            workspace_id=workspace_id,
            runner_id=runner_id,
            now=now + timedelta(seconds=3),
        )


def test_external_write_authorization_rechecks_live_role_and_runner(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="support-team")
    workspace_id = str(workspace["id"])
    approver = Principal(subject="oidc|approver", email="approver@example.test")
    now = datetime.now(UTC)
    invite_token = secrets.token_urlsafe(32)
    invitation = store.create_invitation(
        workspace_id,
        owner,
        email=approver.email,
        role="Approver",
        token=invite_token,
        expires_at=now + timedelta(hours=2),
        now=now,
    )
    store.redeem_invitation(str(invitation["id"]), invite_token, approver, now=now)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="CI runner",
        token=secrets.token_urlsafe(32),
        expires_at=now + timedelta(days=30),
        now=now,
    )
    runner_id = str(runner["id"])
    approver_grant = store.authorize_runner_session(
        workspace_id, runner_id, approver.subject, now=now
    )
    owner_grant = store.authorize_runner_session(
        workspace_id, runner_id, owner.subject, now=now
    )

    assert store.authorize_runner_action(
        workspace_id, runner_id, approver.subject, "publish_ticket_reply",
        membership_generation=approver_grant.membership_generation, now=now
    ) == "Approver"
    assert store.authorize_runner_action(
        workspace_id, runner_id, owner.subject, "manage_retention_policy",
        membership_generation=owner_grant.membership_generation, now=now
    ) == "Owner"
    with pytest.raises(MembershipDenied):
        store.authorize_runner_action(
            workspace_id, runner_id, approver.subject, "manage_retention_policy",
            membership_generation=approver_grant.membership_generation, now=now
        )

    store.change_member_role(
        workspace_id, approver.subject, owner, role="Operator", now=now
    )
    with pytest.raises(WorkspaceNotFound):
        store.authorize_runner_action(
            workspace_id, runner_id, approver.subject, "read_support_data",
            membership_generation=approver_grant.membership_generation, now=now
        )
    operator_grant = store.authorize_runner_session(
        workspace_id, runner_id, approver.subject, now=now
    )
    with pytest.raises(MembershipDenied):
        store.authorize_runner_action(
            workspace_id, runner_id, approver.subject, "publish_ticket_reply",
            membership_generation=operator_grant.membership_generation, now=now
        )

    store.change_member_role(
        workspace_id, approver.subject, owner, role="Approver", now=now
    )
    refreshed_approver_grant = store.authorize_runner_session(
        workspace_id, runner_id, approver.subject, now=now
    )
    store.revoke_runner(workspace_id, runner_id, owner, now=now)
    with pytest.raises(WorkspaceNotFound):
        store.authorize_runner_action(
            workspace_id, runner_id, approver.subject, "publish_ticket_reply",
            membership_generation=refreshed_approver_grant.membership_generation, now=now
        )


def test_reinvited_member_cannot_reuse_pre_removal_runner_session(store, owner) -> None:
    workspace = store.create_workspace(owner, name="Support Team", slug="session-revoke")
    workspace_id = str(workspace["id"])
    now = datetime.now(UTC)
    member = Principal(subject="oidc|returning", email="returning@example.test")
    first_token = secrets.token_urlsafe(32)
    first_invitation = store.create_invitation(
        workspace_id,
        owner,
        email=member.email,
        role="Approver",
        token=first_token,
        expires_at=now + timedelta(hours=1),
        now=now,
    )
    store.redeem_invitation(str(first_invitation["id"]), first_token, member, now=now)
    runner = store.create_runner_enrollment(
        workspace_id,
        owner,
        name="Support runner",
        token=secrets.token_urlsafe(32),
        expires_at=now + timedelta(days=1),
        now=now,
    )
    runner_id = str(runner["id"])
    old_grant = store.authorize_runner_session(
        workspace_id, runner_id, member.subject, now=now
    )

    store.remove_member(workspace_id, member.subject, owner, now=now)
    second_token = secrets.token_urlsafe(32)
    second_invitation = store.create_invitation(
        workspace_id,
        owner,
        email=member.email,
        role="Approver",
        token=second_token,
        expires_at=now + timedelta(hours=1),
        now=now + timedelta(seconds=1),
    )
    store.redeem_invitation(
        str(second_invitation["id"]),
        second_token,
        member,
        now=now + timedelta(seconds=1),
    )

    with pytest.raises(WorkspaceNotFound):
        store.authorize_runner_action(
            workspace_id,
            runner_id,
            member.subject,
            "publish_ticket_reply",
            membership_generation=old_grant.membership_generation,
            now=now + timedelta(seconds=2),
        )

    new_grant = store.authorize_runner_session(
        workspace_id, runner_id, member.subject, now=now + timedelta(seconds=2)
    )
    assert new_grant.membership_generation != old_grant.membership_generation
    assert store.authorize_runner_action(
        workspace_id,
        runner_id,
        member.subject,
        "publish_ticket_reply",
        membership_generation=new_grant.membership_generation,
        now=now + timedelta(seconds=2),
    ) == "Approver"

def test_control_plane_database_target_comparison_ignores_credentials() -> None:
    pytest.importorskip("psycopg")

    control_plane = PostgresControlPlaneStore.database_target(
        "host=db.example.test port=5432 dbname=control user=control_user"
    )
    same_runner_database = PostgresControlPlaneStore.database_target(
        "host=db.example.test port=5432 dbname=control user=runner_user"
    )
    runner_database = PostgresControlPlaneStore.database_target(
        "host=db.example.test port=5432 dbname=runner user=runner_user"
    )

    assert control_plane == same_runner_database
    assert control_plane != runner_database

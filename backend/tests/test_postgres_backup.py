from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from app import postgres_backup


def archive_checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_postgres_backup_uses_service_name_verifies_archive_and_reports_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def run(command, **_kwargs):
        commands.append(command)
        if command[0] == "pg_dump":
            archive_path = Path(command[command.index("--file") + 1])
            archive_path.write_bytes(b"verified archive bytes")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: name)
    monkeypatch.setattr(postgres_backup.subprocess, "run", run)

    destination, checksum = postgres_backup.create_postgres_backup(
        "support-backup", tmp_path / "runner.dump"
    )

    assert destination.read_bytes() == b"verified archive bytes"
    assert checksum == "74e79ddd5e5b690dbfb0995c1af7c4a86feaeff0b5f5b8d667fc2cda3360a489"
    assert commands[0][-2:] == ["--dbname", "service=support-backup"]
    assert commands[0][1:3] == ["--format=custom", "--no-owner"]
    assert commands[1][1] == "--list"
    assert not list(tmp_path.glob("*.staging"))


def test_postgres_backup_never_overwrites_an_existing_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "runner.dump"
    destination.write_bytes(b"keep this archive")
    monkeypatch.setattr(
        postgres_backup.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("Existing destination must fail before pg_dump."),
    )

    with pytest.raises(FileExistsError, match="already exists"):
        postgres_backup.create_postgres_backup("support-backup", destination)

    assert destination.read_bytes() == b"keep this archive"


@pytest.mark.parametrize("service", ["", "postgresql://user:secret@db/prod", "bad name", "a" * 64])
def test_postgres_backup_rejects_dsn_or_invalid_service_names(
    tmp_path: Path, service: str
) -> None:
    with pytest.raises(ValueError, match="service name"):
        postgres_backup.create_postgres_backup(service, tmp_path / "runner.dump")


def test_postgres_backup_does_not_publish_when_archive_verification_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def run(command, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            Path(command[command.index("--file") + 1]).write_bytes(b"unreadable")
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: name)
    monkeypatch.setattr(postgres_backup.subprocess, "run", run)
    destination = tmp_path / "runner.dump"

    with pytest.raises(RuntimeError, match="could not verify"):
        postgres_backup.create_postgres_backup("support-backup", destination)

    assert not destination.exists()
    assert not list(tmp_path.glob("*.staging"))


def test_postgres_backup_fails_closed_when_client_tools_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        postgres_backup.shutil,
        "which",
        lambda name: "pg_dump" if name == "pg_dump" else None,
    )

    with pytest.raises(RuntimeError, match="client tools"):
        postgres_backup.create_postgres_backup("support-backup", tmp_path / "runner.dump")


def test_postgres_restore_checks_empty_target_then_restores_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "runner.dump"
    archive.write_bytes(b"trusted archive")
    commands: list[list[str]] = []

    def run(command, **_kwargs):
        commands.append(command)
        if command[0] == "psql":
            return SimpleNamespace(returncode=0, stdout="ready\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: name)
    monkeypatch.setattr(postgres_backup.subprocess, "run", run)

    database = postgres_backup.restore_postgres_backup(
        "isolated-restore",
        "support_restore_test",
        archive,
        expected_sha256=archive_checksum(archive),
        confirm_empty_target=True,
        confirm_trusted_archive=True,
    )

    assert database == "support_restore_test"
    assert [command[0] for command in commands] == ["pg_restore", "psql", "pg_restore"]
    assert commands[1][commands[1].index("--dbname") + 1] == "service=isolated-restore"
    assert "current_database() = 'support_restore_test'" in commands[1][-1]
    assert "FROM pg_event_trigger" in commands[1][-1]
    assert "FROM pg_publication" in commands[1][-1]
    assert "FROM pg_subscription" in commands[1][-1]
    assert "FROM pg_default_acl" in commands[1][-1]
    assert "FROM pg_largeobject_metadata" in commands[1][-1]
    assert commands[2][1:5] == [
        "--exit-on-error",
        "--single-transaction",
        "--no-owner",
        "--no-privileges",
    ]
    assert commands[2][-2:] == ["service=isolated-restore", str(archive)]


def test_postgres_restore_rejects_an_archive_without_the_recorded_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "runner.dump"
    archive.write_bytes(b"archive whose hash was not approved")
    monkeypatch.setattr(
        postgres_backup.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("Checksum failure must precede database access."),
    )

    with pytest.raises(RuntimeError, match="SHA-256 did not match"):
        postgres_backup.restore_postgres_backup(
            "isolated-restore",
            "support_restore_test",
            archive,
            expected_sha256="0" * 64,
            confirm_empty_target=True,
            confirm_trusted_archive=True,
        )


@pytest.mark.parametrize("checksum", ["", "not-a-hash", "0" * 63, "g" * 64])
def test_postgres_restore_rejects_invalid_expected_checksum_before_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checksum: str
) -> None:
    monkeypatch.setattr(
        postgres_backup.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("Invalid checksum must be rejected before I/O."),
    )

    with pytest.raises(ValueError, match="expected archive SHA-256"):
        postgres_backup.restore_postgres_backup(
            "isolated-restore",
            "support_restore_test",
            tmp_path / "missing.dump",
            expected_sha256=checksum,
            confirm_empty_target=True,
            confirm_trusted_archive=True,
        )


@pytest.mark.parametrize(
    "confirmation, message",
    [
        ({"confirm_empty_target": False, "confirm_trusted_archive": True}, "empty-target"),
        ({"confirm_empty_target": True, "confirm_trusted_archive": False}, "trusted-archive"),
    ],
)
def test_postgres_restore_requires_both_operator_confirmations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    confirmation: dict[str, bool],
    message: str,
) -> None:
    monkeypatch.setattr(
        postgres_backup.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("Confirmation must be checked before execution."),
    )

    with pytest.raises(ValueError, match=message):
        postgres_backup.restore_postgres_backup(
            "restore-target",
            "support_restore_test",
            tmp_path / "missing.dump",
            **confirmation,
        )


def test_postgres_restore_refuses_a_nonempty_or_mismatched_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "runner.dump"
    archive.write_bytes(b"trusted archive")
    commands: list[list[str]] = []

    def run(command, **_kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0, stdout="unsafe\n")

    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: name)
    monkeypatch.setattr(postgres_backup.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="named empty database"):
        postgres_backup.restore_postgres_backup(
            "restore-target",
            "support_restore_test",
            archive,
            expected_sha256=archive_checksum(archive),
            confirm_empty_target=True,
            confirm_trusted_archive=True,
        )

    assert [command[0] for command in commands] == ["pg_restore", "psql"]


def test_postgres_restore_rolls_back_on_restore_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "runner.dump"
    archive.write_bytes(b"trusted archive")
    calls = 0

    def run(command, **_kwargs):
        nonlocal calls
        calls += 1
        if command[0] == "psql":
            return SimpleNamespace(returncode=0, stdout="ready\n")
        if calls == 3:
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(postgres_backup.shutil, "which", lambda name: name)
    monkeypatch.setattr(postgres_backup.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="transaction was rolled back"):
        postgres_backup.restore_postgres_backup(
            "restore-target",
            "support_restore_test",
            archive,
            expected_sha256=archive_checksum(archive),
            confirm_empty_target=True,
            confirm_trusted_archive=True,
        )


@pytest.mark.parametrize("database", ["", "postgresql://db/prod", "bad name", "name' OR true--"])
def test_postgres_restore_rejects_unsafe_database_names(
    tmp_path: Path, database: str
) -> None:
    with pytest.raises(ValueError, match="database name"):
        postgres_backup.restore_postgres_backup(
            "restore-target",
            database,
            tmp_path / "missing.dump",
            confirm_empty_target=True,
            confirm_trusted_archive=True,
        )

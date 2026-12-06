from __future__ import annotations

import sqlite3
import sys

import pytest
from app import backup as backup_cli
from app.backup import create_backup, restore_backup
from app.fixtures import demo_cases
from app.store import LocalStore


def test_backup_and_restore_keep_a_consistent_state_snapshot(tmp_path) -> None:
    source = tmp_path / "state.sqlite3"
    backup = tmp_path / "backups" / "daily.sqlite3"
    backup.parent.mkdir()
    store = LocalStore(source)
    case = demo_cases()[0]
    store.save_case(case)

    assert create_backup(source, backup) == backup
    restored_path, safety_copy = restore_backup(backup, tmp_path / "restored.sqlite3")

    assert safety_copy is None
    restored = LocalStore(restored_path)
    assert restored.load_cases()[case.id] == case
    with sqlite3.connect(restored_path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_backup_refuses_overwrite_and_same_file(tmp_path) -> None:
    source = tmp_path / "state.sqlite3"
    LocalStore(source)

    with pytest.raises(ValueError, match="must differ"):
        create_backup(source, source)
    backup = create_backup(source, tmp_path / "backup.sqlite3")
    with pytest.raises(FileExistsError, match="already exists"):
        create_backup(source, backup)


def test_restore_requires_explicit_replace_and_preserves_a_safety_copy(tmp_path) -> None:
    source = tmp_path / "backup.sqlite3"
    target = tmp_path / "state.sqlite3"
    source_store = LocalStore(source)
    case = demo_cases()[0]
    source_store.save_case(case)
    target_store = LocalStore(target)
    other_case = demo_cases()[1]
    target_store.save_case(other_case)

    with pytest.raises(FileExistsError, match="--replace"):
        restore_backup(source, target)

    restored_path, safety_copy = restore_backup(source, target, replace=True)

    assert restored_path == target
    assert safety_copy is not None and safety_copy.is_file()
    assert LocalStore(restored_path).load_cases() == {case.id: case}
    assert LocalStore(safety_copy).load_cases() == {other_case.id: other_case}


def test_corrupt_backup_does_not_replace_an_existing_target(tmp_path) -> None:
    source = tmp_path / "corrupt.sqlite3"
    target = tmp_path / "state.sqlite3"
    source.write_bytes(b"not a sqlite database")
    target_store = LocalStore(target)
    case = demo_cases()[0]
    target_store.save_case(case)

    with pytest.raises(sqlite3.DatabaseError):
        restore_backup(source, target, replace=True)

    assert LocalStore(target).load_cases() == {case.id: case}


@pytest.mark.parametrize("command", ["create", "restore"])
def test_backup_cli_refuses_sqlite_fallback_when_postgres_is_active(
    command: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "snapshot.sqlite3"
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "postgresql://db.example.test/support")
    monkeypatch.setattr(sys, "argv", ["app.backup", command, str(destination)])
    monkeypatch.setattr(
        backup_cli,
        "create_backup",
        lambda *_args, **_kwargs: pytest.fail("SQLite backup must be blocked before file access"),
    )
    monkeypatch.setattr(
        backup_cli,
        "restore_backup",
        lambda *_args, **_kwargs: pytest.fail("SQLite restore must be blocked before file access"),
    )

    with pytest.raises(SystemExit, match="PostgreSQL is the active runner store"):
        backup_cli.main()

    assert not destination.exists()


@pytest.mark.parametrize("command", ["create", "restore"])
def test_backup_cli_detects_file_backed_postgres_dsn(
    command: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "snapshot.sqlite3"
    dsn_file = tmp_path / "database-url"
    dsn_file.write_text("postgresql://db.example.test/support\n", encoding="utf-8")
    monkeypatch.delenv("SUPPORT_WORKFLOW_DATABASE_URL", raising=False)
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL_FILE", str(dsn_file))
    monkeypatch.setattr(sys, "argv", ["app.backup", command, str(destination)])
    monkeypatch.setattr(
        backup_cli,
        "create_backup",
        lambda *_args, **_kwargs: pytest.fail("SQLite backup must be blocked before file access"),
    )
    monkeypatch.setattr(
        backup_cli,
        "restore_backup",
        lambda *_args, **_kwargs: pytest.fail("SQLite restore must be blocked before file access"),
    )

    with pytest.raises(SystemExit, match="PostgreSQL is the active runner store"):
        backup_cli.main()

    assert not destination.exists()


@pytest.mark.parametrize("command", ["create", "restore"])
def test_backup_cli_requires_explicit_sqlite_only_opt_in_for_postgres(
    command: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.sqlite3"
    destination = tmp_path / "snapshot.sqlite3"
    LocalStore(source)
    monkeypatch.setenv("SUPPORT_WORKFLOW_DATABASE_URL", "postgresql://db.example.test/support")
    if command == "create":
        argv = [
            "app.backup", "create", str(destination), "--source", str(source), "--sqlite-only"
        ]
    else:
        argv = [
            "app.backup", "restore", str(source), "--destination", str(destination), "--sqlite-only"
        ]
    monkeypatch.setattr(sys, "argv", argv)

    assert backup_cli.main() == 0
    assert destination.is_file()


def test_backup_and_restore_reject_source_and_destination_symlinks(tmp_path) -> None:
    source = tmp_path / "state.sqlite3"
    store = LocalStore(source)
    case = demo_cases()[0]
    store.save_case(case)
    backup = create_backup(source, tmp_path / "snapshot.sqlite3")

    source_link = tmp_path / "source-link.sqlite3"
    backup_link = tmp_path / "backup-link.sqlite3"
    dest_target = tmp_path / "dest-target.sqlite3"
    dest_link = tmp_path / "dest-link.sqlite3"
    try:
        source_link.symlink_to(source)
        backup_link.symlink_to(backup)
        dest_link.symlink_to(dest_target)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable in current test environment: {exc}")

    with pytest.raises(ValueError, match="source symlink"):
        create_backup(source_link, tmp_path / "from-sym-src.sqlite3")
    with pytest.raises(ValueError, match="source symlink"):
        restore_backup(backup_link, tmp_path / "from-sym-bak.sqlite3")
    with pytest.raises(ValueError, match="destination symlink"):
        create_backup(source, dest_link)
    with pytest.raises(ValueError, match="destination symlink"):
        restore_backup(backup, dest_link)
    assert not dest_target.exists()


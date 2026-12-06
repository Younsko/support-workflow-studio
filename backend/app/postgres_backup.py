"""Create verified PostgreSQL custom-format backups through libpq services.

The service name, rather than a DSN, is passed to PostgreSQL client tools so a
password is not exposed in process arguments. The operator must configure the
service and password file using the host's approved secret-management process.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_SERVICE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,63}$")
_DATABASE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,63}$")
_DOCKER_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256 = re.compile(r"^[a-fA-F0-9]{64}$")
_EMPTY_TARGET_SQL = """
SELECT CASE
  WHEN current_database() = '{database}'
   AND NOT EXISTS (
     SELECT 1
       FROM pg_class AS c
       JOIN pg_namespace AS n ON n.oid = c.relnamespace
      WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
        AND n.nspname NOT LIKE 'pg_toast%'
        AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
   )
   AND NOT EXISTS (
     SELECT 1
       FROM pg_namespace
      WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'public')
        AND nspname NOT LIKE 'pg_toast%'
   )
   AND NOT EXISTS (
     SELECT 1
       FROM pg_proc AS p
       JOIN pg_namespace AS n ON n.oid = p.pronamespace
      WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
        AND n.nspname NOT LIKE 'pg_toast%'
   )
   AND NOT EXISTS (
     SELECT 1
       FROM pg_type AS t
       JOIN pg_namespace AS n ON n.oid = t.typnamespace
      WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
        AND n.nspname NOT LIKE 'pg_toast%'
   )
   AND NOT EXISTS (SELECT 1 FROM pg_event_trigger)
   AND NOT EXISTS (SELECT 1 FROM pg_publication)
   AND NOT EXISTS (SELECT 1 FROM pg_subscription)
   AND NOT EXISTS (SELECT 1 FROM pg_default_acl)
   AND NOT EXISTS (SELECT 1 FROM pg_largeobject_metadata)
  THEN 'ready'
  ELSE 'unsafe'
END;
"""


def _destination(path: Path) -> Path:
    expanded = path.expanduser()
    if expanded.is_symlink():
        raise ValueError("Refusing to write through a destination symlink.")
    result = expanded.resolve(strict=False)
    if not result.parent.is_dir():
        raise ValueError("The backup directory must already exist.")
    if result.exists():
        raise FileExistsError("Backup already exists; choose a new destination path.")
    return result


def _publish_without_replacement(staged: Path, destination: Path) -> None:
    if os.name == "nt":
        # On Windows, same-volume rename refuses to replace an existing target.
        os.rename(staged, destination)
    else:
        # A same-directory hard link publishes atomically and never clobbers.
        os.link(staged, destination)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as content:
        for block in iter(lambda: content.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _resolve_libpq_file(env_name: str, *, required: bool) -> Path | None:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        if required:
            raise ValueError(
                f"{env_name} must point to an existing regular file when using --docker-container."
            )
        return None
    expanded = Path(raw).expanduser()
    if expanded.is_symlink():
        raise ValueError(f"Refusing to read {env_name} through a symlink.")
    try:
        resolved = expanded.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"{env_name} does not exist or cannot be accessed.") from exc
    if not resolved.is_file():
        raise ValueError(f"{env_name} must point to a regular file.")
    return resolved


@contextmanager
def _docker_pg_session(
    docker: str,
    container: str,
    service_file: Path,
    pass_file: Path | None,
) -> Iterator[tuple[str, list[str]]]:
    mktemp = subprocess.run(
        [docker, "exec", container, "mktemp", "-d", "/tmp/sws-pgbackup.XXXXXX"],
        check=False,
        capture_output=True,
        text=True,
    )
    ctr_dir = mktemp.stdout.strip()
    if (
        mktemp.returncode != 0
        or not ctr_dir.startswith("/tmp/sws-pgbackup.")
        or any(ch.isspace() for ch in ctr_dir)
    ):
        raise RuntimeError("Could not allocate a temporary directory inside the Docker container.")
    try:
        for host_path, ctr_name in (
            (service_file, "pg_service.conf"),
            *([(pass_file, "pgpass.conf")] if pass_file is not None else []),
        ):
            staged_cfg = subprocess.run(
                [
                    docker,
                    "exec",
                    "-i",
                    container,
                    "sh",
                    "-ec",
                    'umask 077 && cat > "$1"',
                    "_",
                    f"{ctr_dir}/{ctr_name}",
                ],
                input=host_path.read_bytes(),
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if staged_cfg.returncode != 0:
                raise RuntimeError(f"Could not stage {ctr_name} inside the Docker container.")
        env_args = ["-e", f"PGSERVICEFILE={ctr_dir}/pg_service.conf"]
        if pass_file is not None:
            env_args.extend(["-e", f"PGPASSFILE={ctr_dir}/pgpass.conf"])
        yield ctr_dir, env_args
    finally:
        subprocess.run(
            [docker, "exec", container, "rm", "-rf", ctr_dir],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def create_postgres_backup(
    service: str,
    destination: Path,
    *,
    docker_container: str | None = None,
) -> tuple[Path, str]:
    """Create and verify an archive without exposing credentials or overwriting."""
    if not _SERVICE_NAME.fullmatch(service):
        raise ValueError("A valid libpq service name is required.")
    if docker_container is not None and not _DOCKER_CONTAINER.fullmatch(docker_container):
        raise ValueError("A valid Docker container name is required.")
    target = _destination(destination)

    if docker_container is not None:
        docker = shutil.which("docker")
        if docker is None:
            raise RuntimeError("Docker CLI is required for --docker-container backup operations.")
        service_file = _resolve_libpq_file("PGSERVICEFILE", required=True)
        assert service_file is not None
        pass_file = _resolve_libpq_file("PGPASSFILE", required=False)
        descriptor, staged_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".staging", dir=target.parent
        )
        os.close(descriptor)
        staged = Path(staged_name)
        try:
            if os.name != "nt":
                staged.chmod(0o600)
            with _docker_pg_session(docker, docker_container, service_file, pass_file) as (
                ctr_dir,
                env_args,
            ):
                ctr_archive = f"{ctr_dir}/archive.dump"
                dump = subprocess.run(
                    [
                        docker,
                        "exec",
                        *env_args,
                        docker_container,
                        "pg_dump",
                        "--format=custom",
                        "--no-owner",
                        "--no-privileges",
                        "--file",
                        ctr_archive,
                        "--dbname",
                        f"service={service}",
                    ],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if dump.returncode != 0:
                    raise RuntimeError("pg_dump failed; the archive was not published.")
                listing = subprocess.run(
                    [
                        docker,
                        "exec",
                        *env_args,
                        docker_container,
                        "pg_restore",
                        "--list",
                        ctr_archive,
                    ],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if listing.returncode != 0:
                    raise RuntimeError("pg_restore could not verify the archive.")
                with staged.open("wb") as staged_handle:
                    copied = subprocess.run(
                        [docker, "exec", docker_container, "cat", ctr_archive],
                        check=False,
                        stdout=staged_handle,
                        stderr=subprocess.DEVNULL,
                    )
                if copied.returncode != 0 or not staged.is_file() or staged.stat().st_size == 0:
                    raise RuntimeError("pg_dump failed; the archive was not published.")
            checksum = _sha256(staged)
            _publish_without_replacement(staged, target)
            return target, checksum
        finally:
            staged.unlink(missing_ok=True)

    pg_dump = shutil.which("pg_dump")
    pg_restore = shutil.which("pg_restore")
    if pg_dump is None or pg_restore is None:
        raise RuntimeError("PostgreSQL client tools pg_dump and pg_restore are required.")

    descriptor, staged_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".staging", dir=target.parent
    )
    os.close(descriptor)
    staged = Path(staged_name)
    try:
        if os.name != "nt":
            staged.chmod(0o600)
        dump = subprocess.run(
            [
                pg_dump,
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                "--file",
                str(staged),
                "--dbname",
                f"service={service}",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if dump.returncode != 0 or not staged.is_file() or staged.stat().st_size == 0:
            raise RuntimeError("pg_dump failed; the archive was not published.")

        listing = subprocess.run(
            [pg_restore, "--list", str(staged)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if listing.returncode != 0:
            raise RuntimeError("pg_restore could not verify the archive.")

        checksum = _sha256(staged)
        _publish_without_replacement(staged, target)
        return target, checksum
    finally:
        staged.unlink(missing_ok=True)


def restore_postgres_backup(
    service: str,
    expected_database: str,
    archive_path: Path,
    *,
    expected_sha256: str = "",
    confirm_empty_target: bool = False,
    confirm_trusted_archive: bool = False,
    docker_container: str | None = None,
) -> str:
    """Restore to a pre-existing, verified empty database in one transaction.

    This command never creates, drops, or cleans a database. The operator must
    provision an isolated empty target and explicitly confirm both the target
    and archive trust before the archive can execute SQL there.
    """
    if not confirm_empty_target:
        raise ValueError("Pass --confirm-empty-target only for an isolated empty database.")
    if not confirm_trusted_archive:
        raise ValueError("Pass --confirm-trusted-archive only for an archive from a trusted source.")
    if not _SERVICE_NAME.fullmatch(service):
        raise ValueError("A valid libpq target service name is required.")
    if not _DATABASE_NAME.fullmatch(expected_database):
        raise ValueError("A valid expected target database name is required.")
    if not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256):
        raise ValueError("A valid expected archive SHA-256 is required.")
    if docker_container is not None and not _DOCKER_CONTAINER.fullmatch(docker_container):
        raise ValueError("A valid Docker container name is required.")

    expanded_archive = archive_path.expanduser()
    if expanded_archive.is_symlink():
        raise ValueError("Refusing to restore through an archive symlink.")
    archive = expanded_archive.resolve(strict=True)
    if not archive.is_file():
        raise ValueError("The PostgreSQL archive must be a regular file.")
    archive_checksum = _sha256(archive)
    if not hmac.compare_digest(archive_checksum, expected_sha256.lower()):
        raise RuntimeError("The archive SHA-256 did not match; no restore was started.")

    if docker_container is not None:
        docker = shutil.which("docker")
        if docker is None:
            raise RuntimeError("Docker CLI is required for --docker-container restore operations.")
        service_file = _resolve_libpq_file("PGSERVICEFILE", required=True)
        assert service_file is not None
        pass_file = _resolve_libpq_file("PGPASSFILE", required=False)
        with _docker_pg_session(docker, docker_container, service_file, pass_file) as (
            ctr_dir,
            env_args,
        ):
            ctr_archive = f"{ctr_dir}/archive.dump"
            with archive.open("rb") as archive_handle:
                upload = subprocess.run(
                    [
                        docker,
                        "exec",
                        "-i",
                        docker_container,
                        "sh",
                        "-ec",
                        'umask 077 && cat > "$1"',
                        "_",
                        ctr_archive,
                    ],
                    check=False,
                    stdin=archive_handle,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            if upload.returncode != 0:
                raise RuntimeError("Could not transfer the archive into the Docker container.")
            listing = subprocess.run(
                [
                    docker,
                    "exec",
                    *env_args,
                    docker_container,
                    "pg_restore",
                    "--list",
                    ctr_archive,
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if listing.returncode != 0:
                raise RuntimeError("pg_restore could not verify the archive; no restore was started.")
            target_check = subprocess.run(
                [
                    docker,
                    "exec",
                    *env_args,
                    docker_container,
                    "psql",
                    "--no-psqlrc",
                    "--no-align",
                    "--tuples-only",
                    "--set=ON_ERROR_STOP=1",
                    "--dbname",
                    f"service={service}",
                    "--command",
                    _EMPTY_TARGET_SQL.format(database=expected_database),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if target_check.returncode != 0 or target_check.stdout.strip() != "ready":
                raise RuntimeError(
                    "The target was not verified as the named empty database; no restore was started."
                )
            if _sha256(archive) != archive_checksum:
                raise RuntimeError("The archive changed during preflight; no restore was started.")
            restored = subprocess.run(
                [
                    docker,
                    "exec",
                    *env_args,
                    docker_container,
                    "pg_restore",
                    "--exit-on-error",
                    "--single-transaction",
                    "--no-owner",
                    "--no-privileges",
                    "--dbname",
                    f"service={service}",
                    ctr_archive,
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if restored.returncode != 0:
                raise RuntimeError("pg_restore failed; the transaction was rolled back.")
        return expected_database

    pg_restore = shutil.which("pg_restore")
    psql = shutil.which("psql")
    if pg_restore is None or psql is None:
        raise RuntimeError("PostgreSQL client tools pg_restore and psql are required.")

    listing = subprocess.run(
        [pg_restore, "--list", str(archive)],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if listing.returncode != 0:
        raise RuntimeError("pg_restore could not verify the archive; no restore was started.")

    target_check = subprocess.run(
        [
            psql,
            "--no-psqlrc",
            "--no-align",
            "--tuples-only",
            "--set=ON_ERROR_STOP=1",
            "--dbname",
            f"service={service}",
            "--command",
            _EMPTY_TARGET_SQL.format(database=expected_database),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if target_check.returncode != 0 or target_check.stdout.strip() != "ready":
        raise RuntimeError(
            "The target was not verified as the named empty database; no restore was started."
        )

    if _sha256(archive) != archive_checksum:
        raise RuntimeError("The archive changed during preflight; no restore was started.")

    restored = subprocess.run(
        [
            pg_restore,
            "--exit-on-error",
            "--single-transaction",
            "--no-owner",
            "--no-privileges",
            "--dbname",
            f"service={service}",
            str(archive),
        ],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if restored.returncode != 0:
        raise RuntimeError("pg_restore failed; the transaction was rolled back.")
    return expected_database


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.postgres_backup",
        description="Create a verified PostgreSQL custom-format archive.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create a new archive without overwriting files.")
    create.add_argument("destination", type=Path)
    create.add_argument("--service", required=True, help="Configured libpq service name; never a DSN.")
    create.add_argument(
        "--docker-container",
        default=None,
        help="Optional Docker container running PostgreSQL client tools for pg_dump/pg_restore.",
    )
    restore = commands.add_parser(
        "restore",
        help="Restore a trusted archive to a verified empty database without dropping objects.",
    )
    restore.add_argument("archive", type=Path)
    restore.add_argument("--service", required=True, help="Configured target libpq service name; never a DSN.")
    restore.add_argument("--expected-database", required=True, help="Database name required by the target preflight.")
    restore.add_argument("--expected-sha256", required=True, help="SHA-256 recorded separately when the trusted archive was created.")
    restore.add_argument(
        "--confirm-empty-target",
        action="store_true",
        help="Confirm that this service points to an isolated database provisioned for this restore.",
    )
    restore.add_argument(
        "--confirm-trusted-archive",
        action="store_true",
        help="Confirm that the archive source is trusted; restore executes SQL from it.",
    )
    restore.add_argument(
        "--docker-container",
        default=None,
        help="Optional Docker container running PostgreSQL client tools for pg_restore/psql.",
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        if args.command == "create":
            path, checksum = create_postgres_backup(
                args.service, args.destination, docker_container=args.docker_container
            )
            print(f"Verified PostgreSQL backup created: {path}")
            print(f"SHA-256: {checksum}")
        else:
            database = restore_postgres_backup(
                args.service,
                args.expected_database,
                args.archive,
                expected_sha256=args.expected_sha256,
                confirm_empty_target=args.confirm_empty_target,
                confirm_trusted_archive=args.confirm_trusted_archive,
                docker_container=args.docker_container,
            )
            print(f"PostgreSQL archive restored to verified database: {database}")
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"PostgreSQL backup operation failed: {exc}") from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

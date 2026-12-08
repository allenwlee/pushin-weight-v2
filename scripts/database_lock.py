from __future__ import annotations

import hashlib
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Protocol, Self

import psycopg
from psycopg.conninfo import conninfo_to_dict

CLUSTER_LOCK_ID = 8_675_309


class DatabaseLockError(RuntimeError):
    """A secret-free cluster-lock failure that can be retried safely."""


class Cursor(Protocol):
    def __enter__(self) -> Self: ...

    def __exit__(self, *_args: object) -> None: ...

    def execute(self, statement: str, parameters: list[object]) -> None: ...

    def fetchone(self) -> tuple[object, ...]: ...


class Connection(Protocol):
    def __enter__(self) -> Self: ...

    def __exit__(self, *_args: object) -> None: ...

    def cursor(self) -> Cursor: ...


def admin_connection_parameters(database_url: str) -> dict[str, str]:
    """Return the same cluster credentials scoped to its administration DB."""

    try:
        parameters = {
            key: str(value)
            for key, value in conninfo_to_dict(database_url).items()
            if value is not None
        }
    except Exception as exc:
        raise DatabaseLockError("database_url_invalid") from exc
    if not parameters.get("host") or not parameters.get("user"):
        raise DatabaseLockError("database_url_invalid")
    parameters["dbname"] = "postgres"
    parameters.setdefault("keepalives", "1")
    parameters.setdefault("keepalives_idle", "30")
    parameters.setdefault("keepalives_interval", "10")
    parameters.setdefault("keepalives_count", "5")
    return parameters


def harvest_coordination_lock_keys(environment: str) -> tuple[int, int]:
    """Return stable signed PostgreSQL keys for one environment's harvest gate."""

    return _coordination_lock_keys("harvest", environment)


def synthesis_coordination_lock_keys(environment: str) -> tuple[int, int]:
    """Return stable signed PostgreSQL keys for one environment's synthesis gate."""

    return _coordination_lock_keys("synthesis", environment)


@contextmanager
def acquire_enrichment_coordination_lock(
    database_url: str, *, environment: str, shared: bool = False,
    connect: Callable[..., Connection] = psycopg.connect,
) -> Iterator[Any]:
    """Workers share this gate; database refresh must acquire it exclusively."""
    keys = _coordination_lock_keys("enrichment", environment)
    suffix = "_shared" if shared else ""
    parameters: dict[str, Any] = admin_connection_parameters(database_url)
    try:
        connection = connect(**parameters, autocommit=True)
    except Exception as exc:
        raise DatabaseLockError("enrichment_refresh_lock_failed") from exc

    acquired = False
    with connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT pg_try_advisory_lock{suffix}(%s, %s)", list(keys))
                row = cursor.fetchone()
                acquired = bool(row and row[0])
                if not acquired:
                    raise DatabaseLockError("enrichment_refresh_lock_unavailable")
        except DatabaseLockError:
            raise
        except Exception as exc:
            raise DatabaseLockError("enrichment_refresh_lock_failed") from exc

        try:
            yield connection
        finally:
            if acquired:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute(f"SELECT pg_advisory_unlock{suffix}(%s, %s)", list(keys))
                except Exception as exc:
                    if sys.exc_info()[1] is None:
                        raise DatabaseLockError("enrichment_refresh_lock_failed") from exc


def _coordination_lock_keys(kind: str, environment: str) -> tuple[int, int]:
    """Build one namespace-separated, environment-specific advisory-lock key."""

    if not environment or "\n" in environment or "\r" in environment:
        raise DatabaseLockError(f"{kind}_lock_environment_invalid")
    digest = hashlib.sha256(
        f"pushinweight:{kind}-coordination:{environment}".encode()
    ).digest()
    unsigned = (
        int.from_bytes(digest[:4], "big"),
        int.from_bytes(digest[4:8], "big"),
    )
    return tuple(value - 2**32 if value >= 2**31 else value for value in unsigned)


@contextmanager
def acquire_harvest_coordination_lock(
    database_url: str,
    *,
    environment: str,
    connect: Callable[..., Connection] = psycopg.connect,
) -> Iterator[None]:
    """Exclude staging harvest and refresh across active-database swaps.

    Both callers connect to the cluster administration database. The lock
    therefore survives termination and renaming of the serving staging
    database during activation.
    """

    parameters: dict[str, Any] = admin_connection_parameters(database_url)
    keys = harvest_coordination_lock_keys(environment)
    try:
        connection = connect(**parameters, autocommit=True)
    except Exception as exc:
        raise DatabaseLockError("harvest_lock_connection_failed") from exc

    acquired = False
    with connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", list(keys))
                row = cursor.fetchone()
                acquired = bool(row and row[0])
                if not acquired:
                    raise DatabaseLockError("harvest_lock_unavailable")
        except DatabaseLockError:
            raise
        except Exception as exc:
            raise DatabaseLockError("harvest_lock_acquire_failed") from exc

        try:
            yield
        finally:
            if acquired:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_unlock(%s, %s)", list(keys))
                except Exception as exc:
                    if sys.exc_info()[1] is None:
                        raise DatabaseLockError("harvest_lock_release_failed") from exc


@contextmanager
def acquire_synthesis_coordination_lock(
    database_url: str,
    *,
    environment: str,
    connect: Callable[..., Connection] = psycopg.connect,
) -> Iterator[None]:
    """Exclude a synthesis worker and database refresh across DB-name swaps."""

    parameters: dict[str, Any] = admin_connection_parameters(database_url)
    keys = synthesis_coordination_lock_keys(environment)
    try:
        connection = connect(**parameters, autocommit=True)
    except Exception as exc:
        raise DatabaseLockError("synthesis_lock_connection_failed") from exc

    acquired = False
    with connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", list(keys))
                row = cursor.fetchone()
                acquired = bool(row and row[0])
                if not acquired:
                    raise DatabaseLockError("synthesis_lock_unavailable")
        except DatabaseLockError:
            raise
        except Exception as exc:
            raise DatabaseLockError("synthesis_lock_acquire_failed") from exc

        try:
            yield
        finally:
            if acquired:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_unlock(%s, %s)", list(keys))
                except Exception as exc:
                    if sys.exc_info()[1] is None:
                        raise DatabaseLockError("synthesis_lock_release_failed") from exc


@contextmanager
def acquire_cluster_lock(
    database_url: str,
    *,
    wait_seconds: int,
    lock_id: int = CLUSTER_LOCK_ID,
    connect: Callable[..., Connection] = psycopg.connect,
) -> Iterator[None]:
    """Own the shared cluster lifecycle lock on the cluster's `postgres` DB."""

    if wait_seconds < 0:
        raise DatabaseLockError("cluster_lock_wait_invalid")
    parameters: dict[str, Any] = admin_connection_parameters(database_url)
    try:
        connection = connect(**parameters, autocommit=True)
    except Exception as exc:
        raise DatabaseLockError("cluster_connection_failed") from exc

    acquired = False
    with connection:
        try:
            with connection.cursor() as cursor:
                if wait_seconds == 0:
                    cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
                    row = cursor.fetchone()
                    acquired = bool(row and row[0])
                    if not acquired:
                        raise DatabaseLockError("cluster_lock_unavailable")
                else:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, false)",
                        [str(wait_seconds * 1000)],
                    )
                    try:
                        cursor.execute("SELECT pg_advisory_lock(%s)", [lock_id])
                    except psycopg.errors.QueryCanceled as exc:
                        raise DatabaseLockError("cluster_lock_timeout") from exc
                    acquired = True
                    cursor.execute(
                        "SELECT set_config('statement_timeout', '0', false)", []
                    )
        except DatabaseLockError:
            raise
        except Exception as exc:
            raise DatabaseLockError("cluster_lock_acquire_failed") from exc

        try:
            yield
        finally:
            if acquired:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
                except Exception as exc:
                    if sys.exc_info()[1] is None:
                        raise DatabaseLockError("cluster_lock_release_failed") from exc

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from scripts.staging_refresh.cli import build_parser, run
from scripts.staging_refresh.policy import (
    DatabaseInspection,
    expected_confirmation,
    load_policy,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = REPO_ROOT / "config" / "staging_refresh.yaml"


class FakeRuntime:
    def __init__(self, policy) -> None:
        self.policy = policy
        self.calls: list[str] = []
        self.source = DatabaseInspection(
            database=policy.source.database,
            role=policy.source.role,
            server_version=180000,
            tls=True,
            default_transaction_read_only=True,
            has_write_privileges=False,
            can_create_database=False,
            readable_tables=policy.relations.copied_tables,
            maintainable_tables=policy.relations.excluded_tables,
            readable_sequences=policy.relations.sequences,
            base_tables=policy.relations.classified_tables,
            views=policy.relations.views,
            sequences=policy.relations.sequences,
        )
        self.target = DatabaseInspection(
            database=policy.target.database,
            role=policy.target.role,
            server_version=180000,
            tls=True,
            default_transaction_read_only=False,
            has_write_privileges=True,
            can_create_database=True,
            readable_tables=frozenset(),
            maintainable_tables=frozenset(),
            readable_sequences=frozenset(),
            base_tables=frozenset(),
            views=frozenset(),
            sequences=frozenset(),
        )
        self.failure: Exception | None = None

    def inspect_source(self, _url: str) -> DatabaseInspection:
        self.calls.append("inspect_source")
        if self.failure:
            raise self.failure
        return self.source

    def inspect_target(self, _url: str) -> DatabaseInspection:
        self.calls.append("inspect_target")
        return self.target

    def execute(self, action: str, *, recovery: str | None = None) -> dict[str, str]:
        self.calls.append(f"execute:{action}")
        return {"action": action, "recovery": recovery or ""}


@pytest.fixture
def policy():
    return load_policy(POLICY_PATH)


@pytest.fixture
def environment(policy) -> dict[str, str]:
    return {
        "RENDER_SERVICE_ID": policy.service.id,
        "RENDER_SERVICE_NAME": policy.service.name,
        policy.enable_environment: "true",
        policy.source.environment: (
            f"postgresql://{policy.source.role}:secret@{policy.source.host}:5432/"
            f"{policy.source.database}?sslmode=require"
        ),
        policy.target.environment: (
            f"postgresql://{policy.target.role}:secret@{policy.target.host}:5432/"
            f"{policy.target.database}"
        ),
    }


def test_help_exposes_the_explicit_lifecycle_only() -> None:
    help_text = build_parser().format_help()

    for command in (
        "preflight",
        "refresh",
        "verify",
        "rollback",
        "prune",
        "render-grants",
    ):
        assert command in help_text
    assert "ollija" not in help_text.lower()


def test_preflight_passes_without_a_mutating_call(policy, environment) -> None:
    runtime = FakeRuntime(policy)
    output = io.StringIO()

    status = run(
        ["--policy", str(POLICY_PATH), "preflight"],
        environ=environment,
        runtime=runtime,
        stdout=output,
    )

    assert status == 0
    assert runtime.calls == ["inspect_source", "inspect_target", "execute:preflight"]
    assert json.loads(output.getvalue())["status"] == "authorized"


def test_verify_recovers_and_emits_the_durable_receipt(policy, environment) -> None:
    runtime = FakeRuntime(policy)
    output = io.StringIO()

    status = run(
        ["--policy", str(POLICY_PATH), "verify"],
        environ=environment,
        runtime=runtime,
        stdout=output,
    )

    assert status == 0
    assert runtime.calls == ["inspect_target", "execute:verify"]
    assert json.loads(output.getvalue()) == {
        "action": "verify",
        "recovery": "",
        "status": "complete",
    }


@pytest.mark.parametrize("command", ["refresh", "rollback", "prune"])
def test_production_service_rejects_mutation_before_database_access(
    command: str, policy, environment
) -> None:
    runtime = FakeRuntime(policy)
    environment["RENDER_SERVICE_ID"] = "srv-production"
    recovery = "pushinweight_staging_recovery_20260827t010203z"
    args = ["--policy", str(POLICY_PATH), command]
    if command in {"rollback", "prune"}:
        args.extend(["--recovery", recovery])
    args.extend(["--confirm", "irrelevant"])

    status = run(args, environ=environment, runtime=runtime, stdout=io.StringIO())

    assert status == 2
    assert runtime.calls == []


def test_refresh_executes_only_after_exact_confirmation(policy, environment) -> None:
    runtime = FakeRuntime(policy)
    confirmation = expected_confirmation(policy, "refresh")

    status = run(
        ["--policy", str(POLICY_PATH), "refresh", "--confirm", confirmation],
        environ=environment,
        runtime=runtime,
        stdout=io.StringIO(),
    )

    assert status == 0
    assert runtime.calls[-1] == "execute:refresh"


def test_url_bearing_runtime_failure_is_not_serialized(policy, environment) -> None:
    runtime = FakeRuntime(policy)
    secret_url = "postgresql://reader:test@source.internal/database"
    runtime.failure = RuntimeError(secret_url)
    output = io.StringIO()

    status = run(
        ["--policy", str(POLICY_PATH), "preflight"],
        environ=environment,
        runtime=runtime,
        stdout=output,
    )

    assert status == 1
    assert secret_url not in output.getvalue()
    assert json.loads(output.getvalue())["code"] == "runtime_error"


def test_render_grants_emits_idempotent_sql_without_environment_or_runtime(
    policy,
) -> None:
    runtime = FakeRuntime(policy)
    output = io.StringIO()

    status = run(
        ["--policy", str(POLICY_PATH), "render-grants"],
        environ={},
        runtime=runtime,
        stdout=output,
    )

    assert status == 0
    assert runtime.calls == []
    sql_text = output.getvalue()
    assert "ALTER DEFAULT PRIVILEGES" not in sql_text.upper()
    assert "SET default_transaction_read_only = on;" in sql_text
    assert (
        f'REVOKE TEMPORARY ON DATABASE "{policy.source.database}" FROM PUBLIC;'
        in sql_text
    )
    assert (
        f'REVOKE CREATE, TEMPORARY ON DATABASE "{policy.source.database}" '
        f'FROM "{policy.source.role}";'
    ) in sql_text
    assert (
        f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{policy.source.role}";'
        in sql_text
    )
    assert (
        f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{policy.source.role}";'
        in sql_text
    )
    for relation in sorted(
        policy.relations.classified_tables | policy.relations.sequences
    ):
        assert f"'{relation}'" in sql_text


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_render_grants_applied_on_postgres_satisfies_source_guard(policy) -> None:
    from dataclasses import replace

    import psycopg
    from django.db import connection
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    from scripts.staging_refresh.database import PostgresRuntime
    from scripts.staging_refresh.grants import render_source_reader_grants_sql
    from scripts.staging_refresh.policy import authorize

    settings_dict = connection.settings_dict
    db_name = str(settings_dict["NAME"])
    role_name = "pw_test_grant_reader_20261208"
    admin_url = make_conninfo(
        host=str(settings_dict.get("HOST") or "127.0.0.1"),
        port=str(settings_dict.get("PORT") or "5432"),
        user=str(settings_dict["USER"]),
        password=str(settings_dict.get("PASSWORD") or ""),
        dbname=db_name,
    )
    reader_url = make_conninfo(
        host=str(settings_dict.get("HOST") or "127.0.0.1"),
        port=str(settings_dict.get("PORT") or "5432"),
        user=role_name,
        dbname=db_name,
    )
    grants_sql = render_source_reader_grants_sql(
        policy, database=db_name, role=role_name
    )
    try:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(grants_sql)
            # Re-run to prove idempotency.
            conn.execute(grants_sql)

        inspection = PostgresRuntime._inspect(reader_url)
        assert inspection.default_transaction_read_only is True
        assert inspection.has_write_privileges is False
        assert inspection.has_temp_privilege is False
        assert inspection.can_create_database is False
        assert inspection.readable_tables == policy.relations.copied_tables
        assert inspection.maintainable_tables == policy.relations.excluded_tables
        assert inspection.readable_sequences == policy.relations.sequences

        env = {
            "RENDER_SERVICE_ID": policy.service.id,
            "RENDER_SERVICE_NAME": policy.service.name,
            policy.enable_environment: "true",
            policy.source.environment: (
                f"postgresql://{policy.source.role}:secret@{policy.source.host}:5432/"
                f"{policy.source.database}?sslmode=require"
            ),
            policy.target.environment: (
                f"postgresql://{policy.target.role}:secret@{policy.target.host}:5432/"
                f"{policy.target.database}"
            ),
        }
        authorize(
            policy,
            action="preflight",
            environ=env,
            source=replace(
                inspection,
                database=policy.source.database,
                role=policy.source.role,
                tls=True,
            ),
            target=FakeRuntime(policy).target,
        )
    finally:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(
                sql.SQL("GRANT TEMPORARY ON DATABASE {} TO PUBLIC").format(
                    sql.Identifier(db_name)
                )
            )
            conn.execute(
                sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(
                    sql.Identifier(db_name), sql.Identifier(role_name)
                )
            )
            conn.execute(
                sql.SQL('REVOKE ALL ON DATABASE "postgres" FROM {}').format(
                    sql.Identifier(role_name)
                )
            )
            conn.execute(
                sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(
                    sql.Identifier(role_name)
                )
            )
            conn.execute(
                sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(
                    sql.Identifier(role_name)
                )
            )
            conn.execute(
                sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(
                    sql.Identifier(role_name)
                )
            )
            conn.execute(
                sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name))
            )

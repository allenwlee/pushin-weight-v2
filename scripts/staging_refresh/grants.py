from __future__ import annotations

import re

from .policy import PolicyError, RefreshPolicy

_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}\Z")


def _ident(name: str) -> str:
    if not _IDENTIFIER.fullmatch(name):
        raise PolicyError(f"grant_identifier_invalid:{name}")
    return f'"{name}"'


def _literal(name: str) -> str:
    if not _IDENTIFIER.fullmatch(name):
        raise PolicyError(f"grant_identifier_invalid:{name}")
    return f"'{name}'"


def _sql_array(names: list[str]) -> str:
    if not names:
        return "ARRAY[]::text[]"
    items = ",\n      ".join(_literal(name) for name in names)
    return f"ARRAY[\n      {items}\n    ]"


def render_source_reader_grants_sql(
    policy: RefreshPolicy,
    *,
    database: str | None = None,
    role: str | None = None,
) -> str:
    """Emit idempotent PostgreSQL 18 least-privilege grants for the source reader."""

    target_db = policy.source.database if database is None else database
    target_role = policy.source.role if role is None else role
    db_ident = _ident(target_db)
    role_ident = _ident(target_role)
    role_lit = _literal(target_role)

    copied_tables = sorted(policy.relations.copied_tables)
    excluded_tables = sorted(policy.relations.excluded_tables)
    sequences = sorted(policy.relations.sequences)

    lines = [
        "-- Generated from config/staging_refresh.yaml by `python -m scripts.staging_refresh render-grants`",
        f"-- Role: {target_role} | Database: {target_db}",
        "-- Idempotent PostgreSQL 18 least-privilege grants (read-only, no TEMP, no writes, no default privileges).",
        "",
        "DO $$",
        "BEGIN",
        f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {role_lit}) THEN",
        f"    CREATE ROLE {role_ident} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;",
        "  END IF;",
        "END",
        "$$;",
        "",
        f"ALTER ROLE {role_ident}",
        "  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;",
        f"ALTER ROLE {role_ident} SET default_transaction_read_only = on;",
        "",
        f"REVOKE ALL ON DATABASE {db_ident} FROM {role_ident};",
        f"REVOKE TEMPORARY ON DATABASE {db_ident} FROM PUBLIC;",
        f"REVOKE CREATE, TEMPORARY ON DATABASE {db_ident} FROM {role_ident};",
        f"GRANT CONNECT ON DATABASE {db_ident} TO {role_ident};",
        f'REVOKE ALL ON DATABASE "postgres" FROM {role_ident};',
        f'REVOKE CREATE, TEMPORARY ON DATABASE "postgres" FROM {role_ident};',
        f'GRANT CONNECT ON DATABASE "postgres" TO {role_ident};',
        "",
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC;",
        f"REVOKE CREATE ON SCHEMA public FROM {role_ident};",
        f"GRANT USAGE ON SCHEMA public TO {role_ident};",
        f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role_ident};",
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role_ident};",
        "",
        "-- Grant SELECT on existing allowlisted copied tables.",
        "DO $$",
        "DECLARE",
        "  rel text;",
        "BEGIN",
        "  FOR rel IN",
        "    SELECT c.relname",
        "    FROM pg_class c",
        "    JOIN pg_namespace n ON n.oid = c.relnamespace",
        "    WHERE n.nspname = 'public'",
        "      AND c.relkind IN ('r', 'p')",
        f"      AND c.relname = ANY({_sql_array(copied_tables)})",
        "    ORDER BY c.relname",
        "  LOOP",
        f"    EXECUTE format('GRANT SELECT ON TABLE public.%I TO %I', rel, {role_lit});",
        "  END LOOP;",
        "END",
        "$$;",
        "",
        "-- Grant PostgreSQL 18 MAINTAIN (lock-only, no row reads) on existing excluded tables.",
        "DO $$",
        "DECLARE",
        "  rel text;",
        "BEGIN",
        "  FOR rel IN",
        "    SELECT c.relname",
        "    FROM pg_class c",
        "    JOIN pg_namespace n ON n.oid = c.relnamespace",
        "    WHERE n.nspname = 'public'",
        "      AND c.relkind IN ('r', 'p')",
        f"      AND c.relname = ANY({_sql_array(excluded_tables)})",
        "    ORDER BY c.relname",
        "  LOOP",
        f"    EXECUTE format('GRANT MAINTAIN ON TABLE public.%I TO %I', rel, {role_lit});",
        "  END LOOP;",
        "END",
        "$$;",
        "",
        "-- Grant SELECT on existing allowlisted sequences.",
        "DO $$",
        "DECLARE",
        "  seq text;",
        "BEGIN",
        "  FOR seq IN",
        "    SELECT c.relname",
        "    FROM pg_class c",
        "    JOIN pg_namespace n ON n.oid = c.relnamespace",
        "    WHERE n.nspname = 'public'",
        "      AND c.relkind = 'S'",
        f"      AND c.relname = ANY({_sql_array(sequences)})",
        "    ORDER BY c.relname",
        "  LOOP",
        f"    EXECUTE format('GRANT SELECT ON SEQUENCE public.%I TO %I', seq, {role_lit});",
        "  END LOOP;",
        "END",
        "$$;",
        "",
    ]
    return "\n".join(lines)

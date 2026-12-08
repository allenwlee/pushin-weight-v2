from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from getpass import getuser
from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from scripts.database_lock import DatabaseLockError
from scripts.staging_refresh import database as refresh_database
from scripts.staging_refresh.database import (
    CandidateCensus,
    CandidateProcessor,
    DatabaseState,
    LifecycleManager,
    PostgresRuntime,
    PsycopgSnapshotAdapter,
    QuiescenceInspection,
    RefreshError,
    ScrubReport,
    SnapshotRestoreEngine,
    SourceCensus,
    _pending_migration_count_deltas,
    _pending_migration_translation_count_deltas,
    inspect_staging_quiescence,
    scrub_candidate_data,
)
from scripts.staging_refresh.policy import load_policy
from scripts.staging_refresh.receipt import (
    Receipt,
    decode_database_comment,
    encode_database_comment,
)
from tests.collection_fixtures import evidence_job

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = REPO_ROOT / "config" / "staging_refresh.yaml"


@contextmanager
def _available_harvest_lock(_url: str, **_options: object) -> Iterator[None]:
    yield


class FakeAdapter:
    def __init__(self, policy, events: list[str]) -> None:
        self.policy = policy
        self.events = events
        self.target_bytes = 100
        self.marker_valid = True
        self.reject_rg6_source = False
        self.census = SourceCensus(
            snapshot_id="00000003-0000001B-1",
            captured_at=datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
            database_bytes=100,
            schema_checksum="a" * 64,
            migration_checksum="b" * 64,
            row_counts={
                **{table: 0 for table in policy.validation.exact_count_tables},
                "accounts": 5,
                "brands": 2,
                "brands_companies": 2,
                "companies": 2,
                "posts": 12,
                "posts_brands": 10,
                "products": 3,
            },
            latest_timestamps={"posts.created_at": "2026-08-27T01:00:00+00:00"},
            translation_counts={
                "posts.text_en": 10,
                "posts.text_zh_cn": 10,
                "brands.display_name_en": 2,
                "brands.display_name_zh_cn": 2,
            },
            classification_counts={
                table: 1 for table in policy.validation.classification_tables
            },
            terminal_narrative_count=4,
            current_narrative_count=4,
            pending_migration_count_deltas={},
            pending_migration_translation_count_deltas={},
        )
        self.candidate_census = CandidateCensus(
            base_tables=policy.relations.classified_tables,
            views=policy.relations.views,
            sequences=policy.relations.sequences,
            columns=policy.validation.required_columns,
            row_counts=self.census.row_counts,
            latest_timestamps=self.census.latest_timestamps,
            translation_counts=self.census.translation_counts,
            classification_counts=self.census.classification_counts,
            scrubbed_counts={table: 0 for table in policy.scrub.truncate_tables},
            terminal_narrative_count=4,
            current_narrative_count=4,
            duplicate_current_windows=(),
            invalid_foreign_keys=(),
            view_valid=True,
            site_domain=policy.scrub.site_domain,
            site_name=policy.scrub.site_name,
        )

    @contextmanager
    def exported_snapshot(self, _url: str) -> Iterator[SourceCensus]:
        self.events.append("snapshot:open")
        try:
            yield self.census
        finally:
            self.events.append("snapshot:close")

    def target_database_bytes(self, _url: str) -> int:
        self.events.append("target:size")
        return self.target_bytes

    def create_shadow(self, _url: str, name: str, marker: str) -> None:
        assert marker.startswith(self.policy.lifecycle.marker_prefix)
        self.events.append(f"shadow:create:{name}")

    def marker_matches(self, _url: str, name: str, marker: str) -> bool:
        self.events.append(f"shadow:marker:{name}")
        return self.marker_valid

    def drop_shadow(self, _url: str, name: str) -> None:
        self.events.append(f"shadow:drop:{name}")

    def purge_collection_runtime(self, _url: str, name: str):
        self.events.append(f"candidate:purge-collection:{name}")
        return {}

    def guard_collection_retirement(self, _url: str, name: str) -> None:
        self.events.append(f"candidate:guard-collection:{name}")
        if self.reject_rg6_source:
            raise RefreshError("candidate_rg6_legacy_collection_columns_present")

    def reinstall_benchmark_views(self, _url: str, name: str) -> None:
        self.events.append(f"candidate:reinstall-benchmark-views:{name}")

    def scrub_candidate(self, _url: str, name: str) -> ScrubReport:
        self.events.append(f"candidate:scrub:{name}")
        return ScrubReport(
            cleared_rows={table: 1 for table in self.policy.scrub.truncate_tables},
            removed_narratives=3,
            retained_narratives=4,
            site_rows=1,
        )

    def inspect_candidate(self, _url: str, name: str) -> CandidateCensus:
        self.events.append(f"candidate:inspect:{name}")
        return self.candidate_census

    def mark_validated(
        self,
        _url: str,
        name: str,
        marker: str,
        evidence: dict[str, object],
    ) -> str:
        assert evidence["validation"] == "passed"
        self.events.append(f"candidate:validated:{name}")
        return marker.replace('"state":"building"', '"state":"validated"')

    def stream_windowed_tables(
        self,
        _source_url: str,
        _target_url: str,
        shadow_name: str,
        _census: SourceCensus,
    ) -> dict[str, tuple[int, bool]]:
        self.events.append(f"windowed:stream:{shadow_name}")
        return {"posts_brands_id_seq": (42, True)}

    def apply_sequence_states(
        self,
        _target_url: str,
        shadow_name: str,
        sequence_states: Mapping[str, tuple[int, bool]],
    ) -> None:
        self.events.append(f"windowed:sequences:{shadow_name}:{len(sequence_states)}")

    def cleanup_shadow_pre_post_data(
        self,
        _target_url: str,
        shadow_name: str,
        _excluded_ref_columns: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.events.append(f"windowed:cleanup:{shadow_name}")


class FakeRunner:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.commands: list[tuple[list[str], dict[str, str]]] = []
        self.fail: str | None = None
        self.interrupt_restore = False
        self.required_restore_seconds = 0

    def __call__(self, command: list[str], **options: object):
        environment = options["env"]
        assert isinstance(environment, dict)
        self.commands.append((command, environment))
        executable = Path(command[0]).name
        self.events.append(f"command:{executable}")
        if command[1:] == ["--version"]:
            return SimpleNamespace(
                returncode=0,
                stdout=f"{executable} (PostgreSQL) 18.1\n",
                stderr="",
            )
        if executable == "pg_dump":
            if self.fail == "pg_dump":
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="contains-password"
                )
            output = Path(command[command.index("--file") + 1])
            output.write_bytes(b"custom-format-dump")
        if executable == "pg_restore":
            if self.required_restore_seconds > options["timeout"]:
                raise subprocess.TimeoutExpired(command, options["timeout"])
            if self.interrupt_restore:
                raise KeyboardInterrupt
            if self.fail == "pg_restore":
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="contains-password"
                )
        if (
            executable == "python"
            and command[-2:] == ["migrate", "--check"]
            and self.fail == "django_migrate_check"
        ):
            return SimpleNamespace(returncode=1, stdout="", stderr="pending")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class FakeLifecycleAdapter(FakeAdapter):
    def __init__(self, policy, events: list[str]) -> None:
        super().__init__(policy, events)
        self.states: dict[str, DatabaseState] = {
            policy.target.database: DatabaseState(
                name=policy.target.database,
                allow_connections=True,
                comment=None,
            )
        }
        self.rename_count = 0
        self.fail_after_rename: int | None = None
        self.fail_every_repair = False
        self.fail_enable_name: str | None = None

    def create_shadow(self, _url: str, name: str, marker: str) -> None:
        super().create_shadow(_url, name, marker)
        self.states[name] = DatabaseState(
            name=name,
            allow_connections=True,
            comment=marker,
        )

    def mark_validated(
        self,
        _url: str,
        name: str,
        marker: str,
        evidence: dict[str, object],
    ) -> str:
        validated = super().mark_validated(_url, name, marker, evidence)
        self.states[name] = replace(self.states[name], comment=validated)
        return validated

    def database_state(self, _url: str, name: str) -> DatabaseState | None:
        return self.states.get(name)

    def database_states(self, _url: str, prefix: str) -> tuple[DatabaseState, ...]:
        return tuple(
            state for name, state in self.states.items() if name.startswith(prefix)
        )

    def set_allow_connections(self, _url: str, name: str, allowed: bool) -> None:
        if allowed and name == self.fail_enable_name:
            self.fail_enable_name = None
            raise RefreshError("injected_enable_failure")
        state = self.states[name]
        self.states[name] = replace(state, allow_connections=allowed)
        self.events.append(f"database:allow:{name}:{str(allowed).lower()}")

    def terminate_connections(self, _url: str, name: str) -> None:
        self.events.append(f"database:terminate:{name}")

    def rename_database(self, _url: str, old: str, new: str) -> None:
        self.rename_count += 1
        state = self.states.pop(old)
        self.states[new] = replace(state, name=new)
        self.events.append(f"database:rename:{old}:{new}")
        if self.fail_after_rename == self.rename_count:
            raise RefreshError("injected_rename_failure")
        if self.fail_every_repair and self.rename_count > 2:
            raise RefreshError("injected_repair_failure")

    def write_receipt_comments(
        self,
        _url: str,
        active_name: str,
        active_comment: str,
        recovery_name: str,
        recovery_comment: str,
    ) -> None:
        self.states[active_name] = replace(
            self.states[active_name], comment=active_comment
        )
        self.states[recovery_name] = replace(
            self.states[recovery_name], comment=recovery_comment
        )
        self.events.append("database:receipt")

    def write_database_comments(
        self, _url: str, comments: Mapping[str, str | None]
    ) -> None:
        for name, comment in comments.items():
            self.states[name] = replace(self.states[name], comment=comment)
        self.events.append("database:comments:restore")

    def drop_recovery(self, _url: str, name: str) -> None:
        del self.states[name]
        self.events.append(f"database:drop:{name}")


@contextmanager
def fake_lock(
    events: list[str], database_url: str, **_options: object
) -> Iterator[None]:
    label = "source" if "staging_refresh_reader" in database_url else "target"
    events.append(f"lock:{label}:acquire")
    try:
        yield
    finally:
        events.append(f"lock:{label}:release")


def _engine(
    tmp_path: Path,
    *,
    free: int = 10_000,
    adapter_class=FakeAdapter,
):
    policy = load_policy(POLICY_PATH)
    events: list[str] = []
    adapter = adapter_class(policy, events)
    runner = FakeRunner(events)
    source_url = (
        f"postgresql://{policy.source.role}:test@{policy.source.host}/"
        f"{policy.source.database}?sslmode=require"
    )
    target_url = (
        f"postgresql://{policy.target.role}:test@{policy.target.host}/"
        f"{policy.target.database}"
    )
    engine = SnapshotRestoreEngine(
        policy=policy,
        source_url=source_url,
        target_url=target_url,
        adapter=adapter,
        runner=runner,
        lock_factory=lambda url, **options: fake_lock(events, url, **options),
        executable_finder=lambda name: f"/usr/local/bin/{name}",
        disk_usage=lambda _path: SimpleNamespace(free=free),
        temporary_root=tmp_path,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    return engine, adapter, runner, events


def test_snapshot_census_and_dump_use_one_exported_snapshot(tmp_path: Path) -> None:
    engine, _adapter, runner, events = _engine(tmp_path)

    artifact = engine.export_dump()
    with engine.target_lock():
        candidate = engine.restore_shadow(artifact)

    dump_command, source_environment = next(
        item
        for item in runner.commands
        if Path(item[0][0]).name == "pg_dump" and item[0][1:] != ["--version"]
    )
    restore_command, target_environment = next(
        item
        for item in runner.commands
        if Path(item[0][0]).name == "pg_restore" and item[0][1:] != ["--version"]
    )
    assert "--snapshot=00000003-0000001B-1" in dump_command
    assert "--format=custom" in dump_command
    assert "--schema=public" in dump_command
    assert all(
        f"--exclude-table-data=public.{table}" in dump_command
        for table in engine.policy.relations.excluded_tables
    )
    assert {
        "--clean",
        "--exit-on-error",
        "--if-exists",
        "--no-owner",
        "--no-privileges",
        "--jobs=1",
    } <= set(restore_command)
    assert candidate.name.startswith(engine.policy.lifecycle.shadow_prefix)
    assert artifact.checksum
    assert artifact.path.stat().st_mode & 0o777 == 0o600
    assert set(source_environment) <= engine.CHILD_ENVIRONMENT_ALLOWLIST
    assert set(target_environment) <= engine.CHILD_ENVIRONMENT_ALLOWLIST
    assert "snapshot:close" in events
    snapshot_open = events.index("snapshot:open")
    snapshot_close = events.index("snapshot:close")
    assert "command:pg_dump" in events[snapshot_open:snapshot_close]
    assert events.index("lock:target:acquire") < events.index(
        "shadow:create:" + candidate.name
    )


def test_preflight_checks_clients_space_capacity_and_both_locks(tmp_path: Path) -> None:
    engine, _adapter, runner, events = _engine(tmp_path)

    census = engine.preflight()

    assert census.database_bytes == 100
    assert not any(
        command[1:] != ["--version"] for command, _environment in runner.commands
    )
    assert events == [
        "command:pg_dump",
        "command:pg_restore",
        "lock:source:acquire",
        "snapshot:open",
        "snapshot:close",
        "lock:source:release",
        "lock:target:acquire",
        "target:size",
        "lock:target:release",
    ]


@pytest.mark.parametrize("failure", ["pg_dump", "pg_restore"])
def test_command_failure_is_secret_free_and_preserves_canonical(
    tmp_path: Path, failure: str
) -> None:
    engine, _adapter, runner, events = _engine(tmp_path)
    runner.fail = failure

    with pytest.raises(RefreshError) as exc_info:
        artifact = engine.export_dump()
        with engine.target_lock():
            engine.restore_shadow(artifact)

    assert "contains-password" not in str(exc_info.value)
    assert not any("pushinweight_staging:" in event for event in events)
    if failure == "pg_dump":
        assert not any(event.startswith("shadow:create") for event in events)
        assert list(tmp_path.glob("*.dump")) == []
    else:
        assert any(event.startswith("shadow:drop") for event in events)


@pytest.mark.parametrize("minutes", [31, 61])
def test_large_restore_has_a_bounded_hour_and_cleans_up_on_timeout(
    tmp_path: Path, minutes: int
) -> None:
    engine, _adapter, runner, events = _engine(tmp_path)
    runner.required_restore_seconds = minutes * 60
    artifact = engine.export_dump()
    with engine.target_lock():
        if minutes == 31:
            candidate = engine.restore_shadow(artifact)
            assert candidate.name.startswith(engine.policy.lifecycle.shadow_prefix)
        else:
            with pytest.raises(RefreshError, match="subprocess_failed"):
                engine.restore_shadow(artifact)
            assert any(event.startswith("shadow:drop") for event in events)
    assert not any("pushinweight_staging:" in event for event in events)


def test_checksum_mismatch_fails_before_shadow_creation(tmp_path: Path) -> None:
    engine, _adapter, _runner, events = _engine(tmp_path)
    artifact = engine.export_dump()
    artifact.path.write_bytes(b"tampered")

    with (
        pytest.raises(RefreshError, match="dump_checksum_mismatch"),
        engine.target_lock(),
    ):
        engine.restore_shadow(artifact)

    assert not any(event.startswith("shadow:create") for event in events)


def test_restore_interruption_cleans_only_the_marked_shadow(tmp_path: Path) -> None:
    engine, adapter, runner, events = _engine(tmp_path)
    runner.interrupt_restore = True
    artifact = engine.export_dump()

    with pytest.raises(KeyboardInterrupt), engine.target_lock():
        engine.restore_shadow(artifact)

    assert any(event.startswith("shadow:marker") for event in events)
    assert any(event.startswith("shadow:drop") for event in events)
    adapter.marker_valid = False
    events.clear()

    with pytest.raises(RefreshError, match="shadow_cleanup_refused"):
        engine.cleanup_shadow("pushinweight_staging_shadow_20260827t010203z", "wrong")

    assert not any(event.startswith("shadow:drop") for event in events)


@pytest.mark.parametrize(
    ("version", "free", "error"),
    [
        ("17.7", 10_000, "postgres_client_version_unsupported"),
        ("18.1", 199, "local_space_insufficient"),
    ],
)
def test_tool_and_local_space_gates_precede_target_mutation(
    tmp_path: Path, version: str, free: int, error: str
) -> None:
    engine, _adapter, runner, events = _engine(tmp_path, free=free)
    original = runner.__call__

    def run(command: list[str], **options: object):
        result = original(command, **options)
        if command[1:] == ["--version"]:
            result.stdout = f"tool (PostgreSQL) {version}\n"
        return result

    engine.runner = run

    with pytest.raises(RefreshError, match=error):
        engine.export_dump()

    assert not any(event.startswith("shadow:create") for event in events)


def test_target_capacity_gate_precedes_shadow_creation(tmp_path: Path) -> None:
    engine, adapter, _runner, events = _engine(tmp_path)
    artifact = engine.export_dump()
    adapter.target_bytes = int(
        engine.policy.storage.target_disk_bytes
        * (1 - engine.policy.storage.required_reserve_ratio)
    )

    with (
        pytest.raises(RefreshError, match="target_capacity_insufficient"),
        engine.target_lock(),
    ):
        engine.restore_shadow(artifact)

    assert not any(event.startswith("shadow:create") for event in events)


def test_restore_requires_the_target_cluster_lock(tmp_path: Path) -> None:
    engine, _adapter, _runner, _events = _engine(tmp_path)
    artifact = engine.export_dump()

    with pytest.raises(RefreshError, match="target_lock_required"):
        engine.restore_shadow(artifact)


def test_cleanup_artifact_removes_only_the_owned_dump(tmp_path: Path) -> None:
    engine, _adapter, _runner, _events = _engine(tmp_path)
    artifact = engine.export_dump()
    unrelated = tmp_path / "unrelated.dump"
    unrelated.write_bytes(b"keep")

    engine.cleanup_artifact(artifact)

    assert not artifact.path.exists()
    assert unrelated.exists()


def test_stale_cleanup_removes_only_old_owned_artifacts(tmp_path: Path) -> None:
    engine, _adapter, _runner, _events = _engine(tmp_path)
    old_owned = tmp_path / "staging-refresh-old.dump"
    fresh_owned = tmp_path / "staging-refresh-fresh.dump"
    unrelated = tmp_path / "other.dump"
    for artifact in (old_owned, fresh_owned, unrelated):
        artifact.write_bytes(b"data")
    old_timestamp = datetime(2026, 8, 25, tzinfo=UTC).timestamp()
    old_owned.touch()
    old_owned.chmod(0o600)
    os.utime(old_owned, (old_timestamp, old_timestamp))

    engine.cleanup_stale_artifacts()

    assert not old_owned.exists()
    assert fresh_owned.exists()
    assert unrelated.exists()


def test_candidate_runs_migrations_scrub_and_full_validation_before_marking(
    tmp_path: Path,
) -> None:
    engine, adapter, runner, events = _engine(tmp_path)
    artifact = engine.export_dump()
    with engine.target_lock():
        candidate = engine.restore_shadow(artifact)
        result = CandidateProcessor(
            policy=engine.policy,
            target_url=engine.target_url,
            adapter=adapter,
            runner=runner,
            python="/usr/local/bin/python",
        ).process(candidate)

    django_commands = [
        command[1:]
        for command, _environment in runner.commands
        if Path(command[0]).name == "python"
    ]
    assert django_commands == [
        ["manage.py", "prepare_refresh_references"],
        ["manage.py", "migrate", "--noinput"],
        ["manage.py", "check", "--deploy"],
        ["manage.py", "migrate", "--check"],
        ["manage.py", "normalize_collection_run_jobs", "--purpose=metric"],
    ]
    assert events.index(f"candidate:guard-collection:{candidate.name}") < events.index(
        f"candidate:purge-collection:{candidate.name}"
    )
    assert events.index(f"candidate:scrub:{candidate.name}") < events.index(
        f"candidate:inspect:{candidate.name}"
    )
    assert events[-2] == f"candidate:validated:{candidate.name}"
    assert result.candidate.marker != candidate.marker
    assert result.scrub.removed_narratives == 3


def test_old_collection_snapshot_is_refused_before_purge_or_migrate(tmp_path: Path) -> None:
    engine, adapter, runner, events = _engine(tmp_path)
    artifact = engine.export_dump()
    with engine.target_lock():
        candidate = engine.restore_shadow(artifact)
        adapter.reject_rg6_source = True
        with pytest.raises(
            RefreshError, match="^candidate_rg6_legacy_collection_columns_present$"
        ):
            CandidateProcessor(
                policy=engine.policy,
                target_url=engine.target_url,
                adapter=adapter,
                runner=runner,
                python="/usr/local/bin/python",
            ).process(candidate)

    assert f"candidate:guard-collection:{candidate.name}" in events
    assert f"candidate:purge-collection:{candidate.name}" not in events
    assert not any("manage.py" in command for command, _ in runner.commands)


@pytest.mark.parametrize("table,column", [
    ("collection_runs", "request_params"),
    ("collection_runs", "source_metadata"),
    ("collection_runs", "raw_payload"),
    ("collection_runs", "invocations"),
    ("collection_runs", "report"),
    ("collection_scope_runs", "ownership"),
    ("collection_scope_runs", "cursor_history"),
    ("collection_scope_runs", "envelopes"),
    ("collection_observations", "dimensions"),
    ("collection_observations", "source_metadata"),
    ("collection_observations", "listing"),
    ("collection_observations", "envelopes"),
    ("collection_observations", "groups"),
])
def test_rg6_snapshot_guard_refuses_any_retired_column(table: str, column: str) -> None:
    class Cursor:
        def __init__(self, columns):
            self.columns = columns

        def execute(self, statement):
            assert "information_schema.columns" in statement

        def fetchall(self):
            return self.columns

    refresh_database.refuse_pre_retirement_collection_source(
        Cursor([("collection_runs", "id"), ("collection_runs", "source_metadata_archive_id"),
                ("collection_observations", "legacy_archive_id")])
    )
    with pytest.raises(
        RefreshError, match="^candidate_rg6_legacy_collection_columns_present$"
    ):
        refresh_database.refuse_pre_retirement_collection_source(
            Cursor([("collection_runs", "id"), (table, column)])
        )


def test_static_pending_migration_deltas_remain_empty_for_source_dependent_seeds() -> (
    None
):
    policy = load_policy(POLICY_PATH)

    assert _pending_migration_count_deltas(policy, [("core", "0032", None)]) == {}
    assert (
        _pending_migration_translation_count_deltas(policy, [("core", "0032", None)])
        == {}
    )


def test_source_exact_counts_skip_absent_optional_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = load_policy(POLICY_PATH)
    observed: list[str] = []
    expected = {"discussion_window_snapshots": 3, "posts": 12}

    def fake_count(_cursor: object, table: str) -> int:
        observed.append(table)
        return expected[table]

    monkeypatch.setattr(refresh_database, "_table_count", fake_count)

    counts = refresh_database._source_exact_row_counts(
        object(),
        policy,
        frozenset(expected),
    )

    assert counts == expected
    assert observed == ["discussion_window_snapshots", "posts"]


def test_source_exact_counts_map_pre_merge_numeric_tables(monkeypatch):
    policy = load_policy(POLICY_PATH)
    expected = {"metric_collection_runs": 2, "metric_observations": 7}
    monkeypatch.setattr(
        refresh_database, "_table_count", lambda cursor, table: expected[table]
    )
    assert refresh_database._source_exact_row_counts(
        object(), policy, frozenset(expected)
    ) == {
        "collection_runs": 2,
        "collection_observations": 7,
    }


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_shared_collection_scrub_preserves_numeric_evidence():
    from django.db import connection, transaction

    from core.benchmark_metric_store import persist_source
    from core.models import (
        CollectionObservation,
        CollectionRun,
        CollectionScopeRun,
        MetricValue,
    )
    from tests.test_benchmark_download_persistence import configured, payload

    numeric = persist_source(configured(), "hf", "9" * 64, payload())
    value_ids = list(MetricValue.objects.values_list("pk", flat=True))
    numeric_scopes = set(numeric.scopes.values_list("pk", flat=True))
    assert numeric_scopes
    catalog = CollectionRun.objects.create(
        job=evidence_job(source_id="hf", purpose="catalog"),
        ingestion_key="8" * 64,
        status="pending",
    )
    scope = CollectionScopeRun.objects.create(
        run=catalog, scope_key="publisher"
    )
    CollectionObservation.objects.create(
        run=catalog,
        scope_run=scope,
        resource_key="publisher/model",
        source_identifier="publisher/model",
        source_subject_kind="repository",
        observation_key="7" * 64,
    )
    policy = load_policy(POLICY_PATH)
    with connection.cursor() as cursor:
        counts = refresh_database._source_exact_row_counts(
            cursor, policy, frozenset({"collection_runs", "collection_observations"})
        )
    assert counts == {
        "collection_runs": 1,
        "collection_observations": numeric.observations.count(),
    }
    with transaction.atomic(), connection.cursor() as cursor:
        scrub_candidate_data(cursor, policy)
    assert CollectionRun.objects.filter(pk=numeric.pk).exists()
    assert not CollectionRun.objects.filter(job__purpose="catalog").exists()
    assert set(CollectionScopeRun.objects.values_list("pk", flat=True)) == numeric_scopes
    assert not CollectionScopeRun.objects.filter(run=catalog).exists()
    assert list(MetricValue.objects.values_list("pk", flat=True)) == value_ids


class SeedSnapshotCursor:
    def __init__(
        self,
        *,
        brands: set[str],
        companies: set[str],
        links: set[tuple[str, str]],
    ) -> None:
        self.results = iter(
            [
                [(nickname,) for nickname in sorted(brands)],
                [(nickname,) for nickname in sorted(companies)],
                sorted(links),
            ]
        )
        self.current: list[tuple[str, ...]] = []

    def execute(self, _statement: str) -> None:
        self.current = next(self.results)

    def fetchall(self) -> list[tuple[str, ...]]:
        return self.current


def _seed_deltas(
    *,
    migrations: list[tuple[str, str, None]],
    brands: set[str],
    companies: set[str],
    links: set[tuple[str, str]],
) -> tuple[dict[str, int], dict[str, int]]:
    return refresh_database._source_dependent_seed_migration_deltas(
        SeedSnapshotCursor(brands=brands, companies=companies, links=links),
        migrations,
    )


def test_source_snapshot_before_0049_counts_only_rows_the_seed_will_create() -> None:
    counts, translations = _seed_deltas(
        migrations=[("core", "0048_rare_type_candidate_tokens", None)],
        brands={"anthropic", "google_deepmind", "gemini"},
        companies={"anthropic", "google", "openai", "xai"},
        links={
            ("anthropic", "anthropic"),
            ("google_deepmind", "google"),
            ("gemini", "google"),
        },
    )

    assert counts == {"brands": 2, "brands_companies": 2}
    assert translations == {"brands.display_name_en": 2}


def test_source_snapshot_partially_seeded_0049_uses_exact_missing_deltas() -> None:
    counts, translations = _seed_deltas(
        migrations=[("core", "0048_rare_type_candidate_tokens", None)],
        brands={"anthropic", "google_deepmind", "openai"},
        companies={"anthropic", "google"},
        links={("anthropic", "anthropic"), ("google_deepmind", "google")},
    )

    assert counts == {
        "brands": 2,
        "brands_companies": 3,
        "companies": 2,
    }
    assert translations == {
        "brands.display_name_en": 2,
        "companies.display_name_en": 2,
    }


def test_fully_seeded_source_with_0049_pending_has_zero_delta() -> None:
    counts, translations = _seed_deltas(
        migrations=[("core", "0048_rare_type_candidate_tokens", None)],
        brands={"anthropic", "gemini", "google_deepmind", "openai", "spacexai"},
        companies={"anthropic", "google", "openai", "xai"},
        links={
            ("anthropic", "anthropic"),
            ("gemini", "google"),
            ("google_deepmind", "google"),
            ("openai", "openai"),
            ("spacexai", "xai"),
        },
    )

    assert counts == {}
    assert translations == {}


def test_applied_0049_needs_no_source_seed_snapshot_or_delta() -> None:
    class NoQueryCursor:
        def execute(self, _statement: str) -> None:
            raise AssertionError("applied seed migrations must not query seed state")

    assert refresh_database._source_dependent_seed_migration_deltas(
        NoQueryCursor(),
        [("core", "0049_rare_type_domain_records", None)],
    ) == ({}, {})


def test_pending_0049_conflicting_company_owner_fails_closed() -> None:
    with pytest.raises(
        RefreshError,
        match=(
            "source_forward_seed_conflict:core.0049_rare_type_domain_records:openai"
        ),
    ):
        _seed_deltas(
            migrations=[("core", "0048_rare_type_candidate_tokens", None)],
            brands={"anthropic", "google_deepmind", "openai"},
            companies={"anthropic", "conflicting-owner", "google", "openai"},
            links={
                ("anthropic", "anthropic"),
                ("google_deepmind", "google"),
                ("openai", "conflicting-owner"),
            },
        )


def test_pending_0033_and_0049_simulate_shared_anthropic_seed_once() -> None:
    counts, translations = _seed_deltas(
        migrations=[("core", "0032_stage1c_people_jobs_events", None)],
        brands=set(),
        companies=set(),
        links=set(),
    )

    assert counts == {
        "brands": 5,
        "brands_companies": 5,
        "companies": 4,
    }
    assert translations == {
        "brands.display_name_en": 5,
        "companies.display_name_en": 4,
    }


def test_candidate_accepts_exact_declared_forward_migration_count_deltas(
    tmp_path: Path,
) -> None:
    engine, adapter, runner, _events = _engine(tmp_path)
    deltas = {"brands": 2, "brands_companies": 2}
    adapter.census = replace(
        adapter.census,
        pending_migration_count_deltas=deltas,
        pending_migration_translation_count_deltas={"brands.display_name_en": 2},
    )
    adapter.candidate_census = replace(
        adapter.candidate_census,
        row_counts={
            **adapter.candidate_census.row_counts,
            "brands": adapter.census.row_counts["brands"] + 2,
            "brands_companies": adapter.census.row_counts["brands_companies"] + 2,
        },
        translation_counts={
            **adapter.candidate_census.translation_counts,
            "brands.display_name_en": (
                adapter.census.translation_counts["brands.display_name_en"] + 2
            ),
        },
    )
    artifact = engine.export_dump()

    with engine.target_lock():
        candidate = engine.restore_shadow(artifact)
        result = CandidateProcessor(
            policy=engine.policy,
            target_url=engine.target_url,
            adapter=adapter,
            runner=runner,
            python="/usr/local/bin/python",
        ).process(candidate)

    assert result.census.row_counts["brands"] == 4
    assert result.census.row_counts["brands_companies"] == 4


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("missing_migration", "candidate_migrations_pending"),
        ("table_policy", "candidate_table_policy_mismatch"),
        ("invalid_view", "candidate_view_invalid"),
        ("missing_each_view", "candidate_view_invalid"),
        ("missing_home_sentiment_view", "candidate_view_invalid"),
        ("stale_timestamp", "candidate_latest_timestamp_mismatch:posts.created_at"),
        ("count_drift", "candidate_count_mismatch:posts"),
        ("orphan", "candidate_foreign_key_invalid:fk_orphan"),
        ("translation", "candidate_translation_mismatch:posts.text_en"),
        ("duplicate_current", "candidate_current_narrative_duplicate:1"),
        ("sensitive", "candidate_scrub_incomplete:auth_user"),
    ],
)
def test_candidate_validation_blocks_every_unsafe_shape(
    tmp_path: Path, change: str, code: str
) -> None:
    engine, adapter, runner, events = _engine(tmp_path)
    artifact = engine.export_dump()
    with engine.target_lock():
        candidate = engine.restore_shadow(artifact)
        census = adapter.candidate_census
        if change == "missing_migration":
            runner.fail = "django_migrate_check"
        elif change == "table_policy":
            census = replace(census, base_tables=census.base_tables - {"posts"})
        elif change == "invalid_view":
            census = replace(census, view_valid=False)
        elif change == "missing_each_view":
            assert 'each_brand_post_facts_source' in census.views
            census = replace(census, views=census.views - {'each_brand_post_facts_source'})
        elif change == "missing_home_sentiment_view":
            assert 'home_post_sentiment_facts_source' in census.views
            census = replace(census, views=census.views - {'home_post_sentiment_facts_source'})
        elif change == "stale_timestamp":
            census = replace(
                census,
                latest_timestamps={"posts.created_at": "2026-08-26T01:00:00+00:00"},
            )
        elif change == "count_drift":
            census = replace(census, row_counts={**census.row_counts, "posts": 11})
        elif change == "orphan":
            census = replace(census, invalid_foreign_keys=("fk_orphan",))
        elif change == "translation":
            census = replace(
                census,
                translation_counts={**census.translation_counts, "posts.text_en": 9},
            )
        elif change == "duplicate_current":
            census = replace(census, duplicate_current_windows=(1,))
        elif change == "sensitive":
            census = replace(
                census,
                scrubbed_counts={**census.scrubbed_counts, "auth_user": 1},
            )
        adapter.candidate_census = census

        with pytest.raises(RefreshError, match=code):
            CandidateProcessor(
                policy=engine.policy,
                target_url=engine.target_url,
                adapter=adapter,
                runner=runner,
                python="/usr/local/bin/python",
            ).process(candidate)

    assert not any(event.startswith("candidate:validated") for event in events)


def _validated_candidate(tmp_path: Path):
    engine, adapter, runner, events = _engine(
        tmp_path,
        adapter_class=FakeLifecycleAdapter,
    )
    artifact = engine.export_dump()
    with engine.target_lock():
        candidate = engine.restore_shadow(artifact)
        result = CandidateProcessor(
            policy=engine.policy,
            target_url=engine.target_url,
            adapter=adapter,
            runner=runner,
            python="/usr/local/bin/python",
        ).process(candidate)
    return engine, adapter, result, events


def test_activation_keeps_the_canonical_name_and_persists_one_receipt(
    tmp_path: Path,
) -> None:
    engine, adapter, result, events = _validated_candidate(tmp_path)
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )

    with engine.target_lock():
        receipt = manager.activate(result)

    canonical = adapter.states[engine.policy.target.database]
    recovery = adapter.states[receipt.recovery_database]
    assert canonical.allow_connections is True
    assert recovery.allow_connections is False
    assert result.candidate.name not in adapter.states
    active_record = decode_database_comment(
        canonical.comment,
        marker_prefix=engine.policy.lifecycle.marker_prefix,
    )
    recovery_record = decode_database_comment(
        recovery.comment,
        marker_prefix=engine.policy.lifecycle.marker_prefix,
    )
    assert active_record.receipt == recovery_record.receipt == receipt
    engine.cleanup_artifact(result.candidate.artifact)
    assert not result.candidate.artifact.path.exists()
    assert manager.verify() == receipt
    assert events.index("database:receipt") < events.index(
        f"database:allow:{engine.policy.target.database}:true"
    )


def test_activation_revalidates_the_isolated_candidate_before_any_rename(
    tmp_path: Path,
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    adapter.candidate_census = replace(
        adapter.candidate_census,
        row_counts={**adapter.candidate_census.row_counts, "posts": 1},
    )
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )

    with (
        pytest.raises(RefreshError, match="candidate_count_mismatch:posts"),
        engine.target_lock(),
    ):
        manager.activate(result)

    assert adapter.rename_count == 0
    assert adapter.states[engine.policy.target.database].allow_connections is True
    assert adapter.states[result.candidate.name].allow_connections is False


def test_activation_enable_failure_repairs_names_and_original_comments(
    tmp_path: Path,
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    canonical_comment = adapter.states[engine.policy.target.database].comment
    candidate_comment = adapter.states[result.candidate.name].comment
    adapter.fail_enable_name = engine.policy.target.database
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )

    with (
        pytest.raises(RefreshError, match="activation_failed_repaired"),
        engine.target_lock(),
    ):
        manager.activate(result)

    canonical = adapter.states[engine.policy.target.database]
    candidate = adapter.states[result.candidate.name]
    assert canonical.allow_connections is True
    assert canonical.comment == canonical_comment
    assert candidate.allow_connections is False
    assert candidate.comment == candidate_comment


@pytest.mark.parametrize(
    ("field", "error"),
    [
        ("translation_counts", "active_translation_mismatch"),
        ("classification_counts", "active_classification_mismatch"),
        ("terminal_narrative_count", "active_terminal_narrative_mismatch"),
        ("current_narrative_count", "active_current_narrative_mismatch"),
    ],
)
def test_verify_rejects_post_activation_census_drift(
    tmp_path: Path, field: str, error: str
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        manager.activate(result)

    census = adapter.candidate_census
    value = getattr(census, field)
    if isinstance(value, Mapping):
        changed = {**value, next(iter(value)): next(iter(value.values())) + 1}
    else:
        changed = value + 1
    adapter.candidate_census = replace(census, **{field: changed})

    with pytest.raises(RefreshError, match=error):
        manager.verify()


@pytest.mark.parametrize("action", ["rollback", "prune"])
def test_lifecycle_refuses_a_receipt_from_another_target_identity(
    tmp_path: Path, action: str
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        receipt = manager.activate(result)

    recovery = adapter.states[receipt.recovery_database]
    record = decode_database_comment(
        recovery.comment,
        marker_prefix=engine.policy.lifecycle.marker_prefix,
    )
    stale_payload = record.receipt.to_payload()
    stale_payload["target_resource_id"] = "dpg-stale-target-a"
    stale_receipt = Receipt.from_payload(stale_payload)
    adapter.states[receipt.recovery_database] = replace(
        recovery,
        comment=encode_database_comment(
            marker_prefix=engine.policy.lifecycle.marker_prefix,
            state="recovery",
            database=receipt.recovery_database,
            receipt=stale_receipt,
        ),
    )

    with (
        pytest.raises(RefreshError, match="receipt_identity_mismatch"),
        engine.target_lock(),
    ):
        getattr(manager, action)(receipt.recovery_database)


@pytest.mark.parametrize("fail_after", [1, 2])
def test_activation_rename_fault_repairs_one_active_canonical(
    tmp_path: Path, fail_after: int
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    adapter.fail_after_rename = fail_after
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )

    with (
        pytest.raises(RefreshError, match="activation_failed_repaired"),
        engine.target_lock(),
    ):
        manager.activate(result)

    canonical = adapter.states[engine.policy.target.database]
    assert canonical.allow_connections is True
    assert sum(state.allow_connections for state in adapter.states.values()) == 1
    assert not any(
        name.startswith(engine.policy.lifecycle.recovery_prefix)
        for name in adapter.states
    )


def test_unrepairable_cutover_reports_all_manual_recovery_names(tmp_path: Path) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    adapter.fail_after_rename = 2
    adapter.fail_every_repair = True
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )

    with pytest.raises(RefreshError) as exc_info, engine.target_lock():
        manager.activate(result)

    message = str(exc_info.value)
    assert "activation_manual_recovery_required" in message
    assert engine.policy.target.database in message
    assert result.candidate.name in message
    assert engine.policy.lifecycle.recovery_prefix in message


def test_rollback_uses_the_receipt_named_recovery_and_keeps_displaced_candidate(
    tmp_path: Path,
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    first = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        refresh_receipt = first.activate(result)

    rollback = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 3, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        rollback_receipt = rollback.rollback(refresh_receipt.recovery_database)

    assert rollback_receipt.action == "rollback"
    assert adapter.states[engine.policy.target.database].allow_connections is True
    displaced = adapter.states[rollback_receipt.recovery_database]
    assert displaced.allow_connections is False
    assert (
        decode_database_comment(
            displaced.comment,
            marker_prefix=engine.policy.lifecycle.marker_prefix,
        ).state
        == "recovery"
    )


def test_rollback_refuses_an_unmarked_or_receipt_mismatched_recovery(
    tmp_path: Path,
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        receipt = manager.activate(result)
    adapter.states[receipt.recovery_database] = replace(
        adapter.states[receipt.recovery_database],
        comment="legacy-unmarked",
    )

    with (
        pytest.raises(RefreshError, match="recovery_marker_invalid"),
        engine.target_lock(),
    ):
        manager.rollback(receipt.recovery_database)


@pytest.mark.parametrize("fail_after", [1, 2])
def test_rollback_rename_fault_repairs_the_current_canonical(
    tmp_path: Path, fail_after: int
) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    refresh = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        receipt = refresh.activate(result)
    adapter.fail_after_rename = adapter.rename_count + fail_after
    rollback = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 3, 3, tzinfo=UTC),
    )

    with (
        pytest.raises(RefreshError, match="rollback_failed_repaired"),
        engine.target_lock(),
    ):
        rollback.rollback(receipt.recovery_database)

    assert rollback.verify() == receipt
    assert sum(state.allow_connections for state in adapter.states.values()) == 1
    assert set(adapter.states) == {
        engine.policy.target.database,
        receipt.recovery_database,
    }


def test_prune_drops_only_excess_marked_recovery_and_retains_the_newest(
    tmp_path: Path,
) -> None:
    engine, adapter, result, events = _validated_candidate(tmp_path)
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        receipt = manager.activate(result)
    old_name = "pushinweight_staging_recovery_20260826t010203z"
    old_payload = receipt.to_payload()
    old_payload["recovery_database"] = old_name
    old_payload["rollback_confirmation"] = (
        f"ROLLBACK staging/{old_name} -> staging/{engine.policy.target.database}"
    )
    old_receipt = Receipt.from_payload(old_payload)
    adapter.states[old_name] = DatabaseState(
        name=old_name,
        allow_connections=False,
        comment=encode_database_comment(
            marker_prefix=engine.policy.lifecycle.marker_prefix,
            state="recovery",
            database=old_name,
            receipt=old_receipt,
        ),
    )

    with engine.target_lock():
        pruned = manager.prune(old_name)

    assert pruned == old_name
    assert old_name not in adapter.states
    assert receipt.recovery_database in adapter.states
    assert f"database:drop:{old_name}" in events


def test_prune_refuses_unmarked_and_retained_recoveries(tmp_path: Path) -> None:
    engine, adapter, result, _events = _validated_candidate(tmp_path)
    manager = LifecycleManager(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        now=lambda: datetime(2026, 8, 27, 1, 2, 3, tzinfo=UTC),
    )
    with engine.target_lock():
        receipt = manager.activate(result)

    with pytest.raises(RefreshError, match="recovery_retained"), engine.target_lock():
        manager.prune(receipt.recovery_database)

    impostor = "pushinweight_staging_recovery_20260825t010203z"
    adapter.states[impostor] = DatabaseState(
        name=impostor,
        allow_connections=False,
        comment="legacy",
    )
    with (
        pytest.raises(RefreshError, match="recovery_marker_invalid"),
        engine.target_lock(),
    ):
        manager.prune(impostor)


def test_runtime_refresh_owns_cleanup_and_returns_the_persisted_receipt(
    tmp_path: Path,
) -> None:
    engine, adapter, runner, events = _engine(
        tmp_path, adapter_class=FakeLifecycleAdapter
    )

    @contextmanager
    def harvest_lock(_url: str, **_options: object) -> Iterator[None]:
        events.append("lock:harvest:acquire")
        try:
            yield
        finally:
            events.append("lock:harvest:release")

    runtime = PostgresRuntime(
        engine.policy,
        source_url=engine.source_url,
        target_url=engine.target_url,
        adapter=adapter,
        engine=engine,
        runner=runner,
        now=engine.now,
        harvest_lock_factory=harvest_lock,
        quiescence_guard=lambda: QuiescenceInspection(
            worker_nodes=(),
            queue_depth=0,
            unacked_count=0,
            envelope_present=False,
        ),
    )

    result = runtime.execute("refresh")

    assert result["action"] == "refresh"
    assert result["canonical_database"] == engine.policy.target.database
    assert list(tmp_path.glob("*.dump")) == []
    assert events.count("lock:target:acquire") == 1
    assert events[0] == "lock:harvest:acquire"
    assert events[-1] == "lock:harvest:release"
    assert events.index("lock:target:release") < events.index("lock:harvest:release")


@pytest.mark.parametrize("action", ["preflight", "refresh"])
def test_harvest_coordination_refusal_precedes_snapshot_work(
    tmp_path: Path, action: str
) -> None:
    engine, adapter, runner, events = _engine(
        tmp_path, adapter_class=FakeLifecycleAdapter
    )

    @contextmanager
    def refusing_harvest_lock(_url: str, **_options: object) -> Iterator[None]:
        events.append("lock:harvest:refused")
        raise DatabaseLockError("harvest_lock_unavailable")
        yield

    runtime = PostgresRuntime(
        engine.policy,
        source_url=engine.source_url,
        target_url=engine.target_url,
        adapter=adapter,
        engine=engine,
        runner=runner,
        now=engine.now,
        harvest_lock_factory=refusing_harvest_lock,
        quiescence_guard=lambda: QuiescenceInspection((), 0, 0),
    )

    with pytest.raises(DatabaseLockError, match="^harvest_lock_unavailable$"):
        runtime.execute(action)

    assert events == ["lock:harvest:refused"]
    assert not list(tmp_path.glob("*.dump"))


@pytest.mark.parametrize("action", ["preflight", "refresh"])
def test_synthesis_coordination_refusal_precedes_snapshot_work(
    tmp_path: Path, action: str
) -> None:
    engine, adapter, runner, events = _engine(
        tmp_path, adapter_class=FakeLifecycleAdapter
    )

    @contextmanager
    def refusing_synthesis_lock(_url: str, **_options: object) -> Iterator[None]:
        events.append("lock:synthesis:refused")
        raise DatabaseLockError("synthesis_lock_unavailable")
        yield

    runtime = PostgresRuntime(
        engine.policy,
        source_url=engine.source_url,
        target_url=engine.target_url,
        adapter=adapter,
        engine=engine,
        runner=runner,
        now=engine.now,
        harvest_lock_factory=_available_harvest_lock,
        synthesis_lock_factory=refusing_synthesis_lock,
        quiescence_guard=lambda: QuiescenceInspection((), 0, 0),
    )

    with pytest.raises(DatabaseLockError, match="^synthesis_lock_unavailable$"):
        runtime.execute(action)

    assert events == ["lock:synthesis:refused"]
    assert not list(tmp_path.glob("*.dump"))


@pytest.mark.parametrize("action", ["preflight", "refresh"])
def test_enrichment_coordination_refusal_precedes_snapshot_work(
    tmp_path: Path, action: str
) -> None:
    engine, adapter, runner, events = _engine(
        tmp_path, adapter_class=FakeLifecycleAdapter
    )

    @contextmanager
    def refusing_enrichment_lock(_url: str, **_options: object) -> Iterator[None]:
        events.append("lock:enrichment:refused")
        raise DatabaseLockError("enrichment_lock_unavailable")
        yield

    runtime = PostgresRuntime(
        engine.policy,
        source_url=engine.source_url,
        target_url=engine.target_url,
        adapter=adapter,
        engine=engine,
        runner=runner,
        now=engine.now,
        harvest_lock_factory=_available_harvest_lock,
        enrichment_lock_factory=refusing_enrichment_lock,
        quiescence_guard=lambda: QuiescenceInspection((), 0, 0),
    )

    with pytest.raises(DatabaseLockError, match="^enrichment_lock_unavailable$"):
        runtime.execute(action)

    assert events == ["lock:enrichment:refused"]
    assert not list(tmp_path.glob("*.dump"))


@pytest.mark.parametrize(
    (
        "workers",
        "queue_depth",
        "unacked",
        "unacked_index",
        "namespace_keys",
        "envelope",
        "code",
    ),
    [
        (("worker-a",), 0, 0, 0, (), False, "staging_headline_worker_active:worker-a"),
        ((), 1, 0, 0, (), False, "staging_headline_queue_not_empty"),
        ((), 0, 1, 0, (), False, "staging_headline_queue_not_empty"),
        ((), 0, 0, 1, (), False, "staging_headline_queue_not_empty"),
        (
            (),
            0,
            0,
            0,
            ("trend-narratives:stale",),
            False,
            "staging_headline_queue_not_empty",
        ),
        ((), 0, 0, 0, (), True, "staging_headline_envelope_present"),
    ],
)
def test_runtime_quiescence_gate_refuses_before_refresh_work(
    tmp_path: Path,
    workers: tuple[str, ...],
    queue_depth: int,
    unacked: int,
    unacked_index: int,
    namespace_keys: tuple[str, ...],
    envelope: bool,
    code: str,
) -> None:
    engine, adapter, runner, events = _engine(
        tmp_path, adapter_class=FakeLifecycleAdapter
    )
    runtime = PostgresRuntime(
        engine.policy,
        source_url=engine.source_url,
        target_url=engine.target_url,
        adapter=adapter,
        engine=engine,
        runner=runner,
        now=engine.now,
        harvest_lock_factory=_available_harvest_lock,
        quiescence_guard=lambda: QuiescenceInspection(
            worker_nodes=workers,
            queue_depth=queue_depth,
            unacked_count=unacked,
            unacked_index_count=unacked_index,
            namespace_keys=namespace_keys,
            envelope_present=envelope,
        ),
    )

    with pytest.raises(RefreshError, match=f"^{code}$"):
        runtime.execute("refresh")

    assert not any(event.startswith("snapshot:open") for event in events)
    assert not list(tmp_path.glob("*.dump"))


def test_live_quiescence_inspection_reads_worker_queue_and_envelope() -> None:
    policy = load_policy(POLICY_PATH)

    class RedisClient:
        def ping(self):
            return True

        def llen(self, key):
            assert key == policy.quiescence.queue_name
            return 2

        def hlen(self, key):
            assert key == "unacked"
            return 1

        def zcard(self, key):
            assert key == "unacked_index"
            return 3

        def scan_iter(self, *, match):
            assert match == "trend-narratives*"
            return iter(("trend-narratives", "trend-narratives:stale"))

        def exists(self, key):
            assert key == policy.quiescence.envelope_key
            return 1

    class Inspector:
        def ping(self):
            return {"stage-worker@host": {"ok": "pong"}}

    class App:
        control = SimpleNamespace(inspect=lambda timeout: Inspector())

    inspection = inspect_staging_quiescence(
        policy,
        "redis://staging-broker/0",
        redis_factory=lambda *_args, **_kwargs: RedisClient(),
        celery_factory=lambda *_args, **_kwargs: App(),
    )

    assert inspection == QuiescenceInspection(
        worker_nodes=("stage-worker@host",),
        queue_depth=2,
        unacked_count=1,
        unacked_index_count=3,
        namespace_keys=("trend-narratives:stale",),
        envelope_present=True,
    )


def test_runtime_refuses_a_lifecycle_adapter_different_from_its_engine(
    tmp_path: Path,
) -> None:
    engine, _adapter, runner, events = _engine(tmp_path)

    with pytest.raises(ValueError, match="engine_adapter_mismatch"):
        PostgresRuntime(
            engine.policy,
            source_url=engine.source_url,
            target_url=engine.target_url,
            adapter=FakeAdapter(engine.policy, events),
            engine=engine,
            runner=runner,
        )


@pytest.mark.parametrize("action", ["rollback", "prune"])
def test_runtime_lock_refusal_happens_before_lifecycle_mutation(
    tmp_path: Path, action: str
) -> None:
    engine, adapter, _runner, events = _engine(
        tmp_path, adapter_class=FakeLifecycleAdapter
    )

    @contextmanager
    def refusing_lock(_url: str, **_options: object) -> Iterator[None]:
        events.append("lock:refused")
        raise DatabaseLockError("cluster_lock_unavailable")
        yield

    runtime = PostgresRuntime(
        engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        lock_factory=refusing_lock,
        harvest_lock_factory=_available_harvest_lock,
        quiescence_guard=lambda: QuiescenceInspection((), 0, 0),
    )
    recovery = "pushinweight_staging_recovery_20260827t010203z"

    with pytest.raises(DatabaseLockError, match="cluster_lock_unavailable"):
        runtime.execute(action, recovery=recovery)

    assert events == ["lock:refused"]


def test_termination_signals_only_app_sessions_and_bounds_managed_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = load_policy(POLICY_PATH)
    statements: list[str] = []
    remaining = iter([1, 0])

    class Cursor:
        result: tuple[int] | None = None

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, statement: str, _parameters: object = None) -> None:
            statements.append(statement)
            if "SELECT count(*) FROM pg_stat_activity" in statement:
                self.result = (next(remaining),)

        def fetchone(self) -> tuple[int]:
            assert self.result is not None
            return self.result

    cursor = Cursor()

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def cursor(self) -> Cursor:
            return cursor

    monkeypatch.setattr(
        "scripts.staging_refresh.database.time.sleep", lambda _seconds: None
    )
    adapter = PsycopgSnapshotAdapter(
        policy,
        connect=lambda **_parameters: Connection(),
    )

    adapter.terminate_connections(
        "postgresql://pushinweight_staging:test@localhost/pushinweight_staging",
        "pushinweight_staging_shadow_test",
    )

    terminate = next(
        statement for statement in statements if "pg_terminate_backend" in statement
    )
    assert "usename = current_user" in terminate
    assert (
        sum("SELECT count(*) FROM pg_stat_activity" in item for item in statements) == 2
    )

    statements.clear()
    remaining = iter([1])
    moments = iter([0.0, 31.0])
    monkeypatch.setattr(
        "scripts.staging_refresh.database.time.monotonic", lambda: next(moments)
    )

    with pytest.raises(RefreshError, match="database_connections_remain"):
        adapter.terminate_connections(
            "postgresql://pushinweight_staging:test@localhost/pushinweight_staging",
            "pushinweight_staging_shadow_test",
        )


@pytest.mark.requires_postgres
def test_postgres_adapter_executes_the_real_database_lifecycle_sql() -> None:
    policy = load_policy(POLICY_PATH)
    canonical = "test_staging_refresh_canonical"
    candidate = "test_staging_refresh_shadow_20260827t010203z"
    recovery = "test_staging_refresh_recovery_20260827t010203z"
    policy = replace(
        policy,
        target=replace(policy.target, database=canonical),
        lifecycle=replace(
            policy.lifecycle,
            shadow_prefix="test_staging_refresh_shadow_",
            recovery_prefix="test_staging_refresh_recovery_",
        ),
    )
    parameters = conninfo_to_dict(os.environ["DATABASE_URL"])
    parameters.setdefault("host", "localhost")
    parameters.setdefault("user", getuser())
    parameters["dbname"] = canonical
    target_url = make_conninfo(**parameters)
    adapter = PsycopgSnapshotAdapter(policy)
    names = (canonical, candidate, recovery)
    building_marker = (
        f'{policy.lifecycle.marker_prefix}:{{"database":"{candidate}",'
        '"state":"building"}'
    )
    assert all(adapter.database_state(target_url, name) is None for name in names)
    try:
        adapter.create_shadow(target_url, canonical, "test-canonical")
        adapter.create_shadow(target_url, candidate, building_marker)
        assert adapter.marker_matches(target_url, candidate, building_marker)
        validated_marker = adapter.mark_validated(
            target_url,
            candidate,
            building_marker,
            {"validation": "passed"},
        )
        assert adapter.marker_matches(target_url, candidate, validated_marker)
        adapter.set_allow_connections(target_url, candidate, False)
        adapter.terminate_connections(target_url, candidate)
        adapter.set_allow_connections(target_url, canonical, False)
        adapter.terminate_connections(target_url, canonical)
        adapter.rename_database(target_url, canonical, recovery)
        adapter.rename_database(target_url, candidate, canonical)
        receipt = Receipt.from_payload(
            {
                "version": 1,
                "action": "refresh",
                "completed_at": "2026-08-27T01:02:03+00:00",
                "source_resource_id": policy.source.resource_id,
                "source_database": policy.source.database,
                "target_resource_id": policy.target.resource_id,
                "canonical_database": canonical,
                "recovery_database": recovery,
                "snapshot_at": "2026-08-27T01:00:00+00:00",
                "dump_checksum": "a" * 64,
                "dump_bytes": 1,
                "source_counts": {"posts": 1},
                "candidate_counts": {"posts": 1},
                "translation_counts": {"posts.text_en": 1},
                "classification_counts": {"posts_brands": 1},
                "scrubbed_rows": {"auth_user": 0},
                "latest_timestamps": {"posts.created_at": "2026-08-27T01:00:00+00:00"},
                "terminal_narrative_count": 1,
                "current_narrative_count": 1,
                "rollback_confirmation": (
                    f"ROLLBACK staging/{recovery} -> staging/{canonical}"
                ),
            }
        )
        adapter.write_receipt_comments(
            target_url,
            canonical,
            encode_database_comment(
                marker_prefix=policy.lifecycle.marker_prefix,
                state="active",
                database=canonical,
                receipt=receipt,
            ),
            recovery,
            encode_database_comment(
                marker_prefix=policy.lifecycle.marker_prefix,
                state="recovery",
                database=recovery,
                receipt=receipt,
            ),
        )
        adapter.set_allow_connections(target_url, canonical, True)

        canonical_state = adapter.database_state(target_url, canonical)
        recovery_state = adapter.database_state(target_url, recovery)
        assert canonical_state.allow_connections is True
        assert recovery_state.allow_connections is False
        assert (
            decode_database_comment(
                canonical_state.comment,
                marker_prefix=policy.lifecycle.marker_prefix,
            ).receipt
            == receipt
        )
        assert (
            decode_database_comment(
                recovery_state.comment,
                marker_prefix=policy.lifecycle.marker_prefix,
            ).receipt
            == receipt
        )
        assert {
            state.name for state in adapter.database_states(target_url, "test_")
        } >= {
            canonical,
            recovery,
        }
    finally:
        for name in names:
            if adapter.database_state(target_url, name) is not None:
                adapter.drop_recovery(target_url, name)


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_database_scrub_removes_private_and_transient_state_but_keeps_history() -> None:
    from django.contrib.auth import get_user_model
    from django.contrib.sites.models import Site
    from django.db import connection, transaction

    from core.models import (
        Account,
        BrandTrendNarrative,
        CallState,
        HarvestBacklogWindow,
        Post,
        PostEnrichmentState,
        TrendNarrative,
        TrendNarrativeProviderCall,
        TrendNarrativeRun,
        TrendNarrativeSubject,
        TrendNarrativeVisibleRun,
        TrendNarrativeWorkSlot,
        TwitterListMembership,
        TwitterListSyncState,
    )

    policy = load_policy(POLICY_PATH)
    now = datetime(2026, 8, 27, 1, 0, tzinfo=UTC)
    get_user_model().objects.create_user(username="private", password="test")
    transient = TrendNarrative.objects.create(
        source_cycle_id="transient",
        window_days=1,
        status="checked",
        facts_as_of=now,
    )
    published = TrendNarrative.objects.create(
        source_cycle_id="published",
        window_days=7,
        status="published",
        facts_as_of=now,
        is_current=True,
        primary_brand_key="brand",
        primary_brand_name_en="Brand",
        primary_brand_name_zh_hans="品牌",
        body_en="Published body",
        body_zh_hans="已发布内容",
        output_hash="output-hash",
        call_slot_consumed=True,
        claim_owner="worker",
        claim_fence=1,
        claimed_at=now,
        claim_expires_at=now.replace(hour=2),
        transport_started_at=now,
        transport_completed_at=now,
        generated_at=now,
        published_at=now,
    )
    from core.models import TrendNarrativeSubjectLabel

    with transaction.atomic():
        transient_subject = TrendNarrativeSubject.objects.create(
            trend_narrative=transient,
            position=1,
            support_type="evidence_only",
            entity_type="organization",
            identity_type="unresolved",
            observed_name="Transient subject",
            evidence_ids=["post:transient"],
        )
        TrendNarrativeSubjectLabel.objects.bulk_create(
            [
                TrendNarrativeSubjectLabel(
                    subject=transient_subject,
                    locale_id=locale,
                    label_snapshot=label,
                )
                for locale, label in (("en", "Transient subject"), ("zh-Hans", "临时主体"))
            ]
        )
    with transaction.atomic():
        published_subject = TrendNarrativeSubject.objects.create(
            trend_narrative=published,
            position=1,
            support_type="evidence_only",
            entity_type="organization",
            identity_type="unresolved",
            observed_name="Published subject",
            evidence_ids=["post:published"],
        )
        TrendNarrativeSubjectLabel.objects.bulk_create(
            [
                TrendNarrativeSubjectLabel(
                    subject=published_subject, locale_id=locale, label_snapshot=label
                )
                for locale, label in (("en", "Published subject"), ("zh-Hans", "已发布主体"))
            ]
        )
    account = Account.objects.create(author_id="staging-state-author", handle="state")
    post = Post.objects.create(
        tweet_id="staging-state-post",
        author=account,
        text="state fixture",
        created_at=now,
    )
    PostEnrichmentState.objects.create(
        post=post,
        claim_owner="staging-worker",
        claim_run_id="staging-run",
        claimed_at=now,
        claim_expires_at=now.replace(hour=2),
    )
    CallState.objects.create(
        brand_id="*",
        call_id="A",
        call_kind="account",
        bucket="",
        query_id="A",
        last_completed_at=now,
    )
    HarvestBacklogWindow.objects.create(
        brand_id="*",
        call_id="A",
        call_kind="account",
        bucket="",
        query_id="A",
        original_since=now.replace(hour=0),
        original_until=now.replace(hour=1),
        remaining_since=now.replace(hour=0, minute=30),
        remaining_until=now.replace(hour=1),
        reason_code="page_cap",
    )
    TwitterListMembership.objects.create(
        list_id=123,
        account=account,
        source="acceptance",
        source_run_id="staging-run",
    )
    TwitterListSyncState.objects.create(
        list_id=123,
        snapshot_id="snapshot-a",
        last_complete_at=now,
    )
    per_brand_run = TrendNarrativeRun.objects.create(
        source_cycle_id="staging-run",
        window_days=1,
        facts_as_of=now,
        packet_schema_version=1,
        snapshot={},
        status=TrendNarrativeRun.Status.ACTIVE,
        activated_at=now,
    )
    original_content = BrandTrendNarrative.objects.create(
        run=per_brand_run,
        brand_key_snapshot="fixture-brand",
        status=BrandTrendNarrative.Status.UNAVAILABLE,
        attempted_at=now,
    )
    from core.models import OriginalContentSubjectLabel

    OriginalContentSubjectLabel.objects.bulk_create(
        [
            OriginalContentSubjectLabel(
                content=original_content, locale_id=locale, label_snapshot=label
            )
            for locale, label in (("en", "Fixture"), ("zh-Hans", "测试"))
        ]
    )
    TrendNarrativeProviderCall.objects.create(
        run=per_brand_run,
        stage=TrendNarrativeProviderCall.Stage.RANK,
        request_identity="staging-request",
        request_hash="a" * 64,
        reserved_at=now,
    )
    TrendNarrativeVisibleRun.objects.create(
        window_days=1,
        run=per_brand_run,
        facts_as_of=now,
        activated_at=now,
    )
    TrendNarrativeWorkSlot.objects.create(
        window_days=1,
        active_source_cycle_id="staging-run",
        active_facts_as_of=now,
        active_run=per_brand_run,
    )

    with transaction.atomic(), connection.cursor() as cursor:
        report = scrub_candidate_data(cursor, policy)

    assert report.removed_narratives == 1
    assert not TrendNarrative.objects.filter(pk=transient.pk).exists()
    assert TrendNarrative.objects.filter(pk=published.pk, status="published").exists()
    assert not TrendNarrativeSubject.objects.filter(pk=transient_subject.pk).exists()
    assert TrendNarrativeSubject.objects.filter(pk=published_subject.pk).exists()
    assert not TrendNarrativeSubjectLabel.objects.filter(
        subject=transient_subject
    ).exists()
    assert set(
        TrendNarrativeSubjectLabel.objects.filter(subject=published_subject).values_list(
            "locale_id", "label_snapshot"
        )
    ) == {("en", "Published subject"), ("zh-Hans", "已发布主体")}
    assert get_user_model().objects.count() == 0
    for model in (
        BrandTrendNarrative,
        CallState,
        HarvestBacklogWindow,
        PostEnrichmentState,
        TrendNarrativeProviderCall,
        TrendNarrativeRun,
        TrendNarrativeVisibleRun,
        TrendNarrativeWorkSlot,
        TwitterListMembership,
        TwitterListSyncState,
    ):
        assert model.objects.count() == 0
    site = Site.objects.get(pk=1)
    assert site.domain == policy.scrub.site_domain
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM trend_narrative_versions")
        assert cursor.fetchone()[0] == 1


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_database_scrub_failure_rolls_back_every_destructive_statement() -> None:
    from django.contrib.auth import get_user_model
    from django.db import DatabaseError, connection, transaction

    policy = load_policy(POLICY_PATH)
    get_user_model().objects.create_user(username="must-survive", password="test")
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE FUNCTION staging_refresh_test_reject_site() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'reject site'; END $$"
        )
        cursor.execute(
            "CREATE TRIGGER staging_refresh_test_reject_site "
            "BEFORE UPDATE ON django_site FOR EACH STATEMENT "
            "EXECUTE FUNCTION staging_refresh_test_reject_site()"
        )
    try:
        with (
            pytest.raises(DatabaseError, match="reject site"),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            scrub_candidate_data(cursor, policy)

        assert get_user_model().objects.filter(username="must-survive").exists()
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "DROP TRIGGER IF EXISTS staging_refresh_test_reject_site ON django_site"
            )
            cursor.execute("DROP FUNCTION IF EXISTS staging_refresh_test_reject_site()")


def test_export_and_restore_shadow_releases_prod_snapshot_before_data_and_post_data(
    tmp_path: Path,
) -> None:
    engine, _adapter, runner, events = _engine(tmp_path)

    with engine.target_lock():
        candidate = engine.export_and_restore_shadow()

    assert candidate.name.startswith(engine.policy.lifecycle.shadow_prefix)

    dump_cmds = [
        cmd
        for cmd, _env in runner.commands
        if Path(cmd[0]).name == "pg_dump" and cmd[1:] != ["--version"]
    ]
    assert len(dump_cmds) == 1
    excluded_flags = {
        arg.removeprefix("--exclude-table-data=public.")
        for arg in dump_cmds[0]
        if arg.startswith("--exclude-table-data=public.")
    }
    assert engine.policy.streamed_tables <= excluded_flags
    assert engine.policy.relations.source_excluded_tables <= excluded_flags

    restore_cmds = [
        cmd
        for cmd, _env in runner.commands
        if Path(cmd[0]).name == "pg_restore" and cmd[1:] != ["--version"]
    ]
    assert len(restore_cmds) == 3
    pre_cmd, data_cmd, post_cmd = restore_cmds
    assert "--section=pre-data" in pre_cmd
    assert "--clean" in pre_cmd and "--if-exists" in pre_cmd
    assert "--section=data" in data_cmd
    assert "--clean" not in data_cmd and "--if-exists" not in data_cmd
    assert "--section=post-data" in post_cmd
    assert "--clean" not in post_cmd and "--if-exists" not in post_cmd

    # Production snapshot and source lock MUST close before data/sequences/cleanup/post-data.
    snap_close_idx = events.index("snapshot:close")
    source_unlock_idx = events.index("lock:source:release")
    stream_idx = next(i for i, e in enumerate(events) if e.startswith("windowed:stream:"))
    seq_idx = next(i for i, e in enumerate(events) if e.startswith("windowed:sequences:"))
    cleanup_idx = next(i for i, e in enumerate(events) if e.startswith("windowed:cleanup:"))
    restore_indices = [i for i, e in enumerate(events) if e == "command:pg_restore"]
    # Skip the initial pg_restore --version probe.
    pre_idx, data_idx, post_idx = restore_indices[1:]

    assert pre_idx < stream_idx < snap_close_idx < source_unlock_idx
    assert source_unlock_idx < data_idx < seq_idx < cleanup_idx < post_idx


def test_preflight_uses_estimated_copied_and_dump_bytes(tmp_path: Path) -> None:
    engine, adapter, _runner, _events = _engine(tmp_path)
    engine.disk_usage = lambda _path: SimpleNamespace(free=2_000_000_000)
    adapter.target_bytes = 5_000_000_000
    adapter.census = replace(
        adapter.census,
        database_bytes=60_000_000_000,
        estimated_dump_bytes=500_000_000,
        estimated_copied_bytes=12_000_000_000,
    )

    census = engine.preflight()
    assert census.estimated_copied_bytes == 12_000_000_000

    adapter.census = replace(adapter.census, estimated_copied_bytes=40_000_000_000)
    with pytest.raises(RefreshError, match="^target_capacity_insufficient$"):
        engine.preflight()


def test_candidate_processor_configures_serving_access_when_role_present(
    tmp_path: Path,
) -> None:
    engine, adapter, runner, _events = _engine(tmp_path)
    with engine.target_lock():
        candidate = engine.export_and_restore_shadow()

    processor = CandidateProcessor(
        policy=engine.policy,
        target_url=engine.target_url,
        adapter=adapter,
        runner=runner,
        serving_role="pushinweight_web_serving",
    )
    processor.process(candidate)

    django_cmds = [
        cmd[2:] for cmd, _env in runner.commands if Path(cmd[0]).name.startswith("python")
    ]
    assert [
        "configure_geolocation_serving_access",
        "--role",
        "pushinweight_web_serving",
    ] in django_cmds
    assert django_cmds.index(
        ["normalize_collection_run_jobs", "--purpose=metric"]
    ) < django_cmds.index(
        [
            "configure_geolocation_serving_access",
            "--role",
            "pushinweight_web_serving",
        ]
    )

from datetime import UTC, datetime, timedelta

import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import sleep

import pytest
from django.test import override_settings
from redis import Redis, RedisError

from monitor.prepared_reader_components import ComponentKey, ReaderStore


NOW = datetime(2026, 12, 3, 8, tzinfo=UTC)


def test_component_identity_includes_scope_and_locale():
    first = ComponentKey("home-chart", "en", ("qwen", "llama"))
    assert first == ComponentKey("home-chart", "en", ("llama", "qwen"))
    assert first.redis_key != ComponentKey("home-chart", "ja", ("llama", "qwen")).redis_key
    assert first.identity != ComponentKey("home-chart", "en", ("qwen",)).identity
    assert first.redis_key == ComponentKey("home-chart", "en", ("qwen",)).redis_key
    assert first.redis_key != ComponentKey("home-feed", "en", ("qwen", "llama")).redis_key


def test_bad_and_expired_payload_are_misses():
    key = ComponentKey("home-chart", "en", ("qwen",))
    record = ReaderStore.encode(key, NOW, NOW + timedelta(minutes=10), {"days": []})
    assert ReaderStore.decode(key, record, NOW).data == {"days": []}
    assert ReaderStore.decode(key, record, NOW + timedelta(minutes=10)) is None
    assert ReaderStore.decode(ComponentKey("home-chart", "ja", ("qwen",)), record, NOW) is None
    assert ReaderStore.decode(key, b'{"schema": 1, "data": null}', NOW) is None
    assert ReaderStore.decode(key, b'\x80', NOW) is None


@override_settings(PREPARED_READER_CACHE_URL="")
def test_missing_cache_config_returns_no_store():
    from monitor.prepared_reader_components import reader_store

    assert reader_store() is None


@pytest.fixture
def redis_clients():
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("Requires redis-server for publication fencing")
    with TemporaryDirectory(prefix="pwpr-", dir="/tmp") as directory:
        socket = f"{directory}/redis.sock"
        with subprocess.Popen(
            [executable, "--port", "0", "--unixsocket", socket, "--save", "",
             "--appendonly", "no", "--maxmemory-policy", "noeviction"],
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
        ) as proc:
            with Redis(unix_socket_path=socket) as writer, Redis(unix_socket_path=socket) as reader:
                try:
                    for _ in range(100):
                        try:
                            if writer.ping():
                                break
                        except RedisError:
                            sleep(.01)
                    else:
                        pytest.fail("Isolated redis-server did not start")
                    yield writer, reader
                finally:
                    proc.terminate()


def test_publication_is_shared_fenced_and_expires(redis_clients):
    writer, reader = redis_clients
    store = ReaderStore(writer)
    second = ReaderStore(reader)
    chart = ComponentKey("home-chart", "en", ("qwen",))
    feed = ComponentKey("home-feed", "en", ("qwen",))
    valid = NOW + timedelta(minutes=15)

    original = store.acquire()
    assert original
    assert second.acquire() is None
    assert store.publish(original, chart, NOW, valid, {"n": 1}, published_at=NOW)
    assert second.read_many([chart, feed], NOW)[chart].data == {"n": 1}

    # Simulate expiry of the old writer lease while its feed build is running.
    writer.delete(store._lease_key)
    current = second.acquire()
    assert current and current.generation != original.generation
    store.release(original)
    assert not store.publish(original, feed, NOW, valid, {"late": True}, published_at=NOW)
    assert second.publish(current, feed, NOW, valid, {"n": 2}, published_at=NOW)
    assert second.publish(current, chart, NOW, valid, {"n": 3}, published_at=NOW)
    assert store.read_many([chart, feed], NOW)[feed].data == {"n": 2}
    assert store.read_many([chart, feed], valid) == {}
    assert writer.pttl(chart.redis_key) > 0
    assert writer.ttl(f"{chart.redis_key}:fence") == -1


def test_lost_fence_requires_new_build_admission(redis_clients):
    writer, reader = redis_clients
    store = ReaderStore(writer)
    key = ComponentKey("general-calendar", "en", ("llama",))
    valid = NOW + timedelta(minutes=5)
    original = store.acquire()
    assert store.publish(original, key, NOW, valid, {"n": 1}, published_at=NOW)
    store.release(original)

    pending = store.acquire()
    reader.delete(f"{key.redis_key}:fence")
    assert not store.publish(pending, key, NOW, valid, {"n": 2}, published_at=NOW)
    assert store.read_many([key], NOW)[key].data == {"n": 1}
    store.release(pending)

    current = store.acquire()
    assert store.publish(current, key, NOW, valid, {"n": 3}, published_at=NOW)
    changed = ComponentKey("general-calendar", "en", ("llama", "qwen"))
    assert store.read_many([changed], NOW) == {}
    assert store.read_many([key], NOW)[key].data == {"n": 3}


def test_store_outage_is_a_miss(monkeypatch, redis_clients):
    writer, _ = redis_clients
    store = ReaderStore(writer)

    def read(keys):
        raise RedisError("simulated cache outage")

    monkeypatch.setattr(writer, "mget", read)
    assert store.read_many([ComponentKey("home-feed", "ja", ("qwen",))], NOW) == {}


@override_settings(PREPARED_READER_CACHE_URL="redis://isolated.test")
def test_scheduled_prepare_yields_to_existing_counts_maintenance(monkeypatch):
    from io import StringIO
    from unittest.mock import Mock

    from monitor.management.commands import refresh_home_counts as command_module
    from monitor import prepared_reader_publisher

    elapsed = iter([0, 835])
    monkeypatch.setattr(command_module, "monotonic", lambda: next(elapsed))
    monkeypatch.setattr(command_module.RefreshCommand, "handle", lambda command: command.stdout.write("counts"))
    publish = Mock()
    monkeypatch.setattr(prepared_reader_publisher, "publish_prepared_readers", publish)
    stdout, stderr = StringIO(), StringIO()
    command_module.Command(stdout=stdout, stderr=stderr).handle()
    assert stdout.getvalue() == "counts\n"
    assert stderr.getvalue() == '{"prepared_readers": {"status": "maintenance_budget"}}\n'
    publish.assert_not_called()


def test_failed_build_retains_previous_component_and_publishes_others(monkeypatch, redis_clients):
    from contextlib import nullcontext

    from monitor import prepared_reader_publisher, views

    writer, reader = redis_clients
    store = ReaderStore(writer)
    second = ReaderStore(reader)
    monkeypatch.setattr(prepared_reader_publisher, "reader_store", lambda: store)
    monkeypatch.setattr(prepared_reader_publisher, "READER_LOCALES", ("en",))
    monkeypatch.setattr(prepared_reader_publisher.EachRequestBudget, "query_scope", lambda self: nullcontext())
    monkeypatch.setattr(prepared_reader_publisher.timezone, "now", lambda: NOW)
    chart = ComponentKey("home-chart", "en", ("qwen",))
    feed = ComponentKey("home-feed", "en", ("qwen",))
    cutoff = NOW - timedelta(minutes=5)
    lease = store.acquire()
    assert store.publish(lease, chart, cutoff, NOW + timedelta(minutes=5),
                         {"original": True}, published_at=cutoff)
    store.release(lease)

    def build(kind, locale, now):
        if kind == "home-chart":
            raise ValueError("injected chart build error")
        return feed, {"updated": True}, None

    monkeypatch.setattr(views, "build_prepared_home", build)
    result = prepared_reader_publisher.publish_prepared_readers(home_only=True)
    assert result["status"] == "partial"
    assert result["components"]["home-chart:en"]["status"] == "failed"
    assert result["components"]["home-feed:en"]["status"] == "published"
    records = second.read_many([chart, feed], NOW)
    assert records[chart].cutoff == cutoff and records[chart].data == {"original": True}
    assert records[feed].cutoff == NOW and records[feed].data == {"updated": True}


@override_settings(PREPARED_READER_CACHE_URL="redis://isolated.test")
def test_scheduled_prepare_runs_after_independent_materialization_failure(monkeypatch):
    from io import StringIO
    from unittest.mock import Mock

    from django.core.management.base import CommandError

    from monitor import prepared_reader_publisher
    from monitor.management.commands import refresh_home_counts as command_module

    def failed_counts(command):
        command.stdout.write("counts results")
        raise CommandError("Each materialization failed")

    monkeypatch.setattr(command_module.RefreshCommand, "handle", failed_counts)
    publish = Mock(return_value={"status": "published"})
    monkeypatch.setattr(prepared_reader_publisher, "publish_prepared_readers", publish)
    stdout, stderr = StringIO(), StringIO()
    with pytest.raises(CommandError, match="Each materialization failed"):
        command_module.Command(stdout=stdout, stderr=stderr).handle()
    assert stdout.getvalue() == "counts results\n"
    assert stderr.getvalue() == '{"prepared_readers": {"status": "published"}}\n'
    publish.assert_called_once()


def test_single_slot_pulse_releases_acquire_and_publish(redis_clients):
    writer, reader = redis_clients
    store = ReaderStore(writer)
    lease = store.acquire()
    assert lease is not None
    key = ComponentKey("pulse-releases", "en", ())
    assert f"{key.redis_key}:fence" in lease.fences
    with pytest.raises(ValueError):
        ComponentKey("pulse-releases", "ja", ())
    valid = NOW + timedelta(minutes=15)
    assert store.publish(lease, key, NOW, valid, {"releases": []}, published_at=NOW)
    assert ReaderStore(reader).read_many([key], NOW)[key].data == {"releases": []}
    store.release(lease)


def test_multi_locale_publish_isolates_per_locale_failure(monkeypatch, redis_clients):
    from contextlib import nullcontext

    from monitor import prepared_reader_publisher, views

    writer, reader = redis_clients
    store = ReaderStore(writer)
    second = ReaderStore(reader)
    monkeypatch.setattr(prepared_reader_publisher, "reader_store", lambda: store)
    monkeypatch.setattr(prepared_reader_publisher, "READER_LOCALES", ("en", "zh_cn", "ja"))
    monkeypatch.setattr(prepared_reader_publisher.EachRequestBudget, "query_scope", lambda self: nullcontext())
    monkeypatch.setattr(prepared_reader_publisher.timezone, "now", lambda: NOW)

    def build_multi(kind, locales, cutoff):
        if kind != "home-chart":
            return [(loc, ComponentKey(kind, loc, ("qwen",)), {"ok": loc}, None) for loc in locales]
        return [
            ("en", ComponentKey("home-chart", "en", ("qwen",)), {"ok": "en"}, None),
            # Overflow MAX_BYTES on zh_cn only; en and ja must still publish cleanly.
            ("zh_cn", ComponentKey("home-chart", "zh_cn", ("qwen",)), {"blob": "x" * (600 * 1024)}, None),
            ("ja", ComponentKey("home-chart", "ja", ("qwen",)), {"ok": "ja"}, None),
        ]

    monkeypatch.setattr(views, "build_prepared_home_locales", build_multi)
    result = prepared_reader_publisher.publish_prepared_readers(home_only=True)
    assert result["status"] == "partial"
    assert result["components"]["home-chart:en"]["status"] == "published"
    assert result["components"]["home-chart:zh_cn"]["status"] == "failed"
    assert result["components"]["home-chart:ja"]["status"] == "published"
    recs = second.read_many([ComponentKey("home-chart", "en", ("qwen",)), ComponentKey("home-chart", "ja", ("qwen",))], NOW)
    assert recs[ComponentKey("home-chart", "en", ("qwen",))].data == {"ok": "en"}
    assert recs[ComponentKey("home-chart", "ja", ("qwen",))].data == {"ok": "ja"}


@override_settings(PREPARED_READER_CACHE_URL="redis://isolated.test")
def test_refresh_home_counts_reserves_publication_floor_after_690s(monkeypatch):
    from io import StringIO
    from types import SimpleNamespace
    from unittest.mock import Mock

    from monitor import prepared_reader_publisher
    from monitor.management.commands import refresh_home_counts as command_module
    from monitor.management.commands import refresh_materializations as base_module

    defs = [
        SimpleNamespace(dataset_key="home.brand_time_counts.v1"),
        SimpleNamespace(dataset_key="each.brand_post_facts.v1"),
        SimpleNamespace(dataset_key="home.post_classification_facts.v3"),
    ]
    monkeypatch.setattr(base_module, "registered_definitions", lambda: defs)
    # Call 0: started=0; Call 1 (def 0): 10s (allowed); Call 2 (def 1): 700s (>=690s -> defer);
    # Call 3 (def 2): 700s (defer); Call 4 (_publish_prepared): 700s -> 140s remaining.
    times = iter([0, 10, 700, 700, 700])
    monkeypatch.setattr(command_module, "monotonic", lambda: next(times))
    refreshed = []
    monkeypatch.setattr(
        base_module, "refresh_materialization",
        lambda definition: refreshed.append(definition.dataset_key) or {"status": "refreshed"},
    )
    publish = Mock(return_value={"status": "published"})
    monkeypatch.setattr(prepared_reader_publisher, "publish_prepared_readers", publish)
    stdout, stderr = StringIO(), StringIO()
    command_module.Command(stdout=stdout, stderr=stderr).handle()
    assert refreshed == ["home.brand_time_counts.v1"]
    publish.assert_called_once_with(seconds=140)
    assert '"status": "deferred"' in stdout.getvalue()


def test_prepared_reader_flag_inheritance(monkeypatch):
    import environ

    def resolve(env_map):
        env = environ.Env()
        for key in (
            "PREPARED_READER_HOME_ENABLED",
            "PREPARED_READER_GENERAL_ENABLED",
            "PREPARED_READER_CHATTER_ENABLED",
            "PREPARED_READER_PULSE_ENABLED",
            "PREPARED_READER_EACH_ENABLED",
        ):
            monkeypatch.delenv(key, raising=False)
        for key, value in env_map.items():
            monkeypatch.setenv(key, value)
        home = env.bool("PREPARED_READER_HOME_ENABLED", default=False)
        general = env.bool("PREPARED_READER_GENERAL_ENABLED", default=False)
        return {
            "chatter": env.bool("PREPARED_READER_CHATTER_ENABLED", default=general),
            "pulse": env.bool("PREPARED_READER_PULSE_ENABLED", default=general),
            "each": env.bool("PREPARED_READER_EACH_ENABLED", default=home),
        }

    assert resolve({}) == {"chatter": False, "pulse": False, "each": False}
    assert resolve({"PREPARED_READER_GENERAL_ENABLED": "true", "PREPARED_READER_HOME_ENABLED": "true"}) == {
        "chatter": True, "pulse": True, "each": True,
    }
    assert resolve({
        "PREPARED_READER_GENERAL_ENABLED": "true",
        "PREPARED_READER_CHATTER_ENABLED": "false",
        "PREPARED_READER_HOME_ENABLED": "true",
        "PREPARED_READER_EACH_ENABLED": "false",
    }) == {"chatter": False, "pulse": True, "each": False}

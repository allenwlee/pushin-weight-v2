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

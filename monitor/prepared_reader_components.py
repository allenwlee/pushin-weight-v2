"""Share bounded, rebuildable public component results across web workers."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
import json
import logging
from uuid import uuid4

from django.conf import settings
from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

log = logging.getLogger(__name__)

MAX_AGE = timedelta(minutes=30)
MAX_BYTES = 512 * 1024
LEASE_SECONDS = 150
HOME_KINDS = ("home-chart", "home-feed")
GENERAL_KINDS = ("general-calendar", "general-free", "general-jobs", "general-moving")
CHATTER_KINDS = ("chatter-feed",)
PULSE_KINDS = ("pulse-releases",)
EACH_KINDS = ("each-chart", "each-feed")
KINDS = frozenset((*HOME_KINDS, *GENERAL_KINDS, *CHATTER_KINDS, *PULSE_KINDS, *EACH_KINDS))
LOCALES = ("en", "zh-hans", "ja")
_KIND_LOCALES = {
    **{kind: LOCALES for kind in KINDS},
    "pulse-releases": ("en",),
}
_PREFIX = "pw:prepared-reader:v1"

_ACQUIRE = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    return false
end
redis.call('INCR', KEYS[2])
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
return redis.call('GET', KEYS[2])
"""

_PUBLISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 0
end
local previous = redis.call('GET', KEYS[2]) or ''
local generation = ARGV[3]
if previous ~= ARGV[2] or #previous > #generation
    or (#previous == #generation and previous >= generation) then
    return 0
end
redis.call('MSET', KEYS[2], generation, KEYS[3], ARGV[4])
redis.call('PEXPIRE', KEYS[3], ARGV[5])
return 1
"""

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('DEL', KEYS[1])
end
"""


@dataclass(frozen=True)
class ComponentKey:
    kind: str
    locale: str
    brands: tuple[str, ...]

    def __post_init__(self):
        locale = "zh-hans" if self.locale in ("zh_cn", "zh_hans", "zh-cn", "zh-CN") else self.locale
        if self.kind not in KINDS or locale not in _KIND_LOCALES[self.kind]:
            raise ValueError("Unsupported prepared component")
        object.__setattr__(self, "locale", locale)
        object.__setattr__(self, "brands", tuple(sorted(set(self.brands))))

    @property
    def redis_key(self):
        # A changing public brand scope replaces a slot. The envelope contains
        # the full identity so a reader with different inputs cannot hit it.
        return f"{_PREFIX}:{self.kind}:{self.locale}"

    @property
    def identity(self):
        return [self.kind, self.locale, list(self.brands)]


@dataclass(frozen=True)
class PreparedRecord:
    cutoff: datetime
    valid_until: datetime
    published_at: datetime
    data: dict


@dataclass(frozen=True)
class PublisherLease:
    token: str
    generation: bytes
    fences: dict[str, bytes | None]


def _utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Prepared component timestamps must be aware")
    return value.astimezone(UTC)


class ReaderStore:
    _lease_key = f"{_PREFIX}:lease"
    _sequence_key = f"{_PREFIX}:sequence"

    def __init__(self, redis):
        self.redis = redis

    @staticmethod
    def encode(key, cutoff, valid_until, data, *, published_at=None):
        cutoff = _utc(cutoff)
        published_at = _utc(published_at or cutoff)
        valid_until = min(_utc(valid_until), cutoff + MAX_AGE)
        if not cutoff <= published_at < valid_until or not isinstance(data, dict):
            raise ValueError("Invalid prepared component lifetime or data")
        payload = json.dumps({
            "schema": 1,
            "identity": key.identity,
            "cutoff": cutoff.isoformat(),
            "published_at": published_at.isoformat(),
            "valid_until": valid_until.isoformat(),
            "data": data,
        }, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
        if len(payload) > MAX_BYTES:
            raise ValueError("Prepared component exceeds the size limit")
        return payload

    @staticmethod
    def decode(key, payload, now):
        if not payload or len(payload) > MAX_BYTES:
            return None
        try:
            envelope = json.loads(payload)
            if (envelope["schema"] != 1 or envelope["identity"] != key.identity
                    or not isinstance(envelope["data"], dict)):
                return None
            cutoff, published_at, valid_until = (
                _utc(datetime.fromisoformat(envelope[field]))
                for field in ("cutoff", "published_at", "valid_until")
            )
            if not cutoff <= published_at <= now < valid_until <= cutoff + MAX_AGE:
                return None
            return PreparedRecord(cutoff, valid_until, published_at, envelope["data"])
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            return None

    def read_many(self, keys, now):
        keys = tuple(keys)
        if not keys:
            return {}
        try:
            payloads = self.redis.mget([key.redis_key for key in keys])
        except RedisError as error:
            log.debug("Prepared component cache unavailable (%s)", type(error).__name__)
            return {}
        return {
            key: record
            for key, payload in zip(keys, payloads, strict=True)
            if (record := self.decode(key, payload, now)) is not None
        }

    def acquire(self):
        token = uuid4().hex
        generation = self.redis.eval(
            _ACQUIRE, 2, self._lease_key, self._sequence_key, token, LEASE_SECONDS,
        )
        if generation is None:
            return None
        keys = [
            f"{_PREFIX}:{kind}:{locale}:fence"
            for kind in sorted(KINDS)
            for locale in _KIND_LOCALES[kind]
        ]
        fences = dict(zip(keys, self.redis.mget(keys), strict=True))
        return PublisherLease(token, generation, fences)

    def publish(self, lease, key, cutoff, valid_until, data, *, published_at):
        valid_until = min(valid_until, cutoff + MAX_AGE)
        payload = self.encode(key, cutoff, valid_until, data, published_at=published_at)
        fence_key = f"{key.redis_key}:fence"
        ttl_ms = int((valid_until - published_at).total_seconds() * 1000)
        if ttl_ms < 1:
            return False
        return bool(self.redis.eval(
            _PUBLISH, 3, self._lease_key, fence_key, key.redis_key,
            lease.token, lease.fences[fence_key] or b"", lease.generation, payload, ttl_ms,
        ))

    def release(self, lease):
        self.redis.eval(_RELEASE, 1, self._lease_key, lease.token)


@lru_cache(maxsize=4)
def _configured_store(url):
    return ReaderStore(Redis.from_url(
        url,
        socket_connect_timeout=.15,
        socket_timeout=.15,
        retry=Retry(NoBackoff(), 0),
    ))


def reader_store():
    url = getattr(settings, "PREPARED_READER_CACHE_URL", "")
    return _configured_store(url) if url else None

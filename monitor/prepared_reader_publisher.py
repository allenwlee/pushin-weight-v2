"""Run provider-free component preparation after the native counts maintenance."""

from time import monotonic

from django.utils import timezone
from redis import RedisError

from monitor.each_request_budget import EachRequestBudget
from monitor.prepared_reader_components import (
    CHATTER_KINDS,
    EACH_KINDS,
    GENERAL_KINDS,
    HOME_KINDS,
    MAX_AGE,
    PULSE_KINDS,
    _KIND_LOCALES,
    reader_store,
)

READER_LOCALES = ("en", "zh_cn", "ja")
PUBLISH_SECONDS = 120
COMPONENT_SECONDS = 8


def _locales_for_kind(kind):
    allowed = _KIND_LOCALES[kind]
    return tuple(
        locale for locale in READER_LOCALES
        if ("zh-hans" if locale in ("zh_cn", "zh_hans", "zh-cn", "zh-CN") else locale) in allowed
    )


def _publish_single(store, lease, cutoff, outcome_key, outcomes, started, key, data, earlier_deadline):
    published_at = timezone.now()
    expiry = earlier_deadline or cutoff + MAX_AGE
    published = store.publish(
        lease, key, cutoff, expiry, data, published_at=published_at,
    )
    outcomes[outcome_key] = {
        "status": "published" if published else "superseded",
        "build_ms": round((monotonic() - started) * 1000),
        "publication_lag_s": (published_at - cutoff).total_seconds(),
    }


def publish_prepared_readers(*, home_only=False, seconds=PUBLISH_SECONDS):
    store = reader_store()
    if store is None:
        return {"status": "disabled"}
    try:
        lease = store.acquire()
    except RedisError as error:
        return {"status": "unavailable", "error": type(error).__name__}
    if lease is None:
        return {"status": "busy"}

    try:
        from monitor import views as home_views

        builders = [(HOME_KINDS, home_views.build_prepared_home, getattr(home_views, "build_prepared_home_locales", None))]
        if not home_only:
            from monitor import general_readers
            from monitor.editorial import readers as editorial_readers

            builders.append((
                GENERAL_KINDS,
                general_readers.build_prepared_general,
                getattr(general_readers, "build_prepared_general_locales", None),
            ))
            builders.append((
                CHATTER_KINDS,
                editorial_readers.build_prepared_chatter,
                None,
            ))
            builders.append((
                EACH_KINDS,
                home_views.build_prepared_each,
                home_views.build_prepared_each_locales,
            ))
            from core import pulse_readers

            builders.append((
                PULSE_KINDS,
                pulse_readers.build_prepared_pulse_releases,
                None,
            ))
        cutoff = timezone.now()
        deadline = monotonic() + min(seconds, PUBLISH_SECONDS)
        outcomes = {}
        for kinds, build, build_multi in builders:
            for kind in kinds:
                locales = _locales_for_kind(kind)
                if build_multi is not None and len(locales) > 1:
                    remaining = deadline - monotonic()
                    if remaining < 1:
                        for locale in locales:
                            outcomes[f"{kind}:{locale}"] = {"status": "budget"}
                        continue
                    started = monotonic()
                    try:
                        with EachRequestBudget(seconds=min(remaining, COMPONENT_SECONDS * len(locales))) as budget:
                            with budget.query_scope():
                                entries = build_multi(kind, locales, cutoff)
                            budget.remaining_ms()
                    except Exception as error:
                        for locale in locales:
                            outcomes[f"{kind}:{locale}"] = {
                                "status": "failed",
                                "error": type(error).__name__,
                                "build_ms": round((monotonic() - started) * 1000),
                            }
                        continue
                    for locale, key, data, earlier_deadline in entries:
                        outcome_key = f"{kind}:{locale}"
                        try:
                            _publish_single(
                                store, lease, cutoff, outcome_key, outcomes,
                                started, key, data, earlier_deadline,
                            )
                        except Exception as error:
                            outcomes[outcome_key] = {
                                "status": "failed",
                                "error": type(error).__name__,
                                "build_ms": round((monotonic() - started) * 1000),
                            }
                    continue
                for locale in locales:
                    outcome_key = f"{kind}:{locale}"
                    remaining = deadline - monotonic()
                    if remaining < 1:
                        outcomes[outcome_key] = {"status": "budget"}
                        continue
                    started = monotonic()
                    try:
                        with EachRequestBudget(seconds=min(remaining, COMPONENT_SECONDS)) as budget:
                            with budget.query_scope():
                                built = build(kind, locale, cutoff)
                            budget.remaining_ms()
                        if built is None:
                            outcomes[outcome_key] = {
                                "status": "skipped",
                                "build_ms": round((monotonic() - started) * 1000),
                            }
                            continue
                        key, data, earlier_deadline = built
                        _publish_single(
                            store, lease, cutoff, outcome_key, outcomes,
                            started, key, data, earlier_deadline,
                        )
                    except Exception as error:
                        # A failed component retains its prior complete publication.
                        outcomes[outcome_key] = {
                            "status": "failed", "error": type(error).__name__,
                            "build_ms": round((monotonic() - started) * 1000),
                        }
        return {
            "status": "published" if all(o["status"] in ("published", "skipped") for o in outcomes.values()) else "partial",
            "cutoff": cutoff.isoformat(),
            "components": outcomes,
        }
    finally:
        try:
            store.release(lease)
        except RedisError:
            # A release failure is bounded by the lease's own expiry.
            pass

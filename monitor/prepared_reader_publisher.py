"""Run provider-free component preparation after the native counts maintenance."""

from time import monotonic

from django.utils import timezone
from redis import RedisError

from monitor.each_request_budget import EachRequestBudget
from monitor.prepared_reader_components import MAX_AGE, reader_store

HOME_KINDS = ("home-chart", "home-feed")
GENERAL_KINDS = ("general-calendar", "general-free", "general-jobs", "general-moving")
READER_LOCALES = ("en", "zh_cn", "ja")
PUBLISH_SECONDS = 90
COMPONENT_SECONDS = 8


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
        from monitor.views import build_prepared_home

        builders = [(HOME_KINDS, build_prepared_home)]
        if not home_only:
            from monitor.general_readers import build_prepared_general

            builders.append((GENERAL_KINDS, build_prepared_general))
        cutoff = timezone.now()
        deadline = monotonic() + min(seconds, PUBLISH_SECONDS)
        outcomes = {}
        for kinds, build in builders:
            for kind in kinds:
                for locale in READER_LOCALES:
                    outcome_key = f"{kind}:{locale}"
                    remaining = deadline - monotonic()
                    if remaining < 1:
                        outcomes[outcome_key] = {"status": "budget"}
                        continue
                    started = monotonic()
                    try:
                        with EachRequestBudget(seconds=min(remaining, COMPONENT_SECONDS)) as budget:
                            with budget.query_scope():
                                key, data, earlier_deadline = build(kind, locale, cutoff)
                            budget.remaining_ms()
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
                    except Exception as error:
                        # A failed component retains its prior complete publication.
                        outcomes[outcome_key] = {
                            "status": "failed", "error": type(error).__name__,
                            "build_ms": round((monotonic() - started) * 1000),
                        }
        return {
            "status": "published" if all(o["status"] == "published" for o in outcomes.values()) else "partial",
            "cutoff": cutoff.isoformat(),
            "components": outcomes,
        }
    finally:
        try:
            store.release(lease)
        except RedisError:
            # A release failure is bounded by the lease's own expiry.
            pass

"""Durable enrichment ownership, due times and actual-attempt accounting.

The collection cycle and continuous worker share these rules. Waiting in this
queue never consumes an attempt or makes a post expire.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.contrib.postgres.fields import ArrayField
from django.db import transaction
from django.db.models import CharField, Exists, F, Func, OuterRef, Q
from django.utils import timezone

from core.models import (
    OriginalContentCall,
    PostBrand,
    PostEnrichmentState,
    TargetedExtractionState,
)

STAGES = ("translation", "classification")
HISTORICAL_SCRIPT_DEMAND = "requested_historical_script_detection"


def targeted_release_due_q(now):
    return Q(status="pending", updated_at__lte=now - timedelta(minutes=1)) | Q(
        status="failed", updated_at__lte=now - timedelta(minutes=5)
    )


def _outstanding_historical_translations(states) -> set[str]:
    """Find paid historical translations that have not finished importing."""
    calls = OriginalContentCall.objects.filter(
        provider_batch__isnull=False, stage="translation", import_state="pending",
        state__in=("reserved", "sent", "ambiguous", "completed"),
    )
    historical = {str(s.pk): s for s in states if s.source_collection_job_id}
    if not historical:
        return set()
    calls = calls.filter(member_post_ids__overlap=list(historical))
    return {post_id for status, members in calls.values_list("state", "member_post_ids")
            for post_id in members if post_id in historical and
            (status != "completed" or historical[post_id].translation_error_code != HISTORICAL_SCRIPT_DEMAND)}


def request_post_translation(post_id: str) -> PostEnrichmentState:
    """Coalesce an explicit request into the existing shared post queue."""
    from core.models import Post
    from monitor.post_artifacts import literal_translation_artifact_complete

    with transaction.atomic():
        PostEnrichmentState.objects.get_or_create(post_id=post_id)
        state = PostEnrichmentState.objects.select_for_update().get(pk=post_id)
        # Publishers lock the state before the post; keep the same ordering.
        post = Post.objects.select_for_update().get(pk=post_id)
        if literal_translation_artifact_complete(post):
            return state
        first_request = not state.translation_requested
        state.translation_requested = True
        if first_request or state.translation_status != PostEnrichmentState.Status.PENDING:
            state.translation_status = PostEnrichmentState.Status.PENDING
            state.translation_next_attempt_at = None
            state.translation_attempts = 0
            state.translation_first_attempt_at = None
            state.translation_last_attempt_at = None
            state.translation_error_code = ""
        state.save(update_fields=[
            "translation_requested", "translation_status", "translation_next_attempt_at",
            "translation_attempts", "translation_first_attempt_at", "translation_last_attempt_at",
            "translation_error_code", "updated_at",
        ])
        return state


def stage_due_q(stage: str, now: datetime) -> Q:
    if stage not in STAGES:
        raise ValueError(f"unknown enrichment stage: {stage}")
    requested = Q(translation_requested=True) if stage == "translation" else Q()
    return requested & Q(**{f"{stage}_status": "pending"}) & (
        Q(**{f"{stage}_next_attempt_at__isnull": True})
        | Q(**{f"{stage}_next_attempt_at__lte": now})
    )


def scheduled_due_q(now: datetime) -> Q:
    """Runnable scheduled work, including discovery-sentinel PostBrand rows."""
    has_classification_target = Exists(PostBrand.objects.filter(post_id=OuterRef("post_id")))
    return stage_due_q("translation", now) | (
        stage_due_q("classification", now) & Q(has_classification_target)
    )


def classification_batch_wait_until(
    tweets: list[dict[str, Any]], states: list[PostEnrichmentState], now: datetime,
) -> datetime | None:
    """Give an otherwise idle worker a bounded window to combine a small batch."""
    from x_monitor.attribution import MAX_FIXED_DECISION_SLOTS

    if not 1 <= len(tweets) <= 5:
        return None
    if sum(len(tweet["brand_ids"]) for tweet in tweets) >= MAX_FIXED_DECISION_SLOTS:
        return None
    ids = {tweet["tweet_id"] for tweet in tweets}
    oldest_ready = min(
        state.classification_next_attempt_at or state.created_at for state in states if state.pk in ids
    )
    due = oldest_ready + timedelta(seconds=60)
    return due if now < due else None


def stage_is_due(state: PostEnrichmentState, stage: str, now: datetime) -> bool:
    if stage == "translation" and not state.translation_requested:
        return False
    retry_at = getattr(state, f"{stage}_next_attempt_at")
    return getattr(state, f"{stage}_status") == "pending" and (
        (state.source_collection_job_id is not None and stage == "classification")
        or retry_at is None
        or retry_at <= now
    )


@dataclass(frozen=True)
class EnrichmentClaimBatch:
    current_cycle_states: tuple[PostEnrichmentState, ...] = ()
    carryover_states: tuple[PostEnrichmentState, ...] = ()
    quarantined: int = 0

    @property
    def states(self) -> tuple[PostEnrichmentState, ...]:
        return self.current_cycle_states + self.carryover_states

    @property
    def current_cycle_post_ids(self) -> tuple[str, ...]:
        return tuple(str(state.pk) for state in self.current_cycle_states)

    @property
    def carryover_post_ids(self) -> tuple[str, ...]:
        return tuple(str(state.pk) for state in self.carryover_states)


def _hydrate_posts(states: list[PostEnrichmentState]) -> None:
    """Attach Post rows via one bounded PK lookup instead of joining across the queue."""
    if not states:
        return
    from core.models import Post

    missing = [state for state in states if "post" not in state._state.fields_cache]
    if not missing:
        return
    posts = Post.objects.in_bulk([state.post_id for state in missing])
    for state in missing:
        post = posts.get(state.post_id)
        if post is not None:
            state.post = post


def _sort_newest(states: list[PostEnrichmentState]) -> list[PostEnrichmentState]:
    """Match ORDER BY post.created_at DESC NULLS LAST, post_id DESC."""
    by_id = sorted(states, key=lambda s: s.post_id, reverse=True)
    with_ts = sorted(
        (s for s in by_id if s.post.created_at is not None),
        key=lambda s: s.post.created_at,
        reverse=True,
    )
    without_ts = [s for s in by_id if s.post.created_at is None]
    return with_ts + without_ts


def _interleave_unique(primary: list[Any], secondary: list[Any], limit: int) -> list[Any]:
    """Alternate two ordered lists (e.g. newest and oldest) without duplicates."""
    out: list[Any] = []
    seen: set[Any] = set()
    i = j = 0
    while len(out) < limit and (i < len(primary) or j < len(secondary)):
        while i < len(primary):
            item = primary[i]
            i += 1
            key = item.pk if hasattr(item, "pk") else item
            if key not in seen:
                seen.add(key)
                out.append(item)
                break
        if len(out) >= limit:
            break
        while j < len(secondary):
            item = secondary[j]
            j += 1
            key = item.pk if hasattr(item, "pk") else item
            if key not in seen:
                seen.add(key)
                out.append(item)
                break
    return out


def _select_other_candidates(
    *,
    cls_retry_qs,
    trans_other_qs,
    release_newest_qs,
    release_oldest_qs,
    limit: int,
    newest_first: bool,
    balanced_release: bool,
    exclude_ids: set[str],
    now: datetime | None = None,
) -> list[PostEnrichmentState]:
    """Merge non-first-attempt due lanes using separate index-backed queries."""
    if limit <= 0:
        return []
    now = now or timezone.now()
    order_fields = (
        (F("post__created_at").desc(nulls_last=True), "-post_id")
        if newest_first
        else ("created_at", "post_id")
    )

    def _fetch(qs, cap: int) -> list[PostEnrichmentState]:
        if qs is None or cap <= 0:
            return []
        if exclude_ids:
            qs = qs.exclude(pk__in=exclude_ids)
        if newest_first:
            qs = qs.select_related("post")
        return list(qs.order_by(*order_fields)[:cap])

    cls_rows = _fetch(cls_retry_qs, limit)
    trans_rows = _fetch(trans_other_qs, limit)

    if balanced_release and (release_newest_qs is not None or release_oldest_qs is not None):
        rel_new = (
            list(
                release_newest_qs.select_related("post")
                .exclude(pk__in=exclude_ids)
                .order_by("-post__created_at", "-post_id")[:limit]
            )
            if release_newest_qs is not None
            else []
        )
        # Prioritize live (<=48h) posts ahead of historical backfill; cap backfill share
        # at 20% of slots when live release retries are present (U1).
        live_cutoff = now - timedelta(hours=48)
        live_rel = [
            s
            for s in rel_new
            if getattr(getattr(s, "post", None), "created_at", None) is not None
            and s.post.created_at >= live_cutoff
        ]
        if live_rel:
            backfill_cap = max(1, limit // 5)
            live_take = live_rel[:limit]
            rem = limit - len(live_take)
            if rem > 0 and release_oldest_qs is not None:
                seen_pks = {str(s.pk) for s in live_take}
                old_take = [
                    s
                    for s in release_oldest_qs.select_related("post")
                    .exclude(pk__in=exclude_ids)
                    .order_by("post__created_at", "post_id")[: min(rem, backfill_cap) + len(seen_pks)]
                    if str(s.pk) not in seen_pks
                ][: min(rem, backfill_cap)]
                rel_rows = live_take + old_take
            else:
                rel_rows = live_take
        else:
            rel_old = (
                list(
                    release_oldest_qs.select_related("post")
                    .exclude(pk__in=exclude_ids)
                    .order_by("post__created_at", "post_id")[:limit]
                )
                if release_oldest_qs is not None
                else []
            )
            rel_rows = _interleave_unique(rel_new, rel_old, limit)
    elif newest_first:
        rel_rows = _fetch(release_newest_qs, limit)
    else:
        rel_rows = _fetch(release_oldest_qs, limit)

    non_release_by_pk: dict[str, PostEnrichmentState] = {}
    for state in cls_rows + trans_rows:
        non_release_by_pk.setdefault(str(state.pk), state)
    non_release = (
        _sort_newest(list(non_release_by_pk.values()))
        if newest_first
        else sorted(non_release_by_pk.values(), key=lambda s: (s.created_at, s.post_id))
    )

    if balanced_release and rel_rows and non_release and limit >= 2:
        # Keep both classification retries and targeted release retries draining
        # in carryover instead of letting one backlog starve the other.
        rel_share = min(len(rel_rows), limit // 2)
        non_rel_share = min(len(non_release), limit - rel_share)
        selected = non_release[:non_rel_share] + rel_rows[:rel_share]
        if len(selected) < limit:
            seen = {str(s.pk) for s in selected}
            for state in non_release[non_rel_share:] + rel_rows[rel_share:]:
                if len(selected) >= limit:
                    break
                if str(state.pk) not in seen:
                    seen.add(str(state.pk))
                    selected.append(state)
        return selected[:limit]

    merged_by_pk: dict[str, PostEnrichmentState] = {}
    for state in non_release + rel_rows:
        merged_by_pk.setdefault(str(state.pk), state)
    if balanced_release and rel_rows and not non_release:
        return rel_rows[:limit]
    merged = (
        _sort_newest(list(merged_by_pk.values()))
        if newest_first
        else sorted(merged_by_pk.values(), key=lambda s: (s.created_at, s.post_id))
    )
    return merged[:limit]


def _first_attempt_share_decomposed(
    *,
    cls_first_qs,
    cls_retry_qs,
    trans_qs,
    trans_other_qs,
    release_newest_qs,
    release_oldest_qs,
    limit: int,
    now: datetime,
    newest_first: bool = False,
    balanced_release: bool = False,
    exclude_ids: set[str] | None = None,
) -> list[PostEnrichmentState]:
    """Reserve most slots for first classifications without OR/exclude full scans."""
    if limit <= 0:
        return []
    excluded = set(exclude_ids or ())
    order_fields = (
        (F("post__created_at").desc(nulls_last=True), "-post_id")
        if newest_first
        else ("created_at", "post_id")
    )
    other_limit = max(1, limit // 5) if limit > 1 else 0
    first_limit = limit - other_limit

    first_base = cls_first_qs.exclude(pk__in=excluded) if excluded else cls_first_qs
    if newest_first:
        first_base = first_base.select_related("post")
    first = list(first_base.order_by(*order_fields)[:first_limit])
    excluded.update(str(s.pk) for s in first)

    other = _select_other_candidates(
        cls_retry_qs=cls_retry_qs,
        trans_other_qs=trans_other_qs,
        release_newest_qs=release_newest_qs,
        release_oldest_qs=release_oldest_qs,
        limit=other_limit,
        newest_first=newest_first,
        balanced_release=balanced_release,
        exclude_ids=excluded,
        now=now,
    )
    excluded.update(str(s.pk) for s in other)

    if (
        trans_qs is not None
        and other_limit >= 2
        and (len(first) == first_limit or len(other) == other_limit)
        and not any(stage_is_due(state, "translation", now) for state in first + other)
    ):
        req_qs = trans_qs.exclude(pk__in=excluded) if excluded else trans_qs
        if newest_first:
            req_qs = req_qs.select_related("post")
        requested = req_qs.order_by(*order_fields).first()
        if requested is not None:
            is_first_due = (
                requested.classification_attempts == 0
                and requested.source_collection_job_id is None
                and stage_is_due(requested, "classification", now)
                and PostBrand.objects.filter(post_id=requested.post_id).exists()
            )
            lane = first if is_first_due else other
            if lane:
                excluded.discard(str(lane[-1].pk))
                lane[-1] = requested
                excluded.add(str(requested.pk))

    selected = first + other
    remaining = limit - len(selected)
    if remaining > 0:
        extra_first_base = cls_first_qs.exclude(pk__in=excluded) if excluded else cls_first_qs
        if newest_first:
            extra_first_base = extra_first_base.select_related("post")
        extra_first = list(extra_first_base.order_by(*order_fields)[:remaining])
        excluded.update(str(s.pk) for s in extra_first)
        extra_other = _select_other_candidates(
            cls_retry_qs=cls_retry_qs,
            trans_other_qs=trans_other_qs,
            release_newest_qs=release_newest_qs,
            release_oldest_qs=release_oldest_qs,
            limit=remaining,
            newest_first=newest_first,
            balanced_release=balanced_release,
            exclude_ids=excluded,
            now=now,
        )
        if balanced_release and not extra_first:
            extra = extra_other[:remaining]
        else:
            extra_by_pk = {str(s.pk): s for s in extra_first + extra_other}
            extra = (
                _sort_newest(list(extra_by_pk.values()))
                if newest_first
                else sorted(extra_by_pk.values(), key=lambda s: (s.created_at, s.post_id))
            )[:remaining]
        selected.extend(extra)
    return selected


def claim_enrichment_states(
    *,
    cfg: Any,
    run_id: str,
    now: datetime | None = None,
    prefer_created_before: datetime | None = None,
    post_ids: set[str] | None = None,
    defer_translation_attempts: bool = False,
    source_collection_job_id: Any | None = None,
    fair_queue: bool = False,
    include_targeted_release: bool = False,
) -> EnrichmentClaimBatch:
    if post_ids is not None and not post_ids:
        return EnrichmentClaimBatch()
    now = now or timezone.now()
    base_available = Q(claim_expires_at__isnull=True) | Q(claim_expires_at__lte=now)
    if post_ids is not None:
        base_available &= Q(post_id__in=post_ids)
    quarantined = 0
    with transaction.atomic():
        if source_collection_job_id is not None:
            # Historical jobs own request/replay timing in their collection budget.
            # Reusing a saved paid reply must not wait for the scheduled retry lane.
            due = (
                Q(translation_requested=True, translation_status="pending")
                | Q(classification_status="pending")
            )
            eligible = (
                PostEnrichmentState.objects.select_for_update(skip_locked=True, of=("self",))
                .select_related("post")
                .filter(base_available, source_collection_job_id=source_collection_job_id)
                .filter(due)
                .order_by("post_id")
            )
            current = []
            carryover = list(
                eligible[: min(cfg.claim_per_cycle, cfg.carryover_claim_per_cycle)]
            )
        else:
            # Check requested translations once so the common 0-row case skips
            # every translation scan and avoids scanning 400k+ unrequested rows.
            has_requested_translation = PostEnrichmentState.objects.filter(
                base_available,
                translation_requested=True,
                translation_status="pending",
            ).exists()
            trans_available = base_available
            if has_requested_translation and PostEnrichmentState.objects.filter(
                base_available,
                translation_requested=True,
                translation_status="pending",
                source_collection_job_id__isnull=False,
            ).exists():
                outstanding = OriginalContentCall.objects.filter(
                    provider_batch__isnull=False, stage="translation", import_state="pending",
                    state__in=("reserved", "sent", "ambiguous", "completed"),
                    member_post_ids__contains=Func(
                        OuterRef("post_id"), template="ARRAY[%(expressions)s]",
                        output_field=ArrayField(CharField(max_length=128)),
                    ),
                )
                blocked = Exists(outstanding.exclude(state="completed")) | (
                    ~Q(translation_error_code=HISTORICAL_SCRIPT_DEMAND) & Q(Exists(outstanding))
                )
                trans_available = base_available & ~(Q(source_collection_job_id__isnull=False) & blocked)

            # A crashed final attempt still terminates on the next claim. Split
            # classification and translation queries so Postgres uses idx_pes_classify_due
            # without scanning unrequested pending translations.
            exhausted_by_pk: dict[str, PostEnrichmentState] = {}
            for state in (
                PostEnrichmentState.objects.select_for_update(skip_locked=True)
                .filter(
                    base_available,
                    source_collection_job_id__isnull=True,
                    classification_status="pending",
                    classification_attempts__gte=cfg.max_attempts,
                )
                .order_by("post_id")
            ):
                exhausted_by_pk[str(state.pk)] = state
            if has_requested_translation:
                for state in (
                    PostEnrichmentState.objects.select_for_update(skip_locked=True)
                    .filter(
                        trans_available,
                        translation_status="pending",
                        translation_requested=True,
                        translation_attempts__gte=cfg.max_attempts,
                    )
                    .order_by("post_id")
                ):
                    exhausted_by_pk[str(state.pk)] = state
            exhausted = [exhausted_by_pk[pk] for pk in sorted(exhausted_by_pk)]
            blocked_hist = _outstanding_historical_translations(exhausted)
            for state in exhausted:
                if str(state.pk) in blocked_hist and state.source_collection_job_id:
                    continue
                for stage in STAGES:
                    if (
                        getattr(state, f"{stage}_status") == "pending"
                        and getattr(state, f"{stage}_attempts") >= cfg.max_attempts
                        and (stage != "translation" or state.translation_requested)
                        and (stage != "classification" or state.source_collection_job_id is None)
                    ):
                        setattr(state, f"{stage}_status", "failed")
                        setattr(state, f"{stage}_next_attempt_at", None)
                        if not getattr(state, f"{stage}_error_code"):
                            setattr(state, f"{stage}_error_code", "attempts_exhausted")
                if all(getattr(state, f"{s}_status") != "pending" for s in STAGES):
                    quarantined += 1
                state.save()

            has_brand = Exists(PostBrand.objects.filter(post_id=OuterRef("post_id")))
            cls_due = stage_due_q("classification", now)
            base_locked = PostEnrichmentState.objects.select_for_update(
                skip_locked=True, of=("self",)
            )
            cls_first_qs = base_locked.filter(
                base_available,
                source_collection_job_id__isnull=True,
                classification_attempts=0,
            ).filter(cls_due, has_brand)
            cls_retry_qs = base_locked.filter(
                base_available,
                source_collection_job_id__isnull=True,
                classification_attempts__gt=0,
            ).filter(cls_due, has_brand)

            trans_qs = None
            trans_other_qs = None
            if has_requested_translation:
                trans_qs = base_locked.filter(trans_available).filter(
                    stage_due_q("translation", now)
                )
                first_due_q = (
                    Q(classification_attempts=0, source_collection_job_id__isnull=True)
                    & cls_due
                    & Q(has_brand)
                )
                trans_other_qs = trans_qs.exclude(first_due_q)

            release_newest_qs = None
            release_oldest_qs = None
            if include_targeted_release:
                # Start from TargetedExtractionState (idx_target_extract_due) instead
                # of scanning 1M+ succeeded PostEnrichmentState rows with EXISTS().
                tes_qs = TargetedExtractionState.objects.filter(
                    role="model_release_extraction",
                    prompt_version="model-release-extraction-v2",
                    attempts__lt=cfg.max_attempts,
                ).filter(targeted_release_due_q(now))
                if post_ids is not None:
                    tes_qs = tes_qs.filter(post_id__in=post_ids)
                pool_size = max(cfg.batch_size * 2, 200)
                # Sort newest_release_ids by actual Post.created_at (not TargetedExtractionState.created_at)
                # so newly back-enqueued historical posts can never jump ahead of live launches (U1).
                newest_release_ids = list(
                    tes_qs.order_by("-post__created_at", "-post_id").values_list("post_id", flat=True)[
                        :pool_size
                    ]
                )
                if len(newest_release_ids) < pool_size:
                    oldest_release_ids = list(reversed(newest_release_ids))
                else:
                    oldest_release_ids = list(
                        tes_qs.order_by("post__created_at", "post_id").values_list("post_id", flat=True)[
                            :pool_size
                        ]
                    )
                if newest_release_ids:
                    release_newest_qs = base_locked.filter(
                        base_available,
                        post_id__in=newest_release_ids,
                        classification_status="succeeded",
                        source_collection_job_id__isnull=True,
                    )
                if oldest_release_ids:
                    release_oldest_qs = base_locked.filter(
                        base_available,
                        post_id__in=oldest_release_ids,
                        classification_status="succeeded",
                        source_collection_job_id__isnull=True,
                    )

            def _slice_time(qs, *, gte=None, lt=None):
                if qs is None:
                    return None
                if gte is not None:
                    qs = qs.filter(created_at__gte=gte)
                if lt is not None:
                    qs = qs.filter(created_at__lt=lt)
                return qs

            current, carryover = [], []
            if fair_queue:
                cutoff = now - timedelta(minutes=cfg.fresh_minutes)
                newest_count = (cfg.fresh_batch_size + 1) // 2
                newest = _first_attempt_share_decomposed(
                    cls_first_qs=_slice_time(cls_first_qs, gte=cutoff),
                    cls_retry_qs=_slice_time(cls_retry_qs, gte=cutoff),
                    trans_qs=_slice_time(trans_qs, gte=cutoff),
                    trans_other_qs=_slice_time(trans_other_qs, gte=cutoff),
                    release_newest_qs=_slice_time(release_newest_qs, gte=cutoff),
                    release_oldest_qs=_slice_time(release_oldest_qs, gte=cutoff),
                    limit=newest_count,
                    now=now,
                    newest_first=True,
                )
                selected_ids = {str(state.pk) for state in newest}
                oldest = _first_attempt_share_decomposed(
                    cls_first_qs=_slice_time(cls_first_qs, gte=cutoff),
                    cls_retry_qs=_slice_time(cls_retry_qs, gte=cutoff),
                    trans_qs=_slice_time(trans_qs, gte=cutoff),
                    trans_other_qs=_slice_time(trans_other_qs, gte=cutoff),
                    release_newest_qs=_slice_time(release_newest_qs, gte=cutoff),
                    release_oldest_qs=_slice_time(release_oldest_qs, gte=cutoff),
                    limit=cfg.fresh_batch_size - len(newest),
                    now=now,
                    exclude_ids=selected_ids,
                )
                current = newest + oldest
                selected_ids.update(str(state.pk) for state in oldest)
                carryover = _first_attempt_share_decomposed(
                    cls_first_qs=_slice_time(cls_first_qs, lt=cutoff),
                    cls_retry_qs=_slice_time(cls_retry_qs, lt=cutoff),
                    trans_qs=_slice_time(trans_qs, lt=cutoff),
                    trans_other_qs=_slice_time(trans_other_qs, lt=cutoff),
                    release_newest_qs=_slice_time(release_newest_qs, lt=cutoff),
                    release_oldest_qs=_slice_time(release_oldest_qs, lt=cutoff),
                    limit=cfg.batch_size - cfg.fresh_batch_size,
                    now=now,
                    balanced_release=include_targeted_release,
                    exclude_ids=selected_ids,
                )
                selected_ids.update(str(state.pk) for state in carryover)
                remainder = cfg.batch_size - len(current) - len(carryover)
                if remainder > 0:
                    extra = _first_attempt_share_decomposed(
                        cls_first_qs=cls_first_qs,
                        cls_retry_qs=cls_retry_qs,
                        trans_qs=trans_qs,
                        trans_other_qs=trans_other_qs,
                        release_newest_qs=release_newest_qs,
                        release_oldest_qs=release_oldest_qs,
                        limit=remainder,
                        now=now,
                        balanced_release=include_targeted_release,
                        exclude_ids=selected_ids,
                    )
                    for state in extra:
                        (current if state.created_at >= cutoff else carryover).append(state)
            else:
                def _select_fifo(limit: int, *, gte=None, lt=None, exclude: set[str] | None = None):
                    if limit <= 0:
                        return []
                    excl = exclude or set()
                    cls_f = _slice_time(cls_first_qs, gte=gte, lt=lt)
                    if excl:
                        cls_f = cls_f.exclude(pk__in=excl)
                    first_rows = list(cls_f.order_by("created_at", "post_id")[:limit])
                    other_rows = _select_other_candidates(
                        cls_retry_qs=_slice_time(cls_retry_qs, gte=gte, lt=lt),
                        trans_other_qs=_slice_time(trans_other_qs, gte=gte, lt=lt),
                        release_newest_qs=_slice_time(release_newest_qs, gte=gte, lt=lt),
                        release_oldest_qs=_slice_time(release_oldest_qs, gte=gte, lt=lt),
                        limit=limit,
                        newest_first=False,
                        balanced_release=False,
                        exclude_ids=excl,
                        now=now,
                    )
                    merged = {str(s.pk): s for s in first_rows + other_rows}
                    return sorted(merged.values(), key=lambda s: (s.created_at, s.post_id))[:limit]

                if prefer_created_before is None:
                    carryover = _select_fifo(
                        min(cfg.claim_per_cycle, cfg.carryover_claim_per_cycle)
                    )
                else:
                    # Retain collection's current/carryover reporting contract. Only
                    # the independent worker uses the fresh/backlog allocation.
                    carryover = _select_fifo(
                        cfg.carryover_claim_per_cycle,
                        lt=prefer_created_before,
                    )
                    current = _select_fifo(
                        min(
                            cfg.current_cycle_claim_per_cycle,
                            cfg.claim_per_cycle - len(carryover),
                        ),
                        gte=prefer_created_before,
                        exclude={str(s.pk) for s in carryover},
                    )
            # Recheck after locking the selected state rows. A reservation that
            # committed after the initial query must win before we issue a claim.
            blocked_hist = _outstanding_historical_translations(current + carryover)
            if blocked_hist:
                current = [
                    s for s in current if not (s.source_collection_job_id and str(s.pk) in blocked_hist)
                ]
                carryover = [
                    s for s in carryover if not (s.source_collection_job_id and str(s.pk) in blocked_hist)
                ]
            _hydrate_posts(current + carryover)

        for state in current + carryover:
            state.claim_owner = f"enrichment:{run_id}"[:128]
            state.claim_run_id = str(run_id)[:128]
            state.claimed_at = now
            state.claim_expires_at = now + timedelta(seconds=cfg.claim_ttl_seconds)
            state.save(
                update_fields=[
                    "claim_owner",
                    "claim_run_id",
                    "claimed_at",
                    "claim_expires_at",
                    "updated_at",
                ]
            )
    return EnrichmentClaimBatch(tuple(current), tuple(carryover), quarantined)


def release_enrichment_claim(post_id: str, *, run_id: str) -> bool:
    return bool(
        PostEnrichmentState.objects.filter(
            post_id=post_id, claim_run_id=str(run_id)[:128]
        ).update(
            claim_owner="",
            claim_run_id="",
            claimed_at=None,
            claim_expires_at=None,
        )
    )


def mark_stage_started(
    *, post_ids: list[str], run_id: str, stage: str, now: datetime | None = None
) -> None:
    """Checkpoint once per claimed stage, immediately before physical dispatch.

    Call inside the dispatch reservation transaction when a budget applies.
    A classifier's two roles and its transport retries share one attempt.
    """
    if stage not in STAGES or not post_ids:
        raise ValueError("enrichment_request_identity_missing")
    now = now or timezone.now()
    with transaction.atomic():
        states = list(
            PostEnrichmentState.objects.select_for_update()
            .filter(
                post_id__in=set(post_ids),
                claim_run_id=str(run_id)[:128],
                claim_expires_at__gt=now,
            )
            .order_by("post_id")
        )
        if len(states) != len(set(post_ids)) or any(
            not stage_is_due(s, stage, now) for s in states
        ):
            from x_monitor.attribution import LLMCallBudgetExhausted

            raise LLMCallBudgetExhausted("enrichment_claim_lost")
        for state in states:
            last = getattr(state, f"{stage}_last_attempt_at")
            if last is not None and last >= state.claimed_at:
                continue
            setattr(state, f"{stage}_attempts", getattr(state, f"{stage}_attempts") + 1)
            if getattr(state, f"{stage}_first_attempt_at") is None:
                setattr(state, f"{stage}_first_attempt_at", now)
            setattr(state, f"{stage}_last_attempt_at", now)
            state.save(
                update_fields=[
                    f"{stage}_attempts",
                    f"{stage}_first_attempt_at",
                    f"{stage}_last_attempt_at",
                    "updated_at",
                ]
            )


def finish_enrichment_stage(
    *,
    post_ids: list[str],
    run_id: str,
    stage: str,
    succeeded_ids: set[str],
    error_code: str,
    cfg: Any,
    now: datetime | None = None,
    called_ids: set[str] | None = None,
    progressed_ids: set[str] | None = None,
    error_codes: dict[str, str] | None = None,
    diagnostics: dict[str, dict[str, str]] | None = None,
    attempts_recorded: bool = False,
) -> int:
    if stage not in STAGES:
        raise ValueError(f"unknown enrichment stage: {stage}")
    now = now or timezone.now()
    failed = 0
    with transaction.atomic():
        states = (
            PostEnrichmentState.objects.select_for_update()
            .filter(
                post_id__in=post_ids,
                claim_run_id=str(run_id)[:128],
                claim_expires_at__gt=now,
            )
            .order_by("post_id")
        )
        for state in states:
            if getattr(state, f"{stage}_status") != "pending":
                continue
            post_id = str(state.post_id)
            called = post_id in (called_ids or set())
            fields = [
                f"{stage}_status",
                f"{stage}_next_attempt_at",
                f"{stage}_error_code",
                "updated_at",
            ]
            if stage == "translation" and called_ids is not None:
                state.translation_diagnostics = (diagnostics or {}).get(post_id, {})
                fields.append("translation_diagnostics")
                if called and not attempts_recorded:
                    state.translation_last_attempt_at = now
                    state.translation_first_attempt_at = (
                        state.translation_first_attempt_at or now
                    )
                    if post_id not in (progressed_ids or set()):
                        state.translation_attempts += 1
                    fields.extend(
                        [
                            "translation_attempts",
                            "translation_first_attempt_at",
                            "translation_last_attempt_at",
                        ]
                    )
                elif called and post_id in (progressed_ids or set()):
                    # Successful long-post chunks are progress, not failures.
                    state.translation_attempts = max(0, state.translation_attempts - 1)
                    fields.append("translation_attempts")
            if post_id in succeeded_ids:
                setattr(state, f"{stage}_status", "succeeded")
                setattr(state, f"{stage}_next_attempt_at", None)
                setattr(state, f"{stage}_error_code", "")
            else:
                attempts = getattr(state, f"{stage}_attempts")
                exhausted = (
                    (state.source_collection_job_id is None or stage == "translation")
                    and attempts >= cfg.max_attempts
                )
                setattr(
                    state,
                    f"{stage}_error_code",
                    str((error_codes or {}).get(post_id, error_code) or "stage_failed")[
                        :128
                    ],
                )
                if exhausted:
                    setattr(state, f"{stage}_status", "failed")
                    setattr(state, f"{stage}_next_attempt_at", None)
                    failed += 1
                else:
                    # No-call deferrals also wait briefly: a missing credential
                    # or exhausted allowance must not create a hot polling loop.
                    minutes = (
                        min(360, 5 * 2 ** min(max(attempts - 1, 0), 7)) if called else 1
                    )
                    if (stage != "translation" and state.source_collection_job_id is not None) or post_id in (
                        progressed_ids or set()
                    ):
                        minutes = 0
                    setattr(
                        state,
                        f"{stage}_next_attempt_at",
                        now + timedelta(minutes=minutes),
                    )
            state.save(update_fields=fields)
    return failed

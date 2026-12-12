"""Bounded acquisition leads; neither a provider match nor a name proves a release."""

from core.product_release_intake import SourceRecord, TextEvidence, detect, search_leads

_PULSE_ASSERTION_SCOPE = "pulse-assertion-v1:"
PULSE_DETECTION_DRAIN_PRIORITY = 3
PULSE_BACKGROUND_PRIORITY = 6
PULSE_ACQUISITION_JOB_KEY_PREFIX = "pushinweight:pulse:wakeup:acq-job:v1:"
PULSE_ACQUISITION_JOB_TTL_SECONDS = 300


def _flush_dispatched_jobs(job_ids):
    import logging

    from django.conf import settings

    from core.models import CollectionJob

    if not settings.PRODUCT_RELEASE_BACKGROUND_ENABLED or not job_ids:
        return
    ids = list(dict.fromkeys(job_ids))
    jobs = list(CollectionJob.objects.filter(pk__in=ids))
    if not jobs:
        return
    pending_ids = set(
        CollectionJob.objects.filter(
            pk__in=[j.pk for j in jobs if j.last_success_id],
            runs__scopes__scope_kind__in=("numeric_projection", "release_integration"),
            runs__scopes__outcome="pending",
        ).values_list("pk", flat=True)
    )
    from monitor.tasks import acquire_product_release

    client = _pulse_wakeup_redis()
    for job in jobs:
        if job.last_success_id and job.pk not in pending_ids:
            continue
        acquired_key = None
        if client is not None:
            key = f"{PULSE_ACQUISITION_JOB_KEY_PREFIX}{job.pk}"
            try:
                if not client.set(key, "1", nx=True, ex=PULSE_ACQUISITION_JOB_TTL_SECONDS):
                    continue
                acquired_key = key
            except Exception:  # noqa: BLE001 - fail open to Celery enqueue
                acquired_key = None
        try:
            acquire_product_release.apply_async(
                kwargs={"job_id": str(job.pk)},
                queue="trend-narratives",
                priority=PULSE_BACKGROUND_PRIORITY,
                retry=False,
            )
        except Exception:
            if client is not None and acquired_key is not None:
                try:
                    client.delete(acquired_key)
                except Exception:  # noqa: BLE001 - best-effort release
                    logging.getLogger(__name__).debug(
                        "Failed to release acquisition wakeup key %s after dispatch error",
                        acquired_key,
                    )
            logging.getLogger(__name__).exception(
                "Release acquisition dispatch failed for job %s; recovery sweep can retry", job.pk,
            )


def _dispatch_if_enabled(job):
    from django.conf import settings
    from django.db import connection, transaction

    if not settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
        return
    if connection.in_atomic_block:
        # Coalesce duplicate on_commit dispatches inside one atomic block into a single
        # batched query + 1 Celery push per unique job_id (U4).
        pending = getattr(connection, "_pw_pending_acq_dispatch_ids", None)
        if pending is None or not connection.run_on_commit:
            pending = set()
            connection._pw_pending_acq_dispatch_ids = pending

            def _flush(captured=pending):
                if getattr(connection, "_pw_pending_acq_dispatch_ids", None) is captured:
                    connection._pw_pending_acq_dispatch_ids = None
                _flush_dispatched_jobs(captured)

            transaction.on_commit(_flush)
        pending.add(job.pk)
        return
    _flush_dispatched_jobs([job.pk])


def queue_after_commit(claim_id, *, provider="hf", exact_only=False):
    """Register follow-up after the evidence commits; never call a provider here.

    Failed registration leaves the saved claim available to the recovery sweep.
    """
    import logging

    from django.db import transaction

    def enqueue():
        try:
            if exact_only:
                from core.models import EventDossierClaim

                claim = EventDossierClaim.objects.select_related("event_dossier_source__post", "source_archive").get(pk=claim_id)
                if not _source_bound_hf_repo(claim):
                    return
            job = (queue_github_repository(claim_id, defer_integration=True) if provider == "github"
                   else queue_hf_name_search(claim_id, exact_only=True, defer_integration=True) if exact_only
                   else queue_hf_name_search(claim_id, defer_integration=True))
        except Exception:  # Preserve committed collection evidence; recovery can retry.
            logging.getLogger(__name__).exception(
                "Release acquisition registration failed for claim %s; recovery sweep can retry",
                claim_id,
            )
            return
        _dispatch_if_enabled(job)

    transaction.on_commit(enqueue)


PULSE_DETECTION_DRAIN_KEY = "pushinweight:pulse:wakeup:detection-drain:v1"
PULSE_DETECTION_DRAIN_DELAYED_KEY = "pushinweight:pulse:wakeup:detection-drain:delayed:v1"
PULSE_DETECTION_DRAIN_RETRY_KEY = "pushinweight:pulse:wakeup:detection-drain:retry:v1"
PULSE_RECOVERY_KEY = "pushinweight:pulse:wakeup:due-recovery:v1"
PULSE_RECOVERY_DELAYED_KEY = "pushinweight:pulse:wakeup:due-recovery:delayed:v1"
PULSE_RECOVERY_RETRY_KEY = "pushinweight:pulse:wakeup:due-recovery:retry:v1"
PULSE_RECOVERY_SCOPED_KEY = "pushinweight:pulse:wakeup:due-recovery:scoped:v1"
PULSE_RECOVERY_SCOPED_DELAYED_KEY = "pushinweight:pulse:wakeup:due-recovery:scoped:delayed:v1"
PULSE_RECOVERY_SCOPED_RETRY_KEY = "pushinweight:pulse:wakeup:due-recovery:scoped:retry:v1"
PULSE_RECOVERY_DOSSIERS_KEY = "pushinweight:pulse:wakeup:due-recovery:dossiers:v1"
PULSE_RECOVERY_DOSSIERS_TTL_SECONDS = 1800
MAX_INTEGRATION_LINKS_PER_CHUNK = 8

_WAKEUP_REDIS_CLIENTS: dict[str, object] = {}


def _pulse_wakeup_redis():
    """Return a cached short-timeout Redis client for broker-side wakeup coalescing, or None."""
    from django.conf import settings

    if not getattr(settings, "PULSE_WAKEUP_COALESCE_ENABLED", True):
        return None
    broker_url = getattr(settings, "CELERY_BROKER_URL", "") or ""
    if not broker_url.startswith(("redis://", "rediss://")):
        return None
    cached = _WAKEUP_REDIS_CLIENTS.get(broker_url)
    if cached is not None:
        return cached
    try:
        import redis

        client = redis.Redis.from_url(
            broker_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
            max_connections=4,
            health_check_interval=30,
        )
        _WAKEUP_REDIS_CLIENTS[broker_url] = client
        return client
    except Exception:  # noqa: BLE001 - fail open to Celery enqueue
        return None


def _acquire_delayed_token(client, key: str, *, delay_seconds: int, max_ttl: int = 300) -> bool:
    """Acquire or supersede a delayed wakeup token so a shorter countdown is never swallowed."""
    import time

    delay = max(int(delay_seconds), 1)
    ttl = max(min(delay, max_ttl), 1)
    due_ts = time.time() + delay
    existing = client.get(key)
    if existing is not None:
        try:
            existing_ts = float(existing)
        except (TypeError, ValueError):
            existing_ts = 0.0
        if existing_ts > 0.0 and existing_ts <= due_ts + 0.5:
            return False
        client.set(key, f"{due_ts:.3f}", ex=ttl)
        return True
    if client.set(key, f"{due_ts:.3f}", nx=True, ex=ttl):
        return True
    existing = client.get(key)
    if existing is not None:
        try:
            existing_ts = float(existing)
        except (TypeError, ValueError):
            existing_ts = 0.0
        if existing_ts > 0.0 and existing_ts <= due_ts + 0.5:
            return False
        client.set(key, f"{due_ts:.3f}", ex=ttl)
        return True
    return False


def clear_acquisition_job_wakeup(job_id: str) -> None:
    """Clear per-job acquisition coalescing token at task start so follow-ups can re-enqueue."""
    if not job_id:
        return
    client = _pulse_wakeup_redis()
    if client is None:
        return
    try:
        client.delete(f"{PULSE_ACQUISITION_JOB_KEY_PREFIX}{job_id}")
    except Exception:  # noqa: BLE001 - fail open
        import logging

        logging.getLogger(__name__).debug(
            "Failed to clear acquisition wakeup key for job %s", job_id,
        )


def clear_detection_drain_wakeup() -> None:
    """Clear queued-drain coalescing tokens at task start so new arrivals can schedule one follow-up."""
    client = _pulse_wakeup_redis()
    if client is None:
        return
    try:
        client.delete(
            PULSE_DETECTION_DRAIN_KEY,
            PULSE_DETECTION_DRAIN_DELAYED_KEY,
            PULSE_DETECTION_DRAIN_RETRY_KEY,
        )
    except Exception:  # noqa: BLE001 - fail open
        pass


def requeue_recovery_wakeup_dossiers(dossier_ids) -> None:
    """Best-effort return of popped scoped dossiers to Redis if a task aborts before running them."""
    items = list(dict.fromkeys(str(d) for d in (dossier_ids or ()) if d))
    if not items:
        return
    client = _pulse_wakeup_redis()
    if client is None:
        return
    try:
        client.sadd(PULSE_RECOVERY_DOSSIERS_KEY, *items)
        client.expire(PULSE_RECOVERY_DOSSIERS_KEY, PULSE_RECOVERY_DOSSIERS_TTL_SECONDS)
    except Exception:  # noqa: BLE001 - fail open
        pass


def pop_recovery_wakeup_dossiers(
    *,
    dossier_ids=None,
    max_dossiers: int = 25,
) -> tuple[list[str] | None, bool]:
    """Clear recovery coalescing tokens and (for scoped turns only) pop <= max_dossiers IDs."""
    client = _pulse_wakeup_redis()
    if dossier_ids is None:
        # Unscoped turns must stay unscoped so they execute the global chart sweep; never pop
        # scoped dossiers or clear the scoped wakeup key.
        if client is not None:
            try:
                client.delete(
                    PULSE_RECOVERY_KEY,
                    PULSE_RECOVERY_DELAYED_KEY,
                    PULSE_RECOVERY_RETRY_KEY,
                )
            except Exception:  # noqa: BLE001 - fail open
                pass
        return None, False

    explicit = list(dict.fromkeys(str(d) for d in dossier_ids if d))[:max_dossiers]
    if client is None:
        return explicit, False
    try:
        client.delete(
            PULSE_RECOVERY_SCOPED_KEY,
            PULSE_RECOVERY_SCOPED_DELAYED_KEY,
            PULSE_RECOVERY_SCOPED_RETRY_KEY,
        )
        if explicit:
            client.srem(PULSE_RECOVERY_DOSSIERS_KEY, *explicit)
        budget = max(0, max_dossiers - len(explicit))
        popped: list[str] = []
        if budget > 0:
            popped_raw = client.spop(PULSE_RECOVERY_DOSSIERS_KEY, budget)
            if isinstance(popped_raw, str):
                popped = [popped_raw]
            elif popped_raw:
                popped = [str(v) for v in popped_raw]
        remaining = bool(client.scard(PULSE_RECOVERY_DOSSIERS_KEY))
    except Exception:  # noqa: BLE001 - fail open
        return explicit, False
    merged = list(dict.fromkeys([*explicit, *popped]))[:max_dossiers]
    return merged, remaining


def dispatch_due_recovery(*, countdown=None, identity_retry=0, dossier_ids=None):
    """Wake the shared collector after commit, optionally for one new source’s dossiers."""
    import logging

    from django.conf import settings
    from django.db import transaction

    if not settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
        return {"status": "disabled"}

    scoped = dossier_ids is not None
    normalized_dossiers = [str(d) for d in dossier_ids if d] if scoped else None
    effective_countdown = int(countdown) if countdown is not None and int(countdown) > 0 else None

    def dispatch():
        acquired_key = None
        client = None
        try:
            from monitor.tasks import recover_due_product_releases

            client = _pulse_wakeup_redis()
            if client is not None:
                try:
                    if scoped and normalized_dossiers:
                        client.sadd(PULSE_RECOVERY_DOSSIERS_KEY, *normalized_dossiers)
                        client.expire(PULSE_RECOVERY_DOSSIERS_KEY, PULSE_RECOVERY_DOSSIERS_TTL_SECONDS)
                    if identity_retry > 0:
                        key = PULSE_RECOVERY_SCOPED_RETRY_KEY if scoped else PULSE_RECOVERY_RETRY_KEY
                        if not _acquire_delayed_token(
                            client, key, delay_seconds=effective_countdown or 5, max_ttl=120
                        ):
                            return
                        acquired_key = key
                    elif effective_countdown is not None:
                        key = PULSE_RECOVERY_SCOPED_DELAYED_KEY if scoped else PULSE_RECOVERY_DELAYED_KEY
                        if not _acquire_delayed_token(
                            client, key, delay_seconds=effective_countdown, max_ttl=300
                        ):
                            return
                        acquired_key = key
                    elif scoped:
                        if not client.set(PULSE_RECOVERY_SCOPED_KEY, "1", nx=True, ex=120):
                            return
                        acquired_key = PULSE_RECOVERY_SCOPED_KEY
                    else:
                        if not client.set(PULSE_RECOVERY_KEY, "1", nx=True, ex=120):
                            return
                        acquired_key = PULSE_RECOVERY_KEY
                except Exception:  # noqa: BLE001 - fail open to Celery enqueue
                    acquired_key = None

            arguments = {"identity_retry": identity_retry} if identity_retry else {}
            if scoped:
                arguments["dossier_ids"] = normalized_dossiers
            options = {"kwargs": arguments} if arguments else {}
            recover_due_product_releases.apply_async(
                queue="trend-narratives",
                priority=PULSE_BACKGROUND_PRIORITY,
                retry=False,
                countdown=effective_countdown,
                **options,
            )
        except Exception:
            if client is not None and acquired_key is not None:
                try:
                    client.delete(acquired_key)
                except Exception:  # noqa: BLE001 - best-effort release
                    pass
            logging.getLogger(__name__).exception(
                "Release acquisition recovery dispatch failed; a later harvest can retry"
            )

    transaction.on_commit(dispatch)
    return {"status": "scheduled"}


def dispatch_detection_drain(*, countdown=None, identity_retry=0):
    """Wake the lightweight DB-only Pulse detection drain task after commit."""
    import logging

    from django.conf import settings
    from django.db import transaction

    if not settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
        return {"status": "disabled"}

    effective_countdown = int(countdown) if countdown is not None and int(countdown) > 0 else None

    def dispatch():
        acquired_key = None
        client = None
        try:
            from monitor.tasks import drain_product_release_detections

            client = _pulse_wakeup_redis()
            if client is not None:
                try:
                    if identity_retry > 0:
                        if not _acquire_delayed_token(
                            client,
                            PULSE_DETECTION_DRAIN_RETRY_KEY,
                            delay_seconds=effective_countdown or 5,
                            max_ttl=120,
                        ):
                            return
                        acquired_key = PULSE_DETECTION_DRAIN_RETRY_KEY
                    elif effective_countdown is not None:
                        if not _acquire_delayed_token(
                            client,
                            PULSE_DETECTION_DRAIN_DELAYED_KEY,
                            delay_seconds=effective_countdown,
                            max_ttl=300,
                        ):
                            return
                        acquired_key = PULSE_DETECTION_DRAIN_DELAYED_KEY
                    else:
                        if not client.set(PULSE_DETECTION_DRAIN_KEY, "1", nx=True, ex=60):
                            return
                        acquired_key = PULSE_DETECTION_DRAIN_KEY
                except Exception:  # noqa: BLE001 - fail open to Celery enqueue
                    acquired_key = None

            arguments = {"identity_retry": identity_retry} if identity_retry else {}
            options = {"kwargs": arguments} if arguments else {}
            drain_product_release_detections.apply_async(
                queue="trend-narratives",
                priority=PULSE_DETECTION_DRAIN_PRIORITY,
                retry=False,
                countdown=effective_countdown,
                **options,
            )
        except Exception:
            if client is not None and acquired_key is not None:
                try:
                    client.delete(acquired_key)
                except Exception:  # noqa: BLE001 - best-effort release
                    pass
            logging.getLogger(__name__).exception(
                "Release detection drain dispatch failed; a later batch can retry"
            )

    transaction.on_commit(dispatch)
    return {"status": "scheduled"}


def hf_search_observation_documents(observation):
    """Read one search hit only from its original, checksum-verified response."""
    from urllib.parse import parse_qs, urlsplit

    from core.collection_capture import read_document
    from core.measurement_taxonomy import digest, require

    run, scope = observation.run, observation.scope_run
    require(
        run.job.source_id == "hf" and run.job.operation == "release_acquisition"
        and scope is not None and scope.run_id == run.pk
        and scope.scope_kind == "release_acquisition",
        "search observation ownership mismatch",
    )
    links = list(observation.inputs.select_related("input_request__archive", "input_request__attempt"))
    require(len(links) == 1, "search observation needs one captured response")
    link = links[0]
    request = link.input_request
    require(
        link.input_role == "hf_search" and request is not None
        and request.scope_run_id == scope.pk and request.attempt.run_id == run.pk
        and request.transport_outcome == "received" and request.http_status == 200
        and request.archive_id is not None
        and link.input_sha256 == request.archive.content_sha256,
        "search response ownership or checksum mismatch",
    )
    endpoint = urlsplit(request.endpoint_url)
    target = run.job.targets.get(target_role="name_search")
    require(
        endpoint.scheme == "https" and endpoint.netloc == "huggingface.co"
        and endpoint.path == "/api/models" and not endpoint.fragment
        and parse_qs(endpoint.query).get("search") == [target.native_identifier],
        "search response endpoint or target mismatch",
    )
    locator = link.row_locator
    require(isinstance(locator, str) and locator.isascii() and locator.isdecimal()
            and str(int(locator)) == locator, "invalid search row locator")
    data = read_document(request.archive)
    require(isinstance(data, list) and int(locator) < len(data), "search row missing")
    row = data[int(locator)]
    require(isinstance(row, dict)
            and (row.get("id") or row.get("modelId")) == observation.source_identifier
            and digest(row) == observation.payload_sha256,
            "search result identity or content changed")
    return row, {}, {}


def hf_exact_observation_documents(observation):
    row, _ = read_exact_hf_capture(observation)
    return row, {}, {}


def read_exact_hf_capture(observation):
    """Return the checked model data and its original response archive."""
    from urllib.parse import parse_qs, urlsplit

    from core.collection_capture import read_document
    from core.hf_metadata_client import EXPAND_FIELDS
    from core.measurement_taxonomy import digest, require

    run, scope = observation.run, observation.scope_run
    require(run.job.source_id == "hf" and run.job.operation == "release_acquisition"
            and scope is not None and scope.run_id == run.pk
            and scope.scope_kind == "release_acquisition", "exact observation ownership mismatch")
    links = list(observation.inputs.select_related("input_request__archive", "input_request__attempt"))
    require(len(links) == 1, "exact observation needs one captured response")
    link = links[0]
    request = link.input_request
    expanded = observation.projection_kind == "hf-release-expanded-v1"
    require(link.input_role == ("hf_expanded" if expanded else "hf_exact") and request is not None
            and request.scope_run_id == scope.pk and request.attempt.run_id == run.pk
            and request.transport_outcome == "received" and request.http_status == 200
            and request.archive_id is not None
            and link.input_sha256 == request.archive.content_sha256,
            "exact response ownership or checksum mismatch")
    target = run.job.targets.get(target_role=("expanded_model" if expanded else
                                             "lineage_model" if observation.projection_kind == "hf-release-parent-v1"
                                             else "exact_model"))
    endpoint = urlsplit(request.endpoint_url)
    require(endpoint.scheme == "https" and endpoint.netloc == "huggingface.co"
            and endpoint.path == f"/api/models/{target.native_identifier}"
            and not endpoint.fragment, "exact response endpoint or target mismatch")
    if expanded:
        fields = parse_qs(endpoint.query).get("expand", [])
        fallback = ["author", "sha", "private", "downloads", "likes", "tags", "cardData"]
        require(fields == list(EXPAND_FIELDS) or fields == fallback, "expanded response fields changed")
    row = read_document(request.archive)
    require(isinstance(row, dict)
            and (row.get("id") or row.get("modelId")) == observation.source_identifier
            and observation.source_identifier.casefold() == target.native_identifier.casefold()
            and digest(row) == observation.payload_sha256, "exact response identity or content changed")
    return row, request.archive


def hf_socials_observation_documents(observation):
    """Read a source-attributed HF social claim without treating it as ownership."""
    from urllib.parse import urlsplit

    from core.collection_capture import read_document
    from core.measurement_taxonomy import digest, require

    run, scope = observation.run, observation.scope_run
    require(run.job.source_id == "hf" and run.job.operation == "release_acquisition"
            and scope is not None and scope.run_id == run.pk
            and scope.scope_kind == "release_acquisition", "socials observation ownership mismatch")
    links = list(observation.inputs.select_related("input_request__archive", "input_request__attempt"))
    require(len(links) == 1, "socials observation needs one captured response")
    link, = links
    request = link.input_request
    require(link.input_role == "hf_socials" and request is not None
            and request.scope_run_id == scope.pk and request.attempt.run_id == run.pk
            and request.transport_outcome == "received" and request.http_status == 200
            and request.archive_id is not None and link.input_sha256 == request.archive.content_sha256,
            "socials response ownership or checksum mismatch")
    target = run.job.targets.get(target_role="publisher_socials")
    endpoint = urlsplit(request.endpoint_url)
    org_path = f"/api/organizations/{target.native_identifier}/socials"
    user_path = f"/api/users/{target.native_identifier}/socials"
    require(endpoint.scheme == "https" and endpoint.netloc == "huggingface.co"
            and endpoint.path in {org_path, user_path}
            and not endpoint.query and not endpoint.fragment, "socials endpoint or target mismatch")
    row = read_document(request.archive)
    identity_field = "org" if endpoint.path == org_path else "user"
    require(isinstance(row, dict) and isinstance(row.get(identity_field), str)
            and row[identity_field].casefold() == target.native_identifier.casefold()
            and observation.source_identifier.casefold() == target.native_identifier.casefold()
            and isinstance(row.get("socialHandles"), dict) and digest(row) == observation.payload_sha256,
            "socials identity or content changed")
    return row, {}, {}


def _resolve_official_search_result(dossier, search_observation, exact_observation, payload):
    """Resolve a no-link report only when independent official evidence agrees."""
    import re

    from django.db import transaction
    from django.utils import timezone

    from core import models
    from core.product_release_intake import SourceRecord, TextEvidence, detect
    from core.product_verification import (
        _normalized_identity,
        _proposal_categories,
        attach_verified_product,
        evaluate_known_publisher,
    )

    hf_search_observation_documents(search_observation)
    hf_exact_observation_documents(exact_observation)
    search_run = search_observation.run
    if search_run.status != "success":
        return 0
    repo = exact_observation.source_identifier
    if search_observation.source_identifier.casefold() != repo.casefold():
        return 0
    name = search_run.job.targets.get(target_role="name_search").native_identifier
    normalized = _normalized_identity(name)
    if not normalized or normalized != _normalized_identity(repo.split("/", 1)[1]):
        return 0
    matching = set()
    for row in search_run.observations.all():
        hf_search_observation_documents(row)
        identifier = row.source_identifier
        if (identifier.split("/", 1)[0].casefold() == repo.split("/", 1)[0].casefold()
                and _normalized_identity(identifier.split("/", 1)[1]) == normalized):
            matching.add(identifier.casefold())
    if matching != {repo.casefold()}:
        return 0
    if models.ProductVerificationProposal.objects.filter(
        source_dossier_id=dossier.pk, review_status="rejected"
    ).exists():
        return 0
    source_links = search_run.job.dossier_claim_links.select_related(
        "claim__event_dossier_source__post__author", "claim__reported_brand"
    )
    for link in source_links:
        report = link.claim
        source = report.event_dossier_source
        if (source.event_dossier_id != dossier.pk or not source.post_id
                or report.claim_kind_reference.code != "release_report"
                or not report.reported_brand_id or report.assertion_text != name):
            continue
        post = source.post
        if not post.author_id or post.is_retweet or not post.text or not post.author_handle:
            continue
        if post.author_handle.removeprefix("@").casefold() != (post.author.handle or "").removeprefix("@").casefold():
            continue
        detected = detect(SourceRecord(
            "post", str(post.pk), (TextEvidence("post-text", "raw", post.text),)
        ))
        if not detected or set(detected.cautions) & {"future_or_uncertain", "negated", "question", "reshare"}:
            continue
        pattern = (r"\b(?:we|i)\s+(?:(?:are|have|today|now)\s+){0,2}"
                   r"(?:announc(?:e|ed|ing)|releas(?:e|ed|ing)|launch(?:ed|ing)?)\s+"
                   r"(?:(?:our|the|new)\s+){0,2}" + re.escape(name) + r"(?![\w.-])")
        if not re.search(pattern, post.text, flags=re.IGNORECASE):
            continue
        if not evaluate_known_publisher(account=post.author, brand=report.reported_brand,
                                        namespace=repo.split("/", 1)[0]).qualifies:
            continue
        with transaction.atomic():
            models.EventDossier.objects.select_for_update().get(pk=dossier.pk)
            post = models.Post.objects.select_for_update().get(pk=post.pk)
            if not post.author_id:
                continue
            account = models.Account.objects.select_for_update().get(pk=post.author_id)
            if (not post.author_handle or not account.handle or
                    post.author_handle.removeprefix("@").casefold()
                    != account.handle.removeprefix("@").casefold()
                    or not re.search(pattern, post.text or "", flags=re.IGNORECASE)):
                continue
            latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
            if (latest and latest.outcome in {"non_release", "scam"}) or models.ProductVerificationProposal.objects.filter(
                source_dossier_id=dossier.pk, review_status="rejected"
            ).exists():
                continue
            proposal = models.ProductVerificationProposal.objects.select_for_update().filter(
                source_post_id=post.pk, source_dossier_id=dossier.pk, proposed_brand_id=report.reported_brand_id,
                account_id=post.author_id, observed_name=name, review_status="pending",
                candidate_repo_id="",
            ).first()
            if (proposal is None or proposal.verification_claim_expires_at is not None
                    and proposal.verification_claim_expires_at > timezone.now()):
                continue
            categories = _proposal_categories(proposal)
            if len(categories) != 1:
                continue
            product = attach_verified_product(
                post=post, brand=report.reported_brand, repo_id=repo, observed_name=name,
                account=account, metadata=payload, product_type=categories[0], source_dossier=dossier,
                evidence={"search_observation_id": search_observation.pk,
                          "exact_observation_id": exact_observation.pk, "report_claim_id": str(report.pk)},
                policy_version="product-official-name-search-v1",
            )
            proposal.candidate_repo_id = repo
            proposal.resolved_product = product
            proposal.hf_outcome = "matched"
            proposal.hf_evidence = payload
            proposal.policy_version = "product-official-name-search-v1"
            proposal.rule_trace = [*proposal.rule_trace, "official_first_person_exact_name_and_verified_hf_owner"]
            proposal.review_status = "approved"
            proposal.review_reason = "automatic_official_name_search"
            proposal.reviewed_at = timezone.now()
            proposal.save()
            return 1
    return 0


def _resolve_candidate_from_socials(dossier, claim, social_observation, socials):
    """Apply the existing cross-platform publisher policy to two saved captures."""
    import uuid
    from datetime import timedelta

    from django.db import IntegrityError, transaction
    from django.utils import timezone

    from core import models
    from core.product_verification import (
        POLICY_VERSION,
        _evaluate_new_publisher_source,
        _finalize_new_publisher,
        _normalized_identity,
        _proposal_categories,
    )

    source = claim.event_dossier_source
    if not source.post_id:
        return 0
    namespace = social_observation.source_identifier
    jobs = models.CollectionJob.objects.filter(
        source_id="hf", operation="release_acquisition", last_success__isnull=False,
        dossier_claim_links__claim=claim, targets__target_role="exact_model",
    ).select_related("last_success").distinct()
    resolved = 0
    for job in jobs:
        target = job.targets.get(target_role="exact_model")
        if target.native_identifier.split("/", 1)[0].casefold() != namespace.casefold():
            continue
        exact = job.last_success.observations.get(projection_kind="hf-release-exact-v1")
        payload, _, _ = hf_exact_observation_documents(exact)
        proposal_ids = models.ProductVerificationProposal.objects.filter(
            source_dossier_id=dossier.pk, source_post_id=source.post_id,
            proposed_candidate__isnull=False, candidate_repo_id__iexact=target.native_identifier,
            review_status="pending", policy_version=POLICY_VERSION,
        ).values_list("pk", flat=True)
        for proposal_id in proposal_ids:
            with transaction.atomic():
                models.EventDossier.objects.select_for_update().get(pk=dossier.pk)
                proposal = models.ProductVerificationProposal.objects.select_for_update(of=("self",)).select_related(
                    "account", "source_post", "proposed_candidate"
                ).get(pk=proposal_id)
                now = timezone.now()
                if (proposal.review_status != "pending" or proposal.proposed_candidate_id is None
                        or proposal.verification_claim_expires_at is not None
                        and proposal.verification_claim_expires_at > now
                        or not _normalized_identity(proposal.observed_name)
                        or _normalized_identity(proposal.observed_name)
                        != _normalized_identity(target.native_identifier.split("/", 1)[1])
                        or len(_proposal_categories(proposal)) != 1
                        or not _evaluate_new_publisher_source(
                            proposal, namespace=namespace, allow_source_declaration=True
                        ).qualifies):
                    continue
                token = uuid.uuid4()
                proposal.verification_claim_token = token
                proposal.verification_claim_expires_at = now + timedelta(minutes=2)
                proposal.save(update_fields=["verification_claim_token", "verification_claim_expires_at", "updated_at"])
                try:
                    with transaction.atomic():
                        resolved += int(_finalize_new_publisher(
                            proposal.pk, token, model_payload=payload, socials_payload=socials,
                            allow_source_declaration=True,
                        ))
                except (IntegrityError, ValueError):
                    proposal.verification_claim_token = None
                    proposal.verification_claim_expires_at = None
                    proposal.rule_trace = [*proposal.rule_trace, "automatic_verification_stopped:identity_conflict"]
                    proposal.save(update_fields=["verification_claim_token", "verification_claim_expires_at",
                                                 "rule_trace", "updated_at"])
    return resolved


def publisher_model_candidates_for_hf(account, slug):
    """Return up to two distinct original Products with matching publisher evidence."""
    from django.db.models import Exists, F, OuterRef, Q

    from core import models
    from core.product_identity_locks import hf_offering_name_pattern

    # A saved Product edge supplies the title and the independently qualified issuer.
    # A matching repository name alone cannot establish Product identity.
    pattern = hf_offering_name_pattern(slug)
    official_author = models.BrandAccount.objects.filter(
        brand_id=OuterRef("brand_id"), account_id=OuterRef("post__author_id"), role_id="official",
    )
    edges = models.PostBrandProduct.objects.filter(
        (Q(Exists(official_author), source_evidence__issuer_claim="source_author")
         | Q(source_evidence__issuer_claim="attributed_party")),
        post__author__data_source_id="x", verification_policy_version="pulse-product-identity-v1",
        brand_id=F("product__brand_id"), product__product_type__code__in=("model-llm", "model-other"),
    ).filter(
        Q(brand__accounts__account=account, brand__accounts__role_id="official")
        | Q(brand__companies__company__accounts__account=account,
            brand__companies__company__accounts__role_id="official",
            brand__companies__company__accounts__ownership_confirmed=True)
    )
    names = Q(observed_name__iregex=pattern, product__display_name__iregex=pattern)
    product_ids = set(edges.filter(names).order_by().values_list("product_id", flat=True).distinct()[:2])
    if len(product_ids) >= 2:
        return sorted(product_ids)

    from core.classified_product_releases import read_publication_findings
    from core.product_aliases import normalize_name_alias

    repo_id = f"{account.normalized_identifier}/{slug}"
    slug_norm = normalize_name_alias(slug)
    alias_evidence = models.ProductAliasEvidence.objects.filter(
        product_alias__product_id=OuterRef("product_id"),
        product_alias__alias_kind__in=(
            models.ProductAlias.AliasKind.RELEASE_CLAIM,
            models.ProductAlias.AliasKind.MANUAL_ALIAS,
        ),
        product_alias__trust_status=models.ProductAlias.TrustStatus.CONFIRMED,
        source_post_id=OuterRef("post_id"),
    )
    slug_alias_evidence = alias_evidence.filter(
        product_alias__normalized_alias=slug_norm,
    )
    cited = edges.filter(
        Q(source_evidence__cited_repo_id__iexact=repo_id)
        | Q(Exists(slug_alias_evidence))
        | Q(Exists(alias_evidence), product__display_name__iregex=pattern)
    ).exclude(
        product_id__in=product_ids,
    )
    for edge in cited.select_related("post").iterator():
        claim_id = edge.source_evidence.get("finding_claim_id")
        if not any(
            row["anchor_claim_id"] == claim_id
            for row in read_publication_findings(edge.post_id) or ()
        ):
            continue
        claim = models.EventDossierClaim.objects.select_related("source_archive", "event_dossier_source").get(pk=claim_id)
        claim.event_dossier_source.post = edge.post
        if (_source_bound_hf_repo(claim) or "").casefold() == repo_id.casefold():
            product_ids.add(edge.product_id)
            if len(product_ids) == 2:
                break
    return sorted(product_ids)


def _publisher_product_for_hf_capture(repo, archive, native_product):
    """Bind a public native model to its uniquely publisher-supported Product."""
    from core import models
    from core.collection_identity import (
        MappingConflict,
        dedicated_product_mapping,
        qualified_catalog_ownership,
    )
    from core.release_provider_identity import bind_hf_model, validated_hf_model_payload

    namespace, slug = repo.split("/", 1)
    account = models.Account.objects.filter(data_source_id="hf", normalized_identifier=namespace.casefold()).first()
    if account is None:
        return None
    mappings = list(models.SourceSubjectMapping.objects.filter(
        purpose="catalog", source_id="hf", identifier_scope__code="model",
        source_subject_kind="repository", normalized_identifier=repo.casefold(),
    ).select_related("subject__product", "publisher_account")[:2])
    if mappings:
        # A reviewed mapping has precedence. A family/shared repository or a
        # conflicting owner cannot be promoted to a dedicated model by name.
        if len(mappings) != 1:
            return None
        mapping = mappings[0]
        if (not dedicated_product_mapping(mapping) or mapping.publisher_account_id != account.pk
                or mapping.subject.subject_kind != "product"
                or not qualified_catalog_ownership(account, mapping.subject)):
            return None
        product = mapping.subject.product
        if (native_product and native_product.pk != product.pk
                or product.repo_id and product.repo_id.casefold() != repo.casefold()):
            raise MappingConflict("Reviewed HF mapping and native repository Product disagree")
        if native_product and product.publisher_account_id == account.pk:
            return product
    elif (native_product and not native_product.brand_id and native_product.publisher_account_id == account.pk
          and qualified_catalog_ownership(account, product=native_product)):
        # Keep the Product's verified native owner even while its Brand is unknown.
        product = native_product
    else:
        product_ids = publisher_model_candidates_for_hf(account, slug)
        if len(product_ids) != 1 or native_product and native_product.pk != product_ids[0]:
            return None
        product = native_product or models.Product.objects.get(pk=product_ids[0])
        if not qualified_catalog_ownership(account, product=product):
            return None
    payload = validated_hf_model_payload(repo, bytes(archive.body))
    if (payload and str(payload[1].get("author", "")).casefold() == namespace.casefold()
            and bind_hf_model(product, payload, "https://huggingface.co/" + repo, require_existing_ownership=True)):
        return product
    if mappings and not native_product:
        # The mapping already claims this model. Keep the capture for review
        # when its Product cannot accept the native evidence.
        raise MappingConflict("Reviewed HF mapping could not accept the captured repository")
    return None


def _retain_exact_hf_product(observation, payload, archive):
    """Retain the repository identity, without asserting it is the release.

    The captured response has already been validated against its exact target.
    Reuse a verified publisher identity before registering a standalone repository.
    """
    from django.core.exceptions import ValidationError
    from django.db import DataError, transaction

    from core import models
    from core.collection_identity import MappingConflict
    from core.measurement_taxonomy import resolve_subject_id
    from core.product_identity import register_hf_product
    from core.product_identity_locks import lock_hf_offering_name
    from core.product_metadata import apply_metadata

    with transaction.atomic():
        observed = models.CollectionObservation.objects.select_for_update().get(pk=observation.pk)
        repo = observed.source_identifier
        slug = repo.split("/", 1)[1]
        lock_hf_offering_name(slug)
        native_product = models.Product.objects.filter(repo_id=repo).first()
        try:
            product = _publisher_product_for_hf_capture(repo, archive, native_product) or native_product
        except MappingConflict:
            if observed.processing_outcome != "identity_conflict":
                observed.processing_outcome = "identity_conflict"
                observed.save(update_fields=["processing_outcome", "updated_at"])
            return None
        created = False
        if product is None:
            product, created = register_hf_product(repo, defaults={"display_name": slug, "hf_type": "model"})
        product = models.Product.objects.select_for_update().get(pk=product.pk)
        models.MeasurementSubject.objects.get_or_create(
            pk=resolve_subject_id("product", str(product.product_key)),
            defaults={"subject_kind": "product", "product": product},
        )
        if observed.product_id not in (None, product.pk):
            raise ValueError("exact repository observation has conflicting product")
        if observed.product_id is None:
            observed.product = product
            observed.created_product = created
            if observed.processing_outcome == "identity_conflict":
                observed.processing_outcome = "unresolved"  # Capture linked; release role awaits review.
            observed.save(update_fields=["product", "created_product", "processing_outcome", "updated_at"])
        if created:
            try:
                with transaction.atomic():
                    apply_metadata(product, payload, group="detail", observation={
                        "id": observed.pk, "run_id": str(observed.run_id),
                    })
            except (ValidationError, DataError, ValueError, TypeError):
                observed.processing_outcome = "projection_error"
                observed.save(update_fields=["processing_outcome", "updated_at"])
        return product


def _revisit_acquired_pulse_finding(claim, product):
    """Let the selected source finding use its newly retained native evidence."""
    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.product_release_dossiers import (
        _read_pulse_packet,
        resolve_saved_release_finding,
    )

    post_id = claim.event_dossier_source.post_id
    if not post_id or not claim.scope_key.startswith("pulse-finding-v1:"):
        return 0
    if (models.PostBrandProduct.objects.filter(
        post_id=post_id, product=product, observed_name__iexact=claim.assertion_text,
    ).exists() and _read_pulse_packet(claim)["finding"]["novelty"] != "availability_update"):
        return 0
    repo = _source_bound_hf_repo(claim)
    if not repo or repo.casefold() != (product.repo_id or "").casefold():
        return 0
    # Classification holds this row while publishing its selected revision.
    # Avoid waiting in the opposite order while acquisition holds the dossier.
    state = models.PostEnrichmentState.objects.filter(post_id=post_id)
    if not state.select_for_update(skip_locked=True).exists():
        if state.exists():
            from core.product_release_pipeline import ReleaseIdentityBusy

            raise ReleaseIdentityBusy("Pulse publication is changing")
        return 0
    selected = read_publication_findings(post_id) or ()
    # A merged dossier copies the anchor. Its immutable source archive still
    # identifies this exact finding in the selected publication.
    anchors = [row["anchor_claim_id"] for row in selected if row["archive_id"] == str(claim.source_archive_id)]
    if len(anchors) != 1:
        return 0
    result = resolve_saved_release_finding(claim_id=anchors[0])
    matched = result["product_id"] == product.pk
    if matched:
        parent_id = claim.event_dossier_source.post.in_reply_to_id
        if parent_id:
            from core.product_release_detection_queue import enqueue_posts
            from django.db import transaction

            transaction.on_commit(lambda: enqueue_posts([parent_id]))
    return int(matched)


def _integrate_acquisition_run(
    run_id,
    *,
    after_link_id: int | None = None,
    max_links: int | None = MAX_INTEGRATION_LINKS_PER_CHUNK,
):
    """Attach captured leads and reuse exact evidence for known-publisher identity.

    This does not confirm an announcement or infer that a search hit is the
    released product. Captures and existing reviews remain independently owned.
    """
    import uuid
    from datetime import timedelta

    from celery.exceptions import SoftTimeLimitExceeded
    from django.db import transaction
    from django.db.models import Q
    from django.utils import timezone

    from core import models
    from core.event_dossiers import add_claim, attach_source
    from core.product_release_pipeline import canonical_dossier
    from core.product_verification import (
        POLICY_VERSION,
        HFMetadataResult,
        _finalize_known_publisher,
        _normalized_identity,
        _proposal_source_gate,
        evaluate_known_publisher,
    )

    run = models.CollectionRun.objects.select_related("job").get(pk=run_id)
    if run.job.operation != "release_acquisition" or run.job.source_id not in {"hf", "github"}:
        raise ValueError("release acquisition run required")
    if run.job.source_id == "github":
        owner_profile = run.job.targets.filter(target_role="publisher_profile").exists()
        projection = "github-release-owner-v1" if owner_profile else "github-release-exact-v1"
        observations = list(run.observations.filter(projection_kind=projection).order_by("pk"))
        count = 0
        more_links = False
        next_cursor = None
        if owner_profile:
            from core.product_release_github_owner import integrate_owner

            for observation in observations:
                integrate_owner(observation)
                count += 1
        else:
            # Snapshot one consistent link chunk across all observations of this run so a later
            # observation cannot advance next_cursor past links unseen by an earlier observation.
            gh_link_qs = run.job.dossier_claim_links.select_related(
                "claim__event_dossier_source"
            ).order_by("pk")
            if after_link_id is not None:
                gh_link_qs = gh_link_qs.filter(pk__gt=after_link_id)
            if max_links is not None:
                fetched_gh = list(gh_link_qs[: max_links + 1])
                more_links = len(fetched_gh) > max_links
                gh_links = fetched_gh[:max_links]
                next_cursor = str(gh_links[-1].pk) if more_links and gh_links else None
            else:
                gh_links = list(gh_link_qs)
            for observation in observations:
                integrate_github_capture(
                    observation,
                    preloaded_links=gh_links,
                    has_more_links=more_links,
                )
                count += 1
        return {
            "observations": count,
            "dossiers": 0,
            "products_resolved": 0,
            "registration_failures": 0,
            "more_links": more_links,
            "next_cursor": next_cursor,
        }
    if run.job.targets.filter(target_role="model_collection").exists():
        from core.product_release_hf_collection import integrate_collection

        totals = {
            "observations": 0,
            "dossiers": 0,
            "products_resolved": 0,
            "registration_failures": 0,
            "more_links": False,
            "next_cursor": None,
        }
        for observation in run.observations.filter(projection_kind="hf-release-collection-v1").order_by("pk"):
            totals["observations"] += 1
            applied = integrate_collection(observation)
            if applied is None:
                totals["awaiting_identity"] = True
            else:
                totals["products_resolved"] += applied
        return totals
    link_qs = _acquisition_claim_links(run.job).order_by("pk")
    if after_link_id is not None:
        link_qs = link_qs.filter(pk__gt=after_link_id)
    if max_links is not None:
        fetched_links = list(link_qs[: max_links + 1])
        more_links = len(fetched_links) > max_links
        links = fetched_links[:max_links]
        next_cursor = str(links[-1].pk) if more_links and links else None
    else:
        links = list(link_qs)
        more_links = False
        next_cursor = None
    totals = {
        "observations": 0,
        "dossiers": 0,
        "products_resolved": 0,
        "registration_failures": 0,
        "more_links": more_links,
        "next_cursor": next_cursor,
    }
    canon_cache: dict = {}

    def _canonical(dossier_id):
        if dossier_id not in canon_cache:
            canon_cache[dossier_id] = canonical_dossier(dossier_id)
        return canon_cache[dossier_id]
    selected_search_repos = set()
    for observation in run.observations.all().order_by("pk"):
        exact = observation.projection_kind == "hf-release-exact-v1"
        parent = observation.projection_kind == "hf-release-parent-v1"
        expanded = observation.projection_kind == "hf-release-expanded-v1"
        socials = observation.projection_kind == "hf-release-socials-v1"
        if exact or expanded or parent:
            payload, _, _ = hf_exact_observation_documents(observation)
        elif socials:
            payload, _, _ = hf_socials_observation_documents(observation)
        else:
            payload, _, _ = hf_search_observation_documents(observation)
        request = observation.inputs.select_related("input_request").get().input_request
        repo = observation.source_identifier
        # An approved X-only Product may be this repository. Do not create a
        # competing identity before the existing verification path reconciles it.
        original_dossiers = {
            link.claim.event_dossier_source.event_dossier_id for link in links
        } if exact else set()
        dossier_ids = original_dossiers | {
            _canonical(pk).pk for pk in original_dossiers
        }
        if dossier_ids:
            list(models.EventDossier.objects.select_for_update().filter(
                pk__in=dossier_ids
            ).order_by("pk").values_list("pk", flat=True))
        prior_x_only = exact and models.ProductVerificationProposal.objects.filter(
            source_dossier_id__in=dossier_ids, review_status="approved",
            resolved_product__isnull=False, resolved_product__repo_id__isnull=True,
        ).exists()
        if exact and not prior_x_only and (more_links or after_link_id is not None):
            from django.db.models import Q as _Q

            job_raw_dossiers = models.EventDossierClaimCollectionJob.objects.filter(
                job=run.job
            ).values("claim__event_dossier_source__event_dossier_id")
            job_merged_dossiers = models.EventDossierClaimCollectionJob.objects.filter(
                job=run.job,
                claim__event_dossier_source__event_dossier__merged_into_id__isnull=False,
            ).values("claim__event_dossier_source__event_dossier__merged_into_id")
            prior_x_only = models.ProductVerificationProposal.objects.filter(
                _Q(source_dossier_id__in=job_raw_dossiers)
                | _Q(source_dossier_id__in=job_merged_dossiers),
                review_status="approved",
                resolved_product__isnull=False,
                resolved_product__repo_id__isnull=True,
            ).exists()
        search_followup = False
        if not exact and not socials and not expanded and not parent:
            normalized = repo.casefold()
            if normalized in selected_search_repos or len(selected_search_repos) < 3:
                selected_search_repos.add(normalized)
                search_followup = True
        seen_dossiers = set()
        eligible_dossiers = set()
        totals["observations"] += 1
        for link in links:
            source = link.claim.event_dossier_source
            dossier = _canonical(source.event_dossier_id)
            latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
            eligible = not latest or latest.outcome not in {"non_release", "scam"}
            if eligible:
                eligible_dossiers.add(dossier.pk)
            if dossier.pk not in seen_dossiers:
                event_source = attach_source(dossier.pk, observation_id=observation.pk)
                captured_claim = add_claim(
                    event_source.pk, claim_kind="release_context",
                    scope_key=f"hf_capture:{observation.pk}",
                    assertion_text=(f"Captured HF parent repository {repo}; the lineage claim remains source-reported"
                                    if parent else
                                    f"Captured HF publisher {repo} social links; ownership is unresolved"
                                    if socials else
                                    f"Captured HF repository {repo}; its release role is unresolved"),
                    source_excerpt=repo,
                    source_locator=f"https://huggingface.co/{repo}",
                    source_archive_id=request.archive_id,
                    extraction_version=observation.projection_kind,
                )
                if expanded:
                    from core.hf_metadata_client import REPO_ID
                    from core.measurement_taxonomy import digest

                    card = payload.get("cardData")
                    if isinstance(card, dict):
                        bases = card.get("base_model")
                        bases = [bases] if isinstance(bases, str) else bases if isinstance(bases, list) else []
                        relation = card.get("base_model_relation")
                        relation = relation if isinstance(relation, str) and len(relation) <= 64 else "unspecified"
                        parents = list(dict.fromkeys(
                            value for value in bases[:50] if isinstance(value, str) and REPO_ID.fullmatch(value)
                        ))
                        if len(parents) > 5:
                            add_claim(event_source.pk, claim_kind="release_context",
                                      scope_key=f"hf_base_model_limit:{observation.pk}",
                                      assertion_text=(f"The first five of at least {len(parents)} valid base-model references "
                                                      "are eligible for targeted parent lookup"),
                                      source_excerpt=repo, source_locator=f"https://huggingface.co/{repo}",
                                      source_archive_id=request.archive_id,
                                      extraction_version="hf-card-base-model-v1")
                        for index, parent_repo in enumerate(parents):
                            parent_claim = add_claim(
                                event_source.pk, claim_kind="release_context",
                                scope_key="hf_base_model:" + digest([parent_repo, relation]),
                                assertion_text=f"HF model card reports base model {parent_repo}; relation {relation}",
                                source_excerpt=parent_repo, source_locator=f"https://huggingface.co/{repo}",
                                source_archive_id=request.archive_id,
                                extraction_version="hf-card-base-model-v1",
                            )
                            if eligible and index < 5 and parent_repo.casefold() != repo.casefold():
                                import logging

                                try:
                                    with transaction.atomic():
                                        parent_job = queue_hf_lineage_parent(parent_claim.pk, observation.pk)
                                    if parent_job is not None:
                                        _dispatch_if_enabled(parent_job)
                                except SoftTimeLimitExceeded:
                                    raise
                                except Exception:
                                    totals["registration_failures"] += 1
                                    logging.getLogger(__name__).exception(
                                        "Parent metadata registration failed for claim %s", parent_claim.pk,
                                    )
                if expanded and eligible and payload.get("author"):
                    # The exact response can omit the owner. A later expanded
                    # receipt makes its original release finding actionable.
                    prior_capture = dossier.sources.filter(
                        collection_observation__projection_kind="hf-release-exact-v1",
                        collection_observation__source_identifier__iexact=repo,
                        collection_observation__product__isnull=False,
                    ).select_related(
                        "collection_observation__run__job", "collection_observation__product",
                    ).order_by("-collection_observation__observed_at").first()
                    if prior_capture is not None:
                        original = prior_capture.collection_observation
                        for original_link in _acquisition_claim_links(original.run.job).filter(
                            claim__scope_key__startswith="pulse-finding-v1:",
                        ).filter(
                            Q(claim__event_dossier_source__event_dossier_id=dossier.pk)
                            | Q(claim__event_dossier_source__event_dossier__merged_into_id=dossier.pk)
                        ):
                            if _canonical(original_link.claim.event_dossier_source.event_dossier_id).pk == dossier.pk:
                                totals["products_resolved"] += _revisit_acquired_pulse_finding(
                                    original_link.claim, original.product,
                                )
                seen_dossiers.add(dossier.pk)
                totals["dossiers"] += 1
                if exact and eligible:
                    import logging

                    try:
                        with transaction.atomic():
                            followup = queue_hf_expanded_capture(captured_claim.pk, observation.pk)
                        _dispatch_if_enabled(followup)
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception:
                        totals["registration_failures"] += 1
                        logging.getLogger(__name__).exception(
                            "Expanded metadata registration failed for capture %s", observation.pk,
                        )
                    try:
                        from core.product_release_hf_collection import queue_collection

                        with transaction.atomic():
                            collection_job = queue_collection(captured_claim.pk, observation.pk)
                        _dispatch_if_enabled(collection_job)
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception:
                        totals["registration_failures"] += 1
                        logging.getLogger(__name__).exception(
                            "Model-collection registration failed for capture %s", observation.pk,
                        )
                    try:
                        from core.product_release_hf_card import queue_card

                        with transaction.atomic():
                            card_job = queue_card(captured_claim.pk, observation.pk)
                        if card_job is not None:
                            _dispatch_if_enabled(card_job)
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception:
                        totals["registration_failures"] += 1
                        logging.getLogger(__name__).exception(
                            "Model-card registration failed for capture %s", observation.pk,
                        )
                if search_followup and eligible:
                    import logging

                    try:
                        with transaction.atomic():
                            followup = queue_hf_search_hit(captured_claim.pk, observation.pk)
                        _dispatch_if_enabled(followup)
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception:
                        totals["registration_failures"] += 1
                        logging.getLogger(__name__).exception(
                            "Exact search-hit registration failed for capture %s", observation.pk,
                        )
            if socials and eligible:
                totals["products_resolved"] += _resolve_candidate_from_socials(
                    dossier, link.claim, observation, payload
                )
            if parent and eligible and _retain_exact_hf_product(observation, payload, request.archive):
                observation.refresh_from_db(fields=["product"])
                link_source_reported_parent(link.claim, observation)
            if not exact:
                continue
            if not eligible:
                continue
            if not prior_x_only:
                product = _retain_exact_hf_product(observation, payload, request.archive)
                if product is not None:
                    totals["products_resolved"] += _revisit_acquired_pulse_finding(link.claim, product)
            if link.claim.reported_brand_id is None:
                import logging

                try:
                    with transaction.atomic():
                        publisher_job = queue_hf_publisher_socials(link.claim_id, observation.pk)
                    _dispatch_if_enabled(publisher_job)
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    totals["registration_failures"] += 1
                    logging.getLogger(__name__).exception(
                        "Publisher evidence registration failed for acquisition claim %s",
                        link.claim_id,
                    )
            if not source.post_id:
                if (source.collection_observation_id
                        and source.collection_observation.projection_kind == "hf-release-search-v1"):
                    totals["products_resolved"] += _resolve_official_search_result(
                        dossier, source.collection_observation, observation, payload
                    )
                continue
            # A report must independently select the same repository and name;
            # links found in the post alone may identify teachers or comparators.
            proposals = models.ProductVerificationProposal.objects.filter(
                source_dossier_id=dossier.pk, source_post_id=source.post_id,
                candidate_repo_id__iexact=repo, proposed_brand__isnull=False,
                review_status="pending", policy_version=POLICY_VERSION,
            ).values_list("pk", flat=True)
            for proposal_id in proposals:
                with transaction.atomic():
                    models.EventDossier.objects.select_for_update().get(pk=dossier.pk)
                    proposal = models.ProductVerificationProposal.objects.select_for_update(of=("self",)).select_related(
                        "account", "source_post", "proposed_brand"
                    ).get(pk=proposal_id)
                    now = timezone.now()
                    if (proposal.review_status != "pending"
                            or proposal.source_dossier_id != dossier.pk
                            or proposal.verification_claim_expires_at is not None
                            and proposal.verification_claim_expires_at > now
                            or not _normalized_identity(proposal.observed_name)
                            or _normalized_identity(proposal.observed_name)
                            != _normalized_identity(repo.split("/", 1)[1])):
                        continue
                    namespace = repo.split("/", 1)[0]
                    if not (_proposal_source_gate(proposal, namespace=namespace).qualifies
                            and evaluate_known_publisher(account=proposal.account,
                                brand=proposal.proposed_brand, namespace=namespace).qualifies):
                        continue
                    token = uuid.uuid4()
                    proposal.verification_claim_token = token
                    proposal.verification_claim_expires_at = now + timedelta(minutes=2)
                    proposal.save(update_fields=["verification_claim_token", "verification_claim_expires_at", "updated_at"])
                    totals["products_resolved"] += int(_finalize_known_publisher(
                        proposal.pk, token, HFMetadataResult("matched", payload)
                    ))
        if exact and eligible_dossiers:
            from core.source_metric_projection import retain_release_projection_followup

            retain_release_projection_followup(observation)
        if (prior_x_only and eligible_dossiers
                and models.ProductVerificationProposal.objects.filter(
                    source_dossier_id__in=eligible_dossiers, review_status="approved",
                    resolved_product__repo_id__iexact=repo,
                ).exists()):
            _retain_exact_hf_product(observation, payload, request.archive)
    return totals


from contextvars import ContextVar

_active_acquisition_integration: ContextVar[bool] = ContextVar(
    "active_acquisition_integration", default=False
)


def integrate_acquisition_run(run_id, *, deadline=None):
    """Apply saved evidence under the selected route's shared identity control."""
    from django.db import connection, transaction

    from monitor.pulse_processing import (
        identity_application,
        identity_application_active,
        identity_control_selected,
    )

    from django.conf import settings

    if _active_acquisition_integration.get() and settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
        # Never recurse into another run's integration while an outer
        # integration atomic block is active in background mode; defer to
        # background recovery so high-fanout jobs cannot explode O(N^3) or
        # break the outer transaction.
        result = _defer_acquisition_integration(run_id, "nested_deferred")
        dispatch_due_recovery()
        return result
    if not identity_control_selected():
        return _apply_acquisition_integration(run_id, deadline=deadline)
    if connection.in_atomic_block and not identity_application_active():
        # Registration may run inside a caller's transaction. Commit its
        # durable request before acquiring the global lock and any identity rows.
        result = _defer_acquisition_integration(run_id, "transaction_pending")
        transaction.on_commit(lambda: integrate_acquisition_run(run_id))
        return result
    with identity_application() as boundary:
        if boundary.status != "running":
            return _defer_acquisition_integration(run_id, boundary.status)
        return _apply_acquisition_integration(run_id, deadline=deadline)


def _defer_acquisition_integration(run_id, status):
    """Retain a recovery request without spending a registration-failure retry."""
    from core import models

    scope, _ = models.CollectionScopeRun.objects.get_or_create(
        run_id=run_id, scope_kind="release_integration", scope_key="post_capture",
        defaults={"phase": "release-integration-v1"},
    )
    # A completed run may have just gained a new source claim. Pending runs with an
    # active chunk cursor also reset cursor=None so an out-of-order concurrent link commit
    # with a lower BigAutoField pk cannot be skipped (attach_source/add_claim are idempotent).
    models.CollectionScopeRun.objects.filter(pk=scope.pk, outcome="complete").update(
        outcome="pending", execution_state="pending", coverage_state="pending",
        retry_at=None, cursor=None, enumeration_complete=False,
    )
    models.CollectionScopeRun.objects.filter(
        pk=scope.pk, outcome="pending", cursor__isnull=False,
    ).update(cursor=None)
    return {"status": status, "registration_failures": 0}


def _apply_acquisition_integration(run_id, *, deadline=None):
    """Reconcile a saved run with durable, finite follow-up retries."""
    from datetime import timedelta
    from time import monotonic

    from celery.exceptions import SoftTimeLimitExceeded
    from django.db import connection, transaction
    from django.utils import timezone

    from core import models

    effective_max_links = MAX_INTEGRATION_LINKS_PER_CHUNK
    if deadline is not None:
        rem = deadline - monotonic()
        if rem < 15.0:
            effective_max_links = min(effective_max_links, 2)
        elif rem < 30.0:
            effective_max_links = min(effective_max_links, 4)

    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('lock_timeout', '3000ms', true), "
                    "set_config('statement_timeout', '15000ms', true)"
                )
        scope, _ = models.CollectionScopeRun.objects.get_or_create(
            run_id=run_id, scope_kind="release_integration", scope_key="post_capture",
            defaults={"phase": "release-integration-v1"},
        )
        scope = models.CollectionScopeRun.objects.select_for_update().get(pk=scope.pk)
        if scope.outcome == "failed":
            return {"status": "retry_limit", "registration_failures": 0}
        if scope.outcome == "pending" and scope.retry_at and scope.retry_at > timezone.now():
            return {"status": "cooldown", "registration_failures": 0}
        from core.collection_identity import MappingBusy
        from core.product_identity_locks import ProductNameBusy
        from core.product_release_pipeline import ReleaseIdentityBusy

        after_link_id = (
            int(scope.cursor)
            if scope.cursor and scope.cursor.isascii() and scope.cursor.isdecimal()
            else None
        )
        try:
            token = _active_acquisition_integration.set(True)
            try:
                with transaction.atomic():
                    result = _integrate_acquisition_run(
                        run_id,
                        after_link_id=after_link_id,
                        max_links=effective_max_links,
                    )
            finally:
                _active_acquisition_integration.reset(token)
        except SoftTimeLimitExceeded:
            # Propagate cleanly so the outer atomic block rolls back without burning retry strikes
            # or attempting scope.save() inside an aborted transaction.
            raise
        except (ReleaseIdentityBusy, ProductNameBusy, MappingBusy):
            scope.outcome = "pending"
            scope.execution_state = "pending"
            scope.coverage_state = "partial"
            scope.retry_at = timezone.now() + timedelta(seconds=5)
            scope.error_code = "identity_busy"
            scope.enumeration_complete = False
            scope.save(update_fields=["outcome", "execution_state", "coverage_state", "retry_at", "error_code", "enumeration_complete"])
            return {"status": "busy", "registration_failures": 0}
        except Exception:
            import logging

            logging.getLogger(__name__).exception("Release integration failed for run %s", run_id)
            result = {"registration_failures": 1}
        if result.get("awaiting_identity") and not result["registration_failures"]:
            scope.outcome = "pending"
            scope.execution_state = "pending"
            scope.coverage_state = "partial"
            scope.retry_at = timezone.now() + timedelta(hours=6)
            scope.error_code = "awaiting_product_identity"
            scope.enumeration_complete = False
        elif result.get("more_links") and not result["registration_failures"]:
            # Fanout cap hit cleanly: persist cursor progress without burning retry strikes.
            scope.cursor = result.get("next_cursor")
            scope.outcome = "pending"
            scope.execution_state = "pending"
            scope.coverage_state = "partial"
            scope.retry_at = None
            scope.error_code = "claim_fanout_chunk"
            scope.enumeration_complete = False
            dispatch_due_recovery()
        elif result["registration_failures"]:
            scope.raw_count += 1
            scope.outcome = "failed" if scope.raw_count >= 3 else "pending"
            scope.execution_state = "failed" if scope.outcome == "failed" else "pending"
            scope.coverage_state = "unavailable" if scope.outcome == "failed" else "partial"
            scope.retry_at = None if scope.outcome == "failed" else timezone.now() + timedelta(hours=6)
            scope.error_code = "followup_registration_failed"
            scope.enumeration_complete = False
        else:
            scope.cursor = None
            scope.outcome = "complete"
            scope.execution_state = "completed"
            scope.coverage_state = "complete"
            scope.retry_at = None
            scope.error_code = None
            scope.enumeration_complete = True
        scope.save(update_fields=["cursor", "raw_count", "outcome", "execution_state", "coverage_state",
                                  "retry_at", "error_code", "enumeration_complete"])
        return {**result, "status": scope.outcome}


def _acquisition_claim_links(job):
    links = job.dossier_claim_links.select_related("claim__event_dossier_source")
    if job.job_key.startswith("release-hf-search:"):
        # Older sweeps treated supporting assertions as standalone reports.
        # Keep shared jobs available to their independently eligible claims.
        links = links.exclude(claim__scope_key__startswith=_PULSE_ASSERTION_SCOPE)
    return links


def _has_eligible_claim(job):
    """Recheck current decisions, including dossiers merged after queuing (bounded, U4)."""
    from core import models
    from core.product_release_pipeline import canonical_dossier

    links = list(_acquisition_claim_links(job).order_by("-pk")[:64])
    if not links:
        return False
    valid_links = []
    dossier_ids = set()
    for link in links:
        if job.source_id == "hf" and link.claim.scope_key.startswith("pulse-finding-v1:"):
            from core.product_release_dossiers import _read_pulse_packet

            try:
                packet = _read_pulse_packet(link.claim)
            except ValueError:
                continue
            if not _pulse_finding_allows_repository_search(packet["finding"]):
                continue
        if link.claim.scope_key.startswith("hf_name_lead:") and not _source_bound_raw_name(link.claim):
            continue
        dossier = canonical_dossier(link.claim.event_dossier_source.event_dossier_id)
        valid_links.append(dossier.pk)
        dossier_ids.add(dossier.pk)
    if not dossier_ids:
        return False
    latest_by_dossier: dict = {}
    for did, outcome in (
        models.EventDossierIntakeDecision.objects.filter(event_dossier_id__in=dossier_ids)
        .order_by("event_dossier_id", "-recorded_at", "-pk")
        .values_list("event_dossier_id", "outcome")
    ):
        latest_by_dossier.setdefault(did, outcome)
    return any(
        latest_by_dossier.get(did) not in {"non_release", "scam"} for did in valid_links
    )


def _provider_retry_at(response):
    import math
    from datetime import UTC, datetime, timedelta

    if not response.attempts:
        return None
    last = response.attempts[-1]
    delay = last.get("retry_delay_seconds")
    if delay is None:
        return None
    if not math.isfinite(delay):
        return datetime.max.replace(tzinfo=UTC)
    try:
        return datetime.fromisoformat(last["observed_at"]) + timedelta(seconds=delay)
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


def _fresh_exact_retry(job, provider_ready, now):
    """Keep an exact model lookup within its original intake window."""
    from datetime import timedelta

    from django.db.models import Max

    from core.release_chart_collection import FRESH_READING_WINDOW

    if provider_ready is None:
        return None
    intake = _acquisition_claim_links(job).filter(
        claim__scope_key__startswith="pulse-finding-v1:",
        claim__event_dossier_source__post__fetched_at__range=(now - FRESH_READING_WINDOW, now),
    ).aggregate(intake=Max("claim__event_dossier_source__post__fetched_at"))["intake"]
    if intake is None:
        return None
    retry_at = max(now + timedelta(seconds=30), provider_ready)
    return retry_at if retry_at < intake + FRESH_READING_WINDOW else None


def execute_hf_name_search(job_id, *, client):
    """Execute a finite, manually authorized job and retain each physical response."""
    from datetime import timedelta

    from django.db import transaction
    from django.utils import timezone

    from core import models
    from core.collection_capture import RequestCapture, link_request
    from core.collection_cursors import replace_scope_cursor_history
    from core.collection_jobs import set_job_state
    from core.collection_state import BusyJob, claim_job, fenced_run, finish_run
    from core.hf_metadata_client import HFMetadataClient
    from core.measurement_taxonomy import digest, require

    job = models.CollectionJob.objects.get(pk=job_id)
    require(job.source_id == "hf" and job.operation == "release_acquisition"
            and job.mode == "manual", "manual HF acquisition job required")
    links = list(job.dossier_claim_links.select_related("claim__event_dossier_source"))
    require(links, "acquisition needs a source claim")
    if not _has_eligible_claim(job):
        return {"run_id": None, "outcome": "excluded", "request_count": 0, "physical_requests": 0}
    if job.last_success_id:
        run = job.last_success
        integration = integrate_acquisition_run(run.pk)
        return {"run_id": str(run.pk), "outcome": "found", "request_count": run.request_count,
                "physical_requests": 0, "integration": integration}
    require(
        not job.last_attempt_id or job.last_attempt.error_code != "cursor_cycle",
        "cursor cycle requires a new reviewed search",
    )
    prior_attempts = models.CollectionAttempt.objects.filter(run__job=job).count()
    checkpointed = bool(job.last_attempt_id and job.last_attempt.completed_at is None
                        and job.last_attempt.scopes.filter(
        scope_kind="release_acquisition", scope_key="execution",
        outcome="found", enumeration_complete=True, cursor__isnull=True,
    ).exists())
    if prior_attempts >= 3 and not checkpointed:
        now = timezone.now()
        with transaction.atomic():
            current = models.CollectionJob.objects.select_for_update().get(pk=job.pk)
            if current.last_attempt_id != job.last_attempt_id or current.last_success_id:
                raise BusyJob("acquisition state changed during retry check")
            if current.active_run_id:
                active = models.CollectionRun.objects.select_for_update().get(pk=current.active_run_id)
                if active.status == "running" and active.lease_expires_at > now:
                    raise BusyJob("acquisition lease is still active")
                if active.scopes.filter(
                    scope_kind="release_acquisition", scope_key="execution", outcome="found",
                    enumeration_complete=True, cursor__isnull=True,
                ).exists():
                    raise BusyJob("acquisition has a completed checkpoint")
            set_job_state(current.pk, "paused", now=now)
            if current.last_attempt_id:
                models.CollectionRun.objects.filter(pk=current.last_attempt_id).update(
                    error_code="acquisition_retry_limit",
                )
        return {"run_id": str(job.last_attempt_id), "outcome": "retry_limit", "physical_requests": 0}
    claim = claim_job(job.pk, typed=True, manual_authorized=True)
    run = models.CollectionRun.objects.get(pk=claim.run_id)
    prior_requests = sum(run.attempts.exclude(pk=claim.attempt_id).values_list("actual_requests", flat=True))
    scope = run.scopes.get(scope_kind="release_acquisition", scope_key="execution")
    if scope.enumeration_complete and scope.outcome == "found" and scope.cursor is None:
        observations = list(run.observations.all())
        require(observations, "completed search checkpoint has no observations")
        for observation in observations:
            if observation.projection_kind in {"hf-release-exact-v1", "hf-release-expanded-v1", "hf-release-parent-v1"}:
                hf_exact_observation_documents(observation)
            elif observation.projection_kind == "hf-release-socials-v1":
                hf_socials_observation_documents(observation)
            else:
                hf_search_observation_documents(observation)
        finish_run(
            claim, typed=True, status="success", request_count=prior_requests,
            selected_count=len(observations), success_count=len(observations),
            physical_accounting_complete=True,
        )
        integration = integrate_acquisition_run(run.pk)
        return {"run_id": str(run.pk), "outcome": "found", "request_count": prior_requests,
                "physical_requests": 0, "integration": integration}
    seen_cursors = scope.recorded_cursors
    target = job.targets.get()
    hf = HFMetadataClient(client, max_requests=job.max_requests,
                          max_seconds=job.max_seconds, max_bytes=job.max_bytes,
                          max_total_bytes=job.max_bytes)
    hf.capture, hf.collection_scope = RequestCapture(claim), scope
    parent = target.target_role == "lineage_model"
    exact = target.target_role == "exact_model" or parent
    expanded = target.target_role == "expanded_model"
    socials = target.target_role == "publisher_socials"
    require(exact or expanded or socials or target.target_role == "name_search", "unsupported acquisition target")
    response = (hf.model_group(target.native_identifier, "detail") if exact else
                hf.model_group(target.native_identifier, "expanded") if expanded else
                hf.organization_socials(target.native_identifier) if socials else
                hf.search_models(target.native_identifier, limit=job.max_items, cursor=scope.cursor))
    outcome = response.outcome
    count = 0
    new_observations = 0
    cursor_cycle = bool(response.next_cursor and response.next_cursor in seen_cursors)
    accepted = response.outcome in {"ok", "partial_expansion"}
    if accepted:
        request_ids = [attempt.get("collection_request_id") for attempt in response.attempts
                       if attempt.get("http_status") == 200]
        require(len(request_ids) == 1, "search result requires one captured successful response")
        request = models.CollectionRequest.objects.select_related("archive").get(pk=request_ids[0])
        RequestCapture.response_metadata(request, cursor=response.next_cursor)
    with fenced_run(claim):
        if accepted:
            rows = [response.payload] if exact or expanded or socials else response.payload
            for position, row in enumerate(rows):
                native_id = (row.get("org") or row["user"]) if socials else row.get("id") or row["modelId"]
                projection = ("hf-release-socials-v1" if socials else "hf-release-expanded-v1" if expanded else
                              "hf-release-parent-v1" if parent else
                              "hf-release-exact-v1" if exact else "hf-release-search-v1")
                key = digest([projection, native_id.casefold(), digest(row)])
                observation, created = models.CollectionObservation.objects.get_or_create(
                    run=run, observation_key=key,
                    defaults={
                        "scope_run": scope, "source_identifier": native_id,
                        "source_subject_kind": "account" if socials else "model",
                        "observation_kind": "hf_release_socials" if socials else "hf_release_expanded" if expanded else "hf_release_exact" if exact else "hf_release_search",
                        "projection_kind": projection, "payload_sha256": digest(row),
                        "observed_at": request.received_at,
                        "processing_outcome": "partial_expansion" if response.outcome == "partial_expansion" else "unresolved",
                    },
                )
                require(observation.scope_run_id == scope.pk
                        and observation.source_identifier == native_id
                        and observation.payload_sha256 == digest(row),
                        "existing search observation differs")
                if created:
                    new_observations += 1
                    link_request(observation, request,
                                 role="hf_socials" if socials else "hf_expanded" if expanded else "hf_exact" if exact else "hf_search",
                                 row_locator=None if exact or expanded or socials else str(position))
                if exact and not parent:
                    from core.source_metric_projection import (
                        enqueue_authorized_release_projection,
                        retain_release_projection_followup,
                    )

                    enqueue_authorized_release_projection(claim, observation)
                    retain_release_projection_followup(observation)
                count += 1
            if not cursor_cycle:
                scope.cursor = response.next_cursor
                if response.next_cursor:
                    replace_scope_cursor_history(scope, [*seen_cursors, response.next_cursor])
            outcome = "cursor_cycle" if cursor_cycle else "incomplete" if response.next_cursor else "found" if run.observations.exists() else "empty"
        scope.outcome = outcome
        scope.error_code = None if outcome == "found" else outcome
        scope.enumeration_complete = accepted and response.next_cursor is None
        scope.raw_count += count
        scope.save(update_fields=["cursor", "outcome", "error_code", "enumeration_complete", "raw_count"])
        run.physical_bytes_received = sum(run.attempts.values_list("actual_response_bytes", flat=True))
        run.save(update_fields=["physical_bytes_received", "updated_at"])
        total_observations = run.observations.count()
        if accepted and total_observations:
            marker, marker_created = models.CollectionScopeRun.objects.get_or_create(
                run=run, scope_kind="release_integration", scope_key="post_capture",
                defaults={"phase": "release-integration-v1"},
            )
            if new_observations and not marker_created:
                marker = models.CollectionScopeRun.objects.select_for_update().get(pk=marker.pk)
                marker.cursor = None
                marker.outcome = "pending"
                marker.execution_state = "pending"
                marker.coverage_state = "pending"
                marker.retry_at = None
                marker.raw_count = 0
                marker.enumeration_complete = False
                marker.error_code = None
                marker.save(update_fields=["cursor", "outcome", "execution_state", "coverage_state", "retry_at",
                                           "raw_count", "enumeration_complete", "error_code"])
    success = outcome == "found"
    exhausted = prior_attempts + 1 >= 3 or cursor_cycle
    now = timezone.now()
    provider_ready = _provider_retry_at(response) if not success and not exhausted else None
    fresh_retry = _fresh_exact_retry(job, provider_ready, now) if target.target_role == "exact_model" else None
    fallback_retry = max(now + timedelta(hours=6), provider_ready or now)
    finish_run(
        claim, typed=True, status="success" if success else "failed" if exhausted else "partial",
        retry_at=None if success or exhausted else fresh_retry or fallback_retry,
        request_count=prior_requests + hf.requests,
        selected_count=total_observations, success_count=total_observations,
        error_code=None if success else outcome,
        physical_accounting_complete=all(a.get("http_status") is not None for a in response.attempts),
    )
    result = {"run_id": str(run.pk), "outcome": outcome, "request_count": prior_requests + hf.requests,
              "physical_requests": hf.requests}
    if fresh_retry:
        result["fresh_acquisition_retry_at"] = fresh_retry.isoformat()
    if expanded and accepted:
        result["metadata_coverage"] = response.outcome
    if accepted and total_observations:
        result["integration"] = integrate_acquisition_run(run.pk)
    return result


def drain_due_hf_acquisitions(*, client, limit=10, execute=False, job_ids=None, max_seconds=None):
    """Select a finite page of due HF or GitHub jobs; preview makes no calls."""
    from contextlib import contextmanager
    from datetime import timedelta
    from time import monotonic
    from uuid import UUID

    from django.db import OperationalError, connection, transaction
    from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Value, When
    from django.utils import timezone

    from core import models
    from core.collection_state import BusyJob, StaleClaim
    from core.source_metric_projection import drain_pending_projections

    if type(limit) is not int or not 1 <= limit <= 100 or type(execute) is not bool:
        raise ValueError("Drain limit must be 1..100 and execute must be boolean")
    deadline = monotonic() + max_seconds if max_seconds is not None else None
    if job_ids is not None:
        if not isinstance(job_ids, (list, tuple)) or not 1 <= len(job_ids) <= 100:
            raise ValueError("Select 1..100 job identities")
        try:
            job_ids = [UUID(str(value)) for value in job_ids]
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("Invalid job identity") from error

    @contextmanager
    def _bounded_read(cap_ms: int = 5000):
        """Run a short selection read under a restored statement_timeout; never held across HTTP."""
        if connection.vendor != "postgresql":
            yield
            return
        timeout_ms = cap_ms
        if deadline is not None:
            rem_ms = int((deadline - monotonic()) * 1000)
            timeout_ms = max(250, min(cap_ms, rem_ms))
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SHOW statement_timeout")
                previous_timeout = cursor.fetchone()[0]
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [f"{timeout_ms}ms"])
            yield
            # Restore only on the normal path; on any PG error (including 57014 statement_timeout),
            # atomic.__exit__ rolls back the transaction/savepoint and automatically reverts SET LOCAL.
            if not connection.needs_rollback:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous_timeout])

    def _safe_select(fn, default):
        if deadline is not None and monotonic() >= deadline:
            return default
        try:
            with _bounded_read():
                return fn()
        except OperationalError:
            import logging

            logging.getLogger(__name__).warning(
                "HF acquisition candidate selection timed out; skipping lane this turn", exc_info=True
            )
            return default

    now = timezone.now()
    # Invert priority sets to drive from indexed CollectionScopeRun partials instead of
    # correlated EXISTS scans across 13k+ CollectionJob rows. Filter strictly to eligible
    # ready release_acquisition jobs so other operations cannot crowd out the bounded slice.
    eligible_scope_job_filter = (
        Q(
            run__job__source_id__in=["hf", "github"],
            run__job__operation="release_acquisition",
            run__job__mode="manual",
            run__job__state="ready",
        )
        & (Q(run__job__active_run__isnull=True) | Q(run__job__active_run__lease_expires_at__lte=now))
    )
    int_scope_qs = models.CollectionScopeRun.objects.filter(
        eligible_scope_job_filter,
        Q(retry_at__isnull=True) | Q(retry_at__lte=now),
        scope_kind="release_integration",
        outcome="pending",
    )
    proj_scope_qs = models.CollectionScopeRun.objects.filter(
        eligible_scope_job_filter,
        scope_kind="numeric_projection",
        outcome="pending",
    )
    if job_ids is not None:
        int_scope_qs = int_scope_qs.filter(run__job_id__in=job_ids)
        proj_scope_qs = proj_scope_qs.filter(run__job_id__in=job_ids)

    def _collect_unique_job_ids(scope_qs, order_fields, cap: int = 200):
        found: set = set()
        for jid in scope_qs.order_by(*order_fields).values_list("run__job_id", flat=True)[: cap * 3]:
            found.add(jid)
            if len(found) >= cap:
                break
        return found

    pending_integration_job_ids = _safe_select(
        lambda: _collect_unique_job_ids(int_scope_qs, ("retry_at", "run_id", "pk")),
        set(),
    )
    pending_projection_job_ids = _safe_select(
        lambda: _collect_unique_job_ids(proj_scope_qs, ("run_id", "pk")),
        set(),
    )
    int_scope_possibly_truncated = len(pending_integration_job_ids) >= 200

    recent_link_job_ids: set = set()
    recent_capture_job_ids: set = set()
    recent_int_ids: set = set()
    if limit > 1:
        from core.release_chart_collection import FRESH_READING_WINDOW

        # Invert recent_links starting from EventDossierClaimCollectionJob joined to recent
        # posts inside FRESH_READING_WINDOW so busy non-release harvest bursts (>500 posts)
        # cannot crowd out fresh release acquisition jobs.
        recent_links_base = models.EventDossierClaimCollectionJob.objects.filter(
            claim__event_dossier_source__post__fetched_at__range=(now - FRESH_READING_WINDOW, now),
            job__source_id__in=["hf", "github"],
            job__operation="release_acquisition",
            job__mode="manual",
            job__state="ready",
        )
        if job_ids is not None:
            recent_links_base = recent_links_base.filter(job_id__in=job_ids)
        recent_link_job_ids = _safe_select(
            lambda: set(recent_links_base.values_list("job_id", flat=True).distinct()[:200]),
            set(),
        )
        if recent_link_job_ids:
            # Query due pending integrations for fresh release jobs directly (never intersected
            # with a truncated global 200 set) and include them in pending_integration_job_ids.
            recent_int_ids = _safe_select(
                lambda: set(
                    int_scope_qs.filter(run__job_id__in=recent_link_job_ids)
                    .values_list("run__job_id", flat=True)
                    .distinct()
                ),
                set(),
            )
            pending_integration_job_ids |= recent_int_ids
            if job_ids is None:
                recent_capture_job_ids = _safe_select(
                    lambda: set(
                        recent_links_base.exclude(
                            job__job_key__startswith="release-hf-search:",
                            claim__scope_key__startswith=_PULSE_ASSERTION_SCOPE,
                        )
                        .values_list("job_id", flat=True)
                        .distinct()[:200]
                    ),
                    set(),
                )

    def _has_due_pending_integration(candidate_job) -> bool:
        if candidate_job.pk in pending_integration_job_ids:
            return True
        if not int_scope_possibly_truncated:
            return False
        return bool(
            _safe_select(
                lambda: int_scope_qs.filter(run__job_id=candidate_job.pk).exists(),
                False,
            )
        )

    qs = (
        models.CollectionJob.objects.filter(
            source_id__in=["hf", "github"],
            operation="release_acquisition",
            mode="manual",
            state="ready",
        )
        .annotate(
            projection_pending=Case(
                When(pk__in=pending_projection_job_ids, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
            integration_pending=Case(
                When(pk__in=pending_integration_job_ids, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .filter(
            Q(last_success__isnull=True)
            | Q(pk__in=pending_projection_job_ids)
            | Q(pk__in=pending_integration_job_ids),
        )
        .filter(
            Q(next_retry_at__isnull=True)
            | Q(next_retry_at__lte=now)
            | Q(pk__in=pending_integration_job_ids)
        )
        .filter(Q(active_run__isnull=True) | Q(active_run__lease_expires_at__lte=now))
    )
    claim_links = models.EventDossierClaimCollectionJob.objects.filter(job_id=OuterRef("pk"))
    if job_ids is not None:
        qs = qs.filter(pk__in=job_ids)
    else:
        independent_links = claim_links.exclude(claim__scope_key__startswith=_PULSE_ASSERTION_SCOPE)
        qs = qs.filter(
            ~Q(job_key__startswith="release-hf-search:")
            | Exists(independent_links)
            | Q(pk__in=pending_integration_job_ids)
        )
    jobs = (
        qs.exclude(targets__target_role="registration_sweep")
        .filter(
            ~Q(last_attempt__status="failed")
            | Q(pk__in=pending_projection_job_ids)
            | Q(pk__in=pending_integration_job_ids)
        )
        .order_by("created_at", "pk")
    )
    from monitor.pulse_processing import identity_control_selected

    stopped = False
    if identity_control_selected():
        from monitor.pulse_control import read_status

        stopped = read_status()["status"] in {"stopped", "stop_requested", "unavailable"}
    capture_page_size = max(limit * 10, 50)
    if stopped and job_ids is None:
        raw_stopped_jobs = _safe_select(
            lambda: list(jobs.exclude(pk__in=pending_integration_job_ids)[:capture_page_size]),
            [],
        )
        ordered_jobs = [job for job in raw_stopped_jobs if not _has_due_pending_integration(job)]
    elif limit > 1:
        recent_jobs = jobs.filter(pk__in=recent_int_ids) if recent_int_ids else jobs.none()

        def eligible_integrations(candidates_qs):
            candidates = _safe_select(lambda: list(candidates_qs[:25]), [])
            for candidate in candidates:
                if _has_eligible_claim(candidate):
                    yield candidate
                elif execute:
                    models.CollectionScopeRun.objects.filter(
                        Q(retry_at__isnull=True) | Q(retry_at__lte=now),
                        run__job=candidate, scope_kind="release_integration", outcome="pending",
                    ).update(retry_at=now + timedelta(hours=6), error_code="source_excluded")

        def fair_jobs():
            selected = set()
            recent = next(eligible_integrations(recent_jobs), None) if recent_int_ids else None
            if recent is not None:
                selected.add(recent.pk)
                yield recent
            captures = jobs.filter(last_success__isnull=True).exclude(pk__in=pending_integration_job_ids)
            fallback = None
            if job_ids is None and recent_capture_job_ids:
                recent_cap_candidates = _safe_select(
                    lambda: list(captures.filter(pk__in=recent_capture_job_ids)[:25]),
                    [],
                )
                fresh = next(
                    (
                        job
                        for job in recent_cap_candidates
                        if not _has_due_pending_integration(job) and _has_eligible_claim(job)
                    ),
                    None,
                )
                if fresh is not None:
                    # Snapshot fallback candidates inside a bounded read BEFORE yielding fresh
                    # so no server-side DB cursor stays open across HTTP capture calls.
                    fallback = _safe_select(
                        lambda: list(captures.exclude(pk=fresh.pk)[:capture_page_size]),
                        [],
                    )
                    selected.add(fresh.pk)
                    yield fresh
            # Keep a turn for already-queued zero-HTTP numeric projections.
            proj_only_ids = pending_projection_job_ids - pending_integration_job_ids - selected
            if proj_only_ids:
                proj_candidates = _safe_select(
                    lambda: list(jobs.filter(pk__in=proj_only_ids)[:25]),
                    [],
                )
                proj_candidate = next((job for job in proj_candidates if _has_eligible_claim(job)), None)
                if proj_candidate is not None:
                    selected.add(proj_candidate.pk)
                    yield proj_candidate
            # Keep a turn for older saved integration alongside new captures.
            if pending_integration_job_ids and (recent is None or limit > 2):
                older_ids = (
                    (pending_integration_job_ids - recent_int_ids - selected)
                    if recent is not None
                    else (pending_integration_job_ids - selected)
                )
                if older_ids:
                    older = next(eligible_integrations(jobs.filter(pk__in=older_ids)), None)
                    if older is not None:
                        selected.add(older.pk)
                        yield older
            fallback_rows = (
                fallback
                if fallback is not None
                else _safe_select(lambda: list(captures[:capture_page_size]), [])
            )
            for job in fallback_rows:
                if job.pk not in selected and not _has_due_pending_integration(job):
                    selected.add(job.pk)
                    yield job
            remaining_proj_ids = pending_projection_job_ids - pending_integration_job_ids - selected
            if remaining_proj_ids:
                for job in _safe_select(
                    lambda: list(jobs.filter(pk__in=remaining_proj_ids)[:capture_page_size]),
                    [],
                ):
                    if job.pk not in selected:
                        selected.add(job.pk)
                        yield job
            remaining_int_ids = pending_integration_job_ids - selected
            if remaining_int_ids:
                yield from eligible_integrations(jobs.filter(pk__in=remaining_int_ids))

        ordered_jobs = fair_jobs()
    else:
        ordered_jobs = _safe_select(lambda: list(jobs[:capture_page_size]), [])
    rows = []
    skipped_excluded = 0
    for job in ordered_jobs:
        if deadline is not None and monotonic() >= deadline:
            break
        if deadline is not None and execute and (deadline - monotonic()) < 6.0 and rows:
            break
        if not _has_eligible_claim(job):
            skipped_excluded += 1
            continue
        if not execute:
            result = {"outcome": "due", "physical_requests": 0,
                      "projection_pending": job.projection_pending}
        else:
            try:
                if job.integration_pending and job.active_run_id is None:
                    pending_scope = models.CollectionScopeRun.objects.filter(
                        Q(retry_at__isnull=True) | Q(retry_at__lte=now),
                        run__job=job, scope_kind="release_integration", outcome="pending",
                    ).order_by("pk").first()
                    result = {"outcome": "integration_only", "physical_requests": 0}
                    if pending_scope is not None:
                        result["run_id"] = str(pending_scope.run_id)
                        result["integration"] = integrate_acquisition_run(
                            pending_scope.run_id, deadline=deadline
                        )
                elif job.projection_pending and not job.integration_pending and (
                    job.last_success_id is not None
                    or (job.last_attempt_id and job.last_attempt.status == "failed")
                ):
                    result = {"outcome": "projection_only", "physical_requests": 0}
                else:
                    if job.source_id == "github":
                        if job.targets.filter(target_role="publisher_profile").exists():
                            from core.product_release_github_owner import execute_owner

                            result = execute_owner(job.pk, client=client)
                        else:
                            result = execute_github_repository(job.pk, client=client)
                    elif job.targets.filter(target_role="model_collection").exists():
                        from core.product_release_hf_collection import execute_collection

                        result = execute_collection(job.pk, client=client)
                    elif job.targets.filter(target_role="model_card").exists():
                        from core.product_release_hf_card import execute_card

                        result = execute_card(job.pk, client=client)
                    else:
                        result = execute_hf_name_search(job.pk, client=client)
            except BusyJob:
                result = {"outcome": "busy", "physical_requests": 0}
            if result["outcome"] in {"found", "projection_only"}:
                try:
                    result["projection"] = drain_pending_projections(job.pk)
                except (BusyJob, StaleClaim):
                    result["projection"] = {"pending": True, "outcome": "busy"}
                except ValueError as error:
                    if str(error) != "metric collection is already running":
                        raise
                    result["projection"] = {"pending": True, "outcome": "busy"}
        rows.append({"job_id": str(job.pk), **result})
        if len(rows) == limit:
            break
    return {"selected": len(rows), "provider_calls": sum(row["physical_requests"] for row in rows),
            "skipped_excluded": skipped_excluded, "jobs": rows}


def _pulse_finding_allows_repository_search(finding):
    """Use explicit release evidence to stop closed model repository recovery."""
    import re

    from core.product_release_findings import MODEL_CATEGORIES

    name = finding.get("observed_name")
    if finding.get("category") not in MODEL_CATEGORIES or not name:
        return False
    # A missing weights link or an API announcement alone leaves openness
    # unknown. Require a statement that names this offering as closed.
    closed = re.compile(
        rf"(?<![\w.-]){re.escape(name)}(?![\w.-])\s+"
        r"(?:is|remains|will remain)\s+(?:a\s+)?(?:closed[- ]source|closed[- ]weight|proprietary)"
        r"\b",
        re.IGNORECASE,
    )
    return not any(closed.search(row["source_excerpt"]) for row in finding.get("assertions", ()))


def _source_bound_hf_repo(claim):
    """Resolve a selected source’s repository through a literal Hub link or its verified provider listing."""
    from core.collection_capture import read_document
    from core.hf_metadata_client import REPO_ID
    from core.product_verification import _repo_from_hf_url, source_repo_evidence

    post = claim.event_dossier_source.post
    if post is None:
        from core.product_release_github_readme import readme_claim_repo
        return readme_claim_repo(claim)
    candidates = []
    packet = None
    if claim.source_locator:
        candidates.append(_repo_from_hf_url(claim.source_locator))
    if claim.source_archive_id:
        packet = read_document(claim.source_archive)
        if isinstance(packet, dict) and isinstance(packet.get("record"), dict):
            candidates.append(packet["record"].get("candidate_repo_id"))
        if isinstance(packet, dict) and isinstance(packet.get("finding"), dict):
            candidates.append(packet["finding"].get("candidate_repo_id"))
    candidates = [value for value in candidates if value]
    if (isinstance(packet, dict) and packet.get("schema") == "pulse-release-intake-v1"
            and isinstance(finding := packet.get("finding"), dict)):
        from core.classified_product_releases import (
            finding_hf_repository_links,
            printed_hf_repositories,
        )

        if not _pulse_finding_allows_repository_search(finding):
            return None
        printed = printed_hf_repositories(post, finding)
        repos = finding_hf_repository_links(post, finding) | printed
        if not repos and not candidates:
            from core.reported_hosted_model_versions import saved_hosted_repository

            return saved_hosted_repository(claim, finding)
        if len({repo.casefold() for repo in repos}) != 1:
            return None
        if candidates:
            native = {repo.casefold() for repo in repos}
            return next((repo for repo in candidates if isinstance(repo, str) and repo.casefold() in native), None)
        if printed:
            return min(printed)
        # A single finding and singleton source link may imply a target with an exact title.
        from core.models import EventDossierClaim
        anchors = EventDossierClaim.objects.filter(
            event_dossier_source__post_id=post.pk, extraction_version=claim.extraction_version,
            scope_key__startswith="pulse-finding-v1:",
        ).values_list("scope_key", flat=True).distinct()[:2]
        return min(repos) if len(list(anchors)) == 1 else None
    for repo in candidates:
        if (isinstance(repo, str) and REPO_ID.fullmatch(repo)
                and source_repo_evidence(post, repo)["exact_hf_repo_link"]):
            return repo
    return None


def link_source_reported_parent(claim, parent_observation):
    """Append a source-attributed Product reference, without reviewing lineage."""
    from django.db import transaction

    from core import models
    from core.event_dossiers import add_claim, attach_source
    from core.hf_metadata_client import REPO_ID
    from core.measurement_taxonomy import digest, require
    from core.product_release_pipeline import canonical_dossier

    source = claim.event_dossier_source
    require(source.collection_observation_id is not None
            and claim.extraction_version == "hf-card-base-model-v1",
            "captured base-model claim required")
    expanded = source.collection_observation
    require(expanded.projection_kind == "hf-release-expanded-v1", "expanded model capture required")
    row, _, _ = hf_exact_observation_documents(expanded)
    parent_row, _, _ = hf_exact_observation_documents(parent_observation)
    require(parent_observation.projection_kind in {"hf-release-exact-v1", "hf-release-parent-v1"}
            and parent_observation.product_id is not None, "resolved exact parent capture required")
    parent_product = parent_observation.product
    repo = claim.source_excerpt
    card = row.get("cardData") if isinstance(row.get("cardData"), dict) else {}
    bases = card.get("base_model")
    bases = [bases] if isinstance(bases, str) else bases if isinstance(bases, list) else []
    relation = card.get("base_model_relation")
    relation = relation if isinstance(relation, str) and len(relation) <= 64 else "unspecified"
    require(isinstance(repo, str) and REPO_ID.fullmatch(repo) and repo in bases[:50]
            and claim.scope_key == "hf_base_model:" + digest([repo, relation])
            and (parent_product.repo_id or "").casefold() == repo.casefold()
            and parent_observation.source_identifier.casefold() == repo.casefold()
            and (parent_row.get("id") or parent_row.get("modelId", "")).casefold() == repo.casefold()
            and expanded.source_identifier.casefold() != repo.casefold(),
            "parent identity differs from captured source evidence")
    dossier = canonical_dossier(source.event_dossier_id)
    with transaction.atomic():
        dossier = models.EventDossier.objects.select_for_update().get(pk=dossier.pk)
        require(dossier.merged_into_id is None, "dossier changed during lineage resolution")
        latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
        require(not latest or latest.outcome not in {"non_release", "scam"}, "excluded release")
        locked = {item.pk: item for item in models.CollectionObservation.objects.select_for_update().filter(
            pk__in=[expanded.pk, parent_observation.pk],
        ).order_by("pk")}
        expanded = locked[expanded.pk]
        locked_parent = locked[parent_observation.pk]
        require(locked_parent.product_id == parent_product.pk
                and locked_parent.source_identifier.casefold() == repo.casefold()
                and locked_parent.projection_kind == parent_observation.projection_kind,
                "parent observation changed during lineage resolution")
        child_id = models.Product.objects.filter(repo_id=expanded.source_identifier).values_list("pk", flat=True).first()
        product_ids = {parent_product.pk}
        if child_id is not None:
            product_ids.add(child_id)
        if expanded.product_id is not None:
            product_ids.add(expanded.product_id)
        products = {item.pk: item for item in models.Product.objects.select_for_update().filter(
            pk__in=product_ids,
        ).order_by("pk")}
        require(parent_product.pk in products and (products[parent_product.pk].repo_id or "").casefold() == repo.casefold(),
                "parent Product identity changed during lineage resolution")
        if expanded.product_id is not None:
            require(expanded.product_id in products
                    and (products[expanded.product_id].repo_id or "").casefold() == expanded.source_identifier.casefold(),
                    "child observation has conflicting Product identity")
        child = products.get(child_id)
        if child is not None:
            require((child.repo_id or "").casefold() == expanded.source_identifier.casefold()
                    and child.pk != parent_product.pk and expanded.product_id in (None, child.pk),
                    "child observation has conflicting Product identity")
            if expanded.product_id is None:
                expanded.product = child
                expanded.save(update_fields=["product", "updated_at"])
        canonical_source = attach_source(dossier.pk, observation_id=expanded.pk)
        request = expanded.inputs.select_related("input_request").get().input_request
        return add_claim(
            canonical_source.pk, claim_kind="release_context",
            scope_key="hf_base_product:" + digest([repo, relation, str(parent_product.product_key)]),
            assertion_text=f"HF model card reports base model {repo}; relation {relation}", source_excerpt=repo,
            source_locator=f"https://huggingface.co/{expanded.source_identifier}", source_archive_id=request.archive_id,
            reported_product_id=parent_product.pk, extraction_version="hf-base-product-v1",
        )


def queue_hf_lineage_parent(claim_id, expanded_observation_id):
    """Reuse saved exact parent evidence or register one nonrecursive lookup."""
    from django.db import transaction

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.event_dossiers import add_claim, attach_source
    from core.hf_metadata_client import REPO_ID
    from core.measurement_taxonomy import digest, require
    from core.product_release_pipeline import canonical_dossier

    observation = models.CollectionObservation.objects.select_related("run__job").get(pk=expanded_observation_id)
    require(observation.projection_kind == "hf-release-expanded-v1", "expanded model capture required")
    row, _, _ = hf_exact_observation_documents(observation)
    claim = models.EventDossierClaim.objects.select_related("event_dossier_source").get(pk=claim_id)
    require(claim.event_dossier_source.collection_observation_id == observation.pk
            and claim.claim_kind_reference.code == "release_context"
            and claim.extraction_version == "hf-card-base-model-v1", "captured base-model claim required")
    card = row.get("cardData") if isinstance(row.get("cardData"), dict) else {}
    bases = card.get("base_model")
    bases = [bases] if isinstance(bases, str) else bases if isinstance(bases, list) else []
    repo = claim.source_excerpt
    relation = card.get("base_model_relation")
    relation = relation if isinstance(relation, str) and len(relation) <= 64 else "unspecified"
    require(isinstance(repo, str) and REPO_ID.fullmatch(repo) and repo in bases[:50]
            and repo.casefold() != observation.source_identifier.casefold()
            and claim.scope_key == "hf_base_model:" + digest([repo, relation]),
            "parent claim differs from captured metadata")
    dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    require(not latest or latest.outcome not in {"non_release", "scam"}, "excluded release")
    product = models.Product.objects.filter(repo_id=repo).first()
    if product is not None:
        saved = models.CollectionObservation.objects.filter(
            product=product, run__job__source_id="hf", run__job__operation="release_acquisition",
            run__status="success", projection_kind__in=["hf-release-exact-v1", "hf-release-parent-v1"],
            source_identifier__iexact=repo, status="ok",
        ).order_by("-observed_at", "-pk").first()
        if saved is not None:
            hf_exact_observation_documents(saved)
            link_source_reported_parent(claim, saved)
            if models.EventDossierSource.objects.filter(
                event_dossier=dossier, collection_observation=saved,
            ).exists():
                return None
            source = attach_source(dossier.pk, observation_id=saved.pk)
            request = saved.inputs.select_related("input_request").get().input_request
            add_claim(source.pk, claim_kind="release_context", scope_key=f"hf_parent_reused:{saved.pk}",
                      assertion_text=f"Reused saved exact HF parent repository {repo}; lineage remains source-reported",
                      source_excerpt=repo, source_locator=f"https://huggingface.co/{repo}",
                      source_archive_id=request.archive_id, extraction_version="hf-release-parent-v1")
            return None
    key = digest(["release-hf-parent-v1", repo.casefold()])
    with transaction.atomic():
        job = register_job(
            job_key="release-hf-parent:" + key, source=models.DataSource.objects.get(pk="hf"),
            purpose="content", operation="release_acquisition", mode="manual", definition={"version": 2, "options": {}},
            settings={"owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                      "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 1},
            targets=[{"target_key": key, "native_identifier": repo, "target_kind": "model",
                      "target_role": "lineage_model", "resolution_state": "unresolved",
                      "gap_reason": "source_reported_parent"}],
        )
        link_claim_to_job(claim.pk, job.pk)
        if job.state == "paused" and not job.runs.exists():
            job = set_job_state(job.pk, "ready")
    if job.last_success_id:
        integrate_acquisition_run(job.last_success_id)
    return job


def queue_hf_expanded_capture(claim_id, exact_observation_id):
    """Register a bounded metadata expansion using a retained exact capture."""
    from django.db import transaction

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.measurement_taxonomy import digest, require
    from core.product_release_pipeline import canonical_dossier

    observation = models.CollectionObservation.objects.select_related("run__job").get(pk=exact_observation_id)
    require(observation.projection_kind == "hf-release-exact-v1", "exact model capture required")
    hf_exact_observation_documents(observation)
    claim = models.EventDossierClaim.objects.select_related("event_dossier_source").get(pk=claim_id)
    require(claim.event_dossier_source.collection_observation_id == observation.pk
            and claim.scope_key == f"hf_capture:{observation.pk}", "exact capture claim required")
    dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    require(not latest or latest.outcome not in {"non_release", "scam"}, "excluded release")
    repo = observation.source_identifier
    key = digest(["release-hf-expanded-v1", repo])
    with transaction.atomic():
        job = register_job(
            job_key="release-hf-expanded:" + key,
            source=models.DataSource.objects.get(pk="hf"), purpose="content",
            operation="release_acquisition", mode="manual", definition={"version": 2, "options": {}},
            settings={"owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                      "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 1},
            targets=[{"target_key": key, "native_identifier": repo, "target_kind": "model",
                      "target_role": "expanded_model", "resolution_state": "unresolved",
                      "gap_reason": "unresolved_product_identity"}],
        )
        link_claim_to_job(claim.pk, job.pk)
        if job.state == "paused" and not job.runs.exists():
            job = set_job_state(job.pk, "ready")
    if job.last_success_id:
        integrate_acquisition_run(job.last_success_id)
    return job


def queue_hf_search_hit(claim_id, search_observation_id):
    """Queue exact metadata for one retained search hit, without asserting identity."""
    from django.db import transaction

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.hf_metadata_client import REPO_ID
    from core.measurement_taxonomy import digest, require
    from core.product_release_pipeline import canonical_dossier

    observation = models.CollectionObservation.objects.select_related("run__job").get(pk=search_observation_id)
    hf_search_observation_documents(observation)
    require(observation.run.status in {"success", "partial", "failed"}, "saved search page required")
    claim = models.EventDossierClaim.objects.select_related("event_dossier_source").get(pk=claim_id)
    require(claim.event_dossier_source.collection_observation_id == observation.pk
            and claim.scope_key == f"hf_capture:{observation.pk}", "search hit claim required")
    dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    linked_ids = observation.run.job.dossier_claim_links.values_list(
        "claim__event_dossier_source__event_dossier_id", flat=True
    )
    require(any(canonical_dossier(pk).pk == dossier.pk for pk in linked_ids),
            "search was not linked to this dossier")
    latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    require(not latest or latest.outcome not in {"non_release", "scam"}, "excluded release")
    repo = observation.source_identifier
    require(REPO_ID.fullmatch(repo), "invalid repository identity")
    key = digest(["release-hf-exact-v1", repo])
    with transaction.atomic():
        job = register_job(
            job_key="release-hf-exact:" + key,
            source=models.DataSource.objects.get(pk="hf"), purpose="content",
            operation="release_acquisition", mode="manual", definition={"version": 2, "options": {}},
            settings={"owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                      "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 10},
            targets=[{"target_key": key, "native_identifier": repo, "target_kind": "model",
                      "target_role": "exact_model", "resolution_state": "unresolved",
                      "gap_reason": "unresolved_product_identity"}],
        )
        link_claim_to_job(claim.pk, job.pk)
        if job.state == "paused" and not job.runs.exists():
            job = set_job_state(job.pk, "ready")
    if job.last_success_id:
        integrate_acquisition_run(job.last_success_id)
    return job


def queue_hf_publisher_socials(claim_id, exact_observation_id):
    """Register a shared, bounded publisher-link lookup from captured repo evidence."""
    from django.db import transaction

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.hf_metadata_client import NAMESPACE
    from core.measurement_taxonomy import digest, require
    from core.product_release_pipeline import canonical_dossier

    observation = models.CollectionObservation.objects.select_related("run__job").get(pk=exact_observation_id)
    hf_exact_observation_documents(observation)
    require(observation.run.job.dossier_claim_links.filter(claim_id=claim_id).exists(),
            "publisher lookup requires the original acquisition claim")
    claim = models.EventDossierClaim.objects.select_related("event_dossier_source").get(pk=claim_id)
    dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    require(not latest or latest.outcome not in {"non_release", "scam"}, "excluded release")
    namespace = observation.source_identifier.split("/", 1)[0]
    require(NAMESPACE.fullmatch(namespace), "invalid publisher namespace")
    key = digest(["release-hf-publisher-socials-v1", namespace])
    with transaction.atomic():
        job = register_job(
            job_key="release-hf-socials:" + key,
            source=models.DataSource.objects.get(pk="hf"), purpose="content",
            operation="release_acquisition", mode="manual", definition={"version": 2, "options": {}},
            settings={"owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                      "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 1},
            targets=[{"target_key": key, "native_identifier": namespace, "target_kind": "account",
                      "target_role": "publisher_socials", "resolution_state": "unresolved",
                      "gap_reason": "unverified_publisher"}],
        )
        link_claim_to_job(claim.pk, job.pk)
        if job.state == "paused" and not job.runs.exists():
            job = set_job_state(job.pk, "ready")
    if job.last_success_id:
        integrate_acquisition_run(job.last_success_id)
    return job


def _source_bound_raw_name(claim):
    """Recompute the deterministic lead from the current saved source text."""
    from core.product_release_intake import raw_versioned_name_leads

    post = claim.event_dossier_source.post
    if post is None or not post.text:
        return None
    for lead in raw_versioned_name_leads(post.text):
        if lead["term"] == claim.assertion_text:
            return lead["term"]
    return None


def github_exact_observation_documents(observation):
    """Resolve an exact public repository from its original checked response."""
    from core.collection_capture import read_document
    from core.github_metadata_client import GitHubMetadataClient
    from core.measurement_taxonomy import digest, require

    run, scope = observation.run, observation.scope_run
    require(observation.projection_kind == "github-release-exact-v1"
            and run.job.source_id == "github" and run.job.operation == "release_acquisition"
            and scope is not None and scope.run_id == run.pk
            and scope.scope_kind == "release_acquisition", "GitHub observation ownership mismatch")
    links = list(observation.inputs.select_related("input_request__archive", "input_request__attempt"))
    require(len(links) == 1, "GitHub observation needs one captured response")
    link = links[0]
    request = link.input_request
    require(link.input_role == "github_exact" and request is not None
            and request.scope_run_id == scope.pk and request.attempt.run_id == run.pk
            and request.transport_outcome == "received" and request.http_status == 200
            and request.archive_id is not None and link.input_sha256 == request.archive.content_sha256,
            "GitHub response ownership or checksum mismatch")
    target = run.job.targets.get(target_role="exact_repository")
    require(request.endpoint_url == GitHubMetadataClient.repo_url(target.native_identifier),
            "GitHub response endpoint or target mismatch")
    row = read_document(request.archive)
    require(isinstance(row, dict) and row.get("private") is False
            and isinstance(row.get("full_name"), str)
            and row["full_name"].casefold() == target.native_identifier.casefold()
            and type(row.get("id")) is int and str(row["id"]) == observation.source_identifier
            and digest(row) == observation.payload_sha256, "GitHub repository identity or content changed")
    return row, {"kind": "repository"}, {}


def link_reviewed_github_product(observation, row):
    """Reuse a uniquely reviewed dedicated mapping without creating a review."""
    from core import models
    from core.collection_identity import DEDICATED_ROLES, qualified_catalog_ownership
    from monitor.pulse_processing import identity_application_active, identity_control_selected

    if identity_control_selected() and not identity_application_active():
        from core.product_release_pipeline import ReleaseIdentityBusy

        raise ReleaseIdentityBusy("Pulse identity control must guard GitHub mapping")
    owner_id = row.get("owner", {}).get("id") if isinstance(row.get("owner"), dict) else None
    if type(owner_id) is not int or owner_id <= 0 or type(row.get("id")) is not int:
        return None
    mappings = list(models.SourceSubjectMapping.objects.filter(
        purpose="catalog", source_id="github", source_subject_kind="repository",
        identifier_scope__code="repository_id", normalized_identifier=str(row["id"]),
        subject__subject_kind="product", publisher_account__data_source_id="github",
        publisher_account__normalized_identifier=str(owner_id),
        identity_snapshot__role__in=DEDICATED_ROLES,
    ).select_related("subject__product", "publisher_account")[:2])
    if len(mappings) != 1:
        return None
    mapping = mappings[0]
    snapshot = mapping.identity_snapshot
    if not (mapping.reviewed_by.strip() and snapshot.get("provider") == "github"
            and snapshot.get("repository_id") == row["id"] and snapshot.get("owner_id") == owner_id
            and snapshot.get("publisher_account_key") == str(mapping.publisher_account_id)
            and snapshot.get("subject_id") == str(mapping.subject_id)
            and qualified_catalog_ownership(mapping.publisher_account, mapping.subject)):
        return None
    if observation.product_id not in (None, mapping.subject.product.pk):
        raise ValueError("GitHub observation has conflicting Product identity")
    if observation.mapping_id not in (None, mapping.pk):
        raise ValueError("GitHub observation has conflicting reviewed mapping")
    if observation.product_id is None or observation.mapping_id is None:
        observation.product = mapping.subject.product
        if observation.mapping_id is None:
            observation.mapping = mapping
            observation.mapping_sha256 = mapping.mapping_hash
        observation.save(update_fields=["product", "mapping", "mapping_sha256", "updated_at"])
    return mapping


def integrate_github_capture(
    observation,
    *,
    after_link_id: int | None = None,
    max_links: int | None = None,
    preloaded_links=None,
    has_more_links: bool = False,
):
    """Attach a verified saved capture to every currently linked dossier."""
    from django.db import transaction

    from core import models
    from core.collection_resources import snapshot_resource
    from core.event_dossiers import add_claim, attach_source
    from core.product_release_pipeline import canonical_dossier

    with transaction.atomic():
        row, _, _ = github_exact_observation_documents(observation)
        observation = models.CollectionObservation.objects.select_for_update().get(pk=observation.pk)
        snapshot_resource(observation)
        link_reviewed_github_product(observation, row)
        request = observation.inputs.select_related("input_request").get().input_request
        if preloaded_links is not None:
            links = list(preloaded_links)
            more_links = bool(has_more_links)
            next_cursor = str(links[-1].pk) if more_links and links else None
        else:
            link_qs = observation.run.job.dossier_claim_links.select_related(
                "claim__event_dossier_source"
            ).order_by("pk")
            if after_link_id is not None:
                link_qs = link_qs.filter(pk__gt=after_link_id)
            if max_links is not None:
                fetched_links = list(link_qs[: max_links + 1])
                more_links = len(fetched_links) > max_links
                links = fetched_links[:max_links]
                next_cursor = str(links[-1].pk) if more_links and links else None
            else:
                links = list(link_qs)
                more_links = False
                next_cursor = None
        for link in links:
            dossier = canonical_dossier(link.claim.event_dossier_source.event_dossier_id)
            event_source = attach_source(dossier.pk, observation_id=observation.pk)
            capture_claim = add_claim(event_source.pk, claim_kind="release_context",
                      scope_key=f"github_capture:{observation.pk}",
                      assertion_text=f"Captured GitHub repository {row['full_name']}; its release role and ownership are unresolved",
                      source_excerpt=row["full_name"], source_locator=f"https://github.com/{row['full_name']}",
                      source_archive_id=request.archive_id, extraction_version="github-release-exact-v1")
            latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
            if not latest or latest.outcome not in {"non_release", "scam"}:
                from core.product_release_github_owner import queue_owner

                owner_job = queue_owner(capture_claim.pk, observation.pk)
                if owner_job is not None:
                    _dispatch_if_enabled(owner_job)
        if not more_links and _has_eligible_claim(observation.run.job):
            from core.source_metric_projection import retain_release_projection_followup

            retain_release_projection_followup(observation)
    return {"more_links": more_links, "next_cursor": next_cursor}


def github_repository_outcome(status, row, target_identifier):
    """Describe only what the response establishes about repository access."""
    if status == 200 and isinstance(row, dict) and row.get("private") is False:
        return ("found" if isinstance(row.get("full_name"), str)
                and row["full_name"].casefold() == target_identifier.casefold()
                and type(row.get("id")) is int and row["id"] > 0 else "identity_mismatch")
    if status == 404:
        return "missing_or_private"
    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden_or_throttled"
    if status == 429:
        return "throttled"
    if status == 200 and isinstance(row, dict) and row.get("private") is True:
        return "private"
    return "private_or_unverified" if status == 200 else "http_error"


def execute_github_repository(job_id, *, client):
    """Fetch one public GitHub repository, retaining evidence without confirming ownership."""
    from datetime import timedelta

    from django.utils import timezone

    from core import models
    from core.collection_capture import RequestCapture, link_request
    from core.collection_state import claim_job, fenced_run, finish_run
    from core.github_metadata_client import GitHubMetadataClient
    from core.measurement_taxonomy import digest, require
    from scripts.benchmark_download_collector.sources import Budget, SourceError

    job = models.CollectionJob.objects.get(pk=job_id)
    require(job.source_id == "github" and job.operation == "release_acquisition"
            and job.mode == "manual", "manual GitHub acquisition required")
    require(job.dossier_claim_links.exists(), "acquisition needs a source claim")
    if not _has_eligible_claim(job):
        return {"outcome": "excluded", "physical_requests": 0}
    if job.last_success_id:
        integrate_acquisition_run(job.last_success_id)
        return {"outcome": "found", "run_id": str(job.last_success_id), "physical_requests": 0}
    attempts = models.CollectionAttempt.objects.filter(run__job=job).count()
    checkpointed = bool(job.last_attempt_id and job.last_attempt.completed_at is None
                        and job.last_attempt.scopes.filter(scope_kind="release_acquisition",
                            scope_key="execution", outcome="found", enumeration_complete=True).exists())
    require(attempts < 3 or checkpointed, "acquisition retry limit exhausted")
    lease = claim_job(job.pk, typed=True, manual_authorized=True)
    run = models.CollectionRun.objects.get(pk=lease.run_id)
    scope = run.scopes.get(scope_kind="release_acquisition", scope_key="execution")
    if scope.outcome == "found" and scope.enumeration_complete:
        prior = sum(run.attempts.exclude(pk=lease.attempt_id).values_list("actual_requests", flat=True))
        finish_run(lease, typed=True, status="success", request_count=prior,
                   selected_count=1, success_count=1, physical_accounting_complete=True)
        integrate_acquisition_run(run.pk)
        return {"outcome": "found", "run_id": str(run.pk), "physical_requests": 0}
    target = job.targets.get(target_role="exact_repository")
    budget = Budget(client, max_requests=job.max_requests, max_seconds=job.max_seconds,
                    max_bytes=job.max_bytes, cumulative=True)
    github = GitHubMetadataClient(budget)
    github.capture, github.collection_scope = RequestCapture(lease), scope
    try:
        response = github.repository(target.native_identifier)
        row = response.payload
        outcome = github_repository_outcome(response.status, row, target.native_identifier)
    except SourceError:
        response, row, outcome = None, None, "request_error"
    with fenced_run(lease):
        if outcome == "found":
            request = models.CollectionRequest.objects.select_related("archive").get(
                pk=response.collection_request_id
            )
            require(request.archive_id is not None, "public repository capture required")
            observation, created = models.CollectionObservation.objects.get_or_create(
                run=run, observation_key=digest(["github-release-exact-v1", row["id"], digest(row)]),
                defaults={"scope_run": scope, "source_identifier": str(row["id"]),
                          "source_subject_kind": "repository", "observation_kind": "github_release_exact",
                          "projection_kind": "github-release-exact-v1", "payload_sha256": digest(row),
                          "observed_at": request.received_at, "processing_outcome": "unresolved"},
            )
            if created:
                link_request(observation, request, role="github_exact")
            from core.source_metric_projection import (
                enqueue_authorized_release_projection,
            )

            enqueue_authorized_release_projection(lease, observation)
            _defer_acquisition_integration(run.pk, "capture_pending")
        scope.outcome = outcome
        scope.error_code = None if outcome == "found" else outcome
        scope.enumeration_complete = outcome == "found"
        scope.raw_count = int(outcome == "found")
        scope.save(update_fields=["outcome", "error_code", "enumeration_complete", "raw_count"])
    physical = job.max_requests - budget.remaining
    prior = sum(run.attempts.exclude(pk=lease.attempt_id).values_list("actual_requests", flat=True))
    success = outcome == "found"
    retry_at = timezone.now() + timedelta(hours=6)
    if response and response.retry_at:
        retry_at = max(retry_at, response.retry_at)
    finish_run(lease, typed=True, status="success" if success else "failed" if attempts + 1 >= 3 else "partial",
               retry_at=None if success or attempts + 1 >= 3 else retry_at,
               request_count=prior + physical, selected_count=int(success), success_count=int(success),
               error_code=None if success else outcome, physical_accounting_complete=response is not None)
    if success:
        integrate_acquisition_run(run.pk)
    return {"outcome": outcome, "run_id": str(run.pk), "physical_requests": physical}


def _source_bound_github_repo(claim):
    from core.measurement_taxonomy import digest
    from core.product_release_sources import stored_posts

    source = claim.event_dossier_source
    if not source.post_id:
        return None
    candidate = detect(stored_posts([source.post_id])[0].record)
    if not candidate:
        return None
    matches = {ref.native_identifier for ref in candidate.references
               if ref.provider == "github" and ref.repository_type == "repository"
               and ref.url == claim.source_locator
               and claim.scope_key == "github_repo_lead:" + digest(ref.native_identifier.casefold())}
    return matches.pop() if len(matches) == 1 else None


def queue_github_repository(claim_id, *, defer_integration=False):
    """Register an exact GitHub lookup only for a retained source-backed lead.

    Registration makes no provider request and does not assert that the linked
    repository is the announced product or that its owner controls the Post.
    """
    from django.db import transaction

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.github_catalog import register_github_source
    from core.github_metadata_client import GitHubMetadataClient
    from core.measurement_taxonomy import digest, require
    from core.product_release_pipeline import canonical_dossier

    with transaction.atomic():
        claim = models.EventDossierClaim.objects.select_related(
            "claim_kind_reference", "event_dossier_source__event_dossier__event_kind_reference"
        ).get(pk=claim_id)
        source = claim.event_dossier_source
        dossier = canonical_dossier(source.event_dossier_id)
        require(dossier.event_kind_reference.code == "product_release"
                and claim.claim_kind_reference.code == "release_context"
                and claim.scope_key.startswith("github_repo_lead:")
                and source.post_id is not None, "source-backed GitHub lead required")
        latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
        require(not latest or latest.outcome not in {"non_release", "scam"}, "excluded release")
        repo = _source_bound_github_repo(claim)
        require(repo is not None, "repository lead differs from saved source")
        GitHubMetadataClient.repo_url(repo)
        key = digest(["release-github-exact-v1", repo.casefold()])
        job = register_job(
            job_key="release-github-exact:" + key,
            source=register_github_source(), purpose="content",
            operation="release_acquisition", mode="manual", definition={"version": 2, "options": {}},
            settings={"owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                      "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 1},
            targets=[{"target_key": key, "native_identifier": repo, "target_kind": "repository",
                      "target_role": "exact_repository", "resolution_state": "unresolved",
                      "gap_reason": "unresolved_product_identity"}],
        )
        link_claim_to_job(claim.pk, job.pk)
        if job.state == "paused" and not job.runs.exists():
            job = set_job_state(job.pk, "ready")
    if job.last_success_id:
        if defer_integration:
            _defer_acquisition_integration(job.last_success_id, "deferred")
        else:
            integrate_acquisition_run(job.last_success_id)
    return job


def _retain_pulse_hf_lead(claim, repo):
    """Freeze the exact source link that justified this acquisition target."""
    import json

    from core.collection_capture import archive_document
    from core.event_dossiers import add_claim, attach_source
    from core.measurement_taxonomy import digest
    from core.product_release_pipeline import canonical_dossier
    from core.product_verification import source_repo_evidence

    post = claim.event_dossier_source.post
    evidence = source_repo_evidence(post, repo)
    if not evidence["exact_hf_repo_link"]:
        from core.classified_product_releases import printed_hf_repositories
        from core.product_release_dossiers import _read_pulse_packet
        from core.reported_hosted_model_versions import saved_hosted_repository

        finding = _read_pulse_packet(claim)["finding"]
        printed = printed_hf_repositories(post, finding)
        if repo.casefold() in {identifier.casefold() for identifier in printed} or saved_hosted_repository(claim, finding) == repo:
            # The original finding or its provider's catalog claim archives the exact reference.
            return None
        raise ValueError("Exact source-bound repository required")
    packet = {"schema": "pulse-hf-source-link-v1", "post_id": post.pk, "repo_id": repo,
              "matched_urls": evidence["matched_hf_urls"], "post_text": post.text or "", "entities": post.entities or {}}
    body = json.dumps(packet, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if len(body) > 1048576:
        raise ValueError("Source link evidence exceeds capture limit")
    archive = archive_document(body, encoding="selected-json-canonical-v1", capture_kind="pulse_hf_source_link")
    url = evidence["matched_hf_urls"][0]
    dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    source = attach_source(dossier.pk, post_id=post.pk)
    return add_claim(source.pk, claim_kind="release_context",
                     scope_key="pulse-hf-source-link-v1:" + digest([str(claim.pk), repo.casefold(), archive.content_sha256]),
                     assertion_text="Saved post includes a link to this Hugging Face repository",
                     source_excerpt=url, source_locator=url, extraction_version="pulse-hf-source-link-v1",
                     source_archive_id=archive.pk)


def compatible_hf_name_search_gap_reason(*, job_key: str, target_key: str, term: str) -> str:
    """Return the existing sealed gap_reason for a shared ``release-hf-search:`` job, or the canonical default.

    Older sealed jobs registered by ``SmartMatcher.schedule_recheck`` carried
    ``gap_reason='expected_open_weights'`` while ``queue_hf_name_search`` used
    ``gap_reason='unresolved_product_identity'`` under the same ``job_key``. Reusing a
    compatible existing sealed target preserves ``CollectionJobTarget`` immutability while
    standardizing all new jobs on ``'unresolved_product_identity'``.
    """
    from core import models

    existing = (
        models.CollectionJobTarget.objects.filter(
            job__job_key=job_key,
            target_key=target_key,
            native_identifier=term,
            target_role="name_search",
            gap_reason__in=("unresolved_product_identity", "expected_open_weights"),
        )
        .values_list("gap_reason", flat=True)
        .first()
    )
    return existing or "unresolved_product_identity"


def queue_hf_name_search(claim_id, *, exact_only=False, defer_integration=False):
    """Queue a bounded source-linked exact lookup, or search the reported name."""
    from django.db import transaction

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.measurement_taxonomy import digest
    from core.product_release_pipeline import canonical_dossier

    with transaction.atomic():
        claim = models.EventDossierClaim.objects.select_related(
            "claim_kind_reference", "event_dossier_source__event_dossier__event_kind_reference"
        ).get(pk=claim_id)
        dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
        is_report = (claim.claim_kind_reference.code == "release_report"
                     and not claim.scope_key.startswith(_PULSE_ASSERTION_SCOPE))
        is_repo_lead = (claim.claim_kind_reference.code == "release_context"
                        and claim.scope_key.startswith("hf_repo_lead:"))
        is_name_lead = (claim.claim_kind_reference.code == "release_context"
                        and claim.scope_key.startswith("hf_name_lead:"))
        if dossier.event_kind_reference.code != "product_release" or not (is_report or is_repo_lead or is_name_lead):
            raise ValueError("Saved product-release name or repository lead required")
        latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
        if latest and latest.outcome in {"non_release", "scam"}:
            raise ValueError("Excluded release is not eligible for acquisition")
        if (exact_only or claim.scope_key.startswith("pulse-finding-v1:")) and claim.event_dossier_source.post_id:
            # Lock the source through validation and capture so the saved
            # evidence and the sealed target describe the same Post revision.
            post = models.Post.objects.select_for_update(no_key=True).get(pk=claim.event_dossier_source.post_id)
            claim.event_dossier_source.post = post
        repo = _source_bound_hf_repo(claim)
        if exact_only and not repo:
            raise ValueError("Exact source-bound repository required")
        if is_repo_lead and not repo:
            raise ValueError("Repository lead is not present in the source post")
        if is_name_lead and not _source_bound_raw_name(claim):
            raise ValueError("Name lead is not present in the source post")
        if repo:
            term = repo
        else:
            candidate = detect(SourceRecord(
                "dossier-claim", str(claim.pk),
                (TextEvidence(f"event_dossier_claims:{claim.pk}", "release_extraction", claim.assertion_text),),
            ))
            leads = search_leads(candidate) if candidate else ()
            if len(leads) != 1 or not leads[0]["eligible"]:
                raise ValueError("Saved name is not eligible for bounded search")
            term = leads[0]["term"]
        role = "exact_model" if repo else "name_search"
        key = digest(["release-hf-exact-v1" if repo else "release-hf-name-search-v1", term])
        job_key = ("release-hf-exact:" if repo else "release-hf-search:") + key
        hf_source = models.DataSource.objects.select_for_update().get(pk="hf")
        gap_reason = (
            "unresolved_product_identity"
            if repo
            else compatible_hf_name_search_gap_reason(job_key=job_key, target_key=key, term=term)
        )
        job = register_job(
            job_key=job_key,
            source=hf_source,
            purpose="content", operation="release_acquisition", mode="manual",
            definition={"version": 2, "options": {}},
            settings={
                "owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 10,
            },
            targets=[{
                "target_key": key, "native_identifier": term, "target_kind": "model",
                "target_role": role, "resolution_state": "unresolved",
                "gap_reason": gap_reason,
            }],
        )
        link_claim_to_job(claim.pk, job.pk)
        if repo and claim.scope_key.startswith("pulse-finding-v1:"):
            lead = _retain_pulse_hf_lead(claim, repo)
            if lead is not None:
                link_claim_to_job(lead.pk, job.pk)
        if job.state == "paused" and not job.runs.exists():
            job = set_job_state(job.pk, "ready")
    if job.last_success_id:
        if defer_integration:
            _defer_acquisition_integration(job.last_success_id, "deferred")
        else:
            integrate_acquisition_run(job.last_success_id)
    return job


def queue_saved_release_claims(*, limit=100, after=None, persist=False):
    """Sweep unqueued release reports and source-backed repository leads.

    The cursor is an exclusive (recorded_at, claim UUID) pair. A restart from
    the beginning skips claims already linked to this operation; unsearchable
    and excluded claims remain visible in the returned page rather than being
    marked as fraud or silently dropped.
    """
    from uuid import UUID

    from django.db.models import Exists, OuterRef, Q
    from django.utils.dateparse import parse_datetime

    from core import models
    from core.product_release_pipeline import canonical_dossier

    if type(limit) is not int or not 1 <= limit <= 1000 or type(persist) is not bool:
        raise ValueError("Sweep limit must be 1..1000 and persist must be boolean")
    links = models.EventDossierClaimCollectionJob.objects.filter(
        claim_id=OuterRef("pk"), job__operation="release_acquisition"
    )
    qs = models.EventDossierClaim.objects.filter(
        Q(claim_kind_reference__code="release_report")
        | Q(claim_kind_reference__code="release_context", scope_key__startswith="hf_repo_lead:")
        | Q(claim_kind_reference__code="release_context", scope_key__startswith="hf_name_lead:")
        | Q(claim_kind_reference__code="release_context", scope_key__startswith="github_repo_lead:"),
        event_dossier_source__event_dossier__event_kind_reference__code="product_release",
    ).exclude(scope_key__startswith=_PULSE_ASSERTION_SCOPE).annotate(already_queued=Exists(links)).filter(already_queued=False)
    if after is not None:
        if not isinstance(after, dict) or set(after) != {"recorded_at", "claim_id"}:
            raise ValueError("Invalid acquisition sweep cursor")
        try:
            when = parse_datetime(after["recorded_at"])
            identifier = UUID(after["claim_id"])
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("Invalid acquisition sweep cursor") from error
        if when is None or when.tzinfo is None:
            raise ValueError("Acquisition cursor requires an aware timestamp")
        qs = qs.filter(Q(recorded_at__gt=when) | Q(recorded_at=when, pk__gt=identifier))
    claims = list(qs.select_related("event_dossier_source").order_by("recorded_at", "pk")[:limit])
    results = []
    for claim in claims:
        dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
        latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
        if claim.scope_key.startswith("github_repo_lead:"):
            eligible = bool(_source_bound_github_repo(claim))
        elif claim.scope_key.startswith("hf_repo_lead:"):
            eligible = bool(_source_bound_hf_repo(claim))
        elif claim.scope_key.startswith("hf_name_lead:"):
            eligible = bool(_source_bound_raw_name(claim))
        else:
            candidate = detect(SourceRecord(
                "dossier-claim", str(claim.pk),
                (TextEvidence(f"event_dossier_claims:{claim.pk}", "release_extraction", claim.assertion_text),),
            ))
            leads = search_leads(candidate) if candidate else ()
            if claim.scope_key.startswith("pulse-finding-v1:"):
                eligible = bool(_source_bound_hf_repo(claim))
            else:
                eligible = bool(leads and leads[0]["eligible"])
        if latest and latest.outcome in {"non_release", "scam"}:
            outcome = "excluded"
        elif not eligible:
            outcome = "ineligible"
        elif persist:
            try:
                job = (queue_github_repository(claim.pk) if claim.scope_key.startswith("github_repo_lead:")
                       else queue_hf_name_search(claim.pk, exact_only=True) if claim.scope_key.startswith("pulse-finding-v1:")
                       else queue_hf_name_search(claim.pk))
                outcome = "queued"
            except Exception as exc:
                from celery.exceptions import SoftTimeLimitExceeded

                if isinstance(exc, SoftTimeLimitExceeded):
                    raise
                import logging

                logging.getLogger(__name__).exception("Release registration recovery failed for claim %s", claim.pk)
                outcome = "registration_failed"
        else:
            outcome = "eligible"
        results.append({"claim_id": str(claim.pk), "outcome": outcome,
                        "job_id": str(job.pk) if outcome == "queued" else None})
    cursor = ({"recorded_at": claims[-1].recorded_at.isoformat(),
               "claim_id": str(claims[-1].pk)} if claims else after)
    return {"scanned": len(claims), "queued": sum(row["outcome"] == "queued" for row in results),
            "complete": len(claims) < limit, "next_cursor": cursor, "claims": results}


def recover_release_registrations(*, limit=25):
    """Revisit one durable bounded page; completed scans restart on the next wake-up."""
    import json

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.collection_state import BusyJob, claim_job, fenced_run, finish_run
    from core.measurement_taxonomy import digest

    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Recovery page limit must be 1..100")
    key = digest(["release-registration-sweep-v1"])
    job = register_job(
        job_key="release-registration-sweep:" + key,
        source=models.DataSource.objects.get(pk="hf"), purpose="content",
        operation="release_acquisition", mode="manual", definition={"version": 2, "options": {}},
        settings={"owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                  "max_requests": 1, "max_bytes": 1048576, "max_seconds": 30, "max_items": 100},
        targets=[{"target_key": key, "native_identifier": "saved-release-claims", "target_kind": "query",
                  "target_role": "registration_sweep", "resolution_state": "unresolved",
                  "gap_reason": "registration_recovery"}],
    )
    if job.state == "paused" and not job.runs.exists():
        job = set_job_state(job.pk, "ready")
    try:
        lease = claim_job(job.pk, typed=True, manual_authorized=True)
    except BusyJob:
        return {"status": "busy", "scanned": 0, "queued": 0}
    run = models.CollectionRun.objects.get(pk=lease.run_id)
    scope = run.scopes.get(scope_kind="release_acquisition", scope_key="execution")
    after = json.loads(scope.cursor) if scope.cursor else None
    result = queue_saved_release_claims(limit=limit, after=after, persist=True)
    with fenced_run(lease):
        scope.cursor = json.dumps(result["next_cursor"], sort_keys=True) if result["next_cursor"] else None
        scope.enumeration_complete = result["complete"]
        scope.outcome = "complete" if result["complete"] else "pending"
        scope.raw_count += result["scanned"]
        scope.save(update_fields=["cursor", "enumeration_complete", "outcome", "raw_count"])
    finish_run(lease, typed=True, status="success" if result["complete"] else "partial",
               request_count=0, selected_count=result["scanned"], success_count=result["queued"],
               physical_accounting_complete=True)
    return {"status": scope.outcome, **result}


def link_claim_to_job(claim_id, job_id):
    """Record why a job is relevant without changing its sealed instructions."""
    from core import models

    claim = models.EventDossierClaim.objects.select_related(
        "event_dossier_source__event_dossier__event_kind_reference"
    ).get(pk=claim_id)
    if claim.event_dossier_source.event_dossier.event_kind_reference.code != "product_release":
        raise ValueError("Product-release claim required")
    return models.EventDossierClaimCollectionJob.objects.get_or_create(
        claim=claim, job_id=job_id
    )[0]


def dossier_name_leads(dossier_id):
    """Read only names claimed for this dossier, even when a Post spans releases."""
    from core import models
    from core.product_release_pipeline import canonical_dossier

    dossier = canonical_dossier(dossier_id)
    if dossier.event_kind_reference.code != "product_release":
        raise ValueError("Product-release dossier required")
    claims = models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier=dossier,
        claim_kind_reference__code="release_report",
    ).order_by("recorded_at", "pk")
    rows = []
    for claim in claims:
        source = SourceRecord(
            "dossier-claim",
            str(claim.pk),
            (TextEvidence(f"event_dossier_claims:{claim.pk}", "release_extraction", claim.assertion_text),),
        )
        candidate = detect(source)
        if candidate:
            rows.extend(
                {**lead, "event_dossier_source_id": claim.event_dossier_source_id}
                for lead in search_leads(candidate)
            )
    return rows


def search_saved_names(candidate, client, *, limit=10):
    """Search saved names while preserving their source locators and unresolved gaps.

    The supplied client owns the physical request/time/byte budgets and capture
    hooks. Identical names share one lookup within this invocation. Returned
    repository identifiers are leads, not verified release or publisher claims.
    """
    return _search_leads(
        search_leads(candidate), client, limit=limit,
        excluded=candidate.disposition == "excluded",
    )


def search_dossier_names(dossier_id, client, *, limit=10):
    """Search names belonging to one dossier, keeping reviewed exclusions intact."""
    from core.product_release_pipeline import canonical_dossier

    dossier = canonical_dossier(dossier_id)
    latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    return _search_leads(
        dossier_name_leads(dossier.pk), client, limit=limit,
        excluded=bool(latest and latest.outcome in {"non_release", "scam"}),
    )


def _search_leads(leads, client, *, limit, excluded):
    cache = {}
    results = []
    for lead in leads:
        row = {**lead, "repository_ids": [], "next_cursor": None, "attempts": []}
        if excluded:
            row["outcome"] = "excluded"
        elif not lead["eligible"]:
            row["outcome"] = "ineligible"
        else:
            term = lead["term"]
            if term not in cache:
                cache[term] = client.search_models(term, limit=limit)
            response = cache[term]
            row["outcome"] = response.outcome
            row["next_cursor"] = response.next_cursor
            row["attempts"] = response.attempts
            if response.outcome == "ok":
                row["repository_ids"] = [
                    item.get("id") or item["modelId"] for item in response.payload
                ]
        results.append(row)
    return results

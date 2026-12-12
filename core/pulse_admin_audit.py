"""Bounded admin Pulse audit table and 24h pipeline health summary.

Reads directly from canonical EventDossier / Product / SourceSubjectMapping
tables with strict LIMIT bounds (never unbounded scans) so /admin stays fast
and aligned with live Pulse behavior.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
import hashlib
from typing import Any

from django.db import connection
from django.db.models import CharField, Count, Func, Min, OuterRef, Q, Subquery
from django.db.models.functions import Upper
from django.utils import timezone

from core.models import (
    Brand,
    BrandCompany,
    CollectionObservation,
    Company,
    EventDossier,
    EventDossierClaim,
    EventDossierIntakeDecision,
    EventDossierSource,
    PostBrandProduct,
    Product,
    ProductReleaseDetectionState,
    SourceSubjectMapping,
)

AUDIT_PAGE_SIZE = 50
AUDIT_FILTER_SCAN_CAP = 400
SUPPRESSED_OUTCOMES = frozenset({"scam", "non_release", "superseded"})
DATE_CLAIM_PRIORITY = {
    "source_stated_release": 1,
    "announcement": 2,
    "release_report": 3,
}
PROVIDER_SHORT_LABELS = {
    "hf": "HF",
    "huggingface": "HF",
    "github": "GH",
    "artificial_analysis": "AA",
    "openrouter": "OR",
    "opencode": "OC",
    "arena": "Arena",
    "x": "X",
}

PULSE_AUDIT_FILTERS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("conflicts", "Conflicts"),
    ("missing", "Missing Date / Product"),
    ("not_chartable", "Not Chartable"),
    ("suppressed", "Suppressed / Merged"),
)


@dataclass(frozen=True)
class AdminPanelSpec:
    """Explicit registry entry for each active panel rendered on /admin."""

    key: str
    title: str
    backing_table: str
    row_cap: int
    status: str = "active"


ADMIN_PANEL_REGISTRY: tuple[AdminPanelSpec, ...] = (
    AdminPanelSpec("pulse_control", "Pulse Control", "event_dossiers", 1),
    AdminPanelSpec("pulse_audit", "Product Release Audit Table", "event_dossiers", AUDIT_PAGE_SIZE),
    AdminPanelSpec("official_accounts", "Official Accounts", "official_company_scans", 50),
    AdminPanelSpec("official_candidates", "Official Candidates", "official_company_candidates", 50),
    AdminPanelSpec("canary", "Canary & Queue Health", "materialization_state", 20),
)

ADMIN_MENU_SECTIONS: tuple[tuple[str, str], ...] = (
    ("product-release", "product-release"),
    ("pulse-control", "pulse-control"),
    ("official-accounts", "official-accounts"),
    ("canary", "canary"),
)

RENDER_WEB_LOGS_URL = "https://dashboard.render.com/web/srv-d9go2breo5us73cg6vqg/logs"
RENDER_CRON_LOGS_URL = "https://dashboard.render.com/cron/crn-dbc33qhsrm7s739g28dg/logs"


def canary_admin_context(*, incidents_dir=None) -> dict[str, Any]:
    """Read-only Canary & Queue Health context for /admin?section=canary."""
    import os
    from pathlib import Path

    from django.db import connection

    from core.models import MaterializationState

    now = timezone.now()
    since_12h = now - timedelta(hours=12)
    since_24h = now - timedelta(hours=24)

    materializations = list(
        MaterializationState.objects.order_by("dataset_key").values(
            "dataset_key", "cutoff", "refreshed_at", "dirty_since", "dirty_post_ids"
        )[:20]
    )
    for row in materializations:
        dirty_ids = row.get("dirty_post_ids")
        row["n_dirty"] = len(dirty_ids) if isinstance(dirty_ids, list) else None

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                (SELECT count(*) FROM product_verification_proposals WHERE review_status = 'pending'),
                (SELECT count(*) FROM product_verification_proposals WHERE created_at >= %s),
                (SELECT count(*) FROM profile_movement_candidates WHERE status = 'pending'),
                (SELECT count(*) FROM profile_movement_candidates WHERE created_at >= %s),
                (SELECT count(*) FROM event_dossiers d JOIN event_kinds k ON k.id = d.event_kind_id
                 WHERE k.code = 'product_release' AND d.created_at >= %s),
                (SELECT count(*) FROM event_dossiers d JOIN event_kinds k ON k.id = d.event_kind_id
                 WHERE k.code = 'product_release' AND d.created_at >= %s)
            """,
            [since_24h, since_24h, since_12h, since_24h],
        )
        pvp_pending, pvp_24h, pmc_pending, pmc_24h, pulse_12h, pulse_24h = cursor.fetchone()

    queues = [
        {
            "name": "product_verification_proposals (retired)",
            "status": "FLOOD" if pvp_24h > 0 else "OK",
            "detail": f"new_24h={pvp_24h} · historical pending={pvp_pending}",
        },
        {
            "name": "profile_movement_candidates",
            "status": "FLOOD" if (pmc_pending > 500 or pmc_24h > 250) else "OK",
            "detail": f"pending={pmc_pending} · new_24h={pmc_24h}",
        },
        {
            "name": "pulse_dossiers (product_release)",
            "status": "STALLED" if pulse_12h == 0 else "OK",
            "detail": f"new_12h={pulse_12h} · new_24h={pulse_24h}",
        },
    ]

    # Read-only local canary state + recent incident packets when running on fuchitalee.
    inc_root = Path(incidents_dir) if incidents_dir else (Path.home() / ".local/state/pushinweight/incidents")
    incidents: list[dict[str, str]] = []
    if inc_root.is_dir():
        for path in sorted(inc_root.glob("*.md"), reverse=True)[:20]:
            try:
                head_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:12]
            except OSError:
                continue
            title = head_lines[0].lstrip("# ").strip() if head_lines else path.name
            summary = next(
                (ln.strip() for ln in head_lines[1:] if ln.strip() and not ln.startswith(("-", "#"))),
                "",
            )
            incidents.append({"filename": path.name, "title": title, "summary": summary[:220]})

    discord_channel_url = (os.environ.get("PUSHINWEIGHT_DISCORD_ALERTS_CHANNEL_URL") or "").strip()
    if discord_channel_url and not discord_channel_url.startswith("https://discord.com/channels/"):
        discord_channel_url = ""

    return {
        "discord_channel_url": discord_channel_url,
        "render_web_logs_url": RENDER_WEB_LOGS_URL,
        "render_cron_logs_url": RENDER_CRON_LOGS_URL,
        "queues": queues,
        "materializations": materializations,
        "incidents": incidents,
    }


def _format_age_minutes(dt, now) -> str:
    if dt is None:
        return "never"
    delta_s = max(0, int((now - dt).total_seconds()))
    if delta_s < 60:
        return f"{delta_s}s ago"
    mins = delta_s // 60
    if mins < 60:
        return f"{mins}m ago"
    hours, rem_m = divmod(mins, 60)
    if hours < 48:
        return f"{hours}h {rem_m}m ago"
    return f"{hours // 24}d ago"


def _pct(num: int, denom: int) -> int:
    if denom <= 0:
        return 0
    return int(round((100.0 * num) / denom))


def _format_duration_compact(delta: timedelta | None) -> str:
    if delta is None:
        return "—"
    secs = max(0, int(delta.total_seconds()))
    mins = secs // 60
    if mins < 1:
        return f"{secs}s"
    if mins < 60:
        return f"{mins}m"
    hours, rem_m = divmod(mins, 60)
    if hours < 48:
        return f"{hours}h {rem_m}m" if rem_m else f"{hours}h"
    return f"{hours // 24}d"


def _dup_branded_products_count() -> int:
    """Count active branded duplicate (brand_id, normalized_display_name) Product groups."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT count(*) FROM (
                    SELECT brand_id, lower(regexp_replace(btrim(display_name::text), '[[:space:]_-]+', '-', 'g'))
                    FROM products
                    WHERE brand_id IS NOT NULL
                      AND brand_id <> ''
                      AND COALESCE(disabled, false) = false
                      AND display_name IS NOT NULL
                      AND btrim(display_name::text) <> ''
                    GROUP BY 1, 2
                    HAVING count(*) > 1
                ) AS dup_groups
                """
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0
    from core.product_aliases import normalize_name_alias

    counts: dict[tuple[str, str], int] = defaultdict(int)
    for brand_id, dname in (
        Product.objects.filter(brand_id__isnull=False)
        .exclude(brand_id="")
        .exclude(disabled=True)
        .values_list("brand_id", "display_name")
    ):
        norm = normalize_name_alias(dname or "")
        if norm:
            counts[(brand_id, norm)] += 1
    return sum(1 for n in counts.values() if n > 1)


def pulse_health_24h(*, now=None) -> dict[str, Any]:
    """Return a fast 1-line 24h Pulse pipeline health strip."""
    at = now or timezone.now()
    since = at - timedelta(hours=24)
    live_cutoff = at - timedelta(hours=48)

    base = EventDossier.objects.filter(event_kind_reference__code="product_release")
    last_created = (
        base.order_by("-created_at", "-id").values_list("created_at", flat=True)[:1]
    )
    last_dt = list(last_created)[0] if last_created else None

    unreviewed_48h_count = base.filter(
        merged_into_id__isnull=True,
        current_review_id__isnull=True,
        created_at__gte=live_cutoff,
    ).count()
    dup_branded_products = _dup_branded_products_count()

    recent_ids = list(
        base.filter(created_at__gte=since)
        .order_by("-created_at", "-id")
        .values_list("id", "merged_into_id", "current_review__product_release__product_id")[:2000]
    )
    total = len(recent_ids)
    if total == 0:
        return {
            "last_dossier_at": last_dt,
            "last_dossier_age": _format_age_minutes(last_dt, at),
            "count_24h": 0,
            "count_24h_live": 0,
            "count_24h_backfill": 0,
            "capped_24h": False,
            "linked_product_pct": 0,
            "supported_date_pct": 0,
            "chartable_pct": 0,
            "conflicts_pct": 0,
            "dup_branded_products": dup_branded_products,
            "unreviewed_48h_count": unreviewed_48h_count,
        }

    dossier_ids = [row[0] for row in recent_ids]
    reviewed_product_by_id = {row[0]: row[2] for row in recent_ids}
    merged_ids = {row[0] for row in recent_ids if row[1] is not None}

    min_post_by_dossier = dict(
        EventDossierSource.objects.filter(
            event_dossier_id__in=dossier_ids,
            post__created_at__isnull=False,
        )
        .values("event_dossier_id")
        .annotate(min_post_at=Min("post__created_at"))
        .values_list("event_dossier_id", "min_post_at")
    )
    count_24h_live = sum(
        1 for did in dossier_ids if (min_post_by_dossier.get(did) or at) >= live_cutoff
    )
    count_24h_backfill = total - count_24h_live

    claimed_products: dict[Any, set[int]] = defaultdict(set)
    claimed_brands: dict[Any, set[str]] = defaultdict(set)
    dated_ids: set[Any] = set()

    claim_rows = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id__in=dossier_ids,
    ).values_list(
        "event_dossier_source__event_dossier_id",
        "reported_product_id",
        "reported_brand_id",
        "effective_precision",
        "claim_kind_reference__code",
    )
    for did, prod_id, brand_id, precision, kind_code in claim_rows:
        if prod_id is not None:
            claimed_products[did].add(prod_id)
        if brand_id:
            claimed_brands[did].add(brand_id)
        if precision in ("day", "datetime") and kind_code in DATE_CLAIM_PRIORITY:
            dated_ids.add(did)

    linked_count = 0
    date_count = 0
    chartable_count = 0
    conflict_count = 0

    for did in dossier_ids:
        has_product = bool(reviewed_product_by_id.get(did) or claimed_products.get(did))
        has_date = did in dated_ids
        if has_product:
            linked_count += 1
        if has_date:
            date_count += 1
        if has_product and has_date and did not in merged_ids:
            chartable_count += 1
        if len(claimed_products.get(did, ())) > 1 or len(claimed_brands.get(did, ())) > 1:
            conflict_count += 1

    return {
        "last_dossier_at": last_dt,
        "last_dossier_age": _format_age_minutes(last_dt, at),
        "count_24h": total,
        "count_24h_live": count_24h_live,
        "count_24h_backfill": count_24h_backfill,
        "capped_24h": total >= 2000,
        "linked_product_pct": _pct(linked_count, total),
        "supported_date_pct": _pct(date_count, total),
        "chartable_pct": _pct(chartable_count, total),
        "conflicts_pct": _pct(conflict_count, total),
        "dup_branded_products": dup_branded_products,
        "unreviewed_48h_count": unreviewed_48h_count,
    }


def _enrich_dossiers(dossiers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not dossiers:
        return []

    dossier_ids = [d["id"] for d in dossiers]

    # 1. Batch-load sources (count + up to 3 preview links/handles per dossier)
    source_counts = dict(
        EventDossierSource.objects.filter(event_dossier_id__in=dossier_ids)
        .values("event_dossier_id")
        .annotate(n=Count("id"))
        .values_list("event_dossier_id", "n")
    )
    sources_by_dossier: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    earliest_post_at: dict[Any, Any] = {}
    primary_post_id: dict[Any, str] = {}
    source_rows = (
        EventDossierSource.objects.filter(event_dossier_id__in=dossier_ids)
        .select_related("post")
        .order_by("event_dossier_id", "-linked_at", "-id")
        .values_list(
            "event_dossier_id",
            "post_id",
            "post__author_handle",
            "collection_observation_id",
            "post__created_at",
        )
    )
    for did, post_id, handle, obs_id, post_created_at in source_rows:
        if post_id:
            primary_post_id.setdefault(did, post_id)
        if post_created_at is not None:
            prev_dt = earliest_post_at.get(did)
            if prev_dt is None or post_created_at < prev_dt:
                earliest_post_at[did] = post_created_at
        bucket = sources_by_dossier[did]
        if len(bucket) >= 3:
            continue
        if post_id:
            label = f"@{handle}" if handle else f"post:{post_id}"
            bucket.append({"kind": "x", "label": label, "post_id": post_id})
        elif obs_id:
            bucket.append({"kind": "obs", "label": f"obs:{obs_id}", "post_id": None})

    # 1b. Batch-load P2 queue detection states for unreviewed dossiers
    now_dt = timezone.now()
    unreviewed_post_ids = {
        primary_post_id[d["id"]]
        for d in dossiers
        if not d.get("review_recorded_at") and d["id"] in primary_post_id
    }
    detection_by_post: dict[str, tuple[Any, str, Any]] = {}
    if unreviewed_post_ids:
        for pid, completed_at, error_code, requested_at in ProductReleaseDetectionState.objects.filter(
            post_id__in=unreviewed_post_ids
        ).values_list("post_id", "completed_at", "error_code", "requested_at"):
            detection_by_post[pid] = (completed_at, error_code or "", requested_at)

    # 2. Batch-load claims for these <=50 dossiers
    names_by_dossier: dict[Any, str] = {}
    name_priority: dict[Any, int] = {}
    novelty_by_dossier: dict[Any, str] = {}
    best_date_by_dossier: dict[Any, tuple[int, Any, str]] = {}
    assertion_dated_dossiers: set[Any] = set()
    claimed_products: dict[Any, set[int]] = defaultdict(set)
    claimed_brands: dict[Any, set[str]] = defaultdict(set)
    access_channels: dict[Any, set[str]] = defaultdict(set)
    claim_categories: dict[Any, set[str]] = defaultdict(set)

    claim_descriptions: dict[Any, str] = {}

    claim_rows = (
        EventDossierClaim.objects.filter(event_dossier_source__event_dossier_id__in=dossier_ids)
        .order_by("-recorded_at", "-id")
        .values_list(
            "event_dossier_source__event_dossier_id",
            "scope_key",
            "assertion_text",
            "claim_kind_reference__code",
            "reported_product_id",
            "reported_brand_id",
            "effective_precision",
            "effective_date",
            "effective_at",
            "release_access_channel_reference__code",
            "source_excerpt",
        )
    )
    for (
        did,
        scope_key,
        assertion_text,
        kind_code,
        prod_id,
        brand_id,
        precision,
        eff_date,
        eff_at,
        access_code,
        source_excerpt,
    ) in claim_rows:
        scope = scope_key or ""
        text = (assertion_text or "").strip()

        if scope.startswith("pulse-name-v1:") and text and name_priority.get(did, 99) > 1:
            names_by_dossier[did] = text[:120]
            name_priority[did] = 1
        elif scope.startswith("pulse-finding-v1:") and text and name_priority.get(did, 99) > 2:
            names_by_dossier[did] = text[:120]
            name_priority[did] = 2
        elif kind_code == "release_report" and text and name_priority.get(did, 99) > 3:
            names_by_dossier[did] = text[:120]
            name_priority[did] = 3

        if scope.startswith("pulse-novelty-v1:") and did not in novelty_by_dossier:
            val = text[:32]
            if val in ("new_release", "historical_release", "availability_update"):
                novelty_by_dossier[did] = val

        if prod_id is not None:
            claimed_products[did].add(prod_id)
        if brand_id:
            claimed_brands[did].add(brand_id)
        if access_code:
            access_channels[did].add(access_code)
        if scope.startswith("pulse-category-v1:") and text:
            claim_categories[did].add(text[:48])
        if did not in claim_descriptions and source_excerpt and not scope.startswith("pulse-novelty-v1:"):
            excerpt = " ".join(str(source_excerpt).split())
            if excerpt:
                claim_descriptions[did] = excerpt[:160]

        if precision in ("day", "datetime") and kind_code in DATE_CLAIM_PRIORITY:
            day = eff_date or (eff_at.date() if eff_at is not None else None)
            if day is not None:
                if scope.startswith("pulse-assertion-v1:"):
                    assertion_dated_dossiers.add(did)
                prio = DATE_CLAIM_PRIORITY[kind_code]
                prev = best_date_by_dossier.get(did)
                if prev is None or prio < prev[0]:
                    best_date_by_dossier[did] = (prio, day, kind_code)

    # 3. Batch-load Product, Brand, Company, and SourceSubjectMapping providers
    product_ids: set[int] = set()
    for d in dossiers:
        if d["reviewed_product_id"]:
            product_ids.add(d["reviewed_product_id"])
    for pset in claimed_products.values():
        product_ids.update(pset)

    products_by_id: dict[int, Product] = {}
    if product_ids:
        products_by_id = {
            p.pk: p
            for p in Product.objects.filter(pk__in=product_ids).select_related("brand", "product_type")
        }

    brand_ids: set[str] = set()
    for bset in claimed_brands.values():
        brand_ids.update(bset)
    for p in products_by_id.values():
        if p.brand_id:
            brand_ids.add(p.brand_id)

    brands_by_id: dict[str, Brand] = {}
    company_names_by_brand: dict[str, list[str]] = defaultdict(list)
    if brand_ids:
        brands_by_id = {
            b.nickname: b
            for b in Brand.objects.filter(nickname__in=brand_ids)
        }
        for bc in BrandCompany.objects.filter(brand_id__in=brand_ids).select_related("company"):
            co = bc.company
            label = getattr(co, "label", None) or co.nickname
            if label and label not in company_names_by_brand[bc.brand_id]:
                company_names_by_brand[bc.brand_id].append(label)

    # Family names via ProductGroupMembership (canonical family storage)
    families_by_product_id: dict[int, str] = {}
    if products_by_id:
        from django.db.models import F as _F
        from core.models import ProductGroupMembership

        for pid, gname in (
            ProductGroupMembership.objects.filter(
                product__id__in=list(products_by_id),
                group__group_kind="family",
                membership_status="included",
                taxonomy_version_id=_F("group__rule_taxonomy_version_id"),
            )
            .order_by("group_id")
            .values_list("product__id", "group__name")
        ):
            families_by_product_id.setdefault(pid, gname)

    providers_by_product_key: dict[str, list[str]] = defaultdict(list)
    product_keys = [p.product_key for p in products_by_id.values() if p.product_key]
    if product_keys:
        mapping_rows = (
            SourceSubjectMapping.objects.filter(
                subject__subject_kind="product",
                subject__product_id__in=product_keys,
            )
            .values_list("subject__product_id", "source_id")
            .distinct()
        )
        for pkey, src_id in mapping_rows:
            short = PROVIDER_SHORT_LABELS.get(src_id, src_id)
            skey = str(pkey)
            if short not in providers_by_product_key[skey]:
                providers_by_product_key[skey].append(short)

    # 3b. Batched live observations & verified PostBrandProduct counts for resolved products
    pbp_counts_by_pid: dict[int, int] = {}
    obs_by_pid: dict[int, list[tuple[str, int]]] = defaultdict(list)
    if products_by_id:
        pids_list = list(products_by_id)
        pbp_counts_by_pid = dict(
            PostBrandProduct.objects.filter(product_id__in=pids_list)
            .values("product_id")
            .annotate(n=Count("post_id"))
            .values_list("product_id", "n")
        )
        for pid, src_id, cnt in (
            CollectionObservation.objects.filter(product_id__in=pids_list, status="ok")
            .values("product_id", "run__job__source_id")
            .annotate(n=Count("id"))
            .values_list("product_id", "run__job__source_id", "n")
        ):
            short = PROVIDER_SHORT_LABELS.get(src_id or "", src_id or "obs")
            obs_by_pid[pid].append((short, int(cnt)))

    # 3c. Batched 7-day duplicate dossier counts by exact upper-cased pulse-name-v1
    dupes_7d_by_upper: dict[str, int] = {}
    upper_names = sorted({n.upper() for n in names_by_dossier.values() if n})
    if upper_names:
        cutoff_7d = now_dt - timedelta(days=7)
        if connection.vendor == "postgresql":
            md5s = [hashlib.md5(u.encode("utf-8")).hexdigest() for u in upper_names]
            dup_qs = (
                EventDossierClaim.objects.annotate(
                    _name_hash=Func(Upper("assertion_text"), function="MD5", output_field=CharField()),
                    _upper_name=Upper("assertion_text"),
                )
                .filter(
                    scope_key__startswith="pulse-name-v1:",
                    _name_hash__in=md5s,
                    _upper_name__in=upper_names,
                    event_dossier_source__event_dossier__merged_into_id__isnull=True,
                    event_dossier_source__event_dossier__created_at__gte=cutoff_7d,
                )
                .values("_upper_name")
                .annotate(n=Count("event_dossier_source__event_dossier_id", distinct=True))
                .values_list("_upper_name", "n")
            )
        else:
            dup_qs = (
                EventDossierClaim.objects.annotate(_upper_name=Upper("assertion_text"))
                .filter(
                    scope_key__startswith="pulse-name-v1:",
                    _upper_name__in=upper_names,
                    event_dossier_source__event_dossier__merged_into_id__isnull=True,
                    event_dossier_source__event_dossier__created_at__gte=cutoff_7d,
                )
                .values("_upper_name")
                .annotate(n=Count("event_dossier_source__event_dossier_id", distinct=True))
                .values_list("_upper_name", "n")
            )
        dupes_7d_by_upper = {u: int(n) for u, n in dup_qs}

    # 4. Assemble plain-text audit rows
    results: list[dict[str, Any]] = []
    for d in dossiers:
        did = d["id"]
        reviewed_pid = d["reviewed_product_id"]
        c_pids = sorted(claimed_products.get(did, ()))
        primary_pid = reviewed_pid or (c_pids[0] if c_pids else None)
        product = products_by_id.get(primary_pid) if primary_pid else None

        brand_id = (
            (product.brand_id if product else None)
            or (sorted(claimed_brands.get(did, ()))[0] if claimed_brands.get(did) else None)
        )
        brand = brands_by_id.get(brand_id) if brand_id else None
        companies = company_names_by_brand.get(brand_id, []) if brand_id else []

        date_tuple = best_date_by_dossier.get(did)
        supported_date = date_tuple[1] if date_tuple else None
        supported_date_kind = date_tuple[2] if date_tuple else None

        providers = (
            sorted(providers_by_product_key.get(str(product.product_key), []))
            if product and product.product_key
            else []
        )
        if sources_by_dossier.get(did) and any(s["kind"] == "x" for s in sources_by_dossier[did]):
            if "X" not in providers:
                providers.append("X")

        intake_outcome = d["intake_outcome"]
        is_merged = d["merged_into_id"] is not None
        is_suppressed = is_merged or (intake_outcome in SUPPRESSED_OUTCOMES)
        identity_conflict = len(c_pids) > 1 or len(claimed_brands.get(did, ())) > 1
        category_conflict = len(claim_categories.get(did, ())) > 1
        can_open_chart = bool(
            product
            and not getattr(product, "private", False)
            and not getattr(product, "disabled", False)
            and not is_suppressed
            and not identity_conflict
        )

        flags: list[str] = []
        if is_merged:
            flags.append("MERGED")
        if intake_outcome in SUPPRESSED_OUTCOMES:
            flags.append(f"SUPPRESSED:{intake_outcome}")
        if identity_conflict:
            flags.append("ID_CONFLICT")
        if category_conflict:
            flags.append("CAT_CONFLICT")
        if product is None:
            flags.append("NO_PRODUCT")
        if brand is None:
            flags.append("NO_BRAND")
        if supported_date is None:
            flags.append("NO_DATE")
        if product is not None and not [p for p in providers if p != "X"]:
            flags.append("NO_PROVIDER")
        if not can_open_chart:
            flags.append("NO_CHART")

        product_type = (
            (
                getattr(product.product_type, "code", None)
                or getattr(product.product_type, "display_name", None)
                or str(product.product_type)
            )
            if product and product.product_type_id
            else (
                sorted(claim_categories.get(did, ()))[0]
                if claim_categories.get(did)
                else "—"
            )
        )
        description = ""
        if product and getattr(product, "notes", None):
            description = " ".join(str(product.notes).split())[:160]
        elif did in claim_descriptions:
            description = claim_descriptions[did]

        # Compute U6 observability fields
        rev_at = d.get("review_recorded_at")
        if rev_at is not None and d.get("created_at") is not None:
            p2_status = f"reviewed · {_format_duration_compact(rev_at - d['created_at'])}"
        else:
            p_pid = primary_post_id.get(did)
            det = detection_by_post.get(p_pid) if p_pid else None
            if det is None:
                p2_status = "untracked"
            elif det[1]:
                p2_status = f"err: {det[1][:24]}"
            elif det[0] is not None:
                p2_status = "done · unlinked"
            else:
                p2_status = f"queued · {_format_duration_compact(now_dt - det[2])}"

        if supported_date is None:
            date_sync = "—"
        elif did in assertion_dated_dossiers:
            date_sync = "synced"
        else:
            date_sync = "finding-only"

        if product is None:
            live_obs_label = "—"
        else:
            parts: list[str] = []
            pbp_n = pbp_counts_by_pid.get(product.pk, 0)
            if pbp_n:
                parts.append(f"PBP:{pbp_n}")
            for src_short, cnt in sorted(obs_by_pid.get(product.pk, ())):
                parts.append(f"{src_short}:{cnt}")
            live_obs_label = " · ".join(parts) if parts else "X-brand only"

        raw_name = names_by_dossier.get(did)
        dupes_7d = dupes_7d_by_upper.get(raw_name.upper(), 1) if raw_name else None

        results.append(
            {
                "id": str(did),
                "short_id": str(did)[:8],
                "name": raw_name
                or (product.display_name if product else None)
                or "(unnamed)",
                "created_at": d["created_at"],
                "post_created_at": earliest_post_at.get(did),
                "first_seen_at": d["first_seen_at"],
                "p2_status": p2_status,
                "supported_date": supported_date,
                "supported_date_kind": supported_date_kind,
                "date_sync": date_sync,
                "dupes_7d": dupes_7d,
                "product_name": product.display_name if product else None,
                "product_repo_id": (product.repo_id or None) if product else None,
                "product_key": str(product.product_key)[:8] if product and product.product_key else None,
                "product_identity_state": (
                    "reviewed" if reviewed_pid else ("reported" if product else "pending")
                ),
                "family": families_by_product_id.get(product.pk) if product else None,
                "brand": (brand.display_name or brand.nickname) if brand else None,
                "companies": companies[:2],
                "product_type": product_type,
                "access_channels": sorted(access_channels.get(did, ())),
                "description": description,
                "sources_count": source_counts.get(did, 0),
                "sources": sources_by_dossier.get(did, []),
                "novelty": novelty_by_dossier.get(did) or "—",
                "intake_outcome": intake_outcome or "—",
                "review_state": d["review_state"] or "pending",
                "merged_into": str(d["merged_into_id"])[:8] if is_merged else None,
                "can_open_chart": can_open_chart,
                "providers": providers,
                "live_obs_label": live_obs_label,
                "flags": flags,
                "has_conflict": identity_conflict or category_conflict,
                "missing_core": product is None or supported_date is None,
                "is_suppressed": is_suppressed,
            }
        )
    return results


def pulse_audit_page(
    *,
    filter_key: str = "all",
    query: str = "",
    page: int = 1,
    page_size: int = AUDIT_PAGE_SIZE,
) -> dict[str, Any]:
    """Return one strictly bounded page of Pulse audit rows + 24h health strip."""
    valid_filters = {k for k, _ in PULSE_AUDIT_FILTERS}
    active_filter = filter_key if filter_key in valid_filters else "all"
    clean_q = (query or "").strip()
    page_num = max(1, int(page or 1))
    limit = max(1, min(int(page_size or AUDIT_PAGE_SIZE), 100))

    latest_intake = Subquery(
        EventDossierIntakeDecision.objects.filter(event_dossier_id=OuterRef("pk"))
        .order_by("-recorded_at", "-id")
        .values("outcome")[:1]
    )

    qs = (
        EventDossier.objects.filter(event_kind_reference__code="product_release")
        .annotate(intake_outcome=latest_intake)
        .order_by("-created_at", "-id")
    )

    if active_filter == "suppressed":
        qs = qs.filter(
            Q(merged_into_id__isnull=False) | Q(intake_outcome__in=list(SUPPRESSED_OUTCOMES))
        )

    if clean_q:
        qs = qs.filter(
            Q(id__icontains=clean_q)
            | Q(sources__claims__assertion_text__icontains=clean_q)
            | Q(sources__claims__reported_product__display_name__icontains=clean_q)
            | Q(sources__claims__reported_brand__nickname__icontains=clean_q)
            | Q(current_review__product_release__product__display_name__icontains=clean_q)
        ).distinct()

    value_fields = (
        "id",
        "created_at",
        "first_seen_at",
        "merged_into_id",
        "intake_outcome",
        "current_review__review_state",
        "current_review__product_release__product_id",
        "current_review__recorded_at",
    )

    def _to_dicts(rows_iter) -> list[dict[str, Any]]:
        return [
            {
                "id": r[0],
                "created_at": r[1],
                "first_seen_at": r[2],
                "merged_into_id": r[3],
                "intake_outcome": r[4],
                "review_state": r[5],
                "reviewed_product_id": r[6],
                "review_recorded_at": r[7],
            }
            for r in rows_iter
        ]

    if active_filter in ("all", "suppressed"):
        offset = (page_num - 1) * limit
        raw_slice = list(qs.values_list(*value_fields)[offset : offset + limit + 1])
        has_next = len(raw_slice) > limit
        rows = _enrich_dossiers(_to_dicts(raw_slice[:limit]))
    else:
        # Bounded recent scan (<=400 newest dossiers) for derived conflict/missing/chart filters.
        raw_pool = list(qs.values_list(*value_fields)[:AUDIT_FILTER_SCAN_CAP])
        enriched_pool = _enrich_dossiers(_to_dicts(raw_pool))
        if active_filter == "conflicts":
            matched = [r for r in enriched_pool if r["has_conflict"]]
        elif active_filter == "missing":
            matched = [r for r in enriched_pool if r["missing_core"]]
        else:  # not_chartable
            matched = [r for r in enriched_pool if not r["can_open_chart"]]
        offset = (page_num - 1) * limit
        rows = matched[offset : offset + limit]
        has_next = len(matched) > offset + limit

    return {
        "rows": rows,
        "page": page_num,
        "page_size": limit,
        "has_prev": page_num > 1,
        "has_next": has_next,
        "active_filter": active_filter,
        "filters": PULSE_AUDIT_FILTERS,
        "query": clean_q,
        "health": pulse_health_24h(),
        "panel_registry": ADMIN_PANEL_REGISTRY,
    }

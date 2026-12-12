"""Persist fresh product-release reports as typed EventDossier claims.

The immutable intake packet preserves source wording for audit and correction.
This module makes no provider or model calls.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

from django.db import connection, transaction
from django.utils import timezone

from core.collection_capture import archive_document
from core.event_dossiers import identity_key
from core.models import (
    EventClaimKind,
    EventDossier,
    EventDossierClaim,
    EventDossierSource,
    EventKind,
    ReleaseMaturity,
)
from core.product_release_findings import NOVELTIES, cited_publisher_handle, same_release_names

CLAIM_FIELDS = frozenset(
    {
        "organization_name",
        "organization_handle",
        "release_precision",
        "brand_id",
        "source_url",
        "version",
        "release_value",
        "model_name",
        "candidate_repo_id",
        "categories",
        "confidence",
        "release_channel",
    }
)


def _validate_record(record):
    if not isinstance(record, dict) or not record.keys() <= CLAIM_FIELDS:
        raise ValueError("Unreviewed product-release extraction keys")
    if (
        not isinstance(record.get("model_name"), str)
        or not record["model_name"].strip()
    ):
        raise ValueError("Product-release extraction needs a model name")
    for name in (
        "organization_name",
        "organization_handle",
        "brand_id",
        "source_url",
        "version",
        "release_value",
        "candidate_repo_id",
        "release_channel",
        "release_precision",
    ):
        if (
            name in record
            and record[name] is not None
            and not isinstance(record[name], str)
        ):
            raise ValueError(f"Invalid product-release extraction {name}")
    if "categories" in record and (
        not isinstance(record["categories"], list)
        or any(not isinstance(value, str) for value in record["categories"])
    ):
        raise ValueError("Invalid product-release categories")
    if "confidence" in record and record["confidence"] is not None:
        if isinstance(record["confidence"], bool):
            raise ValueError("Invalid product-release confidence")
        qualitative = isinstance(record["confidence"], str) and record[
            "confidence"
        ] in {"low", "medium", "high"}
        if not qualitative:
            try:
                confidence = float(record["confidence"])
            except (TypeError, ValueError) as error:
                raise ValueError("Invalid product-release confidence") from error
            if not math.isfinite(confidence) or not 0 <= confidence <= 1:
                raise ValueError("Invalid product-release confidence")
    return record


def _effective_fields(value, precision):
    fields = {"effective_precision": precision}
    if precision == "unknown":
        if value is not None:
            raise ValueError("Unknown release date must have no value")
    elif precision == "day":
        fields["effective_date"] = date.fromisoformat(value)
    elif precision == "month":
        year, month = value.split("-")
        fields.update(effective_year=int(year), effective_month=int(month))
    elif precision == "year":
        fields["effective_year"] = int(value)
    else:
        raise ValueError(f"Unsupported release date precision: {precision}")
    return fields


@transaction.atomic
def record_release_report(
    *,
    post,
    record,
    release_identity,
    observed_name,
    source_url,
    brand=None,
    candidate=None,
    maturity_code,
    release_value,
    release_precision,
    extraction_version,
    queue_acquisition=False,
):
    """Save one fresh source claim without writing the retired prototype tables."""
    if brand is not None and candidate is not None:
        raise ValueError("Release report cannot name two original owners")
    _validate_record(record)
    packet = {
        "schema": "product-release-intake-v1",
        "record": record,
        "source_post_id": post.pk,
        "release_identity": release_identity,
        "extraction_version": extraction_version,
    }
    body = json.dumps(
        packet, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    archive = archive_document(
        body,
        encoding="selected-json-canonical-v1",
        capture_kind="product_release_intake",
    )
    kind = EventKind.objects.get(code="product_release")
    key = identity_key("product-release-v1", release_identity)
    now = timezone.now()
    first_seen_at = post.fetched_at
    last_seen_at = post.fetched_at
    dossier, created = EventDossier.objects.get_or_create(
        identity_key=key,
        defaults={
            "event_kind_reference": kind,
            "first_seen_at": first_seen_at,
            "last_seen_at": last_seen_at,
            "created_at": now,
        },
    )
    dossier = EventDossier.objects.select_for_update().get(pk=dossier.pk)
    if dossier.event_kind_reference_id != kind.pk:
        raise ValueError("Release report identity belongs to another kind")
    source, _ = EventDossierSource.objects.get_or_create(
        event_dossier=dossier, post=post, defaults={"linked_at": now}
    )
    excerpt = post.text or observed_name
    if not excerpt.strip():
        raise ValueError("Release report has no source excerpt")
    claim_hash = hashlib.sha256(
        f"product-release-intake-v1:{post.pk}:{archive.content_sha256}".encode()
    ).hexdigest()
    claim, claim_created = EventDossierClaim.objects.get_or_create(
        claim_hash=claim_hash,
        defaults={
            "event_dossier_source": source,
            "claim_kind_reference": EventClaimKind.objects.get(code="release_report"),
            "source_archive": archive,
            "reported_brand": brand,
            "reported_brand_discovery_candidate": candidate,
            "release_maturity_reference": ReleaseMaturity.objects.get(
                code=maturity_code
            ),
            "scope_key": release_identity,
            "extraction_version": extraction_version,
            "recorded_at": now,
            "assertion_text": observed_name,
            "source_excerpt": excerpt,
            "source_locator": source_url,
            "source_hash": hashlib.sha256(excerpt.encode()).hexdigest(),
            **_effective_fields(release_value, release_precision),
        },
    )
    if (
        claim.event_dossier_source_id != source.pk
        or claim.source_archive_id != archive.pk
    ):
        raise ValueError("Release report claim identity collision")
    if dossier.last_seen_at < post.fetched_at:
        EventDossier.objects.filter(pk=dossier.pk).update(last_seen_at=post.fetched_at)
    if queue_acquisition:
        from core.product_release_acquisition import queue_after_commit

        queue_after_commit(claim.pk)
    return dossier, created, claim_created


# Classifier findings are evidence packets, not canonical Product identities.
_PULSE_FINDING_FIELDS = frozenset(
    {
        "finding_key",
        "observed_name",
        "version",
        "variant",
        "novelty",
        "category",
        "brand_id",
        "brand_candidate_id",
        "candidate_repo_id",
        "assertions",
    }
)
_PULSE_OPTIONAL_FINDING_FIELDS = frozenset({
    "issuer_evidence", "lineage_evidence", "publisher_profile", "family_evidence", "alias_evidence",
    "repository_stop_reason", "reference_evidence", "relationship_evidence", "reporting_window", "access_page",
})
_PULSE_ASSERTION_FIELDS = frozenset(
    {
        "claim_kind",
        "assertion_text",
        "source_excerpt",
        "source_locator",
        "access_channel",
        "effective_precision",
        "event_timezone",
        "effective_at",
        "effective_date",
        "effective_year",
        "effective_month",
        "not_before",
        "not_after",
    }
)


def _pulse_source(source):
    from core.models import CollectionObservation, Post

    if not isinstance(source, dict) or set(source) != {"kind", "id"}:
        raise ValueError("Invalid finding source")
    if source["kind"] == "post" and isinstance(source["id"], str) and source["id"]:
        post = Post.objects.get(pk=source["id"])
        return {"kind": "post", "id": post.pk}, post.fetched_at, post
    if (
        source["kind"] == "observation"
        and type(source["id"]) is int
        and source["id"] > 0
    ):
        observation = CollectionObservation.objects.get(pk=source["id"])
        if observation.post_id:
            return {
                "kind": "post",
                "id": observation.post_id,
            }, observation.post.fetched_at, observation.post
        return {"kind": "observation", "id": observation.pk}, observation.observed_at, None
    raise ValueError("Invalid finding source")


def _cited_references(finding, post, links):
    """Verify every external locator against the source that will own its claim."""
    from core.product_release_findings import source_reference_supported

    references = finding["reference_evidence"]
    if not isinstance(references, list):
        raise ValueError("Invalid finding reference evidence")  # noqa: TRY004 -- Invalid publication payload.
    by_content = {}
    for reference in references:
        if (post is None or not isinstance(reference, dict)
                or set(reference) != {"role", "url", "source_locator", "source_excerpt"}
                or not all(isinstance(value, str) and value for value in reference.values())
                or reference["source_locator"] not in (post.tweet_url, post.tweet_twitter_url)
                or not source_reference_supported(finding["observed_name"], reference, post.text, links)):
            raise ValueError("Finding reference is not supported by its source post")
        encoded = json.dumps(reference, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if encoded in by_content:
            raise ValueError("Duplicate finding reference")
        by_content[encoded] = reference
    return sorted(by_content.items())


def reported_relationship_passages(post):
    """Map saved source URLs to the exact passages supplied for this post."""
    from collections import defaultdict

    from core.models import Post

    passages = defaultdict(set)
    if post is None:
        return passages

    def record(row, *texts):
        for url in (row.tweet_url, row.tweet_twitter_url):
            if url:
                passages[url].update(text for text in texts if text)

    record(post, post.text, post.text_en)
    related_ids = {post.quoted_status_id_id, post.in_reply_to_id} - {None}
    for row in Post.objects.filter(pk__in=related_ids).only("tweet_id", "text", "tweet_url", "tweet_twitter_url"):
        if row.pk == post.quoted_status_id_id:
            record(row, post.quoted_text)
        if row.pk == post.in_reply_to_id:
            record(row, row.text)
    return passages


def _reported_relationships(finding, passages):
    from core.product_release_findings import relationship_is_source_supported

    relationships = finding["relationship_evidence"]
    if not isinstance(relationships, list):
        raise ValueError("Invalid reported offering relationships")  # noqa: TRY004 -- Invalid publication payload.
    by_content = {}
    for edge in relationships:
        if (not isinstance(edge, dict)
                or set(edge) != {"relationship_kind", "related_name", "source_locator", "source_excerpt"}
                or not all(isinstance(value, str) and value for value in edge.values())
                or not any(relationship_is_source_supported(finding["observed_name"], edge, text)
                           for text in passages.get(edge["source_locator"], ()))):
            raise ValueError("Reported offering relationship lacks source evidence")
        encoded = json.dumps(edge, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if encoded in by_content:
            raise ValueError("Duplicate reported offering relationship")
        by_content[encoded] = edge
    return sorted(by_content.items())


def _pulse_assertion(value):
    from datetime import date, datetime

    if not isinstance(value, dict) or set(value) != _PULSE_ASSERTION_FIELDS:
        raise ValueError("Invalid finding assertion")
    result = dict(value)
    if result["claim_kind"] not in {
        "announcement",
        "availability",
        "repository_created",
        "release_report",
        "release_signal",
        "source_stated_release",
        "first_observed_usage",
        "rumor",
        "release_context",
    }:
        raise ValueError("Invalid finding claim kind")
    for field in ("assertion_text", "source_excerpt"):
        if not isinstance(result[field], str) or not result[field].strip():
            raise ValueError("Finding assertion needs source text")
    for field in ("effective_at", "not_before", "not_after"):
        if result[field] is not None:
            result[field] = datetime.fromisoformat(result[field])
    if result["effective_date"] is not None:
        result["effective_date"] = date.fromisoformat(result["effective_date"])
    return result


def _pulse_revision(value):
    import re

    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Invalid finding revision")
    return value


def project_finding_novelty(anchor, finding):
    """Expose a validated source subtype to the web role, retaining only a short excerpt."""
    from core.event_dossiers import add_claim

    if finding["novelty"] not in NOVELTIES:
        raise ValueError("Invalid finding novelty")
    scope = f"pulse-novelty-v1:{finding['finding_key']}"
    existing = EventDossierClaim.objects.filter(
        event_dossier_source_id=anchor.event_dossier_source_id, source_archive_id=anchor.source_archive_id,
        scope_key=scope, extraction_version=anchor.extraction_version,
    ).values_list("assertion_text", flat=True).first()
    if existing is not None:
        if existing != finding["novelty"]:
            raise ValueError("Conflicting saved novelty projection")
        return
    add_claim(anchor.event_dossier_source_id, claim_kind="release_context", scope_key=scope,
              assertion_text=finding["novelty"], source_excerpt=anchor.source_excerpt[:160],
              source_locator=anchor.source_locator, extraction_version=anchor.extraction_version,
              source_archive_id=anchor.source_archive_id)



def _persist_reported_model_repo(source, finding):
    from core.product_release_pipeline import retain_github_lead
    from core.release_github_identity import _path
    from core.release_publisher_recovery import _offering_key, _urls

    post = source.post
    name = finding.get("observed_name")
    if (not name or post.is_retweet or finding.get("novelty") not in
            {"new_release", "availability_update", "historical_release"}):
        return
    matches = {}
    for url in _urls({"text": post.text, "entities": post.entities}):
        parts = _path(url)
        if parts and parts[1] and _offering_key(parts[1]) == _offering_key(name):
            repository = "/".join(parts)
            matches.setdefault(repository.casefold(), (repository, url))
    if len(matches) == 1:
        latest = source.event_dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
        repository, url = next(iter(matches.values()))
        retain_github_lead(source, repository, url, enqueue=not latest or latest.outcome not in {"non_release", "scam"})


def _offering_label(finding):
    return tuple(finding.get(field) for field in ("observed_name", "version", "variant"))


def _compatible_source_finding(prior, current):
    """Keep separate claims when the same words carry conflicting identities."""
    for field in ("brand_id", "brand_candidate_id", "candidate_repo_id"):
        if prior.get(field) and current.get(field) and prior[field] != current[field]:
            return False
    old_issuer = prior.get("issuer_evidence") or {}
    new_issuer = current.get("issuer_evidence") or {}
    for field in ("relation", "observed_name", "observed_handle"):
        old, new = old_issuer.get(field), new_issuer.get(field)
        if old and new and old.casefold() != new.casefold():
            return False
    name = current["observed_name"]
    return any(
        old["source_locator"] == new["source_locator"]
        and name in old["source_excerpt"] and name in new["source_excerpt"]
        and (old["source_excerpt"] in new["source_excerpt"] or new["source_excerpt"] in old["source_excerpt"])
        for old in prior["assertions"]
        for new in current["assertions"]
    )


def _prior_post_findings(source, revision, findings):
    """Read revision evidence for the same post before assigning dossier identities."""
    labels = Counter(
        _offering_label(finding)
        for finding in findings
        if isinstance(finding, dict)
        and isinstance(finding.get("observed_name"), str)
        and all(finding.get(key) is None or isinstance(finding[key], str) for key in ("version", "variant"))
    )
    names = {label[0] for label, count in labels.items() if count == 1}
    existing, prior = {}, defaultdict(list)
    if source["kind"] != "post" or not names:
        return existing, prior

    # Classifier revisions can have different evidence keys for the same post.
    # Serialize this lookup and the writes without locking the Post row.
    lock_key = int(hashlib.sha256(f"pulse-dossier-source:{source['id']}".encode()).hexdigest()[:15], 16)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_key])
        if not cursor.fetchone()[0]:
            raise ValueError("Release dossier source is busy")
    claims = EventDossierClaim.objects.filter(
        event_dossier_source__post_id=source["id"],
        event_dossier_source__event_dossier__merged_into__isnull=True,
        scope_key__startswith="pulse-finding-v1:",
        extraction_version__startswith="pulse-classified-findings-v1:",
    ).select_related("source_archive", "event_dossier_source")
    for claim in claims:
        packet = _read_pulse_packet(claim)
        previous = packet["finding"]
        if previous["observed_name"] not in names:
            continue
        dossier_id = claim.event_dossier_source.event_dossier_id
        if claim.extraction_version == revision:
            key = previous["finding_key"]
            if existing.setdefault(key, dossier_id) != dossier_id:
                raise ValueError("Finding has multiple dossiers for one revision")
        elif labels[_offering_label(previous)] == 1:
            prior[_offering_label(previous)].append((dossier_id, previous))
    return existing, prior


_HOST_PREFIX_RE = re.compile(
    r"(?:"
    r"\b(?:is\s+|are\s+)?(?:now\s+)?(?:live|available|hosted|running|deployed|accessible)\s+(?:on|in|via)\s+"
    r"|上线(?:到[了]?|了)?\s*"
    r"|登陆\s*"
    r"|在\s*"
    r")$",
    re.IGNORECASE,
)


def _is_host_only_mention(text, term):
    """True when every mention of ``term`` in ``text`` is a third-party hosting phrase
    (e.g. 'live on VivaReel', '上线 Renoise 了') rather than a publisher attribution."""
    if not text or not term:
        return False
    matches = list(re.finditer(rf"(?<![0-9a-z]){re.escape(term)}(?![0-9a-z])", text, re.IGNORECASE))
    if not matches:
        return False
    for m in matches:
        before = text[max(0, m.start() - 40):m.start()]
        if not _HOST_PREFIX_RE.search(before):
            return False
    return True


_MULTILINGUAL_BRAND_HINTS = (
    (re.compile(r"英伟达|エヌビディア|\bnvidia\b", re.IGNORECASE), ("nvidia", "nemo_megatron")),
    (re.compile(r"蚂蚁百灵|inclusionai", re.IGNORECASE), ("inclusionai",)),
    (re.compile(r"(?:阿里巴巴|阿里|\balibaba\b)", re.IGNORECASE), ("wan", "qwen")),
    (re.compile(r"\bcohere\b", re.IGNORECASE), ("cohere",)),
    (re.compile(r"\bminimax\b", re.IGNORECASE), ("minimax",)),
    (re.compile(r"\bmeta\b", re.IGNORECASE), ("llama",)),
    (re.compile(r"华为|\bhuawei\b", re.IGNORECASE), ("huawei",)),
    (re.compile(r"\bmicrosoft\b|微软", re.IGNORECASE), ("microsoft",)),
)
_HF_OWNER_URL_RE = re.compile(r"https?://huggingface\.co/([A-Za-z0-9_.-]+)/[A-Za-z0-9_.-]+", re.IGNORECASE)


_MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10, "october": 10,
    "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_FULL_DATE_RE = re.compile(
    r"(?:(?P<y1>20\d{2})\s*[-/年]\s*(?P<m1>1[0-2]|0?[1-9])\s*[-/月]\s*(?P<d1>3[01]|[12]\d|0?[1-9])(?:\s*[日号])?"
    r"|(?P<mon2>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(?P<d2>3[01]|[12]\d|0?[1-9]),?\s+(?P<y2>20\d{2}))",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    r"(?:(?<![0-9年/.\-])(?P<m1>1[0-2]|0?[1-9])\s*月\s*(?P<d1>3[01]|[12]\d|0?[1-9])\s*[日号]"
    r"|\b(?P<mon2>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(?P<d2>3[01]|[12]\d|0?[1-9])\b(?!\s*,?\s*20\d{2}))",
    re.IGNORECASE,
)
_TODAY_RELEASE_RE = re.compile(
    r"本日(?:リリース|公開|発表|発売)|今天(?:正式|发布|上线|开源|推出)|今日(?:正式|发布|上线|开源|推出)"
    r"|刚刚(?:正式)?(?:发布|上线|开源|推出)|刚(?:正式)?(?:发布|上线|开源)"
    r"|\b(?:released|launched|shipped|out|announced|open[- ]?sourced)\s+today\b"
    r"|\bjust\s+(?:released|launched|shipped|announced|dropped|open[- ]?sourced)\b"
    r"|\b(?:launching|releasing|shipping)\s+today\b"
    r"|\b(?:is\s+now\s+(?:live|out|available)|out\s+now|now\s+live|is\s+here)\b"
    r"|\btoday\s+we(?:'re|\s+are)\s+(?:releasing|launching|introducing|announcing|open[- ]?sourcing)\b",
    re.IGNORECASE,
)
_FUTURE_OR_SPECULATIVE_RE = re.compile(
    r"\b(?:coming\s+soon|next\s+(?:week|month|year)|rumor|rumour|leaked?\s+for\s+next|expected\s+to\s+launch|not\s+yet\s+(?:released|launched|available))\b"
    r"|即将(?:发布|上线)|下周(?:发布|上线)|下个月(?:发布|上线)|尚未(?:发布|上线|开源)|还未(?:发布|上线|开源)",
    re.IGNORECASE,
)
_YESTERDAY_RELEASE_RE = re.compile(
    r"\bdepuis\s+hier\b|昨天(?:正式|发布|上线|推出|杀进)|昨日(?:公開|リリース|発表)"
    r"|\b(?:released|launched|shipped|announced|open[- ]?sourced)\s+yesterday\b",
    re.IGNORECASE,
)


def _extract_source_effective_date(post, first, assertions, *, novelty=None):
    """Conservative deterministic date recovery when the extractor left effective_precision='unknown'.

    Only accepts a single unambiguous day in the assertion/excerpt that is anchored within
    [anchor_day - 30d, anchor_day + 1d] (rejecting multi-date recaps and future targets).
    """
    anchor_dt = None
    if post is not None:
        anchor_dt = post.created_at or post.fetched_at
    anchor_day = anchor_dt.date() if anchor_dt is not None else None
    texts = [first.get("assertion_text") or "", first.get("source_excerpt") or ""]
    for a in assertions[1:]:
        if isinstance(a, dict):
            texts.append(a.get("assertion_text") or "")
            texts.append(a.get("source_excerpt") or "")
    combined = "\n".join(t for t in texts if t)
    if not combined:
        return None

    found_dates = set()
    for m in _FULL_DATE_RE.finditer(combined):
        try:
            if m.group("y1"):
                d = date(int(m.group("y1")), int(m.group("m1")), int(m.group("d1")))
            else:
                d = date(int(m.group("y2")), _MONTH_MAP[m.group("mon2").lower()], int(m.group("d2")))
            found_dates.add(d)
        except ValueError:
            continue
    if anchor_day is not None:
        for m in _MONTH_DAY_RE.finditer(combined):
            try:
                month = int(m.group("m1")) if m.group("m1") else _MONTH_MAP[m.group("mon2").lower()]
                day = int(m.group("d1")) if m.group("d1") else int(m.group("d2"))
                d = date(anchor_day.year, month, day)
                # Handle year boundary (e.g., Jan 1 post referencing Dec 31)
                if (d - anchor_day).days > 180:
                    d = date(anchor_day.year - 1, month, day)
                elif (anchor_day - d).days > 180:
                    d = date(anchor_day.year + 1, month, day)
                found_dates.add(d)
            except ValueError:
                continue
    if len(found_dates) == 1:
        candidate = next(iter(found_dates))
        if anchor_day is None or (anchor_day - timedelta(days=30) <= candidate <= anchor_day + timedelta(days=1)):
            return candidate
        return None
    if len(found_dates) > 1 or anchor_day is None:
        return None
    if _FUTURE_OR_SPECULATIVE_RE.search(combined):
        return None
    if _YESTERDAY_RELEASE_RE.search(combined):
        return anchor_day - timedelta(days=1)
    if _TODAY_RELEASE_RE.search(combined) and novelty != "historical_release":
        return anchor_day
    return None


def _is_link_roundup_post(post_text: str | None) -> bool:
    """True when a post is a multi-line show-notes/link roundup (3+ lines with URLs)."""
    if not post_text:
        return False
    url_lines = sum(1 for line in post_text.splitlines() if "http://" in line or "https://" in line)
    return url_lines >= 3


def _source_brand_id(post, finding, first, *, multi_finding: bool = False):
    """Resolve a source-backed Brand nickname when the classifier left brand_id empty.

    Requires direct textual corroboration in the post/excerpt or an explicit issuer/offering
    brand prefix or HF repo owner backed by the Brand catalog; never invents a brand from
    harvest attribution alone (e.g. a third-party post attributed to ``llama`` that never
    mentions Llama stays None) and never promotes a third-party hosting platform
    ('live on X', '上线 X') as issuer. On multi-finding or link-roundup posts, URL and
    single-brand text corroboration are restricted to the finding's own excerpt/references
    so unrelated items cannot inherit another topic's brand.
    """
    if finding.get("brand_id"):
        return finding["brand_id"]
    if post is None:
        return None
    from django.db.models import Q
    from core.models import Brand, BrandAccount, PostBrand

    excerpt_text = " ".join(filter(None, [first.get("source_excerpt"), first.get("assertion_text")]))
    scoped_only = bool((multi_finding or _is_link_roundup_post(post.text)) and excerpt_text)
    text = excerpt_text if scoped_only else " ".join(filter(None, [excerpt_text, post.text or ""]))
    issuer = finding.get("issuer_evidence") or {}
    issuer_name = (issuer.get("observed_name") or "").strip() if isinstance(issuer, dict) else ""
    if issuer_name and not _is_host_only_mention(text, issuer_name):
        hits = list(Brand.objects.filter(is_sentinel=False, display_name__iexact=issuer_name).values_list("nickname", flat=True)[:2])
        if len(hits) == 1:
            return hits[0]

    # 1. Explicit HF repository owner (candidate_repo_id or expanded HF URL in scope).
    hf_owners = set()
    cand_repo = (finding.get("candidate_repo_id") or "").strip()
    if "/" in cand_repo:
        hf_owners.add(cand_repo.split("/", 1)[0])
    if scoped_only:
        ref_urls = [
            row.get("url", "")
            for row in (finding.get("reference_evidence") or ())
            if isinstance(row, dict)
        ]
        url_blobs = [excerpt_text, *ref_urls]
    else:
        urls = [u.get("expanded_url", "") for u in ((post.entities or {}).get("urls") or []) if isinstance(u, dict)]
        url_blobs = [post.text or "", *urls]
    for blob in url_blobs:
        for m in _HF_OWNER_URL_RE.finditer(blob):
            owner_slug = m.group(1)
            if owner_slug.lower() not in {"blog", "spaces", "datasets", "docs", "papers", "collections"}:
                hf_owners.add(owner_slug)
    if len(hf_owners) == 1:
        owner_slug = next(iter(hf_owners))
        hf_brand = (
            BrandAccount.objects.filter(
                account__data_source_id="hf",
                account__normalized_handle=owner_slug.casefold(),
                brand__is_sentinel=False,
            ).values_list("brand_id", flat=True).distinct()[:2]
        )
        if len(hf_brand) == 1:
            return hf_brand[0]
        direct = list(Brand.objects.filter(is_sentinel=False, nickname__iexact=owner_slug).values_list("nickname", flat=True)[:2])
        if len(direct) == 1:
            return direct[0]

    # 2. Offering name prefix backed by a Company-owned Brand.
    obs = (finding.get("observed_name") or "").strip()
    if obs:
        first_tok = re.split(r"[\s\-/:]+", obs, maxsplit=1)[0].strip()
        if len(first_tok) >= 3 and len(first_tok) < len(obs):
            hits = list(
                Brand.objects.filter(
                    is_sentinel=False,
                    companies__isnull=False,
                ).filter(
                    Q(nickname__iexact=first_tok) | Q(display_name__iexact=first_tok)
                ).values_list("nickname", flat=True).distinct()[:2]
            )
            if len(hits) == 1:
                return hits[0]

    # 3. Single non-host Brand from post_brands corroborated in excerpt/post text.
    post_brands = list(
        PostBrand.objects.filter(post=post, brand__is_sentinel=False).select_related("brand")[:6]
    )
    if len(post_brands) == 1:
        brand = post_brands[0].brand
        primary = (brand.display_name or "").split("/", 1)[0].strip()
        terms = [t for t in {brand.nickname, primary} if len(t) >= 3]
        handles = list(
            BrandAccount.objects.filter(
                brand=brand, role_id="official", account__data_source_id="x",
            ).values_list("account__normalized_handle", flat=True)[:4]
        )
        for handle in handles:
            if handle and re.search(rf"@{re.escape(handle)}\b", text, re.IGNORECASE):
                if not _is_host_only_mention(text, f"@{handle}"):
                    return brand.nickname
        for term in terms:
            if re.search(rf"(?<![0-9a-z]){re.escape(term)}(?![0-9a-z])", text, re.IGNORECASE):
                if not _is_host_only_mention(text, term):
                    return brand.nickname
    elif len(post_brands) > 1 and excerpt_text:
        matched_in_excerpt = []
        for pb in post_brands:
            brand = pb.brand
            primary = (brand.display_name or "").split("/", 1)[0].strip()
            terms = [t for t in {brand.nickname, primary} if len(t) >= 3]
            if any(
                re.search(rf"(?<![0-9a-z]){re.escape(term)}(?![0-9a-z])", excerpt_text, re.IGNORECASE)
                and not _is_host_only_mention(excerpt_text, term)
                for term in terms
            ):
                matched_in_excerpt.append(brand.nickname)
        if len(matched_in_excerpt) == 1:
            return matched_in_excerpt[0]

    # 4. Multilingual Company/Brand actor explicitly named in the finding's own excerpt.
    if excerpt_text:
        hint_hits = []
        for pattern, candidate_brands in _MULTILINGUAL_BRAND_HINTS:
            m = pattern.search(excerpt_text)
            if not m or _is_host_only_mention(excerpt_text, m.group(0)):
                continue
            existing = list(
                Brand.objects.filter(is_sentinel=False, nickname__in=candidate_brands)
                .values_list("nickname", flat=True)
            )
            if existing:
                # Pick first preferred brand in catalog order (e.g., 'nvidia' before 'nemo_megatron')
                chosen = next(b for b in candidate_brands if b in existing)
                hint_hits.append(chosen)
        if len(set(hint_hits)) == 1:
            return hint_hits[0]
    return None


@transaction.atomic
def persist_classified_release_findings(
    *, source, revision_id, content_fingerprint, findings, extraction_version, access_page=None
):
    """Persist validated findings atomically without detection or provider work."""
    from core.event_dossiers import add_claim, attach_source, create_dossier
    from core.official_company_offerings import TYPES

    revision_id = _pulse_revision(revision_id)
    _pulse_revision(content_fingerprint)
    if not isinstance(extraction_version, str) or not extraction_version.strip():
        raise ValueError("Invalid extraction version")
    if not isinstance(findings, (tuple, list)):
        raise TypeError("Invalid findings")
    source, first_seen, post = _pulse_source(source)
    from core.product_release_findings import MODEL_CATEGORIES, source_reference_links
    from core.product_release_project_evidence import _source_artifact
    from core.product_release_native_publishers import reported_open_model
    from core.reported_hosted_model_versions import source_listing

    links = source_reference_links(post.text, post.entities) if post is not None and findings else {}
    newly_cited = []
    passages = {}
    if any(isinstance(f, dict) and f.get("relationship_evidence") for f in findings):
        passages = reported_relationship_passages(post)
    keys = set()
    saved = []
    dossiers_skipped_gate = 0
    used_in_call = set()
    revision = f"pulse-classified-findings-v1:{revision_id}"
    existing_dossiers, prior = _prior_post_findings(source, revision, findings)
    for finding in findings:
        if (
            not isinstance(finding, dict)
            or not _PULSE_FINDING_FIELDS <= set(finding)
            or set(finding) - _PULSE_FINDING_FIELDS - _PULSE_OPTIONAL_FINDING_FIELDS
        ):
            raise ValueError("Invalid finding shape")
        references = []
        if "reference_evidence" in finding:
            references = _cited_references(finding, post, links)
            finding = {**finding, "reference_evidence": [row for _, row in references]}
        relationships = []
        if "relationship_evidence" in finding:
            relationships = _reported_relationships(finding, passages)
            finding = {**finding, "relationship_evidence": [row for _, row in relationships]}
        window = finding.get("reporting_window")
        interval = None
        if window is not None:
            from core.release_reporting_windows import reported_interval

            interval = reported_interval(window, finding, post)
            if interval is None:
                raise ValueError("Reported time window lacks a matching source clock or passage")
        family = finding.get("family_evidence")
        if family is not None and (
            not isinstance(family, dict) or set(family) != {"name", "source_locator", "source_excerpt"}
            or not isinstance(family["name"], str) or not family["name"].strip()
            or not isinstance(family["source_excerpt"], str) or family["name"] not in family["source_excerpt"]
            or not isinstance(finding.get("observed_name"), str)
            or finding["observed_name"] not in family["source_excerpt"]
            or (family["source_locator"] is not None and not isinstance(family["source_locator"], str))
        ):
            raise ValueError("Invalid source-backed family evidence")
        lineage = finding.get("lineage_evidence", [])
        if not isinstance(lineage, list):
            raise TypeError("Invalid lineage evidence")
        lineage_keys = set()
        for relation in lineage:
            if (
                not isinstance(relation, dict)
                or set(relation) != {"relationship_kind", "parent_observed_name", "source_locator", "source_excerpt"}
                or relation["relationship_kind"] not in {"new_version", "finetune", "adapter", "quantized", "merge"}
                or not isinstance(relation["parent_observed_name"], str)
                or not relation["parent_observed_name"].strip()
                or not isinstance(relation["source_excerpt"], str)
                or not relation["source_excerpt"].strip()
                or not isinstance(finding["observed_name"], str)
                or finding["observed_name"].casefold() not in relation["source_excerpt"].casefold()
                or relation["parent_observed_name"].casefold() not in relation["source_excerpt"].casefold()
                or (relation["source_locator"] is not None and (
                    not isinstance(relation["source_locator"], str) or not relation["source_locator"].strip()
                ))
            ):
                raise ValueError("Invalid source-backed lineage evidence")
            relation_key = json.dumps(relation, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if relation_key in lineage_keys:
                raise ValueError("Duplicate lineage evidence")
            lineage_keys.add(relation_key)
        profile = finding.get("publisher_profile")
        if profile is not None and (
            not isinstance(profile, dict)
            or set(profile) != {"handle", "display_name", "sources", "domains"}
            or not isinstance(profile["display_name"], str) or not profile["display_name"].strip()
            or not isinstance(profile["sources"], list) or not 1 <= len(profile["sources"]) <= 12
            or any(not isinstance(source, dict) or not {"id", "text"} <= set(source)
                   or set(source) - {"id", "text", "observed_at"}
                   or not isinstance(source["id"], str) or not source["id"]
                   or not isinstance(source["text"], str) or not source["text"] or len(source["text"]) > 2048
                   or ("observed_at" in source and not isinstance(source["observed_at"], str))
                   for source in profile["sources"])
            or not isinstance(profile["domains"], list) or len(profile["domains"]) > 16
            or any(not isinstance(domain, str) for domain in profile["domains"])
            or (profile["handle"] is not None and not isinstance(profile["handle"], str))
            or len(profile["display_name"]) > 256
            or not isinstance(finding.get("issuer_evidence"), dict)
            or finding["issuer_evidence"].get("relation") != "source_author"
            or finding["issuer_evidence"].get("observed_name") != profile["display_name"].strip()
        ):
            raise ValueError("Invalid source-author publisher profile")
        issuer = finding.get("issuer_evidence")
        if issuer is not None:
            if (
                not isinstance(issuer, dict)
                or set(issuer) - {"observed_handle"}
                != {"relation", "source_locator", "source_excerpt", "observed_name"}
                or ("observed_handle" in issuer and (
                    issuer["relation"] != "attributed_party" or not issuer["observed_handle"]
                    or issuer["observed_handle"] != cited_publisher_handle(
                        issuer["observed_name"], issuer["source_excerpt"], offering=finding["observed_name"])
                ))
                or issuer["relation"] not in {"source_author", "attributed_party"}
            ):
                raise ValueError("Invalid issuer evidence")
            if (
                not isinstance(issuer["source_excerpt"], str)
                or not issuer["source_excerpt"].strip()
            ):
                raise ValueError("Issuer evidence needs an excerpt")
            for field in ("source_locator", "observed_name"):
                if issuer[field] is not None and (
                    not isinstance(issuer[field], str) or not issuer[field].strip()
                ):
                    raise ValueError("Invalid issuer evidence text")
            if issuer["relation"] == "attributed_party" and (
                not issuer["observed_name"]
                or issuer["observed_name"] not in issuer["source_excerpt"]
            ):
                raise ValueError("Attributed issuer must occur in source excerpt")
        key = _pulse_revision(finding["finding_key"])
        if key in keys:
            raise ValueError("Duplicate finding key")
        keys.add(key)
        if finding["category"] is not None and finding["category"] not in TYPES:
            raise ValueError("Invalid finding category")
        if finding["novelty"] not in NOVELTIES:
            raise ValueError("Invalid finding novelty")
        if "repository_stop_reason" in finding and (
            finding["candidate_repo_id"] is not None or finding["repository_stop_reason"] not in (
                "no_exact_hf_model_link_in_post", "no_unique_repository_for_finding", "repository_search_ineligible",
            )
        ):
            raise ValueError("Invalid repository stop reason")
        for field in (
            "observed_name",
            "version",
            "variant",
            "brand_id",
            "candidate_repo_id",
        ):
            if finding[field] is not None and (
                not isinstance(finding[field], str) or not finding[field].strip()
            ):
                raise ValueError("Invalid finding text")
        if finding["brand_candidate_id"] is not None and (
            type(finding["brand_candidate_id"]) is not int
            or finding["brand_candidate_id"] <= 0
        ):
            raise ValueError("Invalid brand candidate")
        if finding["brand_id"] and finding["brand_candidate_id"]:
            raise ValueError("Conflicting finding owners")
        assertions = finding["assertions"]
        if not isinstance(assertions, (tuple, list)) or not assertions:
            raise ValueError("Finding needs assertions")
        # Assertions are a set of sourced facts: provider ordering is not identity.
        for assertion in assertions:
            _pulse_assertion(assertion)
        if "alias_evidence" in finding:
            alias = finding["alias_evidence"]
            if (
                not isinstance(alias, dict)
                or set(alias) != {"observed_name", "source_locator", "source_excerpt"}
                or not all(isinstance(alias[key], str) and alias[key] for key in ("observed_name", "source_excerpt"))
                or (alias["source_locator"] is not None
                    and (not isinstance(alias["source_locator"], str) or not alias["source_locator"]))
                or not same_release_names(finding["observed_name"], alias["observed_name"], alias["source_excerpt"])
                or not any(
                    row["source_locator"] == alias["source_locator"]
                    and row["source_excerpt"] == alias["source_excerpt"]
                    for row in assertions
                )
            ):
                raise ValueError("Invalid source-backed alias evidence")
        assertions = sorted(
            assertions,
            key=lambda item: json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ),
        )
        finding = {**finding, "assertions": assertions}
        if "lineage_evidence" in finding:
            finding["lineage_evidence"] = sorted(
                lineage, key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            )
        first = _pulse_assertion(assertions[0])
        resolved_brand_id = _source_brand_id(
            post, finding, first, multi_finding=len(findings) > 1
        )
        # Hosted speed-tier variants (e.g. "DeepSeek V4.1 Flash Ultra Fast") with no separate
        # weights repo are availability updates on the existing base Product, not new products.
        # Normalize BEFORE serializing/archiving `packet` so archive and pulse-novelty-v1 agree.
        if (
            finding["novelty"] == "new_release"
            and not finding.get("candidate_repo_id")
            and finding.get("observed_name")
        ):
            from core.smart_matcher import identify_product, strip_hosted_speed_suffix

            speed_base = strip_hosted_speed_suffix(finding["observed_name"])
            if speed_base:
                base_match = identify_product(
                    speed_base,
                    finding={**finding, "brand_id": resolved_brand_id},
                    post=post,
                    allow_existing_dossier_match=True,
                )
                if base_match.status == "matched" and base_match.product_id is not None:
                    finding = {**finding, "novelty": "availability_update"}
        packet = {
            "schema": "pulse-release-intake-v1",
            "source": source,
            "revision_id": revision_id,
            "content_fingerprint": content_fingerprint,
            "extraction_version": extraction_version,
            "finding": finding,
        }
        body = json.dumps(
            packet,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
        archive = archive_document(
            body,
            encoding="selected-json-canonical-v1",
            capture_kind="product_release_intake",
        )
        matches = {
            dossier_id for dossier_id, previous in prior.get(_offering_label(finding), ())
            if _compatible_source_finding(previous, finding)
        }
        if key in existing_dossiers:
            dossier_id = existing_dossiers[key]
        elif len(matches) == 1:
            dossier_id, = matches
        else:
            matched_dossier_id = None
            if finding.get("observed_name"):
                # Search existing active compatible EventDossiers via Smart-Matcher
                # BEFORE minting a new EventDossier so repeated posts about the same
                # release or availability update attach as additional sources instead
                # of spawning duplicate dossiers.
                from core.smart_matcher import find_existing_release_dossier

                matched_dossier_id = find_existing_release_dossier(
                    finding, post=post, brand_id=resolved_brand_id,
                )
            if matched_dossier_id is not None and matched_dossier_id not in used_in_call:
                dossier_id = matched_dossier_id
            else:
                # Pre-creation gate (U1): do not mint standalone EventDossiers for pure junk,
                # unnamed non-model noise, unbranded category=other updates, or unmatched
                # non-model / bare-token / binding-reviewed unresolved secondary mentions.
                from types import SimpleNamespace

                from core.product_release_reviews import (
                    _is_sentence_like_name,
                    non_release_intake_reason,
                )
                from core.smart_matcher import is_bare_token

                obs_name = (finding.get("observed_name") or "").strip()
                f_novelty = finding.get("novelty")
                f_cat = finding.get("category")
                skip_new_dossier = False
                if post is not None:
                    probe_anchor = SimpleNamespace(
                        assertion_text=first.get("assertion_text") or obs_name,
                        source_excerpt=first.get("source_excerpt") or "",
                        reported_brand_id=resolved_brand_id,
                        event_dossier_source=SimpleNamespace(post=post),
                    )
                    if non_release_intake_reason(
                        probe_anchor, finding, product=None
                    ) is not None:
                        skip_new_dossier = True
                if not skip_new_dossier and not obs_name:
                    if f_novelty in ("unresolved", "availability_update") and f_cat in (None, "other"):
                        skip_new_dossier = True
                if not skip_new_dossier and obs_name and _is_sentence_like_name(obs_name):
                    if f_novelty in ("unresolved", "availability_update") or f_cat in (None, "other"):
                        skip_new_dossier = True
                if not skip_new_dossier and f_novelty == "unresolved":
                    if f_cat not in MODEL_CATEGORIES or not obs_name or is_bare_token(obs_name):
                        skip_new_dossier = True
                if (
                    not skip_new_dossier
                    and f_novelty == "availability_update"
                    and f_cat in (None, "other")
                    and resolved_brand_id is None
                ):
                    skip_new_dossier = True
                if skip_new_dossier:
                    dossiers_skipped_gate += 1
                    continue
                dossier_id = create_dossier(
                    event_kind="product_release",
                    identity_key=identity_key(
                        "pulse-finding-v1",
                        json.dumps([source, key], sort_keys=True, separators=(",", ":")),
                    ),
                    first_seen_at=first_seen,
                ).pk
        used_in_call.add(dossier_id)
        # Merges retain historical rows and copy claims to the canonical dossier.
        from core.product_release_pipeline import canonical_dossier

        event = canonical_dossier(dossier_id)
        linked = attach_source(
            event.pk,
            **(
                {"post_id": source["id"]}
                if source["kind"] == "post"
                else {"observation_id": source["id"]}
            ),
        )
        # The dossier lock makes a repeated source/revision/key deterministic.
        EventDossier.objects.select_for_update().get(pk=event.pk)
        existing = EventDossierClaim.objects.filter(
            event_dossier_source=linked,
            extraction_version=revision,
            scope_key=f"pulse-finding-v1:{key}",
        ).first()
        if existing is not None and existing.source_archive_id != archive.pk:
            raise ValueError("Finding key reused with changed evidence")
        anchor_timing = {}
        timed_source = next(
            (a for a in assertions if a.get("effective_precision") and a["effective_precision"] != "unknown"),
            None,
        )
        recovered_day = None
        if timed_source is not None:
            for timing_field in (
                "effective_precision", "effective_at", "effective_date",
                "effective_year", "effective_month", "event_timezone_id",
                "not_before", "not_after",
            ):
                if timed_source.get(timing_field) is not None:
                    anchor_timing[timing_field] = timed_source[timing_field]
        elif interval is not None:
            anchor_timing = {
                "effective_precision": "range",
                "not_before": interval[0],
                "not_after": interval[1],
            }
        else:
            recovered_day = _extract_source_effective_date(
                post, first, assertions, novelty=finding.get("novelty")
            )
            if recovered_day is not None:
                anchor_timing = {
                    "effective_precision": "day",
                    "effective_date": recovered_day,
                }
        anchor = add_claim(
            linked.pk,
            claim_kind="release_report"
            if finding["observed_name"]
            else "release_signal",
            scope_key=f"pulse-finding-v1:{key}",
            assertion_text=first["assertion_text"] or finding["observed_name"],
            source_excerpt=first["source_excerpt"],
            source_locator=first["source_locator"],
            extraction_version=revision,
            source_archive_id=archive.pk,
            reported_brand_id=resolved_brand_id,
            reported_candidate_id=finding["brand_candidate_id"],
            release_maturity_id=ReleaseMaturity.objects.get(code="unknown").pk
            if finding["observed_name"]
            else None,
            **anchor_timing,
        )
        # Source-linked category and offering-name projections let the restricted
        # web login and exact-name readers read validated fields without raw archive access.
        if len(body) <= 64 * 1024:
            add_claim(linked.pk, claim_kind="release_context", scope_key=f"pulse-category-v1:{key}",
                      assertion_text=finding["category"] or "unknown", source_excerpt=first["source_excerpt"],
                      source_locator=first["source_locator"], extraction_version=revision,
                      source_archive_id=archive.pk)
            if finding["observed_name"]:
                add_claim(linked.pk, claim_kind="release_context", scope_key=f"pulse-name-v1:{key}",
                          assertion_text=finding["observed_name"], source_excerpt=first["source_excerpt"],
                          source_locator=first["source_locator"], extraction_version=revision,
                          source_archive_id=archive.pk)
        project_finding_novelty(anchor, finding)
        if existing is None and post and finding["novelty"] in {"new_release", "historical_release", "availability_update"}:
            has_reference = links and (references or finding.get("category") in MODEL_CATEGORIES)
            if has_reference or _source_artifact(post, finding) or source_listing(post, finding) or reported_open_model(post, finding):
                newly_cited.append(str(event.pk))
        if source["kind"] == "post" and finding.get("category") in MODEL_CATEGORIES:
            from core.product_release_acquisition import queue_after_commit

            queue_after_commit(anchor.pk, exact_only=True)
            _persist_reported_model_repo(linked, finding)
        claim_ids = []
        if "access_page" in finding:
            from core.product_release_access_pages import record_access_page

            claim_ids.append(str(record_access_page(anchor, finding, access_page).pk))
        if interval is not None:
            timed = add_claim(
                linked.pk, claim_kind="release_context", scope_key=f"pulse-reporting-window-v1:{key}",
                assertion_text=f"Reported interval for {finding['observed_name']}",
                source_excerpt=window["source_excerpt"], source_locator=window["source_locator"],
                effective_precision="range", not_before=interval[0], not_after=interval[1],
                extraction_version=revision, source_archive_id=archive.pk,
            )
            claim_ids.append(str(timed.pk))
        for encoded, edge in relationships:
            from core.product_vocabulary import relationship_type_id

            digest = hashlib.sha256(encoded.encode()).hexdigest()
            related = add_claim(
                linked.pk, claim_kind="release_context", scope_key=f"pulse-relationship-v1:{key}:{digest}",
                assertion_text=edge["source_excerpt"], source_excerpt=edge["source_excerpt"],
                source_locator=edge["source_locator"], extraction_version=revision, source_archive_id=archive.pk,
                reported_relationship_type_id=relationship_type_id(edge["relationship_kind"]),
                related_offering_name=edge["related_name"],
            )
            claim_ids.append(str(related.pk))
        for encoded, reference in references:
            reference_hash = hashlib.sha256(encoded.encode()).hexdigest()
            cited = add_claim(
                linked.pk, claim_kind="release_context", scope_key=f"pulse-reference-v1:{key}:{reference_hash}",
                assertion_text=f"{reference['role']} reference for {finding['observed_name']}",
                source_excerpt=reference["source_excerpt"], source_locator=reference["url"],
                extraction_version=revision, source_archive_id=archive.pk,
            )
            claim_ids.append(str(cited.pk))
        if issuer is not None:
            issuer_claim = add_claim(
                linked.pk,
                claim_kind="release_context",
                scope_key=f"pulse-reported-issuer-v1:{key}",
                assertion_text=(
                    "Source reports issuer relation: " + issuer["relation"]
                ),
                source_excerpt=issuer["source_excerpt"],
                source_locator=issuer["source_locator"],
                extraction_version=revision,
                source_archive_id=archive.pk,
            )
            claim_ids.append(str(issuer_claim.pk))
        for relation in finding.get("lineage_evidence", []):
            relation_key = hashlib.sha256(json.dumps(
                relation, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()).hexdigest()
            lineage_claim = add_claim(
                linked.pk, claim_kind="release_context",
                scope_key=f"pulse-lineage-v1:{key}:{relation_key}",
                assertion_text=f"Classifier-reported {relation['relationship_kind']}: {relation['parent_observed_name']}",
                source_excerpt=relation["source_excerpt"], source_locator=relation["source_locator"],
                extraction_version=revision, source_archive_id=archive.pk,
            )
            claim_ids.append(str(lineage_claim.pk))
        assertion_keys = set()
        has_weights_announcement = False
        for assertion_index, assertion in enumerate(assertions):
            values = _pulse_assertion(assertion)
            assertion_key = hashlib.sha256(
                json.dumps(
                    assertion, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            ).hexdigest()
            if assertion_key in assertion_keys:
                continue
            assertion_keys.add(assertion_key)
            # Propagate conservatively recovered source effective date to the first
            # pulse-assertion-v1: claim without mutating the archived finding manifest (U5).
            if (
                assertion_index == 0
                and recovered_day is not None
                and values.get("effective_precision") in (None, "unknown")
            ):
                values["effective_precision"] = "day"
                values["effective_date"] = recovered_day
            if values["claim_kind"] == "announcement" and values.get("access_channel") == "weights":
                has_weights_announcement = True
            if values["claim_kind"] == "release_report":
                values["release_maturity_id"] = ReleaseMaturity.objects.get(
                    code="unknown"
                ).pk
            claim = add_claim(
                linked.pk,
                scope_key=f"pulse-assertion-v1:{key}:{assertion_key}",
                extraction_version=revision,
                source_archive_id=archive.pk,
                **values,
            )
            claim_ids.append(str(claim.pk))
        if (
            not has_weights_announcement
            and post is not None
            and finding.get("category") in MODEL_CATEGORIES
            and (post.text or "").strip()
        ):
            import re

            match = re.search(
                r"(?:^|[.!?\n]\s*)([^\n.!?]*\bopen\s+weights\b[^\n.!?]*\b(?:land|planned|coming|releasing|scheduled)\b[^\n.!?]*[.!?]?)",
                post.text,
                re.IGNORECASE,
            )
            if match:
                sentence = match.group(1).strip()
                if sentence and sentence in post.text:
                    locator = post.tweet_url or first["source_locator"]
                    w_key = hashlib.sha256(
                        json.dumps(
                            {"claim_kind": "announcement", "access_channel": "weights", "source_excerpt": sentence},
                            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                        ).encode()
                    ).hexdigest()
                    weights_claim = add_claim(
                        linked.pk,
                        claim_kind="announcement",
                        access_channel="weights",
                        scope_key=f"pulse-assertion-v1:{key}:{w_key}",
                        assertion_text=sentence,
                        source_excerpt=sentence,
                        source_locator=locator,
                        extraction_version=revision,
                        source_archive_id=archive.pk,
                    )
                    claim_ids.append(str(weights_claim.pk))
        saved.append(
            {
                "finding_key": key,
                "dossier_id": str(event.pk),
                "source_id": linked.pk,
                "anchor_claim_id": str(anchor.pk),
                "assertion_claim_ids": claim_ids,
                "archive_id": str(archive.pk),
                "identity": "unresolved",
            }
        )
    if newly_cited:
        from core.product_release_acquisition import dispatch_due_recovery

        # Register one post-commit wake for the cited offerings. The durable
        # finding and the ordinary periodic sweep survive a broker outage.
        distinct = list(dict.fromkeys(newly_cited))
        for start in range(0, len(distinct), 25):
            dispatch_due_recovery(dossier_ids=distinct[start:start + 25])
    return {
        "source": source,
        "revision_id": revision_id,
        "outcome": "saved" if saved else "no_findings",
        "findings": saved,
        **({"dossiers_skipped_gate": dossiers_skipped_gate} if dossiers_skipped_gate else {}),
    }


def _read_pulse_packet(claim):
    """Verify the saved anchor's checksum, source, revision and finding identity."""
    from core.collection_capture import read_document

    if claim.source_archive_id is None:
        raise ValueError("Finding archive missing")
    archive = claim.source_archive
    if (
        archive.capture_kind != "product_release_intake"
        or archive.encoding != "selected-json-canonical-v1"
    ):
        raise ValueError("Invalid finding archive type")
    packet = read_document(archive)
    linked = claim.event_dossier_source
    source = (
        {"kind": "post", "id": linked.post_id}
        if linked.post_id is not None
        else {"kind": "observation", "id": linked.collection_observation_id}
    )
    if (
        not isinstance(packet, dict)
        or set(packet)
        != {
            "schema",
            "source",
            "revision_id",
            "content_fingerprint",
            "extraction_version",
            "finding",
        }
        or packet["schema"] != "pulse-release-intake-v1"
        or packet["source"] != source
        or not isinstance(packet["finding"], dict)
        or not _PULSE_FINDING_FIELDS <= set(packet["finding"])
        or set(packet["finding"]) - _PULSE_FINDING_FIELDS - _PULSE_OPTIONAL_FINDING_FIELDS
        or claim.scope_key != f"pulse-finding-v1:{packet['finding'].get('finding_key')}"
        or claim.extraction_version
        != f"pulse-classified-findings-v1:{packet['revision_id']}"
        or not isinstance(packet["extraction_version"], str)
        or not packet["extraction_version"].strip()
    ):
        raise ValueError("Finding archive source or identity mismatch")
    _pulse_revision(packet["revision_id"])
    _pulse_revision(packet["content_fingerprint"])
    _pulse_revision(packet["finding"]["finding_key"])
    return packet


def read_saved_release_findings(*, source, revision_id):
    """Read saved finding anchors for one source and exact classifier revision."""
    source, _, _ = _pulse_source(source)
    revision = f"pulse-classified-findings-v1:{_pulse_revision(revision_id)}"
    filters = (
        {"event_dossier_source__post_id": source["id"]}
        if source["kind"] == "post"
        else {"event_dossier_source__collection_observation_id": source["id"]}
    )
    claims = (
        EventDossierClaim.objects.filter(
            **filters,
            extraction_version=revision,
            scope_key__startswith="pulse-finding-v1:",
            claim_kind_reference__code__in=("release_report", "release_signal"),
            event_dossier_source__event_dossier__merged_into__isnull=True,
        )
        .select_related("source_archive", "event_dossier_source__event_dossier")
        .order_by("scope_key", "pk")
    )
    results = []
    for claim in claims:
        packet = _read_pulse_packet(claim)
        results.append(
            {
                "anchor_claim_id": str(claim.pk),
                "dossier_id": str(claim.event_dossier_source.event_dossier_id),
                "archive_id": str(claim.source_archive_id),
                "finding": packet["finding"],
            }
        )
    return tuple(results)


def resolve_saved_release_finding(*, claim_id):
    """Apply shared Product resolution to one persisted source finding."""
    from core.product_identity import resolve_saved_release_finding as resolve

    return resolve(claim_id=claim_id)

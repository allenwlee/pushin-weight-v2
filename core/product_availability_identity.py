"""Identify an undated model upload from its publisher's already saved X post."""

import re

from core.classified_product_releases import read_publication_findings
from core.models import BrandAccount, EventDossier, Post

# A present-tense publisher upload and its consecutive list of model IDs.
# The list ends at a heading, prose, or a blank line.
_UPLOAD_LIST = re.compile(
    r"(?:(?:we are|i am) (?:currently )?|currently )uploading (?:the following|these) models(?: to [\w. /-]+)?:",
    re.IGNORECASE,
)
_LIST_ITEM = re.compile(r"(?:[-*•]\s+)?([\w][\w.-]*)")


def reported_existing_offer(post, finding):
    """Reuse an exact model when its catalogued owner is the subject of the release statement."""
    from core.models import Product
    from core.product_aliases import lookup_product_identifiers
    from core.product_identity_locks import hf_offering_key
    from core.product_release_findings import visible_version_text
    from core.smart_identifier import brand_label_candidates, lookup_identifier

    name = finding.get("observed_name")
    issuer = finding.get("issuer_evidence") or {}
    if (not name or post.is_retweet or finding.get("brand_candidate_id")
            or finding.get("category") not in {"model-llm", "model-other"}
            or finding.get("novelty") == "unresolved"):
        return None
    statement = re.compile(
        r"(?P<publisher>[\w.-]+(?: [A-Z][\w.-]*){0,4}) (?:just |has )?"
        r"(?:released|shipped|launched|open-sourced) " + re.escape(name) + r"(?![\w.-])"
    )
    # A host is distinct from the model publisher explicitly named after "from".
    hosting = re.compile(r"(?:NEWS:\s*)?(?:Introducing " + re.escape(name) + r" on [^:\n]{1,80}:\s*)?"
                         + re.escape(name) + r" from (?P<publisher>[\w.-]+(?: [\w.-]+){0,4}?) "
                         r"(?:is (?:now )?|now )available on [\w]", re.IGNORECASE)
    evidence = {}
    for assertion in finding.get("assertions", ()):
        excerpt = assertion["source_excerpt"]
        locator = assertion["source_locator"]
        if not locator or locator not in {post.tweet_url, post.tweet_twitter_url} or not excerpt:
            continue
        # The assertion must start a sentence in the stored post. A clipped
        # quotation after "might", for example, cannot establish the publisher.
        if (post.text or "").count(excerpt) != 1:
            continue
        before = post.text[:post.text.index(excerpt)].rstrip(" \t")
        match = (hosting.match(visible_version_text(excerpt))
                 if finding.get("novelty") == "availability_update" else None)
        if issuer.get("observed_name"):
            if not match or issuer["observed_name"].casefold() != match["publisher"].casefold():
                continue
        else:
            match = match or statement.match(excerpt)
        at_sentence_start = not before or before.endswith((".", "!", "?", "\n"))
        if match and (at_sentence_start or (
            finding.get("novelty") == "availability_update" and before.strip().casefold() == "news:"
        )):
            evidence.setdefault(match["publisher"], (locator, excerpt))
    if len(evidence) != 1:
        return None
    [(publisher, (locator, excerpt))] = evidence.items()
    identity = lookup_identifier("product", name, brand_id=finding.get("brand_id"), finding=finding)
    if identity.status != "matched":
        return None
    product = Product.objects.filter(pk=identity.record_id, brand__is_sentinel=False).first()
    if product is None or (finding.get("brand_id") and finding["brand_id"] != product.brand_id):
        return None
    if hf_offering_key(product.display_name or "") != hf_offering_key(name):
        alias_hits = lookup_product_identifiers(
            name,
            min_trust="confirmed",
            alias_kinds=("release_claim", "manual_alias"),
            match_mode="name",
            brand_id=product.brand_id,
            finding=finding,
            strict_owner_brand_id=product.brand_id,
            strict_finding=finding,
            entry_sources=("product_alias",),
        )
        if not any(hit.product_id == product.pk for hit in alias_hits):
            return None
    labels = set(brand_label_candidates(publisher).values_list("pk", flat=True)[:2])
    if labels:
        if labels != {product.brand_id}:
            return None
    else:
        company = lookup_identifier("company", publisher)
        if company.status != "matched" or not product.brand.companies.filter(company_id=company.record_id).exists():
            return None
    return product, {"relation": "attributed_party", "observed_name": publisher,
                     "source_excerpt": excerpt, "source_locator": locator}


def names_uploaded_model(text, finding):
    issuer = finding.get("issuer_evidence") or {}
    lines = (text or "").strip().splitlines()
    if not lines or not _UPLOAD_LIST.fullmatch(lines[0].strip()):
        return False
    # P1 can quote the list introduction or the individual item. Both must
    # come from this list; a sibling item's quote cannot identify the model.
    allowed_excerpts = {lines[0].strip(), finding["observed_name"]}
    if (
        issuer.get("relation") != "source_author"
        or issuer.get("source_excerpt") not in allowed_excerpts
        or not any(
            a["claim_kind"] == "availability"
            and a["source_excerpt"] in allowed_excerpts
            for a in finding["assertions"]
        )
    ):
        return False
    for line in lines[1:]:
        item = _LIST_ITEM.fullmatch(line.strip())
        if item is None:
            break
        if item[1].casefold() == finding["observed_name"].casefold():
            return True
    return False


def _official_upload(post, finding):
    brand = finding.get("brand_id")
    if (
        not brand
        or not post.author_id
        or post.author.data_source_id != "x"
        or post.is_retweet
        or post.is_quote
        or post.quoted_status_id_id
        or finding.get("novelty") != "availability_update"
        or finding.get("brand_candidate_id")
        or not names_uploaded_model(post.text, finding)
    ):
        return False
    owners = list(
        BrandAccount.objects.filter(
            account_id=post.author_id,
            role_id="official",
            brand__is_sentinel=False,
        ).values_list("brand_id", flat=True)[:2]
    )
    return owners == [brand]


def _inactive(dossier):
    latest = (
        dossier.intake_decisions.order_by("-recorded_at", "-pk")
        .values_list("outcome", flat=True)
        .first()
    )
    return latest in {"scam", "non_release", "superseded"}


def saved_upload_source(post, finding, claim_id, dossier):
    """Return (existing Brand, issuer evidence, original claim ID) or no match."""
    if (
        finding["novelty"] not in {"availability_update", "historical_release"}
        or finding["category"] not in {"model-llm", "model-other"}
        or finding.get("brand_candidate_id")
        or post.is_retweet
    ):
        return None
    if _inactive(dossier):
        return None
    if finding.get("issuer_evidence"):
        if _official_upload(post, finding):
            return finding["brand_id"], finding["issuer_evidence"], str(claim_id)
        return None
    if not post.created_at or not (
        post.is_quote or post.quoted_status_id_id or post.in_reply_to_id
    ):
        return None

    # The classifier bound each assertion to its original post URL. Recover
    # by primary key even when only the retained quote text and URL survived.
    from monitor.editorial.chatter_discovery import post_id

    name = finding["observed_name"]
    cited = {}
    for assertion in finding["assertions"]:
        if assertion["source_excerpt"].strip().casefold() != name.casefold():
            continue
        try:
            original_id = post_id(assertion["source_locator"])
        except (ValueError, TypeError):
            continue
        if original_id != post.pk:
            cited[original_id] = assertion["source_locator"]
    if len(cited) != 1:
        return None
    original_id, locator = next(iter(cited.items()))
    links = {pk for pk in (post.quoted_status_id_id, post.in_reply_to_id) if pk}
    if links and original_id not in links:
        return None
    original = (
        Post.objects.select_related("author")
        .filter(pk=original_id, created_at__lte=post.created_at)
        .first()
    )
    if original is None or (not links and post.quoted_text != original.text):
        return None

    matches = [
        row
        for row in read_publication_findings(original_id) or ()
        if row["finding"]["observed_name"]
        and row["finding"]["observed_name"].casefold() == name.casefold()
        and row["finding"]["category"] == finding["category"]
        and (
            not finding.get("brand_id")
            or row["finding"]["brand_id"] == finding["brand_id"]
        )
        and all(
            not row["finding"].get(key)
            or row["finding"][key].casefold() in name.casefold()
            for key in ("version", "variant")
        )
        and (row["finding"].get("issuer_evidence") or {}).get("source_locator")
        == locator
    ]
    if len(matches) != 1:
        return None
    (row,) = matches
    from core.event_dossiers import unbound_review_q

    original_dossier = EventDossier.objects.filter(
        unbound_review_q(),
        pk=row["dossier_id"],
        merged_into__isnull=True,
    ).first()
    if not original_dossier or not _official_upload(original, row["finding"]):
        return None
    if _inactive(original_dossier):
        return None
    return (
        row["finding"]["brand_id"],
        row["finding"]["issuer_evidence"],
        row["anchor_claim_id"],
    )


WEIGHTS_DELIVERY_VERSION = "pulse-official-weights-v1"


def linked_weights_delivery(post, name):
    """A present-tense publisher delivery must link the exact named weights."""
    from core.product_verification import _repo_from_hf_url
    from core.release_publisher_recovery import _offering_key, _urls

    line = (post.text or "").strip().partition("\n")[0].strip()
    heading = re.fullmatch(
        r"download\s+" + re.escape(name) + r"\s+(?:on|from) Hugging Face\s*:\s*(https://[^\s]+)",
        line, re.IGNORECASE,
    ) or re.fullmatch(
        r"(?:today,?\s+)?(?:(?:we are|we['’]re|I am|I['’]m) )?releasing (?:the |our )?(?:model |open )?"
        r"weights (?:of|for) " + re.escape(name) + r"(?:\s*[:—-]?\s+(https://[^\s]+)|[.!]?)",
        line, re.IGNORECASE,
    )
    if not heading:
        return None
    if heading[1]:
        link = heading[1]
    else:
        # An announcement can also link a converted sibling or demo. Read
        # only the URL explicitly labeled as the announced product's weights.
        links = re.findall(r"^\s*(?:open |model )?weights\s*[:：]\s*(https://[^\s]+)\s*$",
                           post.text, re.MULTILINE | re.IGNORECASE)
        if len(links) != 1:
            return None
        link = links[0]
    urls = _urls({"text": link, "entities": post.entities})
    repos = {
        repo.casefold(): repo
        for url in urls
        if (repo := _repo_from_hf_url(url.removesuffix("/tree/main")))
    }
    if len(repos) != 1:
        return None
    repo, = repos.values()
    if _offering_key(repo.split("/")[1]) != _offering_key(name):
        return None
    return line, repo


def _weights_delivery_excerpt(post, name, *, repo_id=None):
    delivery = linked_weights_delivery(post, name)
    if delivery and (not repo_id or delivery[1].casefold() == repo_id.casefold()):
        return delivery[0]
    return None


def record_saved_weights_availability(release, now):
    """Attach the authenticated delivery to the existing release, independently of launch."""
    from django.db import transaction
    from django.db.models import Max

    from core.event_dossiers import add_claim, attach_source
    from core.models import EventDossierClaim
    from core.release_chart_handoff import lock_catalog_release
    from core.release_provider_identity import release_product_query

    product = release_product_query().get(product_key=release.product_key)
    if (
        not product.display_name
        or product.brand_id != release.brand_id
        or product.product_type_code not in {"model-llm", "model-other"}
    ):
        return False
    scope = f"pulse-weights-availability-v1:{product.product_key}"
    prior = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=release.dossier_id,
        reported_product=product,
        scope_key=scope,
        extraction_version=WEIGHTS_DELIVERY_VERSION,
    )
    if prior.exists():
        return False
    reported_at = Post.objects.filter(
        event_dossier_sources__event_dossier_id=release.dossier_id,
        product_edges__product=product,
        product_edges__brand_id=release.brand_id,
        text__icontains="weights",
        created_at__lte=now,
    ).aggregate(latest=Max("created_at"))["latest"]
    if reported_at is None:
        return False
    owners = BrandAccount.objects.filter(
        brand_id=release.brand_id, role_id="official", account__data_source_id="x"
    ).values("account_id")
    sources = Post.objects.filter(
        author_id__in=owners,
        created_at__lte=reported_at,
        text__icontains=product.display_name,
    ).filter(
        text__iregex=r"^\s*(today,?\s+)?((we are|we['’]re|I am|I['’]m) )?releasing (the |our )?(model |open )?weights "
    )
    sources = (
        sources.exclude(is_quote=True)
        .exclude(is_retweet=True)
        .filter(quoted_status_id__isnull=True)
        .order_by("created_at", "pk")
    )
    for source in sources.only(
        "pk", "text", "entities", "created_at", "author_handle", "tweet_url"
    )[:8]:
        excerpt = _weights_delivery_excerpt(source, product.display_name, repo_id=product.repo_id)
        if not excerpt:
            continue
        with transaction.atomic():
            lock_catalog_release(release)
            source = (
                sources.select_for_update()
                .filter(pk=source.pk)
                .only("text", "entities", "created_at", "tweet_url")
                .first()
            )
            excerpt = (
                _weights_delivery_excerpt(source, product.display_name, repo_id=product.repo_id)
                if source
                else None
            )
            if prior.exists() or not excerpt:
                return False
            linked = attach_source(release.dossier_id, post_id=source.pk)
            locator = source.tweet_url or f"https://x.com/i/status/{source.pk}"
            add_claim(
                linked.pk,
                claim_kind="availability",
                access_channel="weights",
                scope_key=scope,
                assertion_text=excerpt,
                source_excerpt=excerpt,
                source_locator=locator,
                effective_precision="datetime",
                effective_at=source.created_at,
                reported_product_id=product.pk,
                reported_brand_id=release.brand_id,
                extraction_version=WEIGHTS_DELIVERY_VERSION,
            )
            return True
    return False

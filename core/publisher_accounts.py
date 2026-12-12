"""Publisher identity and ownership use the shared account/company relationship."""

import re
import unicodedata

from django.db import transaction
from django.db.models import Q

from core.account_identity import upsert_account
from core.models import Account, Brand, BrandCompany, CompanyAccount, Role
from core.smart_identifier import brand_label_candidates, lookup_identifier

# Parent company names (English & Chinese) that should resolve to their primary tracked
# Brand via BrandCompany instead of minting 0-post shadow Brand rows.
_COMPANY_NAME_TO_PRIMARY_BRAND = {
    "alibaba": ("alibaba", "qwen"),
    "alibabacloud": ("alibaba", "qwen"),
    "aliyun": ("alibaba", "qwen"),
    "阿里": ("alibaba", "qwen"),
    "阿里巴巴": ("alibaba", "qwen"),
    "阿里云": ("alibaba", "qwen"),
    "tencent": ("tencent", "hunyuan"),
    "腾讯": ("tencent", "hunyuan"),
    "baidu": ("baidu", "ernie"),
    "百度": ("baidu", "ernie"),
    "meta": ("meta", "llama"),
    "metaai": ("meta", "llama"),
    "google": ("google", "google"),
    "googledeepmind": ("google", "google"),
    "deepmind": ("google", "google"),
    "谷歌": ("google", "google"),
    "bytedance": ("bytedance", "doubao"),
    "字节跳动": ("bytedance", "doubao"),
    "字节": ("bytedance", "doubao"),
    "zhipu": ("zhipu", "glm"),
    "zhipuai": ("zhipu", "glm"),
    "智谱": ("zhipu", "glm"),
    "智谱ai": ("zhipu", "glm"),
    "moonshot": ("moonshot", "moonshot_kimi"),
    "moonshotai": ("moonshot", "moonshot_kimi"),
    "月之暗面": ("moonshot", "moonshot_kimi"),
    "deepseek": ("deepseek", "deepseek"),
    "深度求索": ("deepseek", "deepseek"),
    "minimax": ("minimax", "minimax"),
    "稀宇": ("minimax", "minimax"),
    "稀宇科技": ("minimax", "minimax"),
    "anthropic": ("anthropic", "claude"),
}

# Symmetric parent-company <-> primary-brand equivalence pairs (beyond _COMPANY_NAME_TO_PRIMARY_BRAND)
# for matching immutable claim reported_brand_id against repointed or sibling-named Products.
_EXTRA_COMPATIBLE_BRAND_PAIRS: tuple[tuple[str, str], ...] = (
    ("anthropic", "claude"),
    ("openai", "gpt"),
    ("xai", "grok"),
    ("google", "gemini"),
    ("stepfun", "step"),
)


def _compatible_brand_pairs() -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()

    def _compact(value: str) -> str:
        return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())

    def _add(left: str, right: str) -> None:
        left_l = left.casefold()
        right_l = right.casefold()
        if left_l == right_l:
            return
        pairs.add((left_l, right_l))
        pairs.add((left_l, _compact(right_l)))
        pairs.add((right_l, left_l))
        pairs.add((right_l, _compact(left_l)))

    for alias, (_, primary) in _COMPANY_NAME_TO_PRIMARY_BRAND.items():
        _add(primary, alias)
    for left, right in _EXTRA_COMPATIBLE_BRAND_PAIRS:
        _add(left, right)
    return pairs


def resolve_company_brand_alias(name: str | None) -> str | None:
    """Resolve a parent company name or Chinese alias to an existing non-sentinel Brand pk."""
    if not name or not isinstance(name, str):
        return None
    compact = "".join(c for c in unicodedata.normalize("NFKC", name).casefold() if c.isalnum())
    if not compact:
        return None
    mapping = _COMPANY_NAME_TO_PRIMARY_BRAND.get(compact)
    if mapping:
        company_key, preferred_brand = mapping
        if Brand.objects.filter(pk=preferred_brand, is_sentinel=False).exists():
            return preferred_brand
        linked = list(
            BrandCompany.objects.filter(
                company_id=company_key, brand__is_sentinel=False
            ).values_list("brand_id", flat=True)[:2]
        )
        if len(linked) == 1 and not BrandCompany.objects.filter(brand_id=linked[0]).exclude(
            company_id=company_key
        ).exists():
            return linked[0]
    linked = list(
        BrandCompany.objects.filter(
            company__nickname__iexact=compact, brand__is_sentinel=False
        ).values_list("brand_id", flat=True)[:2]
    )
    if len(linked) == 1:
        # Never resolve a company to a brand that is also claimed by another company
        # (guards against ambiguous/dirty multi-company rows such as mimo <-> meituan).
        if not BrandCompany.objects.filter(brand_id=linked[0]).exclude(
            company__nickname__iexact=compact
        ).exists():
            return linked[0]
    return None


def claim_brand_matches_product(
    reported_brand_id: str | None,
    product_brand_id: str | None,
    *,
    allow_null: bool = True,
) -> bool:
    """True when an immutable claim's reported_brand_id matches product.brand_id
    directly or via symmetric parent-company / Chinese shadow-brand equivalence."""
    if reported_brand_id is None:
        return allow_null
    if not product_brand_id:
        return False
    left = reported_brand_id.casefold()
    right = product_brand_id.casefold()
    if left == right:
        return True
    pairs = _compatible_brand_pairs()
    left_compact = "".join(c for c in unicodedata.normalize("NFKC", left) if c.isalnum())
    right_compact = "".join(c for c in unicodedata.normalize("NFKC", right) if c.isalnum())
    if (right, left_compact) in pairs or (right_compact, left_compact) in pairs:
        return True
    resolved_nick = resolve_company_brand_alias(reported_brand_id)
    if resolved_nick and resolved_nick.casefold() == right:
        return True
    display_name = (
        Brand.objects.filter(pk=reported_brand_id, is_sentinel=False)
        .values_list("display_name", flat=True)
        .first()
    )
    if display_name:
        disp_compact = "".join(c for c in unicodedata.normalize("NFKC", display_name).casefold() if c.isalnum())
        if (right, disp_compact) in pairs or (right_compact, disp_compact) in pairs:
            return True
        resolved_display = resolve_company_brand_alias(display_name)
        if resolved_display and resolved_display.casefold() == right:
            return True
    return False


def shadow_brand_match_sql(claim_brand_expr: str, product_brand_expr: str) -> str:
    """SQL boolean predicate matching a repointed parent-company or Chinese shadow brand.

    Generated directly from _compatible_brand_pairs() plus 1:1 BrandCompany fallback so
    SQL and Python stay in sync. Uses COLLATE "C" + translate() because brands.nickname
    uses a nondeterministic ICU collation.
    """
    pairs = ", ".join(
        f"('{left}', '{right}')"
        for left, right in sorted(_compatible_brand_pairs())
    )
    nick_norm = "translate(lower(_sb.nickname::text COLLATE \"C\"), ' -_.,/()\t\n', '')"
    disp_norm = "translate(lower(coalesce(_sb.display_name, '') COLLATE \"C\"), ' -_.,/()\t\n', '')"
    return (
        f"EXISTS (SELECT 1 FROM brands _sb WHERE _sb.nickname = {claim_brand_expr} "
        f"AND NOT _sb.is_sentinel AND ("
        f"(lower({product_brand_expr}::text COLLATE \"C\"), {nick_norm}) IN (VALUES {pairs}) "
        f"OR (lower({product_brand_expr}::text COLLATE \"C\"), {disp_norm}) IN (VALUES {pairs}) "
        f"OR EXISTS ("
        f"SELECT 1 FROM brands_companies _bc1 "
        f"WHERE _bc1.brand_id = {product_brand_expr} "
        f"AND lower(_bc1.company_id::text COLLATE \"C\") IN ({nick_norm}, {disp_norm}) "
        f"AND NOT EXISTS ("
        f"SELECT 1 FROM brands_companies _bc2 JOIN brands _b2 ON _b2.nickname = _bc2.brand_id "
        f"WHERE _bc2.company_id = _bc1.company_id AND NOT _b2.is_sentinel AND _bc2.brand_id <> _bc1.brand_id"
        f") "
        f"AND NOT EXISTS ("
        f"SELECT 1 FROM brands_companies _bc3 "
        f"WHERE _bc3.brand_id = _bc1.brand_id AND _bc3.company_id <> _bc1.company_id"
        f")"
        f")"
        f"))"
    )


def saved_self_replies(post, *, through=None):
    """Return a small direct thread from one native X author, in posting order."""
    from core.models import Post

    if not post.author_id or not post.created_at:
        return []
    # The insert trigger sets the native ID before it is visible on the returned ORM instance.
    original_native_id = Post.objects.filter(pk=post.pk).values("native_author_id")[:1]
    replies = Post.objects.filter(
        in_reply_to_id=post.pk, author_id=post.author_id, native_author_id=original_native_id,
        created_at__gte=post.created_at,
    )
    if through is not None:
        replies = replies.filter(created_at__lte=through)
    rows = list(replies.select_related("author").order_by("created_at", "pk")[:6])
    return rows if len(rows) <= 5 else []


def brand_name_candidates(name, *, nickname=None, include_sentinel=True):
    """Find candidate brands; callers decide whether their evidence supports reuse."""
    query = Q(display_name__iexact=name)
    if nickname is not None:
        query |= Q(nickname=nickname)
    candidates = Brand.objects.filter(query)
    return candidates if include_sentinel else candidates.filter(is_sentinel=False)


def publisher_links(
    *, source, identifier=None, company_id=None, confirmed=None, lock=False
):
    links = CompanyAccount.objects.filter(
        account__data_source_id=source
    ).select_related("account", "company")
    if identifier is not None:
        normalized = identifier.casefold() if source == "hf" else identifier
        links = links.filter(account__normalized_identifier=normalized)
    if company_id is not None:
        links = links.filter(company_id=company_id)
    if confirmed is not None:
        links = links.filter(ownership_confirmed=confirmed)
    if lock:
        links = links.select_for_update(of=("self", "account"))
    return links


def get_publisher(**kwargs):
    """Return exactly one ownership link, refusing ambiguous company ownership."""
    try:
        return publisher_links(**kwargs).get()
    except CompanyAccount.MultipleObjectsReturned as exc:
        raise ValueError("conflicting publisher company ownership") from exc


@transaction.atomic
def register_publisher(
    *,
    source,
    identifier,
    company=None,
    company_id=None,
    confirmed=None,
    discovered_via=None,
    added_at=None,
):
    if confirmed is not None and not isinstance(confirmed, bool):
        raise ValueError("publisher confirmation must be boolean or unknown")
    if not identifier or identifier != identifier.strip():
        raise ValueError("exact nonblank publisher identifier required")
    owner = company.pk if company is not None else company_id
    if not owner:
        raise ValueError("publisher company ownership is required")
    normalized = identifier.casefold() if source == "hf" else identifier
    account = (
        Account.objects.select_for_update()
        .filter(data_source_id=source, normalized_identifier=normalized)
        .first()
    )
    if account is None:
        account = upsert_account(
            source=source,
            external_identifier=identifier,
            handle=identifier if source == "hf" else None,
        )
    if (
        CompanyAccount.objects.filter(account=account)
        .exclude(company_id=owner)
        .exists()
    ):
        raise ValueError("conflicting publisher company ownership")
    role, _ = Role.objects.get_or_create(pk="official")
    link, created = CompanyAccount.objects.get_or_create(
        account=account,
        company_id=owner,
        defaults={"role": role, "ownership_confirmed": bool(confirmed)},
    )
    if confirmed is not None and link.ownership_confirmed != confirmed:
        link.ownership_confirmed = confirmed
        link.save(update_fields=["ownership_confirmed"])
    if created and added_at is not None:
        CompanyAccount.objects.filter(pk=link.pk).update(added_at=added_at)
        link.added_at = added_at
    metadata = dict(account.provider_metadata)
    if discovered_via is not None:
        metadata.setdefault("discovered_via", discovered_via)
    if created and added_at is not None:
        metadata.setdefault("legacy_added_at", added_at.isoformat())
    if metadata != account.provider_metadata:
        account.provider_metadata = metadata
        account.save(update_fields=["provider_metadata"])
    return link, created


def link_brand_company(*, brand, company):
    """Reuse the established Brand–Company relationship for qualified callers."""
    return BrandCompany.objects.get_or_create(brand=brand, company=company)


def _link_confirmed_publisher_company(brand, companies):
    """Use a clear CompanyAccount attestation for an already official Brand."""
    if len(companies) != 1 or not companies[0].ownership_confirmed:
        return
    brand = Brand.objects.select_for_update().get(pk=brand.pk)
    company = companies[0].company
    if not BrandCompany.objects.filter(brand=brand).exclude(company=company).exists():
        link_brand_company(brand=brand, company=company)


def cited_x_account(post, handle, *, lock=False):
    """Resolve an exact indexed X handle; a saved native mention ID must agree."""
    handle = handle.lstrip("@").casefold()
    if not handle:
        return None
    accounts = Account.objects.filter(data_source_id="x", normalized_handle=handle)
    if lock:
        accounts = accounts.select_for_update()
    entities = post.entities if isinstance(post.entities, dict) else {}
    native_ids = {
        str(entity.get("id_str") or entity.get("id"))
        for entity in entities.get("user_mentions") or []
        if isinstance(entity, dict) and str(entity.get("screen_name", "")).casefold() == handle
        and str(entity.get("id_str") or entity.get("id") or "").isascii()
        and str(entity.get("id_str") or entity.get("id") or "").isdecimal()
    }
    if len(native_ids) > 1:
        return None
    if native_ids:
        accounts = accounts.filter(normalized_identifier=native_ids.pop())
    return accounts.first()


def cited_company_lines(post, offering, company, excerpt):
    """Find an existing line explicitly named by this offering under its cited Company."""
    if not offering or not company or not excerpt or offering not in excerpt or company not in excerpt or excerpt not in (getattr(post, "text", None) or ""):
        return set()
    team = re.fullmatch(r"(.+?)['’]s\s+(.+?)\s+team", company, re.IGNORECASE)
    company_name = team.group(1) if team else company
    identified = lookup_identifier("company", company_name)
    if identified.status != "matched":
        return set()
    if team:
        line = team.group(2)
        return {
            brand_id
            for label in (line, f"{company_name} {line}")
            for brand_id in brand_label_candidates(label).filter(companies__company_id=identified.record_id)
            .values_list("pk", flat=True)
        }
    rows = Brand.objects.filter(companies__company_id=identified.record_id, is_sentinel=False)
    result = set()
    for brand in rows.only("nickname", "display_name", "display_name_en", "display_name_zh_cn"):
        for label in (brand.display_name, brand.display_name_en, brand.display_name_zh_cn):
            if label and (offering.casefold() == label.casefold() or offering.casefold().startswith(label.casefold() + " ")):
                result.add(brand.pk)
    return result


def company_attribution_needs_brand_evidence(post, offering, issuer, brand_id):
    """A named parent company alone cannot identify one of its Brands."""
    name = issuer["observed_name"]
    company_matches = Q(company__nickname__iexact=name) | Q(company__labels__label__iexact=name)
    if not BrandCompany.objects.filter(company_matches, brand_id=brand_id).exists():
        return False
    if brand_label_candidates(name).filter(pk=brand_id).exists():
        return False
    return brand_id not in cited_company_lines(post, offering, name, issuer["source_excerpt"])


def only_official_x_handle(brand_id):
    from core.models import BrandAccount

    handles = list(BrandAccount.objects.filter(brand_id=brand_id, role_id="official", account__data_source_id="x")
                   .exclude(account__normalized_handle__isnull=True).exclude(account__normalized_handle="")
                   .values_list("account__normalized_handle", flat=True).distinct()[:2])
    return handles[0] if len(handles) == 1 else None


@transaction.atomic
def resolve_release_publisher(*, post, finding, verified_account=None):
    """Resolve the selected P1 issuer. A verified account must come from publisher-owned evidence."""
    from core.models import (
        BrandAccount,
        BrandKeyword,
        OfficialCompanyAccountState,
        ProductGroup,
    )
    from core.official_company_accounts import (
        official_organization_links,
        registration_slug,
    )
    from core.organization_identity_locks import (
        acquire_writer_identity_locks,
        organization_lock_keys,
    )

    issuer = finding.get("issuer_evidence") or {}
    name = (issuer.get("observed_name") or "").strip()
    selected = finding.get("brand_id")
    relation = issuer.get("relation")
    if relation not in ("source_author", "attributed_party"):
        return None

    account = None
    profile_supported = False
    accounts = Account.objects.select_for_update().filter(data_source_id="x")
    if relation == "source_author" and post.author_id:
        account = accounts.filter(pk=post.author_id).first()
        profile = finding.get("publisher_profile") or {}
        if profile and account:
            binding = profile.get("external_identifier")
            handle = (profile.get("handle") or "").casefold()
            if (binding and str(binding) != str(account.author_id)) or (
                not binding and (not handle or handle != (account.handle or "").casefold())
            ):
                return None
            if not name or (profile.get("display_name") or "").casefold() != name.casefold():
                return None
            # The source's stable account, own launch and corroborating profile
            # identify its line. An account display name by itself is only a lead.
            def identifier(value):
                return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())

            organization = identifier(name)
            domain_labels = {
                identifier(label) for domain in profile.get("domains", ()) for label in domain.split(".")[:-1]
            }
            has_profile_context = bool(domain_labels) or any(
                src.get("text") and not src.get("id", "").endswith(":display_name")
                for src in profile.get("sources", ())
            )
            profile_supported = bool(organization and has_profile_context and (
                organization == identifier(account.handle or "") or organization in domain_labels
            ))
    elif relation == "attributed_party" and issuer.get("observed_handle"):
        account = cited_x_account(post, issuer["observed_handle"], lock=True)

    if verified_account is not None and (not account or account.pk != verified_account.pk):
        return None
    if name:
        from django.utils.text import slugify

        stable_account = account if account and str(account.author_id or "").isdecimal() else None
        slug = registration_slug(name, stable_account) if stable_account else slugify(name)[:64] or None
        # Ingestion may be publishing this exact organization while P2 has only
        # a reporter's name. Read current official links and aliases after it commits.
        acquire_writer_identity_locks(organization_lock_keys(
            name=name, nickname=slug, account=stable_account.pk if stable_account else None,
        ))
    owners, companies = official_organization_links(account) if account else ([], [])
    owner_ids = {link.brand_id for link in owners if not link.brand.is_sentinel}
    matches = set(brand_label_candidates(name).values_list("pk", flat=True)[:2]) if name else set()
    if name and relation == "attributed_party" and not matches and not owner_ids:
        matches = cited_company_lines(post, finding.get("observed_name"), name, issuer.get("source_excerpt"))
    # One publisher account can officially represent several catalog lines.
    # P1 may select a specific, already verified member of that set.
    if selected in owner_ids:
        if matches and selected not in matches:
            return None
        _link_confirmed_publisher_company(next(link.brand for link in owners if link.brand_id == selected), companies)
        return selected
    if len(owner_ids) > 1 or len(companies) > 1:
        return None
    owner = next(iter(owner_ids), None)
    if selected:
        if not Brand.objects.filter(pk=selected, is_sentinel=False).exists():
            return None
        if (owner and selected != owner) or (name and owner != selected and matches != {selected}):
            return None
    if owner:
        if matches and owner not in matches:
            return None
        _link_confirmed_publisher_company(next(link.brand for link in owners if link.brand_id == owner), companies)
        return owner
    if len(matches) > 1:
        return None
    known = selected or next(iter(matches), None)
    if account and (BrandAccount.objects.filter(account=account).exclude(role_id="official").exists()
                    or CompanyAccount.objects.filter(account=account).exclude(role_id="official").exists()):
        return None

    # Historical packets without a publisher profile may reuse P1's known
    # catalog attribution. They cannot qualify a new official affiliation.
    state = (OfficialCompanyAccountState.objects.filter(account=account).first() if account else None)
    approved_name = (state.decision or {}).get("organization_name") if state else None
    if state and state.status in {"rejected", "suppressed"}:
        return None
    attested = (verified_account is not None or profile_supported or (
        state and state.status in {"accepted", "registered"} and approved_name and name
        and approved_name.casefold() == name.casefold()
    ))
    if not attested and relation == "attributed_party" and account and name and not owner_ids:
        from core.classified_product_releases import cited_release_sentence
        from core.models import Post
        from core.official_company_accounts import build_evidence

        excerpt = issuer.get("source_excerpt") or ""
        if (excerpt and name.casefold() == (account.display_name or "").strip().casefold()
                and cited_release_sentence(post.text, finding.get("observed_name"), name,
                                           account.normalized_handle, finding.get("version")) == excerpt):
            # Read the publisher's own website from its saved profile, independently
            # of the reporter. Only read the
            # bounded profile columns already available to the enrichment role.
            profiles = Post.objects.filter(author=account, author_profile_bio__isnull=False).order_by(
                "-fetched_at", "-pk",
            ).values_list("pk", "author_profile_bio")[:5]
            evidence = build_evidence(account, [{"id": pk, "profile_bio": bio} for pk, bio in profiles])
            label = "".join(c for c in unicodedata.normalize("NFKC", name).casefold() if c.isalnum())
            attested = bool(label and any(
                domain.count(".") == 1 and domain.partition(".")[0] == label
                for domain in evidence["domains"]
            ))
    # Search terms, Products and families locate plausible existing identities.
    # They cannot certify the publisher of a new Brand.
    if not known and name:
        from core.product_aliases import lookup_product_identifiers

        name_cf = name.casefold()
        has_named_product = any(
            hit.raw_value.casefold() == name_cf
            for hit in lookup_product_identifiers(
                name,
                min_trust="confirmed",
                match_mode="name",
                include_inactive=True,
                entry_sources=("product_display_name",),
            )
        )
        if (
            BrandKeyword.objects.filter(pattern__iexact=name, is_regex=False).exists()
            or has_named_product
            or ProductGroup.objects.filter(group_kind="family", name__iexact=name).exists()
        ):
            return None
    if not (account and attested and name and str(account.author_id or "").isdecimal()):
        if name and (finding.get("observed_name") or "").casefold() == name.casefold():
            return None
        return known or resolve_company_brand_alias(name)
    company_link = companies[0] if companies and companies[0].ownership_confirmed else None
    if not known and company_link:
        linked = list(BrandCompany.objects.filter(company_id=company_link.company_id)
                      .values_list("brand_id", flat=True)[:2])
        if len(linked) > 1:
            return None
        known = linked[0] if linked else None
    if not known and name:
        known = resolve_company_brand_alias(name)
    created = False
    if known:
        brand = Brand.objects.select_for_update().get(pk=known)
    else:
        brand, created = Brand.objects.get_or_create(pk=slug, defaults={"display_name": name})
        if not created and (brand.is_sentinel or (brand.display_name or "").casefold() != name.casefold()):
            return None
    # A different official account for a name-only match can be a namesake.
    if BrandAccount.objects.filter(brand=brand, role_id="official").exclude(account=account).exists():
        return None
    if company_link and BrandCompany.objects.filter(brand=brand).exclude(company_id=company_link.company_id).exists():
        return None
    role, _ = Role.objects.get_or_create(pk="official")
    BrandAccount.objects.get_or_create(brand=brand, account=account, defaults={"role": role})
    if company_link:
        link_brand_company(brand=brand, company=company_link.company)
    if created:
        from core.smart_connector import schedule_identified_entity

        schedule_identified_entity(brand)
    return brand.pk

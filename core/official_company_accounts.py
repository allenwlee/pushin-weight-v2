"""Evidence and identity boundary for official AI product developers.

The current database stores X accounts. Keep that implementation detail here;
provider-neutral callers must never interpret an arbitrary Account.pk as an X ID.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from core.account_vocabulary import code_for
from core.official_company_offerings import SYSTEM_PROMPT

ROLE = "official_co_account_extraction"
POLICY_VERSION = "official-ai-offerings-v4"
BLOCKCHAIN_POLICY_VERSION = "official-ai-offerings-v4-web3-v1"
# Prompt revisions change attempt provenance, not unchanged public evidence.
EVIDENCE_POLICY_VERSION = "official-model-developer-v2"
MODEL = "deepseek-ai/DeepSeek-V4-Flash-0731"
MODEL_TYPES = {
    "language",
    "image",
    "video",
    "audio",
    "speech",
    "multimodal",
    "robotics",
    "embedding",
    "other",
}
OWNER_ATTESTATIONS = {
    "1800594921704898560": "Reflection",
    "1073704329528438785": "Aleph Alpha",
    "2048427879273218048": "Bad Theory Labs",
}


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def x_account_identifier(account: Any, *, provider: str = "x") -> str:
    if provider != "x":
        raise ValueError("unsupported provider for X account adapter")
    identifier = str(account.author_id or "").strip()
    if not identifier.isdecimal():
        raise ValueError("X account requires a stable native numeric identifier")
    return identifier


def build_evidence(
    account: Any, posts: list[dict], profiles: list[dict] | None = None,
    *, include_release_display_name: bool = False,
) -> dict:
    """Normalize selected evidence without dates/engagement imposing eligibility."""
    sources: dict[str, dict] = {}
    domains: set[str] = set()

    def add(source_id, text, observed_at=None):
        if isinstance(text, str) and text.strip():
            sources[source_id] = {"id": source_id, "text": text.strip()}
            if observed_at:
                sources[source_id]["observed_at"] = str(observed_at)

    def profile(source_id, value):
        if not isinstance(value, Mapping):
            return
        add(
            source_id,
            value.get("description")
            or value.get("profile_bio_text")
            or value.get("bio"),
        )
        entities = value.get("entities")
        if not isinstance(entities, Mapping):
            return
        url_entity = entities.get("url")
        if not isinstance(url_entity, Mapping):
            return
        urls = url_entity.get("urls")
        for index, row in enumerate(urls if isinstance(urls, list) else []):
            if not isinstance(row, Mapping):
                continue
            url = row.get("expanded_url")
            if not isinstance(url, str):
                continue
            try:
                parsed = urlparse(url)
                hostname = parsed.hostname
            except ValueError:
                continue
            if parsed.scheme in {"http", "https"} and hostname:
                domains.add(hostname.lower().removeprefix("www."))
                add(f"{source_id}:url:{index}", url)

    identifier = str(account.author_id)
    if include_release_display_name:
        add(f"account:{identifier}:display_name", account.display_name, getattr(account, "last_seen_at", None))
    for field in ("bio", "description", "profile_bio_text"):
        add(
            f"account:{field}",
            getattr(account, field, None),
            getattr(account, "bio_fetched_at", None)
            or getattr(account, "last_seen_at", None),
        )
    for row in posts:
        post_id = str(row["id"])
        add(f"post:{post_id}", row.get("text"))
        add(f"post:{post_id}:author_description", row.get("author_description"))
        profile(f"post:{post_id}:bio", row.get("profile_bio"))
        for key, source in sources.items():
            if (
                key == f"post:{post_id}" or key.startswith(f"post:{post_id}:")
            ) and row.get("observed_at"):
                source["observed_at"] = str(row["observed_at"])
    for row in profiles or []:
        profile(f"profile:{row['id']}", row.get("profile", {}))
        for key, source in sources.items():
            if (
                key == f"profile:{row['id']}" or key.startswith(f"profile:{row['id']}:")
            ) and row.get("observed_at"):
                source["observed_at"] = str(row["observed_at"])
    result = {
        "provider": "x",
        "external_identifier": identifier,
        "handle": account.handle,
        "display_name": account.display_name,
        "sources": sorted(sources.values(), key=lambda s: s["id"]),
        "domains": sorted(domains),
        "policy_version": EVIDENCE_POLICY_VERSION,
    }
    if code_for(account, "verified_type"):
        result["verification_type"] = code_for(account, "verified_type")
    result["identity"] = digest(
        {
            **result,
            "sources": [
                {key: value for key, value in source.items() if key != "observed_at"}
                for source in result["sources"]
            ],
        }
    )
    return result


def validate_decision(value: Any, evidence: dict) -> dict:
    """Reject ungrounded accepted claims before any identity or membership write."""
    if not isinstance(value, Mapping):
        raise TypeError("decision must be an object")
    allowed = {
        "outcome",
        "organization_name",
        "model_types",
        "rationale",
        "contradictions",
        "claims",
        "development_type",
        "offering_screen",
        "offering_categories",
    }
    if set(value) - allowed:
        raise ValueError("unsupported decision fields")
    outcome = value.get("outcome")
    if outcome not in {"accepted", "rejected", "review_needed"}:
        raise ValueError("unsupported outcome")
    if not isinstance(value.get("rationale"), str) or not value["rationale"].strip():
        raise ValueError("decision requires rationale")
    contradictions = value.get("contradictions")
    if not isinstance(contradictions, list) or not all(
        isinstance(x, str) for x in contradictions
    ):
        raise ValueError("contradictions must be a list of strings")
    if outcome == "accepted":
        if contradictions:
            raise ValueError("accepted identity has contradictions")
        name = value.get("organization_name")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("accepted identity requires bounded organization name")
        types = value.get("model_types")
        development_type = value.get("development_type", "model")
        if development_type not in {"model", "agent", "harness", "other"}:
            raise ValueError("unsupported development type")
        if (
            not isinstance(types, list)
            or (development_type == "model" and not types)
            or (development_type != "model" and types)
            or any(t not in MODEL_TYPES for t in types)
        ):
            raise ValueError("accepted identity requires model types")
        claims = value.get("claims")
        legacy = isinstance(claims, Mapping) and set(claims) == {
            "organization", "official_account", "model_developer",
        }
        current = isinstance(claims, Mapping) and set(claims) == {
            "organization", "official_account", "product_developer",
        }
        if not current and not (legacy and development_type == "model"):
            raise ValueError("accepted identity requires all three claims")
        sources = {s["id"]: s["text"] for s in evidence["sources"]}
        for citations in claims.values():
            if not isinstance(citations, list) or not citations or len(citations) > 5:
                raise ValueError("identity claim requires bounded citations")
            for citation in citations:
                if not isinstance(citation, Mapping):
                    raise TypeError("invalid citation")
                source = sources.get(citation.get("source_id"))
                quote = citation.get("quote")
                if (
                    not source
                    or not isinstance(quote, str)
                    or len(quote.strip()) < 8
                    or quote not in source
                ):
                    raise ValueError("unsupported evidence citation")
    if "offering_screen" in value:
        from core.official_company_offerings import qualification_decision

        projected = qualification_decision(value["offering_screen"], evidence)
        for key in ("offering_categories", "development_type", "model_types"):
            if value.get(key) != projected[key]:
                raise ValueError("inconsistent offering categories")
        if outcome == "accepted" and projected["outcome"] != "accepted":
            raise ValueError("offering screen does not support account acceptance")
    return dict(value)




def evaluator_prompt(evidence):
    """Raise the development-evidence hurdle only for the owner's risk signal."""
    flagged = any(
        re.search(r"\b(?:blockchain|web[ -]?3)\b|区块链|區塊鏈|ブロックチェーン", source.get("text", ""), re.IGNORECASE)
        for source in evidence.get("sources", [])
    )
    if not flagged:
        return SYSTEM_PROMPT, POLICY_VERSION
    return SYSTEM_PROMPT + """
Additional verification rule: supplied evidence mentions blockchain or Web3.
Apply a higher technical-evidence hurdle to the claimed model, agent, harness or own AI platform/service
contribution. Require explicit first-party evidence of what this organization
actually develops, fine-tunes, quantizes or implements. A token, partnership,
AI branding, repository upload, model hosting or decentralized compute claim
alone is insufficient. A real proprietary agent/harness using third-party models
can qualify; underlying model authorship is not mandatory. Hold missing or
ambiguous development evidence for review. Blockchain association alone is not
rejection. Cite actual development work, not token/coin marketing.
""", BLOCKCHAIN_POLICY_VERSION


def evidence_for_account(account):
    """Read bounded representative inputs over all history, never a date window."""
    from django.db.models import Q

    from core.geolocation_evidence import source_evidence
    from core.models import AccountProfileSnapshot, Post

    fields = (
        "tweet_id",
        "text",
        "author_description",
        "author_profile_bio",
        "fetched_at",
    )
    qs = Post.objects.filter(author=account)
    recent = list(qs.order_by("-fetched_at", "-tweet_id").values(*fields)[:5])
    # Supplement latest material with older announcement evidence. This ranks
    # evidence, never filters which accounts enter the complete inventory.
    historical = list(
        qs.filter(
            Q(text__icontains="model")
            | Q(text__icontains="模型")
            | Q(text__icontains="モデル")
            | Q(text__icontains="weights")
        )
        .order_by("-created_at", "-tweet_id")
        .values(*fields)[:3]
    )
    rows = {
        r["tweet_id"]: {
            "id": r["tweet_id"],
            "text": r["text"],
            "author_description": r["author_description"],
            "profile_bio": r["author_profile_bio"],
            "observed_at": r["fetched_at"].isoformat(),
        }
        for r in recent + historical
    }
    profiles = [
        {
            "id": str(p.pk),
            "profile": source_evidence(p).raw_profile_payload or source_evidence(p).profile_data,
            "observed_at": p.last_observed_at.isoformat(),
        }
        for p in AccountProfileSnapshot.objects.filter(account=account).order_by(
            "-last_observed_at", "-pk"
        )[:3]
    ]
    return build_evidence(account, list(rows.values()), profiles)


_EXPLICIT_CANDIDATE = object()


def enqueue_account(
    account, *, initial_scan=None, candidate_priority=_EXPLICIT_CANDIDATE
):
    """Ordinary discovery supplies a filter result; explicit IDs are overrides."""
    from django.db import transaction

    from core.models import OfficialCompanyAccountState
    from core.official_company_candidates import CANDIDATE_POLICY, MANUAL_POLICY

    explicit = candidate_priority is _EXPLICIT_CANDIDATE
    if explicit:
        candidate_priority = (
            1 if (code_for(account, "verified_type") or "").casefold() == "business" else 2
        )
    if candidate_priority not in {None, 1, 2, 3}:
        raise ValueError("invalid candidate priority")
    policy = MANUAL_POLICY if explicit else CANDIDATE_POLICY
    with transaction.atomic():
        state = (
            OfficialCompanyAccountState.objects.select_for_update()
            .filter(account=account)
            .first()
        )
        if state and state.status == "suppressed":
            return state
        if state and state.candidate_policy_version == MANUAL_POLICY and not explicit:
            # An explicitly selected account is not an accidental scan admission.
            candidate_priority = (
                1
                if (code_for(account, "verified_type") or "").casefold() == "business"
                else state.candidate_priority
            )
            policy = MANUAL_POLICY
        if candidate_priority is None:
            if state is None:
                return None
            state.candidate_priority = None
            state.candidate_policy_version = policy
            fields = ["candidate_priority", "candidate_policy_version"]
            if state.status in {
                "pending",
                "claimed",
                "retry_due",
                "no_evidence",
                "deferred",
            }:
                state.status = "deferred"
                state.claim_token = ""
                state.claim_expires_at = None
                state.next_attempt_at = None
                fields += [
                    "status",
                    "claim_token",
                    "claim_expires_at",
                    "next_attempt_at",
                ]
            if initial_scan:
                state.initial_scan = initial_scan
                fields.append("initial_scan")
            state.save(update_fields=fields)
            return state
        if state and (
            state.model == "owner-attestation" or state.status == "registered"
        ):
            state.candidate_priority = candidate_priority
            state.candidate_policy_version = policy
            fields = ["candidate_priority", "candidate_policy_version"]
            if initial_scan:
                state.initial_scan = initial_scan
                fields.append("initial_scan")
            state.save(update_fields=fields)
            return state
        evidence = evidence_for_account(account)
        created = state is None
        if created:
            state = OfficialCompanyAccountState(account=account, evidence_hash="")
        changed = state.evidence_hash != evidence["identity"]
        reentered = state.status == "deferred"
        fields = ["candidate_priority", "candidate_policy_version"]
        state.candidate_priority = candidate_priority
        state.candidate_policy_version = policy
        if initial_scan:
            state.initial_scan = initial_scan
            fields.append("initial_scan")
        if created or changed or reentered:
            state.evidence = evidence
            state.evidence_hash = evidence["identity"]
            if changed:
                state.decision = {}
            state.policy_version = POLICY_VERSION
            state.status = (
                "pending"
                if evidence["sources"] or candidate_priority == 1
                else "no_evidence"
            )
            state.attempts = 0
            state.claim_token = ""
            state.claim_expires_at = None
            state.next_attempt_at = None
            state.last_error = ""
            state.save()
        else:
            state.save(update_fields=fields)
        if created and str(account.author_id) in OWNER_ATTESTATIONS:
            _apply_owner_attestation(state)
        _hold_existing_tracked_account(state)
    return state


def restore_model_acceptances(*, limit):
    """Resume accepted decisions previously held only for human review."""
    from django.db import transaction

    from core.models import OfficialCompanyAccountState

    with transaction.atomic():
        states = list(
            OfficialCompanyAccountState.objects.select_for_update(skip_locked=True)
            .filter(
                status="review_needed",
                last_error="human_review_required",
                decision__outcome="accepted",
            )
            .order_by("updated_at", "pk")[:limit]
        )
        for state in states:
            state.status = "accepted"
            state.last_error = ""
            state.next_attempt_at = None
            state.save(update_fields=["status", "last_error", "next_attempt_at", "updated_at"])
        return len(states)


def _apply_owner_attestation(state):
    """Apply the owner's versioned settlement once, never as classifier logic."""
    import uuid

    from django.utils import timezone

    from core.models import OfficialCompanyAttempt

    name = OWNER_ATTESTATIONS[x_account_identifier(state.account)]
    source = {
        "id": "owner:2026-10-06:preverified-model-labs:v1",
        "text": f"The owner verified this stable account as the official account of {name}, an AI model developer.",
        "observed_at": "2026-10-06",
    }
    state.evidence = {**state.evidence, "sources": [*state.evidence["sources"], source]}
    citation = {"source_id": source["id"], "quote": source["text"]}
    state.decision = validate_decision(
        {
            "outcome": "accepted",
            "organization_name": name,
            "model_types": ["other"],
            "rationale": "Explicit owner settlement, 2026-10-06; no provider inference.",
            "contradictions": [],
            "claims": {
                key: [citation]
                for key in ("organization", "official_account", "model_developer")
            },
        },
        state.evidence,
    )
    state.status = "accepted"
    state.model = "owner-attestation"
    state.policy_version = source["id"]
    state.save()
    OfficialCompanyAttempt.objects.create(
        state=state,
        evidence_hash=state.evidence_hash,
        evidence=state.evidence,
        claim_token=uuid.uuid4().hex,
        model=state.model,
        policy_version=state.policy_version,
        status="owner_attested",
        decision=state.decision,
        reserved_usd=0,
        actual_usd=0,
        completed_at=timezone.now(),
    )


def claim_account(
    state_id, *, cfg, budget_scope, initial=False,
    expected_account_key=None, expected_evidence_hash=None, run_budget=None,
):
    """Reserve conservative cost under ordered row locks before one physical call."""
    import uuid
    from datetime import timedelta
    from decimal import ROUND_UP, Decimal

    from django.db import transaction
    from django.utils import timezone

    from core.models import (
        OfficialCompanyAccountState,
        OfficialCompanyAttempt,
        OfficialCompanyBudget,
    )

    now = timezone.now()
    with transaction.atomic():
        state = OfficialCompanyAccountState.objects.select_for_update().get(pk=state_id)
        if expected_account_key is not None and str(state.account_id) != str(expected_account_key):
            return None
        if expected_evidence_hash is not None and state.evidence_hash != expected_evidence_hash:
            return None
        if state.status not in {"pending", "retry_due", "claimed"}:
            return None
        if state.candidate_priority not in {1, 2, 3}:
            return None
        if state.next_attempt_at and state.next_attempt_at > now:
            return None
        if (
            state.status == "claimed"
            and state.claim_expires_at
            and state.claim_expires_at > now
        ):
            return None
        # A lease expiring does not prove the provider did not receive the call.
        # Keep the original reservation until its outcome is reconciled.
        unknown_attempts = OfficialCompanyAttempt.objects.filter(
            state=state, actual_usd__isnull=True, reserved_usd__gt=0
        ).values_list("status", "budget_keys", "claim_token")
        if any(
            expected_evidence_hash is not None
            or (status == "reserved" and state.claim_token and token == state.claim_token)
            or any(key.startswith("queue-pass:") for key in keys)
            for status, keys, token in unknown_attempts
        ):
            return None
        if _hold_existing_tracked_account(state):
            return None
        if state.attempts >= 3:
            state.status = "review_needed"
            state.last_error = "attempt_limit"
            state.save()
            return None
        payload = json.dumps(state.evidence, ensure_ascii=False, sort_keys=True)
        prompt, policy_version = evaluator_prompt(state.evidence)
        input_bytes = len((prompt + payload).encode())
        if input_bytes > cfg.max_input_bytes:
            state.status = "review_needed"
            state.last_error = "evidence_envelope_exceeded"
            state.save()
            return None
        # UTF-8 bytes + framing is a conservative token upper bound. No local
        # character truncation and no reservation based on an average ratio.
        reserve = (
            (
                Decimal(input_bytes + 1024) * cfg.input_usd_per_million
                + Decimal(cfg.max_tokens) * cfg.output_usd_per_million
            )
            / Decimal(1_000_000)
        ).quantize(Decimal("0.0000000001"), rounding=ROUND_UP)
        budget_prefix = "on-demand:" if run_budget is not None else ""
        limits = (
            {"initial-total": cfg.initial_scan_max_usd}
            if initial
            else {
                budget_prefix + "day:" + now.date().isoformat(): cfg.max_usd_per_day,
                budget_prefix + "cycle:" + budget_scope: cfg.max_usd_per_cycle,
            }
        )
        if run_budget is not None:
            key, limit = run_budget
            if initial or not key.startswith("queue-pass:") or len(key) > 96:
                raise ValueError("invalid queue-pass budget")
            limits[key] = limit
        budgets = []
        for key in sorted(limits):
            if limits[key] <= 0:
                return None
            OfficialCompanyBudget.objects.get_or_create(key=key)
            budget = OfficialCompanyBudget.objects.select_for_update().get(key=key)
            if budget.spent_usd + budget.reserved_usd + reserve > limits[key]:
                return None
            budgets.append(budget)
        token = uuid.uuid4().hex
        for budget in budgets:
            budget.reserved_usd += reserve
            budget.save(update_fields=["reserved_usd"])
        state.status = "claimed"
        state.claim_token = token
        state.claim_expires_at = now + timedelta(
            seconds=cfg.request_timeout_seconds + 30
        )
        state.attempts += 1
        state.model = cfg.model
        state.policy_version = policy_version
        state.save()
        return OfficialCompanyAttempt.objects.create(
            state=state,
            evidence_hash=state.evidence_hash,
            evidence=state.evidence,
            claim_token=token,
            model=cfg.model,
            policy_version=policy_version,
            reserved_usd=reserve,
            budget_keys=list(limits),
        )


def complete_attempt(attempt_id, *, cfg, response=None, error=None):
    from datetime import timedelta
    from decimal import Decimal

    from django.db import transaction
    from django.utils import timezone

    from core.models import (
        OfficialCompanyAccountState,
        OfficialCompanyAttempt,
        OfficialCompanyBudget,
    )

    now = timezone.now()
    with transaction.atomic():
        attempt = OfficialCompanyAttempt.objects.select_for_update().get(pk=attempt_id)
        if attempt.completed_at:
            return False
        state = OfficialCompanyAccountState.objects.select_for_update().get(
            pk=attempt.state_id
        )
        usage = (
            response.get("usage", {})
            if isinstance(response, Mapping)
            else getattr(error, "provider_usage", {}) or {}
        )
        valid_usage = all(
            isinstance(usage.get(k), int)
            and not isinstance(usage[k], bool)
            and usage[k] >= 0
            for k in ("input_tokens", "output_tokens")
        )
        if valid_usage:
            attempt.input_tokens = usage["input_tokens"]
            attempt.output_tokens = usage["output_tokens"]
            attempt.actual_usd = (
                Decimal(attempt.input_tokens) * cfg.input_usd_per_million
                + Decimal(attempt.output_tokens) * cfg.output_usd_per_million
            ) / Decimal(1_000_000)
            for key in sorted(attempt.budget_keys):
                budget = OfficialCompanyBudget.objects.select_for_update().get(pk=key)
                budget.reserved_usd -= attempt.reserved_usd
                budget.spent_usd += attempt.actual_usd
                budget.save()
        # Unknown spend stays reserved even after a failed or stale response.
        decision = {}
        if error is None:
            try:
                value = {k: v for k, v in response.items() if k != "usage"}
                if attempt.policy_version in {POLICY_VERSION, BLOCKCHAIN_POLICY_VERSION}:
                    from core.official_company_offerings import qualification_decision
                    value = qualification_decision(value, attempt.evidence)
                decision = validate_decision(value, attempt.evidence)
            except (TypeError, ValueError, AttributeError):
                error = ValueError("invalid_decision")
        code = type(error).__name__ if error else ""
        attempt.status = "failed" if error else "completed"
        attempt.error_code = code
        attempt.decision = decision or (
            {k: v for k, v in response.items() if k != "usage"}
            if isinstance(response, Mapping)
            else {}
        )
        attempt.completed_at = now
        attempt.save()
        if (
            state.claim_token != attempt.claim_token
            or state.evidence_hash != attempt.evidence_hash
        ):
            return False
        if error:
            from x_monitor.deepinfra import DeepInfraPermanentError

            terminal = isinstance(
                error, (TypeError, ValueError, DeepInfraPermanentError)
            ) or getattr(error, "status_code", None) in {400, 401, 403}
            unknown_queue_pass = attempt.actual_usd is None and any(
                key.startswith("queue-pass:") for key in attempt.budget_keys
            )
            state.status = (
                "review_needed"
                if terminal or state.attempts >= 3 or unknown_queue_pass
                else "retry_due"
            )
            state.next_attempt_at = (
                now + timedelta(minutes=15) if state.status == "retry_due" else None
            )
            state.last_error = "unresolved_provider_call" if unknown_queue_pass else code
        else:
            state.status = decision["outcome"]
            state.decision = decision
            state.last_error = ""
            state.next_attempt_at = None
        state.claim_token = ""
        state.claim_expires_at = None
        state.save()
        return True


def evaluate_account(
    state_id, *, cfg, call, budget_scope, initial=False,
    expected_account_key=None, expected_evidence_hash=None, run_budget=None,
    provider_state_key="deepinfra",
):
    if not cfg.enabled or call is None:
        return False
    from django.db import transaction
    from django.utils import timezone

    from core.models import OfficialCompanyProviderState

    revision = getattr(call, "credential_revision", None)
    if isinstance(revision, str):
        with transaction.atomic():
            gate, _ = (
                OfficialCompanyProviderState.objects.select_for_update().get_or_create(
                    key=provider_state_key, defaults={"credential_revision": revision}
                )
            )
            if gate.credential_revision != revision:
                gate.credential_revision = revision
                gate.blocked_reason = ""
                gate.save()
            if gate.blocked_reason:
                return False
    attempt = claim_account(
        state_id, cfg=cfg, budget_scope=budget_scope, initial=initial,
        expected_account_key=expected_account_key,
        expected_evidence_hash=expected_evidence_hash,
        run_budget=run_budget,
    )
    if attempt is None:
        return False
    try:
        response = call(
            evaluator_prompt(attempt.evidence)[0],
            json.dumps(attempt.evidence, ensure_ascii=False, sort_keys=True),
            cfg.model,
            cfg.max_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - persist a provider failure and retain unknown spend
        complete_attempt(attempt.pk, cfg=cfg, error=exc)
        from x_monitor.deepinfra import DeepInfraPermanentError

        if (
            isinstance(revision, str)
            and isinstance(exc, DeepInfraPermanentError)
            and str(exc)
            in {
                "deepinfra_http_status_400",
                "deepinfra_http_status_401",
                "deepinfra_http_status_402",
                "deepinfra_http_status_403",
            }
        ):
            OfficialCompanyProviderState.objects.filter(
                key=provider_state_key, credential_revision=revision
            ).update(blocked_reason=str(exc), updated_at=timezone.now())
    else:
        complete_attempt(attempt.pk, cfg=cfg, response=response)
    return True


def official_organization_links(account):
    """One shared current-schema read boundary for official organization roles."""
    from core.models import BrandAccount, CompanyAccount

    return (
        list(
            BrandAccount.objects.filter(
                account=account, role_id="official"
            ).select_related("brand")
        ),
        list(
            CompanyAccount.objects.filter(
                account=account, role_id="official"
            ).select_related("company")
        ),
    )


def _hold_existing_tracked_account(state):
    """Known official links avoid rediscovery; they grant no new list approval."""
    if state.model == "owner-attestation" or state.status == "registered":
        return False
    if state.status not in {"pending", "retry_due", "claimed"}:
        return False
    brands, companies = official_organization_links(state.account)
    if not brands and not companies:
        return False
    state.status = "review_needed"
    state.last_error = "already_tracked"
    state.claim_token = ""
    state.claim_expires_at = None
    state.next_attempt_at = None
    state.save(update_fields=[
        "status", "last_error", "claim_token", "claim_expires_at",
        "next_attempt_at", "updated_at",
    ])
    return True


class RegistrationIdentityConflict(ValueError):
    """The evidence does not uniquely identify an organization."""


def registration_slug(name, account):
    """Derive the scheduled writer's organization key from accepted evidence."""
    from django.utils.text import slugify

    return slugify(name)[:64] or "lab-" + x_account_identifier(account)


def registration_identity(state, account):
    """Resolve the scheduled writer's identity decisions without writing."""
    from core.models import (
        Brand,
        BrandAccount,
        BrandCompany,
        BrandDiscoveryCandidate,
        Company,
        CompanyAccount,
        CompanyLabel,
    )

    brands, companies = official_organization_links(account)
    if len(brands) > 1 or len(companies) > 1:
        raise RegistrationIdentityConflict("multiple_official_organizations")
    if (
        BrandAccount.objects.filter(account=account)
        .exclude(role_id="official")
        .exists()
        or CompanyAccount.objects.filter(account=account)
        .exclude(role_id="official")
        .exists()
    ):
        raise RegistrationIdentityConflict("conflicting_account_role")
    brand = brands[0].brand if brands else None
    company = companies[0].company if companies else None
    # A reviewed candidate is reusable only when its evidence names this
    # stable account. A handle or similar name alone is never identity.
    reviewed = list(
        BrandDiscoveryCandidate.objects.filter(
            verification_status="confirmed",
            reviewed_brand__isnull=False,
            source_identities__contains=[f"official-company-state:{state.pk}"],
        )
        .values_list("reviewed_brand_id", flat=True)
        .distinct()
    )
    if len(reviewed) > 1 or (brand and reviewed and brand.pk != reviewed[0]):
        raise RegistrationIdentityConflict("conflicting_reviewed_identity")
    if brand is None and reviewed:
        brand = Brand.objects.get(pk=reviewed[0])
    if brand and not company:
        linked = list(
            BrandCompany.objects.filter(brand=brand).select_related("company")
        )
        if len(linked) > 1:
            raise RegistrationIdentityConflict("ambiguous_brand_ownership")
        company = linked[0].company if linked else None
    if company and not brand:
        linked = list(
            BrandCompany.objects.filter(company=company).select_related("brand")
        )
        if len(linked) > 1:
            raise RegistrationIdentityConflict("ambiguous_company_brand")
        brand = linked[0].brand if linked else None
    name = state.decision.get("organization_name")
    if not isinstance(name, str) or not name.strip():
        raise RegistrationIdentityConflict("organization_name_missing")
    slug = registration_slug(name, account)
    from core.publisher_accounts import brand_name_candidates

    if brand is None and brand_name_candidates(name, nickname=slug).exists():
        raise RegistrationIdentityConflict("existing_brand_identity_collision")
    if (
        company is None
        and (
            Company.objects.filter(nickname=slug).exists()
            or CompanyLabel.objects.filter(
                locale_id="und", label__iexact=name
            ).exists()
        )
    ):
        raise RegistrationIdentityConflict("existing_company_identity_collision")
    if (
        brand
        and company
        and BrandCompany.objects.filter(brand=brand)
        .exclude(company=company)
        .exists()
    ):
        raise RegistrationIdentityConflict("inconsistent_organization_edges")
    return brand, company, name, slug


def register_account(
    state_id, *, cfg, select_for_list=False, preserve_list_intents=False,
    propagate_conflicts=False, expected_role_creation=None, expected_actions=None,
):
    from django.db import IntegrityError, transaction
    from django.utils import timezone

    from core.company_labels import set_company_label
    from core.models import (
        Account,
        Brand,
        BrandAccount,
        BrandDiscoveryCandidate,
        Company,
        CompanyAccount,
        OfficialCompanyAccountState,
        OfficialCompanyListIntent,
        Role,
    )

    if not cfg.registration_enabled:
        return None
    if preserve_list_intents and select_for_list:
        raise ValueError("cannot select a list while preserving list intents")

    try:
        with transaction.atomic():
            state = (
                OfficialCompanyAccountState.objects.select_for_update()
                .select_related("account")
                .get(pk=state_id)
            )
            if state.status not in {"accepted", "registered"}:
                return None
            account = Account.objects.select_for_update().get(pk=state.account_id)
            x_account_identifier(account)
            name_for_lock = state.decision.get("organization_name")
            if isinstance(name_for_lock, str) and name_for_lock.strip():
                from core.organization_identity_locks import (
                    acquire_writer_identity_locks,
                    organization_lock_keys,
                )

                acquire_writer_identity_locks(organization_lock_keys(
                    name=name_for_lock, nickname=registration_slug(name_for_lock, account),
                    account=account.pk, state=state.pk,
                ))
            brand, company, name, slug = registration_identity(state, account)
            if expected_actions is not None and (
                (brand is None) != (expected_actions["brand_action"] == "create")
                or (company is None) != (expected_actions["company_action"] == "create")
            ):
                raise RegistrationIdentityConflict("organization_action_changed")
            role, role_created = Role.objects.get_or_create(key="official")
            if expected_role_creation is not None and role_created != expected_role_creation:
                raise RegistrationIdentityConflict("official_role_changed")
            new_organization = brand is None and company is None
            identified = []
            if brand is None:
                if preserve_list_intents:
                    from core.publisher_accounts import brand_name_candidates

                    if brand_name_candidates(name, nickname=slug).exists():
                        raise RegistrationIdentityConflict("existing_brand_identity_collision")
                brand = Brand.objects.create(nickname=slug, display_name=name)
                identified.append(brand)
            if company is None:
                company = Company.objects.create(nickname=slug)
                identified.append(company)
                set_company_label(company, "und", name)
            _, brand_link_created = BrandAccount.objects.get_or_create(
                brand=brand, account=account, defaults={"role": role}
            )
            _, company_link_created = CompanyAccount.objects.get_or_create(
                company=company, account=account, defaults={"role": role}
            )
            if expected_actions is not None and (
                brand_link_created != (expected_actions["brand_account_action"] == "create")
                or company_link_created != (expected_actions["company_account_action"] == "create")
            ):
                raise RegistrationIdentityConflict("account_link_action_changed")
            if new_organization:
                from core.publisher_accounts import link_brand_company

                _, edge_created = link_brand_company(brand=brand, company=company)
                if expected_actions is not None and edge_created != (
                    expected_actions["brand_company_action"] == "create"
                ):
                    raise RegistrationIdentityConflict("organization_link_action_changed")
            state.registered_brand = brand
            state.registered_company = company
            state.status = "registered"
            state.save()
            if identified:
                from core.smart_connector import schedule_identified_entity

                for entity in identified:
                    schedule_identified_entity(entity)
            if preserve_list_intents:
                return state.pk
            intent = OfficialCompanyListIntent.objects.select_for_update().filter(
                list_id=int(cfg.list_id), account=account
            ).first()
            if intent is None and select_for_list:
                intent = OfficialCompanyListIntent.objects.create(
                    list_id=int(cfg.list_id), account=account,
                    state=state, evidence_hash=state.evidence_hash,
                )
            if intent is None:
                return state.pk
            # Do not clear suppression or manual-removal review on new evidence.
            if (
                intent.status
                in {
                    "pending",
                    "retry_due",
                    "verify_needed",
                    "claimed",
                    "blocked_auth",
                }
                and intent.evidence_hash != state.evidence_hash
            ):
                intent.state = state
                intent.evidence_hash = state.evidence_hash
                # A superseded claim cannot complete against this new revision.
                # Auth blocks still require credential repair and explicit retry.
                if intent.status != "blocked_auth":
                    intent.status = "verify_needed"
                intent.claim_token = ""
                intent.claim_expires_at = None
                intent.next_attempt_at = None
                intent.attempts = 0
                intent.save()
            return intent.pk if select_for_list else state.pk
    except (IntegrityError, ValueError) as exc:
        if propagate_conflicts:
            raise
        with transaction.atomic():
            state = OfficialCompanyAccountState.objects.select_for_update().get(
                pk=state_id
            )
            state.status = "review_needed"
            state.last_error = (
                str(exc) if isinstance(exc, RegistrationIdentityConflict) else type(exc).__name__
            )
            state.save()
            name = state.decision.get("organization_name")
            if name:
                now = timezone.now()
                BrandDiscoveryCandidate.objects.get_or_create(
                    candidate_identity=digest(
                        {"official_account": str(state.account_id), "name": name}
                    ),
                    defaults={
                        "observed_name": name,
                        "candidate_handles": [state.account.handle]
                        if state.account.handle
                        else [],
                        "source_identities": [f"official-company-state:{state.pk}"],
                        "verification_status": "pending",
                        "first_observed_at": now,
                        "last_observed_at": now,
                    },
                )
        return None

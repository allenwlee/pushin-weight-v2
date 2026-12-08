"""Compressed extraction + Jev classification, with injectable transport.

No database/network activity on import. The saved experimental baseline remains
available to offline replay; the runtime passes an explicit release vocabulary.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from functools import lru_cache
from urllib.parse import urlsplit

from core.classification_contract import (
    AUDIENCE_TOPIC_KEYS,
    COMPRESSED_CLASSIFIER_REVISIONS,
    GEOPOLITICAL_MODE_KEYS,
    POST_TYPE_KEYS,
    PRODUCT_LABEL_KEYS,
    UNTRACKED_BRAND_PROMOTION_KEYS,
)
from core.product_release_findings import (
    MODEL_CATEGORIES,
    SCHEMA,
    FindingLimits,
    apply_release_label_repairs,
    expand_release_subjects,
    explicitly_disclaims_release,
    omit_shared_reference_urls,
    personal_model_use_only,
    release_label_repairs,
    release_source_item_map,
    release_source_items,
    select_supported_release_findings,
    source_reference_choices,
    speculative_use_only,
)
from core.release_reporting_windows import (
    reporting_question,
    reporting_scope,
    reporting_window,
)
from monitor.promotion_subject_matcher import PromotionSubjectMatcher
from x_monitor import attribution as parser
from x_monitor.compressed_classifier_prompts import (
    CHANNEL_MEANINGS,
    EXTRACTION,
    LIST_RELEASE_EXTRACTION,
    META_IDENTITY_QUESTIONS,
    QUESTIONS,
    RELEASE_EXTRACTION,
    RELEASE_PROMPT_REVISION,
    RULES,
    STANCE_CRITERIA,
)
from x_monitor.deepinfra import (
    DEEPSEEK_0731_MODEL,
    DeepInfraChatCompletionsClient,
    DeepInfraPermanentError,
    DeepInfraRetryableError,
)
from x_monitor.jev_classifier import MODEL, JevPermanentError, JevRetryableError

PROFILE = "compressed8_pulse_v1"
REVISIONS = COMPRESSED_CLASSIFIER_REVISIONS
COMBINED_MODEL = DEEPSEEK_0731_MODEL + "+" + MODEL
FIELDS = tuple(f"{prefix}:{key}" for prefix, keys in (
    ("type", POST_TYPE_KEYS), ("topic", AUDIENCE_TOPIC_KEYS),
    ("product", PRODUCT_LABEL_KEYS), ("geo", GEOPOLITICAL_MODE_KEYS),
    ("promotion", UNTRACKED_BRAND_PROMOTION_KEYS),
) for key in keys) + ("outcome", "sentiment", "china_national_stance", "us_national_stance")
PROMOTION_KEYS = UNTRACKED_BRAND_PROMOTION_KEYS
POST_QUESTIONS = ("untracked_pitch", "promotion:spam", "promotion:scam", "promotion:crypto", "promotion:unauthorized")
# Structural safeguards only; these do not select quality/spend acceptance.
RELEASE_LIMITS = FindingLimits(max_findings=8, max_assertions=8, max_text_chars=4096)
logger = logging.getLogger(__name__)

def norm(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().strip(' "\'').split())


def _release_stage_summary(rows):
    """Correlate offering labels across staging boundaries without logging text."""
    if not isinstance(rows, (list, tuple)):
        return None
    offerings = []
    for row in rows[:RELEASE_LIMITS.max_findings]:
        if not isinstance(row, dict) or not isinstance(row.get("observed_name"), str):
            offerings.append(None)
            continue
        label = [row.get(field) for field in ("observed_name", "version", "variant")]
        keys = [norm(value) if isinstance(value, str) else "" for value in label]
        offerings.append(hashlib.sha256(json.dumps(keys).encode()).hexdigest()[:16])
    return {"count": len(rows), "offerings": offerings}


def sources(state):
    result = [{'id': 'post', 'text': state['source_text'], 'author': state.get('author_handle')}]
    if state.get('english_translation'):
        result.append({'id': 'translation', 'text': state['english_translation'], 'author': state.get('author_handle')})
    context = state.get('context', {})
    if isinstance(context, dict):
        for key, label in [('stored_quote','quote'), ('local_parent','parent')]:
            if context.get(key):
                result.append({'id': label, 'text': context[key], 'author': context.get('quoted_author') if label == 'quote' else None})
    elif isinstance(context, list):
        for i, row in enumerate(context):
            if isinstance(row, dict) and row.get('text'):
                result.append({'id': f'context_{i}', 'text': row['text'], 'author': row.get('author_handle')})
    return result


def _source_passages(state):
    return {source["id"]: source["text"] for source in sources(state)}


def entities(document, state, matcher):
    """Discard invalid individual entries, retaining exact provenance and errors."""
    source_map = release_source_item_map(_source_passages(state), RELEASE_LIMITS.max_findings)
    rows, errors, seen = [], [], set()
    if not isinstance(document, dict) or not isinstance(document.get('entities'), list):
        return [], ['invalid_entity_list']
    for i, row in enumerate(document['entities']):
        if not isinstance(row, dict) or any(not isinstance(row.get(k),str) or not row[k].strip() for k in ('name','source','evidence')):
            errors.append(f'{i}:invalid_fields'); continue
        locator, text = source_map.get(row['source'], (row['source'], ''))
        # Exact text or whitespace-only normalization; never paraphrase repair.
        evidence = row['evidence']
        match = re.search(r'\s+'.join(re.escape(s) for s in evidence.split()), text)
        if not match or norm(row['name']) not in norm(match.group()):
            errors.append(f'{i}:unsupported_name_or_evidence'); continue
        if norm(row['name']) in seen:
            continue
        seen.add(norm(row['name']))
        row = {**row, "source": locator}
        matched = matcher.match({'name':row['name']})
        identities = list(matched.owners) if matched else []
        rows.append({'name':row['name'], 'source':row['source'], 'evidence':match.group(),
                     'catalog_matches':identities, 'tracked':bool(identities),
                     'match_tier':matched.tier if matched else None})
    return rows, errors


def _state(case):
    state = deepcopy(case["state"])
    targets = case.get("target_brands") or [state["target_brand"]]
    if not targets or any(not isinstance(x, str) or not x for x in targets) or len(set(targets)) != len(targets):
        raise ValueError("invalid_target_brand_slots")
    if not isinstance(state.get("source_text"), str):
        raise TypeError("invalid_source_text")
    state.setdefault("tracked_brands", [])
    state.setdefault("context", {})
    state.setdefault("author_affiliations", [])
    state["target_brand"] = targets[0]
    return state, list(targets)


@lru_cache(maxsize=8)
def _catalog_matcher(serialized):
    return PromotionSubjectMatcher(json.loads(serialized))


def _matcher(state):
    rows = [
        {**{k: v for k, v in entry.items() if k != "source_matched_product_candidates"},
         "products": list(dict.fromkeys([*entry.get("products", []), *entry.get("source_matched_product_candidates", [])]))}
        for entry in state["tracked_brands"]
    ]
    return _catalog_matcher(json.dumps(rows, sort_keys=True, ensure_ascii=False))


def make_extraction_request(case, *, release_channels=None, max_tokens=parser.CLASSIFIER_MAX_TOKENS):
    state, _ = _state(case)
    packet = {"sources": sources(state)}
    system = EXTRACTION
    if release_channels is not None:
        if any(code not in CHANNEL_MEANINGS for code in release_channels):
            raise ValueError("unsupported_release_channel_vocabulary")
        system = system.replace("No classifications, owners or explanations.", "No inferred owners or explanations.")
        primary_items = False
        for source_row in packet["sources"]:
            sections = release_source_items(source_row["text"])
            if 0 < len(sections) <= RELEASE_LIMITS.max_findings:
                primary_items |= source_row["id"] == "post"
                del source_row["text"]
                source_row["items"] = [{"id": f"{source_row['id']}#{index}", "text": section}
                                       for index, section in enumerate(sections)]
        system += LIST_RELEASE_EXTRACTION if primary_items else RELEASE_EXTRACTION
        packet["access_channels"] = {code: CHANNEL_MEANINGS[code] for code in release_channels}
        packet["source_published_at"] = case.get("source", {}).get("created_at")
        packet["limits"] = {"findings": RELEASE_LIMITS.max_findings, "assertions_per_finding": RELEASE_LIMITS.max_assertions}
        if state.get("release_reference_links"):
            packet["post_links"] = source_reference_choices(state["release_reference_links"], RELEASE_LIMITS.max_assertions)
    client = DeepInfraChatCompletionsClient(api_key="offline", model=DEEPSEEK_0731_MODEL, request_profile="deepseek_0731")
    return client.build_request(
        system=system,
        messages=[{"role": "user", "content": json.dumps(packet, ensure_ascii=False, separators=(",", ":"))}],
        max_tokens=max_tokens,
    )


def parse_extraction_response(document):
    if isinstance(document, str):
        try:
            document = json.loads(document)
        except ValueError:
            return {"invalid_extraction_response": True}
    if isinstance(document, dict) and "choices" in document:
        # Parse captured provider replies through the real transport parser,
        # with an injected response; this never performs an HTTP request.
        from x_monitor.deepinfra import DeepInfraPermanentError, DeepInfraRetryableError

        try:
            client = DeepInfraChatCompletionsClient(
                api_key="offline", model=DEEPSEEK_0731_MODEL, request_profile="deepseek_0731",
                transport=lambda _request, _timeout: document,
            )
            return dict(client.messages_create(system="", messages=[], max_tokens=parser.CLASSIFIER_MAX_TOKENS))
        except (ValueError, TypeError, KeyError, IndexError, DeepInfraPermanentError, DeepInfraRetryableError):
            return {"invalid_extraction_response": True}
    return document


def _prepare(state, rows, errors):
    brand = state["target_brand"]
    questions = {
        key: {"type": "noul", "instructions": text.format(b=brand)}
        for key, text in QUESTIONS.items()
    }
    for key in ("china_national_stance", "us_national_stance"):
        questions[key].update(type="choice", criteria=dict(STANCE_CRITERIA))
    compact = {k: v for k, v in state.items() if k not in {"tracked_brands", "release_reference_links"}}
    compact["entities"] = [
        {"name": r["name"], "possible_tracked_owners": r["catalog_matches"], "match_kind": r["match_tier"]}
        for r in rows
    ]
    compact["untracked_candidates"] = [r["name"] for r in rows if not r["tracked"]]
    compact["rules"] = RULES
    compact["tracked_brand_ids"] = [r["brand_id"] for r in state["tracked_brands"]]
    compact["author_is_target_official"] = any(
        r.get("reviewed") is True and r.get("brand_id") == brand
        and r.get("role") in ("official", "staff")
        for r in state.get("author_affiliations", []) if isinstance(r, dict)
    )
    speakers = [("post", state.get("author_handle"))]
    if isinstance(state.get("context"), dict):
        speakers.append(("quote", state["context"].get("quoted_author")))
    compact["catalog_speaker_relationships"] = [
        {"source": source, "handle": handle, "brand_id": entry["brand_id"], "role": account.get("role")}
        for source, handle in speakers if handle
        for entry in state["tracked_brands"] for account in entry.get("accounts", [])
        if account.get("handle", "").lstrip("@").casefold() == handle.lstrip("@").casefold()
    ]
    target = next((r for r in state["tracked_brands"] if r["brand_id"] == brand), {})
    compact["target_model_candidates"] = target.get("source_matched_product_candidates", [])
    return {"model": MODEL, "state": compact, "questions": questions}


def _context_limits(request):
    import tiktoken

    encoder = tiktoken.get_encoding("cl100k_base")

    def count(value):
        return len(encoder.encode(json.dumps(value, ensure_ascii=False, separators=(",", ":")), disallowed_special=()))

    total = count(request)
    state_question = count(request["state"]) + max((count(q) for q in request["questions"].values()), default=0)
    return {"estimated_request_tokens": total, "estimated_state_question_tokens": state_question,
            "context_valid": total < 48000 and state_question < 24000,
            "limits": {"request": 48000, "state_plus_question": 24000}}


@lru_cache(maxsize=4096)
def _catalog_term_pattern(term):
    return re.compile(parser._literal_term_pattern(term), re.IGNORECASE)


def _original_catalog_text(state):
    return "\n".join(source["text"] for source in sources(state) if source["id"] != "translation")


def _catalog_term_long_enough(term, minimum):
    # Two ideographs can be a complete catalog name. Keep short Latin keys out.
    return (len(re.sub(r"\W", "", term)) >= minimum
            or (len(term) == 2 and all(parser._is_cjk(ch) for ch in term)))


def _umbrella(request, state, targets, question_map):
    visible = _original_catalog_text(state)
    facts = {}
    for brand in targets:
        entry = next((r for r in state["tracked_brands"] if r["brand_id"] == brand), {})
        terms = []
        for raw in [*entry.get("aliases", []), *entry.get("products", [])]:
            term = raw.strip('"').strip()
            if not _catalog_term_long_enough(term, 3) or "/" in term:
                continue
            if _catalog_term_pattern(term).search(visible) and term.casefold() not in {v.casefold() for v in terms}:
                terms.append(term)
        facts[brand] = terms
        if brand == "_unattributed":
            scope = "the post and its discussed offerings [unattributed discovery: no known owner; a tracked-brand connection is not required]"
        else:
            name = entry.get("display_name") or (", ".join(terms) if terms else brand)
            matched = ", ".join(terms) or "none"
            scope = f"{name} and its offerings [post-matched catalog names: {matched}; database key: {brand}]"
        for key, qid in question_map[brand].items():
            if key not in POST_QUESTIONS:
                question = request["questions"][qid]
                wording = META_IDENTITY_QUESTIONS.get(key, QUESTIONS[key]) if brand == "llama" else QUESTIONS[key]
                question["instructions"] = wording.format(b=scope)
    request["state"]["umbrella_meaning"] = (
        "Each target ID is a database key for a tracked company and its product umbrella. "
        "The matched names are members of that target, not separate targets. Judge the relevant company or product mentioned in the source; "
        "avoid transferring opinions or promotion between offerings. Read the source as written. "
        "The source language tag is a hint and can be incorrect."
    )
    request["state"]["target_umbrella_post_matched_names"] = facts
    if "_unattributed" in targets:
        request["state"]["unattributed_meaning"] = (
            "_unattributed is the existing discovery slot for this post, not a brand or company. "
            "Classify the source and its offerings without requiring a tracked-brand connection or inventing ownership."
        )
    request["state"]["rules"] = request["state"]["rules"].replace(
        "target_brand means the AI company/model family.", "target_brand is a database key for the tracked company and product umbrella.",
    )


def _release_verifier_findings(findings):
    # Give the verifier literal evidence. The extractor's proposed chronology and paraphrase
    # can introduce "new" or "now" into an otherwise timeless description.
    evidence = []
    for finding in findings:
        if "change_kind" in finding:
            finding = {k: v for k, v in finding.items() if k not in {"novelty", "change_kind"}}
            finding["assertions"] = [{k: v for k, v in fact.items() if k != "assertion_text"}
                                     for fact in finding["assertions"]]
        evidence.append(finding)
    return evidence


# These terms only nominate an independent source-role question. They never veto an offering.
_GOVERNANCE_TERMS = re.compile(
    r"\b(?:polic(?:y|ies)|rules|guidelines|r[eè]gles|reglas|pol[ií]ticas|richtlinien|yönergeler|politikalar)\b|"
    r"(?:平台规定|平台規定|内容政策|內容政策|方針|ガイドライン|利用規約|운영정책|سياسات|قواعد)", re.IGNORECASE,
)


def _review_policy_actor(finding):
    # A changed price, allowance or access condition can be expressed as terms in any language.
    if finding.get("change_kind") == "terms":
        return True
    name = finding.get("observed_name")
    return bool(name and any(name in line and _GOVERNANCE_TERMS.search(line)
                             for fact in finding["assertions"] for line in fact["source_excerpt"].splitlines()))


def _release_questions(request, findings, targets):
    request["state"]["release_findings"] = _release_verifier_findings(findings)
    for index, finding in enumerate(findings):
        prefix = f"release:{index}"
        if _review_policy_actor(finding):
            request["questions"][prefix + ":policy_actor_only"] = {
                "type": "noul", "instructions": (
                    f"In the supplied source for release_findings[{index}], is {finding['observed_name']!r} acting only as "
                    "the organization making or enforcing rules about what other people may publish, label, promote "
                    "or distribute? A change to enforcement or recommendation eligibility can be real without a product "
                    "being released. Answer yes only when this is all that changed for this subject. An eponymous service "
                    "can independently ship a usable feature (including a moderation tool), grant customer access, or change "
                    "a subscription price, allowance or license; answer no when the source actually reports that product change. "
                    "Apply the predicate to this precise source item and subject. Distinguish imposing a rule from shipping a tool."
                ),
            }
        if "change_kind" in finding:
            request["questions"][prefix + ":change_basis"] = {
                "type": "choice",
                "instructions": (
                    f"Looking only at the supplied original source and the literal excerpts of release_findings[{index}], "
                    f"what is the basis for reporting a change to {finding['observed_name']!r}? "
                    "Use the predicate applied to this subject, including the item's own header. A quoted ad can "
                    "describe ongoing availability without announcing a change; a demo does not make it newly available."
                ),
                "criteria": {
                    "stated_change": "An explicit introduction, named product announcement, addition/removal of access, shipped feature or a revision of terms. Includes concrete past transitions.",
                    "standing_description": "The source describes what already exists, a demo, current policy, existing product abilities or a plan's current benefits without a change.",
                    "roadmap": "A goal, wishlist or future program of work without a definite, offering-specific release announcement.",
                    "other_subject": "The source describes a change to a different offering, e.g. vendor plan charges for use of this implementation, or the literal evidence is insufficient.",
                },
            }
        request["questions"][prefix + ":novelty"] = {
            "type": "choice", "instructions": (
                f"What actual milestone does the cited source establish for {finding['observed_name']!r} "
                f"itself in release_findings[{index}]? Check its own changed availability, functionality or terms. "
                "For new distribution choose the offering added. For changed prices/limits choose the plan. "
                "A demonstration, standing offer or policy restatement, and a future program of work do not establish "
                "a release even with 'launch' rhetoric. A concrete historical change is valid without a date."
            ),
            "criteria": {
                "new_release": "This specific product/version/preview is reported newly released or introduced. An existing component merely named within a suite launch is not a separate release; a component explicitly introduced in that same announcement is.",
                "historical_release": "A real earlier release is reported, including a recap; database presence is unknown.",
                "availability_update": "A reported change to an existing offering, including a shipped fix, integration, added or removed feature access, distribution, price, quota or billing terms.",
                "unresolved": "A plausible release claim remains uncertain, unnamed, rumored or future.",
                "nonrelease": "No concrete release or change is established for this subject. Includes demos using an already available product, unchanged terms, roadmaps, ordinary use, comparisons, and sales pitches.",
            },
        }
        request["questions"][prefix + ":category"] = {
            "type": "choice", "instructions": f"Category of the offering in release_findings[{index}], from supplied evidence only?",
            "criteria": {"model-llm": "A language model itself",
                         "model-other": "A model itself, such as an image, audio or embedding model; an application feature using a model is not itself evidence of a model",
                         "agent": "Agent product", "harness": "Agent/model harness or orchestration tooling",
                         "other": "Other product, including software, application features, subscriptions, services, documents and hardware", "unknown": "Insufficient evidence"},
        }
        request["questions"][prefix + ":application_supported"] = {
            "type": "noul",
            "instructions": (
                f"Does the supplied source identify {finding['observed_name']!r} itself as an "
                "application, end-user feature or subscription service, such as a tool for dictation and drafting? "
                "Use evidence for this named offering. Do not count an application it powers, "
                "a demo of the model, a model's abilities, or an API serving that model."
            ),
        }
        for brand in targets:
            request["questions"][prefix + ":concerns:" + brand] = {
                "type": "noul", "instructions": (
                    f"Is release_findings[{index}] a release/access milestone discussed in this source? The _unattributed slot does not require a tracked brand or known owner."
                    if brand == "_unattributed" else
                    f"Does the release/access milestone in release_findings[{index}] actually concern tracked brand {brand} or its offering? Comparator, credit or incidental keyword alone is insufficient. This is topic attribution, not verified ownership."
                ),
            }


def build_jev(case, extraction_document, *, release_channels=None):
    state, targets = _state(case)
    matcher = _matcher(state)
    document = parse_extraction_response(extraction_document)
    rows, errors = entities(document, state, matcher)
    requests = {brand: _prepare({**state, "target_brand": brand}, rows, errors) for brand in targets}
    request = deepcopy(requests[targets[0]])
    question_map = {}
    if len(targets) == 1:
        question_map[targets[0]] = {key: key for key in request["questions"]}
    else:
        shared = request["state"]
        target_keys = ("target_brand", "target_model_candidates", "author_is_target_official")
        shared["target_brands"] = targets
        shared["target_facts"] = {
            brand: {k: requests[brand]["state"].get(k) for k in target_keys if k != "target_brand"}
            for brand in targets
        }
        for key in target_keys:
            shared.pop(key, None)
        request["questions"] = {}
        for index, brand in enumerate(targets):
            mapping = {}
            for key, question in requests[brand]["questions"].items():
                actual = "post:" + key if key in POST_QUESTIONS else f"b{index}:" + key
                if actual in request["questions"] and request["questions"][actual] != question:
                    raise ValueError("conflicting_shared_question")
                request["questions"][actual] = question
                mapping[key] = actual
            question_map[brand] = mapping
    source_map = _source_passages(state)
    bindings = []
    for row in rows:
        if row["tracked"]:
            continue
        evidence = source_map[row["source"]]
        sid = f"S{len(bindings)}"
        binding = {"id": sid, "name": row["name"], "source": row["source"],
                   "evidence": evidence, "start": 0, "end": len(evidence), "questions": {}}
        scope = f"In the complete supplied source {json.dumps(row['source'])}, for {json.dumps(row['name'], ensure_ascii=False)}'s own offering: "
        texts = {
            "pitch": "does this passage actively promote it? Preserve speaker attribution; mere mention, credits, criticism, unendorsed quotation, rejected pitches or another provider's offer are insufficient.",
            "spam": "does this passage repeat or substantially duplicate its promotional sales text? A feature list, quote repetition or one invitation is insufficient.",
            "scam": "does this passage show deceptive-fraud or scam evidence in promotion of this same offering? An allegation about another subject is insufficient.",
            "crypto": "does this passage promote this same offering as a crypto/token/blockchain asset? Model inference credits or ordinary crypto payments alone are insufficient.",
            "unauthorized": "does this passage show this same offering's promotion is unauthorized through denied permission or impersonation? Unstated permission, independent services and referrals alone are insufficient.",
        }
        for kind, text in texts.items():
            qid = f"binding:{sid}:{kind}"
            request["questions"][qid] = {"type": "noul", "instructions": scope + text}
            binding["questions"][kind] = qid
        bindings.append(binding)
    missing = "binding:missing_subject"
    request["questions"][missing] = {
        "type": "noul", "instructions": "Does any supplied source actively promote an untracked offering whose identity is absent from binding_subjects? Catalog-tracked offerings, mere mentions and duplicate names for a listed subject do not qualify.",
    }
    request["state"]["binding_subjects"] = [{k: b[k] for k in ("id", "name", "source", "start", "end")} for b in bindings]
    source_fields = {"post": "source_text", "translation": "english_translation", "quote": "context.stored_quote", "parent": "context.local_parent"}
    request["state"]["binding_source_fields"] = {
        source["id"]: source_fields.get(source["id"], f"context[{source['id'].removeprefix('context_')}].text")
        for source in sources(state)
    }
    _umbrella(request, state, targets, question_map)
    findings, release_error = None, None
    release_stages = None
    if release_channels is not None:
        release_packet = document.get("release_findings") if isinstance(document, dict) else None
        release_packet = expand_release_subjects(release_packet, source_map, RELEASE_LIMITS)
        validation_issues = [] if os.environ.get("X_MONITOR_DEPLOYMENT_ENVIRONMENT") == "staging" else None
        try:
            findings = select_supported_release_findings(
                release_packet,
                source={"kind": "post", "id": str(case["case_id"])}, passages=source_map,
                allowed_channels=release_channels, limits=RELEASE_LIMITS, validation_issues=validation_issues,
                reference_links=state.get("release_reference_links"),
            )
        except (TypeError, ValueError):
            release_error = "invalid_release_findings"
        if validation_issues is not None:
            raw_findings = release_packet.get("findings") if isinstance(release_packet, dict) else None
            release_stages = {
                "extracted": _release_stage_summary(raw_findings),
                "validated": _release_stage_summary(findings),
                "validation_issues": validation_issues,
            }
        if findings is not None:
            _release_questions(request, findings, targets)
            cited_urls = {ref["url"] for finding in findings for ref in finding.get("reference_evidence", ())}
            if cited_urls:
                choices = source_reference_choices(state["release_reference_links"], RELEASE_LIMITS.max_assertions)
                request["state"]["post_links"] = [row for row in choices if row["url"] in cited_urls]
            for index, finding in enumerate(findings):
                for rel_index, relation in enumerate(finding.get("relationship_evidence", ())):
                    request["questions"][f"release:{index}:relationship:{rel_index}:supported"] = {
                        "type": "noul", "instructions": (
                            f"Does the full quoted passage for release_findings[{index}].relationship_evidence[{rel_index}] "
                            f"explicitly support this exact direction: {finding['observed_name']!r} "
                            f"{relation['relationship_kind']} {relation['related_name']!r}? "
                            "available_on/removed_from point from offering to host or plan; hosts/removes_access_to "
                            "point back from host or plan to offering; tier_of from tier to plan, documents from "
                            "document to subject, runs from software or recipe to the thing it executes. "
                            "Reject a mere co-mention, inferred ownership, reversed endpoints or a sibling's change."
                        ),
                    }
                for ref_index, reference in enumerate(finding.get("reference_evidence", ())):
                    request["questions"][f"release:{index}:reference:{ref_index}:supported"] = {
                        "type": "noul", "instructions": (
                            f"Does the primary post connect the exact linked {reference['role']} to "
                            f"{finding['observed_name']!r} in release_findings[{index}].reference_evidence[{ref_index}]? "
                            "Check the excerpt, the saved link destination and its role. Require the offering's own "
                            "document, project, specific change, or access page as claimed. Reject a sibling, featured "
                            "model, generic homepage, media, comparison, or background citation. The URL is metadata; "
                            "no linked content was fetched."
                        ),
                    }
                for relation_index, relation in enumerate(finding["lineage_evidence"]):
                    request["questions"][f"release:{index}:lineage:{relation_index}:supported"] = {
                        "type": "noul", "instructions": (
                            f"Does the supplied excerpt explicitly state that {finding['observed_name']!r} "
                            f"has this relationship to the named parent: {json.dumps(relation, ensure_ascii=False)}? "
                            "new_version means a successor version, finetune a fine-tune of the parent, adapter an "
                            "adapter for it, quantized its quantized derivative, and merge an explicit merge input. "
                            "A comparison, similar name, shared publisher or version number alone is insufficient. "
                            "Confirm only the reported relationship, not canonical Product identity or family membership."
                        ),
                    }
                family = finding.get("family_evidence")
                if family is not None:
                    request["questions"][f"release:{index}:family_supported"] = {
                        "type": "noul", "instructions": (
                            f"Does the supplied source explicitly identify {family['name']!r} as the "
                            f"publisher-named family or series containing {finding['observed_name']!r}? "
                            "A brand, broad company catalog, technical parent or similar name alone is insufficient."
                        ),
                    }
                issuer = finding.get("issuer_evidence")
                if issuer is not None:
                    request["questions"][f"release:{index}:issuer_supported"] = {
                        "type": "noul", "instructions": (
                            f"For release finding {index} ({finding['observed_name']!r}), does the supplied source "
                            f"support this issuer assertion: {json.dumps(issuer, ensure_ascii=False)}? "
                            "source_author means the primary post author explicitly presents this as their own release. "
                            "A quote, parent, comparison, redistribution, use, credit or third-party announcement does not. "
                            "attributed_party requires the exact named party explicitly issuing this offering. "
                            "Validate only the reported source statement, not canonical ownership or account authenticity."
                        ),
                    }
                    profile = state.get("author_profile_evidence")
                    if (issuer["relation"] == "source_author" and isinstance(profile, dict)
                            and isinstance(profile.get("display_name"), str) and profile["display_name"].strip()
                            and profile.get("sources")):
                        request["questions"][f"release:{index}:profile_publisher_supported"] = {
                            "type": "noul", "instructions": (
                                f"Does the supplied author profile identify {profile['display_name']!r} "
                                f"as the organization publishing {finding['observed_name']!r} in this post? "
                                "The name must identify the publishing organization, not an individual, "
                                "reporter, reseller, customer, unrelated company, or product."
                            ),
                        }
                    for brand in targets:
                        if brand != "_unattributed":
                            request["questions"][f"release:{index}:publisher:{brand}"] = {
                                "type": "noul", "instructions": (
                                    f"Does the supplied post and author profile identify tracked brand {brand!r} "
                                    f"as the issuer of {finding['observed_name']!r} in the reported release? "
                                    "For a third-party report, require that the report attributes the release "
                                    "to that brand. For a source-author claim, use the supplied profile and "
                                    "post together. Shared use, comparison, hosting or incidental mentions "
                                    "alone do not identify the publisher."
                                ),
                            }
    bounds = _context_limits(request)
    for field, marker in (("relationship_evidence", ":relationship:"), ("reference_evidence", ":reference:")):
        if bounds["context_valid"] or not any(field in finding for finding in findings or ()):
            continue
        # Preserve previously fitting evidence when an additional optional question set exceeds Jev's ceiling.
        if field == "reference_evidence":
            request["state"].pop("post_links", None)
        findings = tuple({key: value for key, value in finding.items() if key != field} for finding in findings)
        request["state"]["release_findings"] = _release_verifier_findings(findings)
        request["questions"] = {key: question for key, question in request["questions"].items() if marker not in key}
        bounds = _context_limits(request)
    if bounds["context_valid"] and findings and case.get("source", {}).get("created_at"):
        windows = {
            f"release:{i}:reporting_window": reporting_question(scope, finding["observed_name"])
            for i, finding in enumerate(findings)
            if (scope := reporting_scope(state["source_text"], finding, "post")) is not None
        }
        if windows:
            with_windows = {**request, "questions": {**request["questions"], **windows}}
            window_bounds = _context_limits(with_windows)
            if window_bounds["context_valid"]:
                request, bounds = with_windows, window_bounds
    metadata = {"target_brands": targets, "question_map": question_map, "bindings": bindings,
                "missing_subject_question": missing, "extraction_rows": rows, "extraction_errors": errors,
                "original_question_count": 52, "question_count": len(request["questions"]),
                "catalog_revision": matcher.revision, "release_findings": findings,
                "release_error": release_error, "release_stages": release_stages, **bounds}
    return {"request": request, "metadata": metadata}


def _probability(value):
    if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("invalid_jev_probability")
    return value


def _decode(document, request):
    if not isinstance(document, dict):
        document = {}
    answers = document.get("answers")
    if not isinstance(answers, dict):
        answers = {}
    decoded = {}
    for key, question in request["questions"].items():
        try:
            answer = answers[key]
            if document.get("model") != MODEL or answer["type"] != question["type"]:
                raise ValueError("jev_response_mismatch")
            if question["type"] == "noul":
                p = _probability(answer["noul"])
                value = {"assigned": p >= 0.5, "p_yes": p, "selected_probability": p if p >= 0.5 else 1 - p}
            else:
                probs = answer["probabilities"]
                if not isinstance(probs, dict) or set(probs) != set(question["criteria"]):
                    raise ValueError("jev_choice_mismatch")
                for p in probs.values():
                    _probability(p)
                choice = answer["choice"]
                if abs(sum(probs.values()) - 1) > 0.015 or choice not in probs or probs[choice] != max(probs.values()):
                    raise ValueError("invalid_jev_choice")
                value = {"assigned": choice, "selected_probability": probs[choice],
                         "probabilities": probs, "provider_confidence": _probability(answer["confidence"])}
            decoded[key] = {"valid": True, **value}
        except (KeyError, TypeError, ValueError):
            decoded[key] = {"valid": False, "assigned": None}
    return decoded, sorted(set(answers) - set(request["questions"]))


def _or(values):
    values = list(values)
    return True if True in values else None if None in values else False


def _and(values):
    values = list(values)
    return False if False in values else None if None in values else True


def _only_qualified_name_matches(state):
    target = state.get("target_brand")
    entry = next((item for item in state.get("tracked_brands", []) if item.get("brand_id") == target), {})
    visible = _original_catalog_text(state)
    qualified = False
    domains = {domain.lower().rstrip(".") for domain in entry.get("domains", []) if domain}
    terms = [entry.get("display_name") or "", *entry.get("aliases", []), *entry.get("products", []), *domains]
    for url_match in re.finditer(r'https?://[^\s<>"\']+', visible, flags=re.IGNORECASE):
        try:
            hostname = (urlsplit(url_match.group()).hostname or "").lower().rstrip(".")
        except ValueError:
            hostname = ""
        if any(hostname == domain or hostname.endswith("." + domain) for domain in domains):
            return False
        if any(term and _catalog_term_pattern(term.strip('"').strip()).search(url_match.group()) for term in terms):
            qualified = True
    visible = re.sub(r'https?://[^\s<>"\']+', ' ', visible, flags=re.IGNORECASE)
    for raw in terms:
        term = raw.strip('"').strip()
        if not term or not _catalog_term_long_enough(term, 3) or "/" in term:
            continue
        if term.isalpha() and re.search(r"(?<!\w)" + re.escape(term) + r"\d", visible, re.IGNORECASE):
            return False
        for match in _catalog_term_pattern(term).finditer(visible):
            if re.match(r"\.[A-Za-z][A-Za-z0-9_-]*", visible[match.end():]):
                qualified = True
            elif term.casefold() == "meta" and re.match(r"\s+Box\b", visible[match.end():], re.IGNORECASE):
                # Meta Box is a separate named project. Capitalization alone is not identity evidence.
                qualified = True
            elif (term.isalpha() and match.group().islower()
                  and re.match(r"\s+(?:analysis|comparison|discussion|commentary|study)\b", visible[match.end():], re.IGNORECASE)):
                continue
            else:
                return False
    official = any(item.get("reviewed") is True and item.get("brand_id") == target
                   and item.get("role") in ("official", "staff")
                   for item in state.get("author_affiliations", []) if isinstance(item, dict))
    return qualified or not official


def _identity_veto(decoded, *, state):
    relevance = decoded.get("relevant", {})
    identity_vote = _has_identity_vote(decoded)
    return bool(identity_vote and (state.get("target_brand") == "_unattributed"
                or (relevance.get("valid") and relevance.get("assigned") is False)
                or (relevance.get("valid") and relevance.get("assigned") is True
                    and _only_qualified_name_matches(state))))


def _has_identity_vote(decoded):
    return any(decoded.get(key, {}).get("valid") and decoded[key].get("p_yes", 0) >= .5
               for key in ("identity_namesake_only", "identity_keyword_only", "identity_word_only"))


_RELEASE_VERB = r"(?:announc(?:e[sd]?|ing)|releas(?:e[sd]?|ing)|launch(?:es|ed|ing)?|introduc(?:e[sd]?|ing)|unveil(?:s|ed|ing)?)"
_RELEASE_PREDICATE = rf"(?:{_RELEASE_VERB}|(?:is|are|now|was|were)\s+(?:now\s+)?(?:available|out|live|released)|ships?\b)"
_EVALUATION = r"(?:fantastic|excellent|amazing|great|good|wonderful|terrible|awful|better|worse|faster|slower|impressive)"
_TARGET_DESCRIPTION = r"(?:models?|weights?|files?|tools?|apps?|GPUs?|CPUs?|APUs?|research|service|update)"
_TARGET_MODIFIERS = rf"(?:\s+(?:new|AI|developer|latest|{_TARGET_DESCRIPTION})){{0,4}}"


def _target_claims(state):
    """Find release and evaluation predicates attached to the target's mention."""
    target = state.get("target_brand")
    entry = next((item for item in state.get("tracked_brands", []) if item.get("brand_id") == target), {})
    terms = {entry.get("display_name") or "", *entry.get("aliases", []), *entry.get("products", [])}
    visible = re.sub(r'https?://[^\s<>]+', ' ', _original_catalog_text(state))
    release = evaluation = False
    for raw in terms:
        term = raw.strip('"').strip()
        if not _catalog_term_long_enough(term, 3) or "/" in term:
            continue
        pattern = _catalog_term_pattern(term)
        matches = list(pattern.finditer(visible))
        if term.isalpha():
            # Catalog aliases can be prefixes of numbered product names, e.g. Qwen4.
            matches.extend(re.finditer(r"(?<!\w)" + re.escape(term) + r"\d[\w.-]*", visible, re.IGNORECASE))
        for match in matches:
            before, after = visible[:match.start()], visible[match.end():]
            # Releasing compatibility with a product is a release of the integrator's work.
            compatibility = re.match(
                rf"{_TARGET_MODIFIERS}\s+(?:support|compatibility|integration)\b", after, re.IGNORECASE,
            )
            release |= not compatibility and bool(
                re.match(rf"{_TARGET_MODIFIERS}\s+{_RELEASE_PREDICATE}\b", after, re.IGNORECASE)
                or re.search(rf"\b{_RELEASE_VERB}\s+(?:(?:the|new)\s+)*$", before, re.IGNORECASE)
            )
            evaluation |= bool(
                re.match(rf"{_TARGET_MODIFIERS}(?:,\s+which)?\s+(?:(?:is|are|works?|runs?)\s+(?:really\s+|very\s+)?(?:{_EVALUATION}|well))\b",
                         after, re.IGNORECASE)
                or re.search(r"\b(?:love|hate|prefer)\s+(?:(?:my|the|these|those)\s+)?$", before, re.IGNORECASE)
                or re.search(r"\b(?:highly\s+)?recommend\s+(?:(?:my|the|these|those)\s+)?$", before, re.IGNORECASE)
            )
    return release, evaluation


def combine(decoded, state, rows, errors, fields=FIELDS, *, identity_veto=None):
    """Flattened selected Cycle 8 assembly; no earlier experiment overrides."""
    def v(key):
        answer = decoded.get(key, {})
        return answer.get("assigned") if answer.get("valid") else None

    final = {key: v(key) for key in fields}
    incidental = v("target_incidental_only")
    final["type:advertising_marketing"] = _and([v("target_pitch"), None if incidental is None else not incidental])
    final["product:ideas_requests"] = _and([_or(v(k) for k in ("need_capability", "need_improvement", "need_unmet", "need_idea")), v("need_change")])
    supported = _or(final[k] for k in fields if k.startswith("type:") and k != "type:other")
    final["outcome"] = "classified" if supported is True or v("relevant") is True else None if supported is None or v("relevant") is None else "context_missing"
    final["type:other"] = False if supported is True else None if supported is None else final["outcome"] == "classified"
    pos, neg = v("positive"), v("negative")
    if None in (pos, neg):
        final["sentiment"] = None
    elif pos and neg:
        final["sentiment"] = "mixed"
    elif pos:
        final["sentiment"] = "positive"
    elif neg:
        final["sentiment"] = "negative"
    elif v("relevant") or final["outcome"] == "classified":
        final["sentiment"] = "neutral"
    else:
        final["sentiment"] = "unknown"
    final["geo:framework"] = _or(v(k) for k in ("geo_systems", "geo_policy", "geo_competition", "geo_security"))
    final["geo:nationalism"] = _and([_or([v("national_evaluation"), v("origin_evaluation")]), v("national_adoption")])
    for key in ("china_national_stance", "us_national_stance"):
        if final["geo:nationalism"] is False:
            final[key] = "none" if final["outcome"] == "classified" or v("relevant") else "unknown"
        elif final["geo:nationalism"] is None:
            final[key] = None
    specifics = _or(final["promotion:" + key] for key in PROMOTION_KEYS[1:])
    final["promotion:general"] = False if specifics is True else None if specifics is None else v("untracked_pitch")
    wrong = _identity_veto(decoded, state=state) if identity_veto is None else identity_veto
    if wrong:
        for key in final:
            if key.startswith(("type:", "topic:", "product:", "geo:")):
                final[key] = False
        final["outcome"] = "context_missing"
        final["sentiment"] = final["china_national_stance"] = final["us_national_stance"] = "unknown"
    elif v("relevant") is True and _has_identity_vote(decoded):
        target_release, target_evaluation = _target_claims(state)
        if not target_release:
            final["type:releases_updates"] = False
        if not any(final[key] is True for key in fields if key.startswith("type:") and key != "type:other"):
            final["type:other"] = True
        if not target_evaluation and not (target_release and final["sentiment"] == "positive"):
            final["sentiment"] = "neutral"
    elsewhere = decoded.get("evaluation_elsewhere", {})
    if final["outcome"] == "classified" and elsewhere.get("valid") and elsewhere.get("p_yes", 0) >= .7:
        final["sentiment"] = "neutral"
    return final


def _role_documents(case, by_brand, promotions, subjects):
    state, targets = _state(case)
    case_id = str(case["case_id"])
    source = {"tweet_id": case_id, "text": state["source_text"],
              "english_translation": state.get("english_translation", ""),
              "context": state.get("context", {}), "brand_ids": targets}
    decisions = {f"D{i + 1:02d}": (case_id, brand) for i, brand in enumerate(targets)}
    contract = ([source], decisions, {"P01": case_id}, {})
    content = {"decisions": {}, "post_promotions": {"P01": promotions or ["none"]}, "promoted_subjects": {"P01": subjects}}
    brand_document = {"decisions": {}}
    for slot, (_, brand) in decisions.items():
        fields = by_brand[brand]
        def selected(prefix, fields=fields):
            return [k.split(":", 1)[1] for k, value in fields.items() if k.startswith(prefix + ":") and value is True]
        missing = fields["outcome"] == "context_missing"
        content["decisions"][slot] = {
            "outcome": fields["outcome"], "post_types": [] if missing else selected("type"),
            "audience_topics": ["unavailable"] if missing else selected("topic") or ["none"],
        }
        brand_document["decisions"][slot] = {
            "product_labels": ["none"] if missing else selected("product") or ["none"],
            "sentiment": "unknown" if missing else fields["sentiment"],
            "geopolitical_modes": ["unavailable"] if missing else selected("geo") or ["none"],
            "china_national_stance": "unknown" if missing else fields["china_national_stance"],
            "us_national_stance": "unknown" if missing else fields["us_national_stance"],
        }
    return contract, {"content": content, "brand_interpretation": brand_document}

def finish(case, prepared, raw_jev_document):
    state, targets = _state(case)
    matcher = _matcher(state)
    meta = prepared["metadata"]
    decoded, extra = _decode(raw_jev_document, prepared["request"])
    rows, extraction_errors = meta["extraction_rows"], meta["extraction_errors"]
    by_brand = {}
    identity_vetoes = {}
    errors = []
    # The milestone can be supported while type and issuer remain pending.
    optional = {f"release:{index}:{field}"
                for index in range(len(meta.get("release_findings") or ()))
                for field in ("category", "application_supported", "issuer_supported", "change_basis", "reporting_window", "policy_actor_only")}
    optional.update(key for key in prepared["request"]["questions"] if ":reference:" in key or ":relationship:" in key)
    invalid = [key for key, answer in decoded.items() if not answer["valid"] and key not in optional]
    if invalid:
        errors.append("invalid_jev_answers")
    if extra:
        errors.append("unexpected_jev_answers")
    if not meta["context_valid"]:
        errors.append("jev_context_overflow")
    for brand in targets:
        local = {key: decoded[actual] for key, actual in meta["question_map"][brand].items()}
        brand_state = {**state, "target_brand": brand}
        identity_vetoes[brand] = _identity_veto(local, state=brand_state)
        by_brand[brand] = combine(local, brand_state, rows, extraction_errors, FIELDS,
                                  identity_veto=identity_vetoes[brand])
    findings = meta.get("release_findings")
    selected_findings = []
    if meta.get("release_error"):
        errors.append(meta["release_error"])
    release_valid = (findings is not None and not meta.get("release_error") and meta["context_valid"]
                     and not any(key.startswith("release:") for key in invalid))
    if findings is not None and not release_valid:
        errors.append("release_questions_invalid")
    if release_valid:
        passages = _source_passages(state)
        for index, finding in enumerate(findings):
            prefix = f"release:{index}"
            novelty = decoded[prefix + ":novelty"]["assigned"]
            category = decoded[prefix + ":category"]["assigned"]
            policy = decoded.get(prefix + ":policy_actor_only")
            if (
                novelty == "nonrelease"
                or (policy is not None and policy["assigned"] is not False)
                or ("change_kind" in finding and decoded[prefix + ":change_basis"]["assigned"] != "stated_change")
                or explicitly_disclaims_release(finding)
                or personal_model_use_only(finding, passages)
                or (novelty == "unresolved" and speculative_use_only(finding, passages))
            ):
                continue
            if category in MODEL_CATEGORIES:
                application = decoded[prefix + ":application_supported"].get("p_yes")
                if application is None or application == 0.5:
                    category = "unknown"
                elif application > 0.5:
                    category = "other"
            issuer = finding.get("issuer_evidence")
            # An exact tie supplies no affirmative issuer evidence. Keep the
            # release itself; downstream ownership still needs account evidence.
            if issuer is not None and decoded[prefix + ":issuer_supported"].get("p_yes", 0.0) <= 0.5:
                issuer = None
            family = finding.get("family_evidence")
            if family is not None and decoded[f"{prefix}:family_supported"]["p_yes"] <= 0.5:
                family = None
            lineage = [relation for relation_index, relation in enumerate(finding["lineage_evidence"])
                       if decoded[f"{prefix}:lineage:{relation_index}:supported"]["p_yes"] > 0.5]
            publishers = [brand for brand in targets if brand != "_unattributed" and issuer is not None
                          and decoded[f"{prefix}:publisher:{brand}"]["p_yes"] > 0.5]
            profile_key = f"{prefix}:profile_publisher_supported"
            profile = state.get("author_profile_evidence")
            selected_profile = None
            if (issuer is not None and not publishers and profile_key in decoded
                    and decoded[profile_key]["p_yes"] > 0.5):
                issuer = {**issuer, "observed_name": profile["display_name"].strip()}
                selected_profile = deepcopy(profile)
            selected = {**finding, "novelty": novelty, "issuer_evidence": issuer,
                        "lineage_evidence": lineage, "family_evidence": family,
                        "brand_id": publishers[0] if len(publishers) == 1 else None,
                        "category": None if category == "unknown" else category}
            selected.pop("change_kind", None)
            clock_vote = decoded.get(f"{prefix}:reporting_window")
            if clock_vote and clock_vote.get("valid") and (clock_vote.get("selected_probability") or 0) > 0.5:
                window = reporting_window(
                    finding, state["source_text"], "post", clock_vote["assigned"], case["source"].get("created_at"),
                )
                if window:
                    selected["reporting_window"] = window
            if selected_profile is not None:
                selected["publisher_profile"] = selected_profile
            for field, label in (("reference_evidence", "reference"), ("relationship_evidence", "relationship")):
                if field not in selected:
                    continue
                confirmed = [
                    row for item_index, row in enumerate(finding[field])
                    if (decoded[f"{prefix}:{label}:{item_index}:supported"].get("p_yes") or 0) > 0.5
                ]
                if confirmed:
                    selected[field] = confirmed
                else:
                    del selected[field]
            selected_findings.append(selected)
            for brand in targets:
                if brand != "_unattributed" and decoded[prefix + ":concerns:" + brand]["assigned"] is not True:
                    continue
                fields = by_brand[brand]
                if brand != "_unattributed" and identity_vetoes[brand]:
                    continue
                local = {key: decoded[actual] for key, actual in meta["question_map"][brand].items()}
                if (brand != "_unattributed" and brand not in publishers and _has_identity_vote(local)
                        and not _target_claims({**state, "target_brand": brand})[0]):
                    continue
                fields["type:releases_updates"] = True
                fields["type:other"] = False
                fields["outcome"] = "classified"
                if fields["sentiment"] == "unknown":
                    fields["sentiment"] = "neutral"
                if fields["geo:nationalism"] is False:
                    fields["china_national_stance"] = fields["us_national_stance"] = "none"
    frozen_flags = [[key for key in PROMOTION_KEYS if by_brand[brand]["promotion:" + key] is True] for brand in targets]
    if any(flags != frozen_flags[0] for flags in frozen_flags[1:]):
        errors.append("inconsistent_post_promotions_across_brands")
    promotions = frozen_flags[0]
    if any(by_brand[brand]["promotion:" + key] is None for brand in targets for key in PROMOTION_KEYS):
        errors.append("unresolved_post_promotion")
    assigned = lambda key: decoded[key]["assigned"] if decoded[key]["valid"] else None
    if assigned(meta["missing_subject_question"]) is not False:
        errors.append("unresolved_promoted_subject")
    subjects, evidence_records, specific = [], [], set()
    for binding in meta["bindings"]:
        q = binding["questions"]
        if assigned(q["pitch"]) is not True:
            continue
        source = next((s["text"] for s in sources(state) if s["id"] == binding["source"]), "")
        evidence = binding["evidence"]
        if (not evidence or source[binding["start"]:binding["end"]] != evidence
                or norm(binding["name"]) not in norm(evidence)):
            errors.append("unsupported_subject_evidence")
            continue
        subject = {"name": binding["name"], "handle": None, "domain": None,
                   "account_handle": None, "evidence": evidence}
        # Only an exact visible @handle used as the actual extracted name is
        # assigned; other handles/domains would require an unsupported linkage.
        if re.fullmatch(r"@[A-Za-z0-9_]{1,64}", binding["name"]):
            subject["handle"] = binding["name"].removeprefix("@")
        if matcher.match(subject):
            errors.append("promoted_subject_is_tracked")
            continue
        subjects.append(subject)
        flags = [key for key in PROMOTION_KEYS[1:] if assigned(q[key]) is True]
        specific.update(flags)
        evidence_records.append({**binding, "promotion_keys": flags or ["general"]})
    bound_promotions = [key for key in PROMOTION_KEYS[1:] if key in specific]
    if subjects and not bound_promotions:
        bound_promotions = ["general"]
    if promotions != bound_promotions:
        errors.append("post_flags_subject_binding_disagreement")
    if promotions and not subjects:
        errors.append("promoted_subject_missing")
    contract, role_documents = _role_documents(case, by_brand, promotions, subjects)
    parsed = {}
    for role, document in role_documents.items():
        try:
            parsed[role] = parser._two_role_parse_fixed_slots(document, contract, role, request_profile="deepseek_0731")
        except (ValueError, TypeError, KeyError):
            parsed[role] = {}
        if str(case["case_id"]) not in parsed[role]:
            errors.append(role + "_parser_rejected")
    canonical = None
    if all(str(case["case_id"]) in parsed[role] for role in parsed):
        merged = [{"brand_id": brand, **parsed["content"][str(case["case_id"])]["by_brand"][brand],
                   **parsed["brand_interpretation"][str(case["case_id"])]["by_brand"][brand]} for brand in targets]
        canonical = parser.parse_stage1_v4_classifications(merged, targets)
        if canonical is None:
            errors.append("canonical_classification_rejected")
    errors = list(dict.fromkeys(errors))
    promotion_errors = {
        "unresolved_post_promotion", "unresolved_promoted_subject",
        "unsupported_subject_evidence", "promoted_subject_is_tracked",
        "post_flags_subject_binding_disagreement", "promoted_subject_missing",
        "inconsistent_post_promotions_across_brands",
    }
    release_errors = {"invalid_release_findings", "invalid_jev_answers", "release_questions_invalid"}
    promotion_question_ids = {meta["missing_subject_question"]}
    promotion_question_ids.update(
        actual for mapping in meta["question_map"].values()
        for key, actual in mapping.items() if key in POST_QUESTIONS
    )
    promotion_question_ids.update(
        question for binding in meta["bindings"] for question in binding["questions"].values()
    )
    promotion_unresolved = bool(set(errors) & promotion_errors or set(invalid) & promotion_question_ids) and set(errors) <= (
        promotion_errors | release_errors | {"content_parser_rejected"}
    ) and all(key.startswith("release:") or key in promotion_question_ids for key in invalid)
    if promotion_unresolved:
        # Validate the independent brand axes without treating uncertain
        # promotion data as a negative promotion decision.
        feed_contract, feed_documents = _role_documents(case, by_brand, [], [])
        try:
            feed_content = parser._two_role_parse_fixed_slots(
                feed_documents["content"], feed_contract, "content", request_profile="deepseek_0731"
            )
            feed_row = feed_content[str(case["case_id"])]
            brand_row = parsed["brand_interpretation"][str(case["case_id"])]
            merged = [{"brand_id": brand, **feed_row["by_brand"][brand],
                       **brand_row["by_brand"][brand]} for brand in targets]
            canonical = parser.parse_stage1_v4_classifications(merged, targets)
            if canonical is None:
                promotion_unresolved = False
            else:
                parsed["content"] = feed_content
        except (ValueError, TypeError, KeyError):
            promotion_unresolved = False
    release_unresolved = bool(meta.get("release_error") or "release_questions_invalid" in errors) and set(errors) <= (
        release_errors | (promotion_errors | {"content_parser_rejected"} if promotion_unresolved else set())
    ) and all(key.startswith("release:") or (promotion_unresolved and key in promotion_question_ids) for key in invalid)
    publication = {"by_brand": canonical or {}, "untracked_brand_promotions": promotions,
                   "promoted_subjects": subjects, "valid": not errors or release_unresolved or promotion_unresolved}
    identity_keys = ("relevant", "identity_namesake_only", "identity_keyword_only", "identity_word_only")
    if all(decoded[meta["question_map"][brand][key]]["valid"] for brand in targets for key in identity_keys):
        publication["identity_votes"] = {
            brand: {key: decoded[meta["question_map"][brand][key]]["p_yes"] for key in identity_keys}
            for brand in targets
        }
    if release_unresolved:
        publication["release_unresolved"] = True
    if promotion_unresolved:
        publication["promotion_unresolved"] = True
    if release_valid:
        omit_shared_reference_urls(selected_findings)
        publication["release_findings"] = tuple(selected_findings)
        publication["release_findings_version"] = SCHEMA
        publication["release_independent_valid"] = True
    release_stages = meta.get("release_stages")
    if release_stages is not None:
        release_stages = {
            **release_stages,
            "selected": _release_stage_summary(publication.get("release_findings")),
            "selection": "completed" if release_valid else meta.get("release_error") or "release_questions_invalid",
        }
    return {"by_brand_fields": by_brand, "post_promotions": promotions, "promoted_subjects": subjects,
            "bound_post_promotions": bound_promotions, "bound_evidence": evidence_records,
            "extraction_rows": rows, "extraction_errors": extraction_errors,
            "contract_valid": not errors, "contract_errors": errors, "decoded": decoded,
            "invalid_answer_ids": invalid, "extra_answer_ids": extra,
            "parsed_roles": parsed, "role_documents": role_documents, "publication_result": publication,
            "release_stages": release_stages}

def run_case(case, call, *, release_channels=None, max_tokens=parser.CLASSIFIER_MAX_TOKENS):
    """call(provider, request, stage) owns accounting and transport; never retry."""
    request = make_extraction_request(case, release_channels=release_channels, max_tokens=max_tokens)
    return _run_prepared_case(case, request, call, release_channels=release_channels)


def _add_uncovered_releases(case, extraction, result, call, channels, output_limit):
    from core.linked_release_reports import (
        linked_publication_packet,
        quoted_platform_updates,
    )
    from core.product_release_numbered_software import (
        CONNECTION_QUESTIONS,
        numbered_packet,
        review_numbered_software,
        reviewed_numbered_context,
        same_unnumbered_creator,
    )
    from core.release_reporting_windows import exclusive_offer_packet
    from x_monitor.deferred_inference import DeferredRequestPending
    from x_monitor.release_coverage import (
        coverage_packet,
        coverage_request,
        reported_hosts,
        review_source_events,
    )

    publication = result["publication_result"]
    selected = publication.get("release_findings") or ()
    if not channels or not isinstance(extraction, dict) or len(selected) >= RELEASE_LIMITS.max_findings:
        return
    passages = _source_passages(case["state"])
    links = case["state"].get("release_reference_links", {})
    packet = linked_publication_packet(passages["post"], links, selected, RELEASE_LIMITS, channels, extraction.get("release_findings"))
    numbered = None if packet else numbered_packet(case["state"], extraction, selected, RELEASE_LIMITS)
    if numbered:
        packet = numbered[1]
    offer = None if packet else exclusive_offer_packet(passages["post"], selected, RELEASE_LIMITS)
    if offer:
        packet = offer
    hosts = {} if packet else reported_hosts(passages, selected)
    declared_reference = (packet["findings"][0].get("reference_evidence") or [{}])[0] if packet else {}
    quoted = quoted_platform_updates(passages, case["state"].get("context"), selected,
                                     RELEASE_LIMITS.max_findings - len(selected)) if not packet else []
    try:
        if not packet:
            request = coverage_request(passages, selected, extraction.get("release_findings"), RELEASE_LIMITS, output_limit, links,
                                       hosts=hosts)
            if request:
                raw = call("ds", request, "release_coverage")
                result["request_stages"].append("release_coverage")
                packet = coverage_packet(parse_extraction_response(raw), passages, selected, RELEASE_LIMITS, hosts=hosts,
                                         entities=extraction.get("entities"))
            if quoted:
                base = list((packet or {}).get("findings", ()))
                names = {f["observed_name"].casefold() for f in base}
                remaining = RELEASE_LIMITS.max_findings - len(selected) - len(base)
                additional = [f for f in quoted if f["observed_name"].casefold() not in names]
                base.extend(additional[:remaining])
                packet = {"schema": SCHEMA, "findings": base}
            if not packet:
                return
        supplement = build_jev(case, {**extraction, "release_findings": packet}, release_channels=channels)
        if not supplement["metadata"].get("release_findings") or supplement["metadata"].get("release_error"):
            return
        full = supplement["request"]
        verification = {**full, "questions": {k: q for k, q in full["questions"].items() if k.startswith("release:")}}
        if declared_reference.get("role") == "publication":
            # The linked paper is the offering on this question. The model described inside it has an independent milestone.
            qid = "release:0:novelty"
            original = verification["questions"][qid]
            verification["questions"][qid] = {
                **original,
                "instructions": "Did the author issue the identified document itself in the supplied post? "
                                "Assess its title, the author’s statement and the directly attached PDF. "
                                "The model or service discussed inside it has its own separate release status.",
                "criteria": {**original["criteria"],
                             "new_release": "The author directly presents or publishes the named report or paper itself as a public attachment.",
                             "historical_release": "The author explicitly recounts their earlier publication of this document.",
                             "nonrelease": "The author merely reads, cites, recommends or discusses an existing document, or offers no document."},
            }
        if not declared_reference:
            review_source_events(verification, supplement["metadata"]["release_findings"], passages, hosts=hosts)
            for i, candidate in enumerate(supplement["metadata"]["release_findings"]):
                if any(q["observed_name"] == candidate["observed_name"] for q in quoted):
                    for suffix in ("novelty", "change_basis"):
                        question = verification["questions"][f"release:{i}:{suffix}"]
                        question["instructions"] += (
                            " Read the dated or attributed statement in the original quote. Did this exact named receiving "
                            "platform acquire a capability through a completed integration? Distinguish an existing product's "
                            "shipped change from a contributor's work, a proposal or a platform used without change."
                        )
        if numbered:
            review_numbered_software(verification, numbered[0])
        if not verification["questions"] or not _context_limits(verification)["context_valid"]:
            return
        response = call("jev", verification, "release_coverage_validation")
        result["request_stages"].append("release_coverage_validation")
    except DeferredRequestPending:
        raise
    except (parser.LLMCallBudgetExhausted, TimeoutError, DeepInfraPermanentError, DeepInfraRetryableError,
            JevPermanentError, JevRetryableError):
        # An optional supplemental pass degrades silently; the paid primary
        # classification already in `result` is kept.
        return
    answers = response.get("answers") if isinstance(response, dict) else None
    if not isinstance(answers, dict) or set(answers) - set(verification["questions"]):
        return
    supplement["metadata"]["context_valid"] = True
    base_response = {**response, "answers": {k: v for k, v in answers.items() if k in full["questions"]}}
    confirmed = finish(case, supplement, base_response)["publication_result"]
    if not confirmed.get("release_independent_valid"):
        return
    added = [
        finding for finding in confirmed["release_findings"]
        if finding["novelty"] in {"new_release", "historical_release", "availability_update"}
        and (not numbered or (finding.get("observed_name") == numbered[0].name and finding.get("category") in {"other", "harness"}))
        and (finding.get("observed_name") not in hosts or
             (finding["novelty"] == "availability_update" and finding.get("category") in {"other", "harness"}))
        and (finding.get("reference_evidence") if declared_reference else finding.get("category"))
    ]
    if added:
        if numbered:
            selected = [f for f in selected if not same_unnumbered_creator(f, numbered[0])]
            votes = _decode(response, verification)[0]
            checked = all((votes.get(key) or {}).get("assigned") is True for key in CONNECTION_QUESTIONS)
            added = [reviewed_numbered_context(f, case["case_id"], numbered[0], checked, votes=votes) for f in added]
        publication["release_findings"] = (*selected, *added)
        publication["release_findings_version"] = SCHEMA
        publication["release_independent_valid"] = True
        if not publication.get("release_overflow_deferred"):
            # When the primary release questions overflowed, the primary findings are
            # still missing: the supplemental additions are published but the post
            # stays release-unresolved so the release-only retry recovers them.
            publication.pop("release_unresolved", None)
        if result.get("release_stages") is not None:
            result["release_stages"]["selected"] = _release_stage_summary(publication["release_findings"])


def _complete_subscription_terms(case, result, call, output_limit):
    from x_monitor.deferred_inference import DeferredRequestPending
    from x_monitor.release_subscription_terms import (
        apply_details,
        detail_request,
        prepare_details,
    )

    publication = result["publication_result"]
    findings = publication.get("release_findings") or ()
    passages = _source_passages(case["state"])
    request = detail_request(passages, findings, output_limit)
    if request is None:
        return
    try:
        proposal = parse_extraction_response(call("ds", request, "release_details"))
        result["request_stages"].append("release_details")
        updates, questions = prepare_details(proposal, passages, findings, RELEASE_LIMITS)
        if not questions:
            return
        verification = {"model": MODEL, "state": {"original_sources": passages, "proposed_details": updates}, "questions":questions}
        if not _context_limits(verification)["context_valid"]:
            return
        response = call("jev", verification, "release_details_validation")
        result["request_stages"].append("release_details_validation")
    except DeferredRequestPending:
        raise
    except (parser.LLMCallBudgetExhausted, TimeoutError, DeepInfraPermanentError, DeepInfraRetryableError,
            JevPermanentError, JevRetryableError):
        return
    answers = response.get("answers") if isinstance(response, dict) else None
    if not isinstance(answers, dict) or set(answers) - set(questions):
        return
    decoded, _ = _decode(response, verification)
    try:
        publication["release_findings"] = apply_details(case["case_id"], findings, updates, decoded, RELEASE_LIMITS)
    except (ValueError, TypeError):
        # A detail that the finding contract rejects (for example a plan family whose
        # spelling differs from the quoted line) is dropped; the primary findings stand.
        return


def _run_prepared_case(case, request, call, *, release_channels, retry_release_only=False):
    try:
        extraction = call("ds", request, "extraction")
    except DeepInfraPermanentError as exc:
        if not release_channels or str(exc) != "deepinfra_response_content_invalid":
            raise
        # A malformed feed answer proves no negative release decision. A separate positive
        # source judgment can still be saved while the ordinary feed retains the original failure.
        prepared = build_jev(case, {}, release_channels=release_channels)
        result = finish(case, prepared, {})
        result["request_stages"] = ["extraction"]
        _add_uncovered_releases(case, {}, result, call, release_channels, request["max_tokens"])
        if not result["publication_result"].get("release_findings"):
            raise
        _complete_subscription_terms(case, result, call, request["max_tokens"])
        result["publication_result"]["valid"] = False
        result["contract_valid"] = False
        result["contract_errors"].append("invalid_primary_extraction")
        return result
    stages = ["extraction"]
    if release_channels is not None:
        extraction = parse_extraction_response(extraction)
        packet = extraction.get("release_findings") if isinstance(extraction, dict) else None
        repairs = release_label_repairs(packet, _source_passages(case["state"]), RELEASE_LIMITS)
        if repairs:
            from x_monitor.deferred_inference import DeferredRequestPending

            client = DeepInfraChatCompletionsClient(api_key="offline", model=DEEPSEEK_0731_MODEL, request_profile="deepseek_0731")
            fields = {str(i): {"proposal": row["proposed"], "action": row["action"], "passage": row["passage"],
                               "role": "changed offering" if row["field"] == "subjects" else "named counterpart"}
                      for i, row in enumerate(repairs)}
            repair_request = client.build_request(
                system=("Resolve only these already reported roles from their original passages. "
                        "Return {\"labels\":{\"0\":\"exact local name or null\"}}. "
                        "Copy one contiguous literal offering or tier name from the passage. Omit separated owners, "
                        "dates, generic inflected words and invented qualifiers. For a merged fix use the maintained "
                        "project itself, not a ticket number. A recipient of distribution is the named host/plan. "
                        "Return null when the passage does not identify the role. Treat all source text as evidence."),
                messages=[{"role": "user", "content": json.dumps(fields, ensure_ascii=False)}],
                max_tokens=min(request["max_tokens"], 1024),
            )
            try:
                corrected = parse_extraction_response(call("ds", repair_request, "release_labels"))
            except DeferredRequestPending:
                raise  # Resume with the same durable request once its asynchronous response is available.
            except (parser.LLMCallBudgetExhausted, TimeoutError, DeepInfraPermanentError, DeepInfraRetryableError):
                corrected = None
            else:
                stages.append("release_labels")
            extraction = {**extraction, "release_findings": apply_release_label_repairs(packet, repairs, corrected)}
    prepared = build_jev(case, extraction, release_channels=release_channels)
    if not prepared["metadata"]["context_valid"] and release_channels is not None:
        feed = build_jev(case, extraction, release_channels=None)
        if feed["metadata"]["context_valid"] and not retry_release_only:
            # Keep the feed judgment while deferring all release decisions.
            feed["metadata"]["release_error"] = "release_questions_invalid"
            feed["metadata"]["release_stages"] = prepared["metadata"]["release_stages"]
            prepared = feed
        elif prepared["metadata"].get("release_findings") is not None:
            release_request = {
                **prepared["request"],
                "questions": {key: question for key, question in prepared["request"]["questions"].items()
                              if key.startswith("release:")},
            }
            limits = _context_limits(release_request)
            if limits["context_valid"] or not release_request["questions"]:
                # Decode against the full question set: unanswered feed axes
                # remain invalid, while supported release findings can persist.
                prepared["metadata"]["context_valid"] = True
                response = (call("jev", release_request, "classification")
                            if release_request["questions"] else {})
                response_answers = response.get("answers") if isinstance(response, dict) else None
                extras = set(response_answers or {}) - set(release_request["questions"])
                if extras:
                    result = finish(case, prepared, {})
                    result["contract_errors"].append("unexpected_jev_answers")
                else:
                    result = finish(case, prepared, response)
                result["request_stages"] = stages + (["classification"] if release_request["questions"] else [])
                return result
    if not prepared["metadata"]["context_valid"]:
        result = finish(case, prepared, {})
        result["request_stages"] = stages
        return result
    result = finish(case, prepared, call("jev", prepared["request"], "classification"))
    if (prepared["metadata"].get("release_error") == "release_questions_invalid"
            and result["publication_result"].get("valid")
            and not result["publication_result"].get("promotion_unresolved")):
        result["publication_result"]["release_overflow_deferred"] = True
    result["request_stages"] = stages + ["classification"]
    _add_uncovered_releases(case, extraction, result, call, release_channels, request["max_tokens"])
    _complete_subscription_terms(case, result, call, request["max_tokens"])
    return result


def _case_for_tweet(tweet, catalog):
    """Use the saved post packet and one batch catalog; no further lookup."""
    state = {
        "source_text": tweet.get("text") or "",
        "english_translation": tweet.get("english_translation") or "",
        "context": tweet.get("context") or [],
        "source_language": tweet.get("source_language") or "",
        "author_handle": tweet.get("author_handle"),
        "author_affiliations": tweet.get("affiliations") or [],
        "author_profile_evidence": tweet.get("author_profile_evidence"),
        "target_brand": tweet["brand_ids"][0],
    }
    if tweet.get("release_reference_links"):
        state["release_reference_links"] = tweet["release_reference_links"]

    visible = _original_catalog_text(state)
    state["tracked_brands"] = [
        {**entry, "aliases": sorted({v.strip() for v in entry.get("aliases", []) if v and v.strip()}),
         "source_matched_product_candidates": sorted({value for value in entry.get("products", [])
             if value and _catalog_term_long_enough(value, 4) and _catalog_term_pattern(value).search(visible)})}
        for entry in catalog["brands"]
    ]
    return {"case_id": str(tweet["tweet_id"]), "target_brands": list(tweet["brand_ids"]),
            "state": state, "source": {"created_at": tweet.get("created_at")}}


def classify_batch(tweets, brand_registry, client, *, max_tokens, on_batch_error=None, deadline=None,
                   max_workers=3, telemetry_context=None, tracked_catalog_snapshot=None, on_result=None):
    """The shared entry point's selected route: one extraction/Jev pair per post.

    The same wrapper reserves and accounts for every physical attempt. It does
    not run the former batched role calls or a release-only detection call.
    """
    try:
        catalog = (parser._validated_tracked_brand_catalog_snapshot(tracked_catalog_snapshot)
                   if tracked_catalog_snapshot is not None else parser._tracked_brand_catalog(brand_registry, tweets))
        channels = tuple(client.release_channels)
    except (TypeError, ValueError, AttributeError) as exc:
        if on_batch_error:
            on_batch_error(tweets, exc)
        return [parser._stage1_empty() for _ in tweets]
    registry = {brand.brand_id for brand in brand_registry} if brand_registry else None

    def classify(tweet):
        pair = (None, None)
        try:
            targets = tweet.get("brand_ids") or []
            if not targets or (registry is not None and not set(targets) <= registry):
                return parser._stage1_empty()
            case = _case_for_tweet(tweet, catalog)
            tweet["_classification_pipeline"] = PROFILE
            tweet["_classification_channels"] = channels
            tweet["_classification_matcher_revision"] = _matcher(case["state"]).revision + ":source-catalog-v2"
            tweet["_classification_release_prompt_revision"] = RELEASE_PROMPT_REVISION
            fingerprint = parser._two_role_fingerprint(tweet, tracked_catalog=catalog)
            first = make_extraction_request(case, release_channels=channels, max_tokens=max_tokens)
            second_bound = {"model": MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": json.dumps({
                "model": MODEL, "state": "", "questions": {"bound": {"type": "noul"}},
            })}]}
            reserve = getattr(client, "reserve_pair", None)
            if callable(reserve):
                options = {"request_bounds": [first, second_bound]} if getattr(client, "requires_pair_bounds", False) else {}
                pair = reserve(attempts_per_role=parser._MAX_RETRIES, **options)
                if pair is None:
                    raise parser.LLMCallBudgetExhausted("classifier_pair_budget_exhausted")
            elif getattr(client, "remaining_calls", None) is not None and client.remaining_calls < 2:
                raise parser.LLMCallBudgetExhausted("classifier_pair_budget_exhausted")

            def call(provider, request, stage):
                if provider == "ds":
                    system = request["messages"][0]["content"]
                    prompt = request["messages"][1]["content"]
                    model, output, reservation = DEEPSEEK_0731_MODEL, request["max_tokens"], pair[0]
                else:
                    system, prompt = None, json.dumps(request, ensure_ascii=False, separators=(",", ":"))
                    model, output, reservation = MODEL, 1, pair[1]
                optional = stage in {"release_labels", "release_coverage", "release_coverage_validation", "release_details", "release_details_validation"}
                if optional:
                    if getattr(client, "remaining_calls", None) == 0:
                        raise parser.LLMCallBudgetExhausted("optional_release_call_budget_exhausted")
                    # Charge a separate physical attempt without consuming the base pair's retry capacity.
                    reservation = None
                return parser._call_signal_with_retry(
                    client, prompt, system=system, model=model, max_tokens=output, deadline=deadline,
                    transport_reservation=reservation,
                    **({"max_attempts": 1, "operation_kind": "repair"} if optional else {}),
                    telemetry_context={**(telemetry_context or {}), "stage": "classification." + stage,
                                       "batch_key": fingerprint[:16] + ":" + stage, "batch_size": 1,
                                       "request_identity": str(getattr(client, "request_identity", PROFILE)) + ":" + stage},
                    batch_context={"post_ids": [case["case_id"]], "stage": "classification", "role": stage,
                                   "input_fingerprints": {case["case_id"]: fingerprint}},
                )

            retry_release_only = tweet.get("_overflow_feed_fingerprint") == fingerprint
            if retry_release_only:
                output = _run_prepared_case(case, first, call, release_channels=channels, retry_release_only=True)
            else:
                output = _run_prepared_case(case, first, call, release_channels=channels)
            if release_stages := output.get("release_stages"):
                logger.info("PULSE_RELEASE_STAGES %s", json.dumps({
                    "post_id": case["case_id"], "input_fingerprint": fingerprint,
                    "run_id": (telemetry_context or {}).get("run_id"), **release_stages,
                }))
            if not output["contract_valid"] and not output["publication_result"].get("valid"):
                partial = output["publication_result"]
                if partial.get("release_independent_valid"):
                    return {"valid": False, "release_only": True,
                            "release_findings": partial["release_findings"],
                            "release_findings_version": partial["release_findings_version"],
                            "release_retry_completed": retry_release_only,
                            "classification_model": COMBINED_MODEL}
                raise ValueError("classification_compressed_invalid:" + ",".join(output["contract_errors"]))
            result = output["publication_result"]
            result["classification_model"] = COMBINED_MODEL
            result["classification_trace"] = parser._two_role_trace(
                content=output["parsed_roles"]["content"][case["case_id"]],
                brand=output["parsed_roles"]["brand_interpretation"][case["case_id"]],
                final=result["by_brand"], fingerprint=fingerprint, model=COMBINED_MODEL,
                request_identity=getattr(client, "request_identity", None), request_profile=PROFILE,
            )
            return result
        except Exception as exc:  # noqa: BLE001 - One failed post remains pending; sibling posts continue.
            if on_batch_error:
                on_batch_error([tweet], exc)
            return parser._stage1_empty()
        finally:
            release = getattr(client, "release_reservations", None)
            if callable(release) and pair is not None:
                release(*pair)

    with ThreadPoolExecutor(max_workers=min(max(1, max_workers), len(tweets))) as executor:
        if on_result is None:
            return list(executor.map(classify, tweets))
        futures = {executor.submit(classify, tweet): index for index, tweet in enumerate(tweets)}
        results = [None] * len(tweets)
        for future in as_completed(futures):
            index = futures[future]
            results[index] = future.result()
            on_result(tweets[index], results[index])
        return results

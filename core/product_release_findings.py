"""Validate source-backed findings from the initial classifier, without I/O.

This is a transport/evidence contract, not proof of novelty, ownership or exact
Product identity. A finding key identifies an evidence packet, never a Product.
The caller supplies tested resource limits and the selected channel vocabulary.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.official_company_offerings import TYPES

SCHEMA = "pulse-release-findings-v1"
CATEGORIES = frozenset(TYPES)
MODEL_CATEGORIES = ("model-llm", "model-other")
NOVELTIES = frozenset({"new_release", "availability_update", "historical_release", "unresolved"})
RELEASE_REFERENCE_ROLES = frozenset({"publication", "project", "change", "access"})
REPORTED_RELATION_KINDS = frozenset({
    "available_on", "removed_from", "hosts", "removes_access_to", "tier_of", "integrates_with", "documents", "runs", "installs",
})
_RELATION_FIELDS = {"relationship_kind", "related_name", "source_excerpt", "source_locator"}
_LIST_START = re.compile(r"(?m)^[ \t]*(?:[•●▪*-][ \t]+|[1-9][0-9]?[.)、]?[ \t]+)(?=\S)")
_ACTION_RELATIONS = {"distribution": "available_on", "removal": "removes_access_to", "new_tier": "tier_of",
                     "integration": "integrates_with", "documentation": "documents", "execution": "runs"}
_CHANGE_KINDS = frozenset({"launch", "terms", "capability", "fix", "other", *_ACTION_RELATIONS})
_URL_TOKEN = re.compile(r"""https?://[^\s<>"'。，！？「」]+""", re.IGNORECASE)
# Verification/ownership claims belong to the independently evidenced resolver.
CLAIM_KINDS = frozenset({
    "announcement", "availability", "repository_created", "release_report",
    "release_signal", "source_stated_release", "first_observed_usage", "rumor", "release_context",
})
_FINDING_FIELDS = {"observed_name", "version", "variant", "novelty", "category", "assertions"}
_ASSERTION_FIELDS = {
    "claim_kind", "assertion_text", "source_excerpt", "source_locator", "access_channel", "effective",
}
_TEMPORAL_FIELDS = {
    "effective_at", "effective_date", "effective_year", "effective_month", "not_before", "not_after",
}


def release_source_items(text):
    """Split only explicit multi-item lists. Every returned item is a literal slice of the source."""
    starts = [match.start() for match in _LIST_START.finditer(text)]
    if len(starts) < 2:
        return ()
    if starts[0]:
        starts.insert(0, 0)
    return tuple(text[start:end] for start, end in zip(starts, [*starts[1:], len(text)]))


def headed_release_list(text):
    items = release_source_items(text)
    if not items or _LIST_START.match(items[0]):
        return "", ()
    return items[0].strip(), items[1:]


def release_source_item_map(passages, limit):
    items = {locator: (locator, text) for locator, text in passages.items()}
    for locator, text in passages.items():
        sections = release_source_items(text)
        if len(sections) > limit:
            continue
        for index, section in enumerate(sections):
            items[f"{locator}#{index}"] = (locator, section)
    return items


def release_source_sentences(text):
    """Return only literal text slices. Keep decimal points and version numbers intact."""
    return tuple(piece.strip() for piece in re.split(r"(?<=[。！？])|(?<=[.!?])\s+|\n+", text) if piece.strip())


def _grouped_subject_assertion(name, text, locator, limits):
    # A clustered proposal may quote only its first subject. Give the independent verifier
    # the omitted member's own sentence without copying the first member's action or metadata.
    cited = [piece for piece in release_source_sentences(text) if name in piece]
    if len(cited) != 1 or len(cited[0]) > limits.max_text_chars or cited[0] == name:
        return []
    piece = cited[0]
    return [{"source_locator": locator, "source_excerpt": piece, "assertion_text": piece,
             "claim_kind": "release_report", "access_channel": None,
             "effective": {"precision": "unknown", "value": None, "timezone": None}}]


def _source_subject(value, passage):
    label = value.get("name") if isinstance(value, dict) else value
    scope = value.get("scope") if isinstance(value, dict) else None
    if not isinstance(label, str) or not label.strip():
        return None
    labels = [label]
    if isinstance(scope, str) and scope and scope in passage and label.startswith(scope + " "):
        labels.insert(0, label[len(scope):].strip())
    for candidate in labels:
        # Only whitespace around printed punctuation may differ. Return the source's exact spelling.
        chunks = re.split(r"\s*([.·-])\s*", candidate)
        pattern = "".join(re.escape(part) if i % 2 == 0 else r"\s*" + re.escape(part) + r"\s*"
                          for i, part in enumerate(chunks))
        matches = set(re.findall(r"(?<![a-zA-Z0-9_-])" + pattern + r"(?![a-zA-Z0-9_-])", passage))
        if len(matches) == 1:
            return matches.pop()
    return None


def release_label_repairs(packet, passages, limits):
    """Identify unresolved, explicitly proposed participants; a missing finding alone triggers no request."""
    if (not isinstance(packet, dict) or not isinstance(packet.get("findings"), list)
            or len(packet["findings"]) > limits.max_findings):
        return []
    items = release_source_item_map(passages, limits.max_findings)
    repairs = []
    for number, row in enumerate(packet["findings"]):
        if not isinstance(row, dict) or not isinstance(row.get("source_item"), str) or row["source_item"] not in items:
            continue
        passage = items[row["source_item"]][1].strip()
        subjects = row.get("subjects")
        if not isinstance(subjects, list) or len(subjects) > limits.max_findings or len(passage) > limits.max_text_chars:
            continue
        participants = [("subjects", index, value) for index, value in enumerate(subjects)]
        if isinstance(row.get("change_kind"), str) and row["change_kind"] in _ACTION_RELATIONS and row.get("counterpart"):
            participants.append(("counterpart", None, row["counterpart"]))
        for field, index, value in participants:
            label = value.get("name") if isinstance(value, dict) else value
            if not isinstance(label, str) or not label.strip():
                continue
            literal = _source_subject(value, passage)
            ticket = row.get("change_kind") == "fix" and field == "subjects" and re.fullmatch(r"#\d+", label)
            if literal and not ticket:
                continue
            repairs.append({"record": number, "field": field, "index": index, "proposed": label,
                            "action": row.get("change_kind"), "passage": passage})
    return repairs[:limits.max_findings]


def apply_release_label_repairs(packet, repairs, answer):
    from copy import deepcopy

    if not isinstance(answer, dict) or not isinstance(answer.get("labels"), dict):
        return packet
    packet = deepcopy(packet)
    for index, issue in enumerate(repairs):
        label = _source_subject(answer["labels"].get(str(index)), issue["passage"])
        if not label or (issue["action"] == "fix" and re.fullmatch(r"#\d+", label)):
            continue
        record = packet["findings"][issue["record"]]
        if issue["field"] == "subjects":
            record["subjects"][issue["index"]] = label
            if issue["action"] == "fix" and re.fullmatch(r"#\d+", issue["proposed"]):
                # The contributor or relations of the cited ticket cannot establish the project's own identity.
                for field in ("issuer_evidence", "family_evidence", "lineage_evidence", "relationship_evidence"):
                    record.pop(field, None)
        else:
            record["counterpart"] = label
    return packet


def _compact_item_change(raw, item, scope, kind):
    """Bind the stated action and its named counterpart to the cited source item."""
    summary = raw["assertion_text"]
    if not isinstance(summary, str) or not summary.strip():
        return raw
    detail = {key: value for key, value in raw.items()
              if key not in {"assertion_text", "counterpart", "access_channel", "effective"}}
    detail.setdefault("novelty", "unresolved")
    detail.setdefault("category", None)
    detail.setdefault("version", None)
    detail.setdefault("variant", None)
    detail["assertions"] = [{
        "claim_kind": "announcement" if kind == "launch" else "availability", "assertion_text": summary,
        "source_excerpt": scope.strip(), "source_locator": item, "access_channel": raw.get("access_channel"),
        "effective": raw.get("effective") or {"precision": "unknown", "value": None, "timezone": None},
    }]
    counterpart = _source_subject(raw.get("counterpart"), scope)
    if counterpart and kind in _ACTION_RELATIONS:
        detail["relationship_evidence"] = [{
            "relationship_kind": _ACTION_RELATIONS[kind], "related_name": counterpart,
            "source_excerpt": scope.strip(), "source_locator": item,
        }]
    return detail


def relationship_is_source_supported(observed_name, relationship, text):
    if (not isinstance(relationship, dict) or set(relationship) != _RELATION_FIELDS
            or any(not isinstance(value, str) or not value.strip() for value in relationship.values())
            or not isinstance(observed_name, str) or not observed_name or not isinstance(text, str)
            or relationship["relationship_kind"] not in REPORTED_RELATION_KINDS):
        return False
    related, excerpt = relationship["related_name"], relationship["source_excerpt"]
    if observed_name.casefold() == related.casefold() or not all(
        re.search(r"(?<![a-zA-Z0-9_-])" + re.escape(label) + r"(?![a-zA-Z0-9_-])", excerpt)
        for label in (observed_name, related)
    ):
        return False
    return any(excerpt in section for section in release_source_items(text) or (text,))


def _item_evidence(row, items, *, default_item, whole_item_limit=0):
    if not isinstance(row, dict):
        return row
    item = row.get("source_locator", default_item)
    if not isinstance(item, str) or item not in items:
        return row
    if "#" in default_item and item == items[default_item][0]:
        item = default_item
    if "#" in default_item and "#" in item and item != default_item and items[item][0] == items[default_item][0]:
        return {**row, "source_locator": ""}
    locator, section = items[item]
    excerpt = row.get("source_excerpt")
    # The extractor may cite a whole numbered section by ID, never an unseen passage.
    if excerpt is None and "#" in item:
        excerpt = section.strip()
    if isinstance(excerpt, str) and excerpt.strip() and excerpt not in section:
        # The model can flatten a paragraph break. Recover only a unique verbatim source span.
        matched = list(re.finditer(r"\s+".join(re.escape(word) for word in excerpt.split()), section))
        excerpt = matched[0].group() if len(matched) == 1 else None
    if not isinstance(excerpt, str) or not excerpt or excerpt not in section:
        return {**row, "source_locator": ""}  # Keep an invalid citation for the ordinary validator.
    if "#" in item and len(section.strip()) <= whole_item_limit:
        # Preserve the real heading and qualifiers for short names or references later in this item.
        excerpt = section.strip()
    return {**row, "source_locator": locator, "source_excerpt": excerpt}


def expand_release_subjects(packet, passages, limits):
    """Translate item citations to ordinary individual findings within the registered budget."""
    if (not isinstance(packet, dict) or not isinstance(packet.get("findings"), list)
            or len(packet["findings"]) > limits.max_findings):
        return packet
    items = release_source_item_map(passages, limits.max_findings)
    first, additional = [], []
    for raw in packet["findings"]:
        if not isinstance(raw, dict) or "subjects" not in raw:
            first.append(raw)
            continue
        subjects, item = raw["subjects"], raw.get("source_item")
        if (not isinstance(subjects, list) or len(subjects) > limits.max_findings
                or not isinstance(item, str) or item not in items):
            continue
        scope = items[item][1]
        if "#" not in item and f"{item}#0" in items:
            continue
        row = {key: value for key, value in raw.items() if key not in {"subjects", "source_item", "observed_name"}}
        change_kind = row.get("change_kind")
        row["change_kind"] = change_kind if isinstance(change_kind, str) and change_kind in _CHANGE_KINDS else "other"
        if "assertion_text" in row and "#" in item:
            row = _compact_item_change(row, item, scope, row["change_kind"])
        if not isinstance(row.get("assertions"), list):
            continue
        for field in ("assertions", "relationship_evidence", "lineage_evidence", "reference_evidence"):
            if isinstance(row.get(field), list):
                maximum = limits.max_text_chars if field in {"assertions", "relationship_evidence"} else 0
                row[field] = [_item_evidence(value, items, default_item=item, whole_item_limit=maximum)
                              for value in row[field]]
        for field in ("family_evidence", "issuer_evidence"):
            if isinstance(row.get(field), dict):
                row[field] = _item_evidence(row[field], items, default_item=item)
        if not any(isinstance(fact, dict) and fact.get("source_locator") == items[item][0]
                   and isinstance(fact.get("source_excerpt"), str) and fact["source_excerpt"] in scope
                   for fact in row["assertions"]):
            continue
        names = [name for subject in subjects if (name := _source_subject(subject, scope))]
        if row["change_kind"] == "fix":
            names = [name for name in names if not re.fullmatch(r"#\d+", name)]
        if not subjects or subjects == [None]:
            names = [None]
        for index, name in enumerate(dict.fromkeys(names)):
            finding = {**row, "observed_name": name}
            for field in ("version", "variant"):
                if not isinstance(finding.get(field), str) or finding[field] not in scope or len(names) > 1:
                    finding[field] = None
            if len(names) > 1:
                # Co-subjects share only the cited change. Jev assesses each subject independently.
                finding["assertions"] = [
                    {**fact, "assertion_text": fact["source_excerpt"]} for fact in row["assertions"]
                    if isinstance(fact, dict) and isinstance(fact.get("source_excerpt"), str)
                    and name in fact["source_excerpt"]
                ]
                if not finding["assertions"]:
                    finding["assertions"] = _grouped_subject_assertion(name, scope, items[item][0], limits)
                for field in ("issuer_evidence", "family_evidence", "lineage_evidence", "reference_evidence"):
                    finding.pop(field, None)
            (first if index == 0 else additional).append(finding)
    # A malformed nonempty answer must remain a validation failure, not a successful empty decision.
    if packet["findings"] and not first and not additional:
        return packet
    return {**packet, "findings": [*first, *additional][:limits.max_findings]}


def _url_tokens(text, known):
    for match in _URL_TOKEN.finditer(text):
        token = match.group()
        if token in known:
            yield match.start(), token
            continue
        token = token.rstrip(".,;!。！，、")
        for opening, closing in (("(", ")"), ("[", "]")):
            while token.endswith(closing) and token.count(closing) > token.count(opening):
                token = token[:-1]
        yield match.start(), token


def _external_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return False
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower().rstrip(".")
        if url.scheme not in {"http", "https"} or "." not in host or url.username is not None or url.password is not None:
            return False
        if url.port is not None and not 1 <= url.port <= 65535:
            return False
    except ValueError:
        return False
    return not any(host == domain or host.endswith("." + domain) for domain in ("t.co", "x.com", "twitter.com", "twimg.com"))


def source_reference_links(text, entities):
    """Return only external URLs actually linked from the primary Post, in text order."""
    if not isinstance(text, str):
        return {}
    entries = entities.get("urls") if isinstance(entities, dict) else None
    expanded = {}
    for row in entries if isinstance(entries, list) else ():
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            continue
        destination = row.get("expanded_url") or row.get("unwound_url")
        if isinstance(destination, str):
            expanded.setdefault(row["url"], set()).add(destination)
    links = {}
    for _, token in _url_tokens(text, expanded):
        destinations = expanded.get(token, {token})
        if len(destinations) == 1:
            destination, = destinations
            if _external_url(destination):
                links[token] = destination
    return links


def excluded_release_promotion(post, promoted_subjects=(), *, tweet=None):
    """Apply the release feed's B.AI promotion exclusion to the primary source."""
    source = tweet or {}
    text = source.get("text", getattr(post, "text", "")) or ""
    account = re.search(r"(?<![\w@])@bai_agi\b", text, re.IGNORECASE)
    signed_campaign = account and re.search(r"(?:^|\s)#tronecostar\s*$", text, re.IGNORECASE)
    authored = (getattr(post, "author_handle", "") or "").lstrip("@").casefold() == "bai_agi"
    if authored:
        return True
    judged_promotion = any(
        isinstance(subject, dict)
        and (str(subject.get("name") or "").casefold() == "b.ai"
             or str(subject.get("handle") or "").lstrip("@").casefold() == "bai_agi"
             or str(subject.get("domain") or "").casefold() == "b.ai")
        for subject in (promoted_subjects or ())
    )
    if not (signed_campaign or judged_promotion):
        return False
    links = source_reference_links(text, source.get("entities", getattr(post, "entities", None)))
    domains = {(urlsplit(url).hostname or "").lower().rstrip(".").removeprefix("www.") for url in links.values()}
    platform_domains = {domain for domain in domains if domain == "b.ai" or domain.endswith(".b.ai")}
    if signed_campaign:
        return bool(platform_domains)
    return bool((account or platform_domains) and not (domains - platform_domains))


def source_reference_supported(name, reference, text, links):
    """Bind the verified role to one named passage and exact native URL, without reading the target."""
    if not isinstance(name, str) or not name or not isinstance(reference, dict) or not isinstance(text, str):
        return False
    role, excerpt, url = (reference.get(field) for field in ("role", "source_excerpt", "url"))
    if (not isinstance(role, str) or role not in RELEASE_REFERENCE_ROLES or not isinstance(excerpt, str)
            or not excerpt or not _external_url(url)):
        return False
    start = text.find(excerpt)
    if start == -1:
        return False
    end = start + len(excerpt)
    destinations = {links[token] for offset, token in _url_tokens(text, links)
                    if token in links and start <= offset and offset + len(token) <= end}
    if destinations != {url}:
        return False
    wording = _URL_TOKEN.sub(" ", excerpt)
    subject = re.compile(r"(?<![a-zA-Z0-9_-])" + re.escape(name) + r"(?![a-zA-Z0-9_-])")
    if not subject.search(wording) or not any(char.isalpha() for char in subject.sub("", wording)):
        return False
    # A hosted code change is distinct from its enclosing project. Reject a
    # conflicting issue number even if the model proposed that saved URL.
    target = urlsplit(url)
    if target.hostname.lower().rstrip(".") in {"github.com", "www.github.com"}:
        change = re.fullmatch(r"/[^/]+/[^/]+/(pull|issues|commit)/([^/]+)/?", target.path)
        if change:
            numbers = set(re.findall(r"#([0-9]+)\b", wording))
            return role == "change" and (change[1] == "commit" or not numbers or change[2] in numbers)
        if role == "change" and re.fullmatch(r"/[^/]+/[^/]+/?", target.path):
            return False
    if role in {"project", "change"} and target.path.lower().endswith(".pdf"):
        return False
    provider = re.search(r"/providers/([^/]+)/?$", target.path)
    if provider:
        label_words = re.findall(r"[^\W_]+", unquote(provider[1]).casefold())
        name_words = re.findall(r"[^\W_]+", name.casefold())
        return role == "access" and bool(label_words) and all(word in name_words for word in label_words)
    # The ordinary verifier checks the semantic role from this passage in its original language.
    return True


def source_reference_choices(links, limit):
    """These IDs identify URLs only within this exact classifier input."""
    return [
        {"id": f"url_{index}", "source_url": token, "url": destination}
        for index, (token, destination) in enumerate(list(links.items())[:limit])
    ]


def _references(value, name, text, links, limits):
    if not isinstance(value, list) or len(value) > limits.max_assertions:
        return []
    destinations = {row["id"]: row["url"] for row in source_reference_choices(links, limits.max_assertions)}
    supported = {}
    for row in value:
        if (not isinstance(row, dict) or set(row) != {"role", "reference_id", "source_locator", "source_excerpt"}
                or row["source_locator"] != "post" or not isinstance(row["reference_id"], str)
                or row["reference_id"] not in destinations or not isinstance(row["source_excerpt"], str)
                or len(row["source_excerpt"]) > limits.max_text_chars):
            continue
        reference = {"role": row["role"], "url": destinations[row["reference_id"]],
                     "source_locator": "post", "source_excerpt": row["source_excerpt"]}
        # The PR can be cited by number in the same source and linked on its final line.
        # Require the exact ticket, one external destination and an already attested offering.
        if (reference["role"] == "change" and len(links) == 1 and isinstance(text, str)
                and len(text) <= limits.max_text_chars and isinstance(name, str) and name in reference["source_excerpt"]
                and reference["source_excerpt"] in text and not source_reference_supported(name, reference, text, links)):
            target = urlsplit(reference["url"])
            issue = re.fullmatch(r"/[^/]+/[^/]+/(?:pull|issues)/([0-9]+)/?", target.path)
            if (target.hostname in {"github.com", "www.github.com"} and issue
                    and re.search(r"#" + issue[1] + r"(?![0-9])", reference["source_excerpt"])):
                reference["source_excerpt"] = text
        if source_reference_supported(name, reference, text, links):
            supported[_encoded(reference)] = reference
    return list(supported.values())


def omit_shared_reference_urls(findings):
    """Drop URLs assigned conflicting subjects or roles while keeping all findings."""
    attachments = {}
    for finding in findings:
        for row in finding.get("reference_evidence", ()):
            attachments.setdefault(row["url"], set()).add((finding["observed_name"].casefold(), row["role"]))
    for finding in findings:
        if "reference_evidence" in finding:
            unique = [row for row in finding["reference_evidence"] if len(attachments[row["url"]]) == 1]
            if unique:
                finding["reference_evidence"] = unique
            else:
                del finding["reference_evidence"]


def same_release_names(left, right, excerpt):
    """Recognize explicit equivalent names for one offering in its source."""
    if not left or not right or left.casefold() == right.casefold():
        return False
    variant_words = r"\b(?:base|preview|lite|pro|mini|max|nano|turbo|instruct|thinking|code|coder)\b"
    if set(re.findall(variant_words, left.casefold())) != set(re.findall(variant_words, right.casefold())):
        return False
    from core.product_aliases import (
        has_version_or_code_mismatch,
        is_bare_brand_or_company_label,
    )

    if has_version_or_code_mismatch(left, right, allow_unversioned_codename=True):
        return False
    for first, second in ((left, right), (right, left)):
        first, second = re.escape(first), re.escape(second)
        predicate = (
            rf"(?<![\w-]){first}\s*,?\s+(?:aka|a\.k\.a\.|also known as)\s+{second}(?![\w-])"
            rf"|\b(?:released|introduced|launched)\s+{first}\s+\({second}\)\s*,"
            r"\s+an?\s+[^!?\n]{0,90}?\bmodel\b"
        )
        if re.search(predicate, excerpt, re.IGNORECASE):
            if is_bare_brand_or_company_label(left) or is_bare_brand_or_company_label(right):
                return False
            return True
    return False


def explicitly_disclaims_release(finding):
    """A finding with only explicit negative assertions carries no release evidence."""
    missing_milestone = re.compile(
        r"\bno explicit (?:product )?(?:release|launch|availability)"
        r"(?: or (?:release|launch|availability)){0,2} (?:statement|announcement|claim)"
        r" (?:is|was) (?:made|given|stated)[.!]?$",
        re.IGNORECASE,
    )
    assertions = finding["assertions"]
    return bool(assertions) and all(missing_milestone.search(row["assertion_text"].strip()) for row in assertions)


def speculative_use_only(finding, passages):
    """Recognize a named offering mentioned only in a wait or usage question."""
    name = finding.get("observed_name")
    if not name:
        return False
    subject = re.compile(rf"(?<!\w){re.escape(name)}(?![\w.-])", re.IGNORECASE)
    matches = {text for text in passages.values() if subject.search(text)}
    if len(matches) != 1:
        return False
    text, = matches
    if len(subject.findall(text)) != 1 or not all(
        passages.get(row["source_locator"]) == text and subject.search(row["source_excerpt"])
        for row in finding["assertions"]
    ):
        return False

    mention = subject.pattern
    wait = rf"\bjust wait until [^.!?\n]+? (?:makes|builds) {mention}(?:[ \t][^.!?\n]+)?[.!]?$"
    usage = rf"\b(?:aren['’]t|are) you able to run (?:a quanti[sz]ed version of )?{mention}\?"
    if re.search(wait, text.strip(), re.IGNORECASE):
        return True
    question = re.search(usage, text, re.IGNORECASE)
    return question is not None and all(
        row["source_excerpt"].strip() in question.group()
        for row in finding["assertions"]
    )


# Personal inference can carry an access-channel label without reporting a release.
_PERSONAL_WEIGHT_USE = re.compile(
    r"(?:我(?:已[经經]|已)?(?:[记記]住|背下)了?[^，。！？\n]{1,140}[权權]重[，,]\s*"
    r"(?:并且|并)?正在[^，。！？\n]{0,80}推理"
    r"|I (?:have )?memorized (?:every|all(?: the)?) weights?(?: of)? [^,!?\n]{1,140}"
    r"(?:,? and (?:I am |am |I'm )?(?:actively )?running inference[^!?\n]{0,80}))"
    r"[.!。！]?",
    re.IGNORECASE,
)
_DISTRIBUTION_LANGUAGE = re.compile(
    r"[发發]布|放出|[开開]放|上[线線]|推出|[释釋]出|提供下[载載]|可下[载載]|[现現]已|"
    r"\b(?:releas(?:e|ed|es|ing)|launch(?:ed|es|ing)?|publish(?:ed|es|ing)?|"
    r"introduc(?:e|ed|es|ing)|deliver(?:ed|s|ing)?|distribut(?:e|ed|es|ing)|"
    r"rolling out|rollout|shipped|is here|is out|are out|now live|available|availability|"
    r"download(?:able|ed|s)?|open[- ]sourc(?:e|ed|ing))\b",
    re.IGNORECASE,
)


def personal_model_use_only(finding, passages):
    """Reject clear first-person inference claims while preserving separate release evidence."""
    name = (finding.get("observed_name") or "").casefold()
    assertions = finding["assertions"]
    return bool(name and assertions) and all(
        name in row["source_excerpt"].casefold()
        and _PERSONAL_WEIGHT_USE.fullmatch(row["source_excerpt"].strip())
        for row in assertions
    ) and not any(_DISTRIBUTION_LANGUAGE.search(text) for text in passages.values())


def model_guide_only(finding):
    """Check whether every selected model assertion describes its guide."""
    name = finding.get("observed_name")
    assertions = finding["assertions"]
    if not name or not assertions or finding.get("category") not in {"model-llm", "model-other"}:
        return False
    guide = re.compile(
        rf"(?:(?:the|our)\s+)?(?:official\s+)?{re.escape(name)}\s+(?:user\s+)?guide\s+"
        r"(?:is\s+(?:now\s+)?(?:live|available|out)|(?:went|goes)\s+live)[.!]?",
        re.IGNORECASE,
    )
    return all(guide.fullmatch(assertion["source_excerpt"].strip()) for assertion in assertions)


def discussion_only_reason(finding):
    """Recognize assertions that discuss a model without offering it."""
    if model_guide_only(finding):
        return "The source announces a guide about the model."
    name = finding.get("observed_name")
    excerpts = {a["source_excerpt"].strip() for a in finding["assertions"]}
    if not name or not excerpts:
        return None
    subject = re.escape(name)
    ranking = re.compile(r"(?:most[ -]used|top[ -]ranked)\s+(?:model|llm)\s*:\s*(?:[\w.-]+/)?" + subject + r"[.!]?", re.IGNORECASE)
    training = re.compile(r"\b(?:released|launched|introduced)\s+[^,;!?\n]+?,\s*"
                          r"(?:trained|fine[- ]?tuned)\s+(?:with [^,;.!?]+? )?on\s+(?P<subject>" + subject + r")[.!]?$", re.IGNORECASE)
    for excerpt in excerpts:
        if ranking.fullmatch(excerpt):
            continue
        match = training.search(excerpt)
        if not match or name.casefold() in excerpt[:match.start("subject")].casefold():
            return None
    return "The saved source identifies this offering only as a ranking entry or the training base of another release."


@dataclass(frozen=True)
class FindingLimits:
    """Explicit caller policy; fixture limits do not select production budgets."""

    max_findings: int
    max_assertions: int
    max_text_chars: int

    def __post_init__(self):
        for value in (self.max_findings, self.max_assertions, self.max_text_chars):
            if type(value) is not int or value < 1:
                raise ValueError("invalid_finding_limits")


def _shape(value, fields):
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("invalid_finding_shape")


def _text(value, maximum, *, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError("invalid_finding_text")
    return value


def _choice(value, choices, *, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or value not in choices:
        raise ValueError("unsupported_finding_value")
    return value


def _instant(value):
    _text(value, 64)
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("finding_datetime_needs_offset")
    return parsed


def _effective(value):
    _shape(value, {"precision", "value", "timezone"})
    precision = _choice(value["precision"], {"unknown", "datetime", "day", "month", "year", "range"})
    zone = _text(value["timezone"], 128, nullable=True)
    if zone is not None:
        try:
            ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("unknown_finding_timezone") from exc
    result = dict.fromkeys(_TEMPORAL_FIELDS)
    result.update(effective_precision=precision, event_timezone=zone)
    raw = value["value"]
    if precision == "unknown":
        if raw is not None:
            raise ValueError("unknown_finding_date_has_value")
    elif precision == "datetime":
        result["effective_at"] = _instant(raw).isoformat()
    elif precision == "day":
        if not isinstance(raw, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) is None:
            raise ValueError("invalid_finding_day")
        result["effective_date"] = date.fromisoformat(raw).isoformat()
    elif precision in {"month", "year"}:
        pattern = r"\d{4}-\d{2}" if precision == "month" else r"\d{4}"
        if not isinstance(raw, str) or re.fullmatch(pattern, raw) is None:
            raise ValueError("invalid_finding_period")
        year = int(raw[:4])
        month = int(raw[5:]) if precision == "month" else 1
        date(year, month, 1)
        result["effective_year"] = year
        if precision == "month":
            result["effective_month"] = month
    else:
        _shape(raw, {"not_before", "not_after"})
        if all(item is None for item in raw.values()):
            raise ValueError("empty_finding_date_range")
        bounds = {key: None if item is None else _instant(item) for key, item in raw.items()}
        if bounds["not_before"] is not None and bounds["not_after"] is not None and bounds["not_before"] > bounds["not_after"]:
            raise ValueError("reversed_finding_date_range")
        result.update({key: item.isoformat() if item is not None else None for key, item in bounds.items()})
    return result


def _source(value):
    _shape(value, {"kind", "id"})
    kind = _choice(value["kind"], {"post", "observation"})
    if kind == "post":
        _text(value["id"], 64)
    elif type(value["id"]) is not int or value["id"] <= 0:
        raise ValueError("invalid_finding_observation")
    return dict(value)


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def visible_version_text(text):
    """Remove the zero-width line break some publishers insert inside a decimal version."""
    return re.sub(r"(?<=\d\.)\u200b(?=\d)", "", text)


def finding_identity(source, *, observed_name, version, variant, assertions):
    """Identity of validated source passages, before mapping keys to URLs."""
    anchors = sorted(
        {(fact["source_locator"], fact["source_excerpt"], fact["claim_kind"]) for fact in assertions},
        key=lambda anchor: (anchor[0] or "", anchor[1], anchor[2]),
    )
    packet = {"schema": SCHEMA, "source": _source(source), "observed_name": observed_name,
              "version": version, "variant": variant, "anchors": anchors}
    return hashlib.sha256(_encoded(packet).encode()).hexdigest()


def cited_builder(offering, excerpt):
    if not offering or not isinstance(excerpt, str):
        return None
    match = re.match(r"Introducing\s+" + re.escape(offering)
                     + r"[.!]\s+Built by @([A-Za-z0-9_]{1,15})(?=[.!](?:\s|$)|,?\s+powered by\b|\n|$)",
                     excerpt, re.IGNORECASE)
    return match[1] if match else None


def cited_publisher_handle(name, excerpt, *, offering=None):
    """A handle directly paired with the cited publisher in its source passage."""
    if not isinstance(name, str) or not name or not isinstance(excerpt, str):
        return None
    matches = {handle.lower() for handle in re.findall(
        rf"(?<![\w@]){re.escape(name)}\s*\(@([A-Za-z0-9_]{{1,15}})\)", excerpt
    )}
    builder = cited_builder(offering, excerpt)
    if builder == name:
        matches.add(builder.casefold())
    return matches.pop() if len(matches) == 1 else None


def _issuer(value, *, passages, limits):
    if value is None:
        return None
    _shape(value, {"relation", "source_locator", "source_excerpt", "observed_name"})
    relation = _choice(value["relation"], {"source_author", "attributed_party"})
    locator = _text(value["source_locator"], limits.max_text_chars)
    excerpt = _text(value["source_excerpt"], limits.max_text_chars)
    name = _text(value["observed_name"], limits.max_text_chars, nullable=True)
    if locator not in passages or excerpt not in passages[locator]:
        raise ValueError("issuer_evidence_not_supplied")
    if name is not None and name not in excerpt:
        raise ValueError("issuer_name_not_supplied")
    if relation == "source_author" and locator not in {"post", "translation"}:
        raise ValueError("issuer_author_is_not_primary_source")
    if relation == "attributed_party" and name is None:
        raise ValueError("issuer_party_needs_source_name")
    return {"relation": relation, "source_locator": locator, "source_excerpt": excerpt, "observed_name": name}


def _lineage(value, *, observed_name, passages, limits):
    if not isinstance(value, list) or len(value) > limits.max_assertions:
        raise ValueError("finding_lineage_limit")
    records = []
    keys = set()
    for relation in value:
        _shape(relation, {"relationship_kind", "parent_observed_name", "source_locator", "source_excerpt"})
        kind = _choice(relation["relationship_kind"], {"new_version", "finetune", "adapter", "quantized", "merge"})
        parent = _text(relation["parent_observed_name"], limits.max_text_chars)
        locator = _text(relation["source_locator"], limits.max_text_chars)
        excerpt = _text(relation["source_excerpt"], limits.max_text_chars)
        if locator not in passages or excerpt not in passages[locator]:
            raise ValueError("lineage_evidence_not_supplied")
        if not observed_name or observed_name not in excerpt or parent not in excerpt:
            raise ValueError("lineage_names_not_supplied")
        record = {"relationship_kind": kind, "parent_observed_name": parent,
                  "source_locator": locator, "source_excerpt": excerpt}
        key = _encoded(record)
        if key in keys:
            raise ValueError("duplicate_lineage_evidence")
        keys.add(key)
        records.append(record)
    return records


def _family(value, *, observed_name, passages, limits):
    if value is None:
        return None
    _shape(value, {"name", "source_locator", "source_excerpt"})
    family_name = _text(value["name"], limits.max_text_chars)
    locator = _text(value["source_locator"], limits.max_text_chars)
    excerpt = _text(value["source_excerpt"], limits.max_text_chars)
    if (locator not in passages or excerpt not in passages[locator] or family_name not in excerpt
            or not observed_name or observed_name not in excerpt):
        raise ValueError("family_evidence_not_supplied")
    return {"name": family_name, "source_locator": locator, "source_excerpt": excerpt}


def parse_release_findings(value, *, source, passages, allowed_channels, limits, reference_links=None):
    """Return strict, JSON-compatible records for the shared evidence writer.

    ``passages`` contains only evidence actually supplied to the classifier;
    locators are keys in that map, not model-selected URLs to fetch. Expanded
    date fields are ISO strings/integers for deterministic archive serialization.
    The database writer converts them to typed values and validates live codes.
    """
    if not isinstance(limits, FindingLimits):
        raise TypeError("missing_finding_limits")
    canonical_source = _source(source)
    if not isinstance(passages, dict) or any(
        not isinstance(key, str) or not key or not isinstance(text, str)
        for key, text in passages.items()
    ):
        raise ValueError("invalid_finding_passages")
    if not isinstance(allowed_channels, (tuple, list, set, frozenset)):
        raise TypeError("invalid_channel_vocabulary")
    channels = {_text(code, 64) for code in allowed_channels}
    _shape(value, {"schema", "findings"})
    if value["schema"] != SCHEMA or not isinstance(value["findings"], list):
        raise ValueError("unknown_finding_contract")
    if len(value["findings"]) > limits.max_findings:
        raise ValueError("finding_count_limit")
    normalized = []
    keys = set()
    for finding in value["findings"]:
        if not isinstance(finding, dict):
            raise TypeError("invalid_finding_shape")
        optional = {"issuer_evidence", "lineage_evidence", "family_evidence", "reference_evidence", "relationship_evidence",
                    "change_kind"}
        _shape({key: value for key, value in finding.items() if key not in optional}, _FINDING_FIELDS)
        issuer = _issuer(finding.get("issuer_evidence"), passages=passages, limits=limits)
        names = {key: _text(finding[key], limits.max_text_chars, nullable=True)
                 for key in ("observed_name", "version", "variant")}
        lineage = _lineage(finding.get("lineage_evidence", []), observed_name=names["observed_name"],
                           passages=passages, limits=limits)
        family = _family(finding.get("family_evidence"), observed_name=names["observed_name"],
                         passages=passages, limits=limits)
        references = _references(finding.get("reference_evidence"), names["observed_name"],
                                 passages.get("post"), reference_links or {}, limits)
        novelty = _choice(finding["novelty"], NOVELTIES)
        category = _choice(finding["category"], CATEGORIES, nullable=True)
        assertions = finding["assertions"]
        if not isinstance(assertions, list) or not assertions or len(assertions) > limits.max_assertions:
            raise ValueError("finding_assertion_limit")
        facts = []
        fact_keys = set()
        cited_passages = []
        for assertion in assertions:
            _shape(assertion, _ASSERTION_FIELDS)
            locator = _text(assertion["source_locator"], limits.max_text_chars)
            excerpt = _text(assertion["source_excerpt"], limits.max_text_chars)
            if locator not in passages:
                raise ValueError("finding_passage_not_supplied")
            if excerpt not in passages[locator]:
                raise ValueError("finding_excerpt_mismatch")
            cited_passages.append(passages[locator])
            fact = {
                "claim_kind": _choice(assertion["claim_kind"], CLAIM_KINDS),
                "assertion_text": _text(assertion["assertion_text"], limits.max_text_chars),
                "source_excerpt": excerpt, "source_locator": locator,
                "access_channel": _choice(assertion["access_channel"], channels, nullable=True),
                **_effective(assertion["effective"]),
            }
            fact_key = _encoded(fact)
            if fact_key in fact_keys:
                raise ValueError("duplicate_finding_assertion")
            fact_keys.add(fact_key)
            facts.append(fact)
        for name in names.values():
            if name is not None and not any(name in passage or name in visible_version_text(passage) for passage in cited_passages):
                raise ValueError("finding_name_not_supplied")
        relations = {}
        proposed = finding.get("relationship_evidence")
        cited_locators = {fact["source_locator"] for fact in facts}
        if isinstance(proposed, list) and len(proposed) <= limits.max_assertions:
            for relation in proposed:
                if (isinstance(relation, dict) and isinstance(relation.get("source_locator"), str)
                        and relation["source_locator"] in cited_locators
                        and all(isinstance(val, str) and len(val) <= limits.max_text_chars for val in relation.values())
                        and relationship_is_source_supported(names["observed_name"], relation, passages[relation["source_locator"]])):
                    relations[_encoded(relation)] = relation
        finding_key = finding_identity(canonical_source, **names, assertions=facts)
        if finding_key in keys:
            raise ValueError("duplicate_finding_key")
        keys.add(finding_key)
        normalized.append({
            "finding_key": finding_key, **names, "novelty": novelty, "category": category,
            **({"change_kind": _choice(finding["change_kind"], _CHANGE_KINDS)} if "change_kind" in finding else {}),
            "issuer_evidence": issuer,
            "lineage_evidence": lineage, "family_evidence": family,
            **({"reference_evidence": references} if references else {}),
            **({"relationship_evidence": list(relations.values())} if relations else {}),
            "brand_id": None, "brand_candidate_id": None, "candidate_repo_id": None,
            "assertions": tuple(facts),
        })
    return tuple(normalized)


_VALIDATION_REASON_CODES = frozenset({
    "duplicate_finding_assertion",
    "duplicate_finding_key",
    "duplicate_lineage_evidence",
    "empty_finding_date_range",
    "family_evidence_not_supplied",
    "finding_assertion_limit",
    "finding_count_limit",
    "finding_datetime_needs_offset",
    "finding_excerpt_mismatch",
    "finding_passage_not_supplied",
    "finding_lineage_limit",
    "finding_name_not_supplied",
    "invalid_channel_vocabulary",
    "invalid_finding_day",
    "invalid_finding_observation",
    "invalid_finding_passages",
    "invalid_finding_period",
    "invalid_finding_shape",
    "invalid_finding_text",
    "issuer_author_is_not_primary_source",
    "issuer_evidence_not_supplied",
    "issuer_name_not_supplied",
    "issuer_party_needs_source_name",
    "lineage_evidence_not_supplied",
    "lineage_names_not_supplied",
    "missing_finding_limits",
    "reversed_finding_date_range",
    "unknown_finding_contract",
    "unknown_finding_date_has_value",
    "unknown_finding_timezone",
    "unsupported_finding_value",
})


def _validation_reason(error):
    # Only emit known codes. A library error may include provider values.
    reason = str(error)
    return reason if reason in _VALIDATION_REASON_CODES else "invalid_finding"


def _without_invalid_optional_claims(raw, *, passages, limits):
    """Validate ancillary claims separately from the release assertion."""
    if not isinstance(raw, dict):
        return raw, {}
    name = raw.get("observed_name")
    discarded = {}
    for field, validate, options in (
        ("issuer_evidence", _issuer, {}),
        ("family_evidence", _family, {"observed_name": name}),
        ("lineage_evidence", _lineage, {"observed_name": name}),
    ):
        if field not in raw:
            continue
        try:
            validate(raw[field], passages=passages, limits=limits, **options)
        except (TypeError, ValueError) as error:
            discarded[field] = _validation_reason(error)
    if discarded:
        raw = {key: value for key, value in raw.items() if key not in discarded}
    return raw, discarded


def select_supported_release_findings(value, *, source, passages, allowed_channels, limits,
                                      validation_issues=None, reference_links=None):
    """Keep independently valid release assertions and their supported details."""
    options = {
        "source": source, "passages": passages,
        "allowed_channels": allowed_channels, "limits": limits, "reference_links": reference_links,
    }
    try:
        return parse_release_findings(value, **options)
    except (TypeError, ValueError) as batch_error:
        if (not isinstance(value, dict) or set(value) != {"schema", "findings"}
                or value["schema"] != SCHEMA or not isinstance(value["findings"], list)
                or not isinstance(limits, FindingLimits) or len(value["findings"]) > limits.max_findings):
            if validation_issues is not None:
                validation_issues.append({"rejected": _validation_reason(batch_error)})
            raise

        accepted = {}
        conflicts = set()
        for index, raw in enumerate(value["findings"]):
            raw, discarded = _without_invalid_optional_claims(raw, passages=passages, limits=limits)
            try:
                finding, = parse_release_findings({"schema": SCHEMA, "findings": [raw]}, **options)
            except (TypeError, ValueError) as error:
                if validation_issues is not None:
                    validation_issues.append({"index": index, "rejected": _validation_reason(error)})
                continue

            if discarded and validation_issues is not None:
                validation_issues.append({"index": index, "discarded_optional": discarded})
            key = finding["finding_key"]
            if key in conflicts:
                continue
            prior = accepted.get(key)
            if prior is None:
                accepted[key] = finding, discarded
                continue

            prior_finding, prior_discards = prior
            differences = {field for field in finding.keys() | prior_finding.keys()
                           if finding.get(field) != prior_finding.get(field)}
            if differences and differences <= {"reference_evidence", "relationship_evidence"}:
                for field in differences:
                    shared = [row for row in prior_finding.get(field, ()) if row in finding.get(field, ())]
                    if shared:
                        prior_finding[field] = shared
                    else:
                        prior_finding.pop(field, None)
                continue
            if differences <= discarded.keys():
                continue  # The other row supplies independently validated details.
            if differences <= prior_discards.keys():
                accepted[key] = finding, discarded
                continue

            del accepted[key]
            conflicts.add(key)
            if validation_issues is not None:
                validation_issues.append({"index": index, "rejected": "conflicting_finding_key"})
        if not accepted:
            raise
        return tuple(finding for finding, _ in accepted.values())

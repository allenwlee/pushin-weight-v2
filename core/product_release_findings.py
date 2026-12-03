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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.official_company_offerings import TYPES

SCHEMA = "pulse-release-findings-v1"
CATEGORIES = frozenset(TYPES)
MODEL_CATEGORIES = ("model-llm", "model-other")
NOVELTIES = frozenset({"new_release", "availability_update", "historical_release", "unresolved"})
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


def same_release_names(left, right, excerpt):
    """Recognize explicit equivalent names for one offering in its source."""
    if not left or not right or left.casefold() == right.casefold():
        return False
    variant_words = r"\b(?:base|preview|lite|pro|mini|max|nano|turbo|instruct|thinking)\b"
    if set(re.findall(variant_words, left.casefold())) != set(re.findall(variant_words, right.casefold())):
        return False
    for first, second in ((left, right), (right, left)):
        first, second = re.escape(first), re.escape(second)
        predicate = (
            rf"(?<![\w-]){first}\s*,?\s+(?:aka|a\.k\.a\.|also known as)\s+{second}(?![\w-])"
            rf"|\b(?:released|introduced|launched)\s+{first}\s+\({second}\)\s*,"
            r"\s+an?\s+[^!?\n]{0,90}?\bmodel\b"
        )
        if re.search(predicate, excerpt, re.IGNORECASE):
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


def parse_release_findings(value, *, source, passages, allowed_channels, limits):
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
        _shape({key: value for key, value in finding.items() if key not in {"issuer_evidence", "lineage_evidence", "family_evidence"}}, _FINDING_FIELDS)
        issuer = _issuer(finding.get("issuer_evidence"), passages=passages, limits=limits)
        names = {key: _text(finding[key], limits.max_text_chars, nullable=True)
                 for key in ("observed_name", "version", "variant")}
        lineage = _lineage(finding.get("lineage_evidence", []), observed_name=names["observed_name"],
                           passages=passages, limits=limits)
        family = _family(finding.get("family_evidence"), observed_name=names["observed_name"],
                         passages=passages, limits=limits)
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
        finding_key = finding_identity(canonical_source, **names, assertions=facts)
        if finding_key in keys:
            raise ValueError("duplicate_finding_key")
        keys.add(finding_key)
        normalized.append({
            "finding_key": finding_key, **names, "novelty": novelty, "category": category,
            "issuer_evidence": issuer,
            "lineage_evidence": lineage, "family_evidence": family,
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


def select_supported_release_findings(value, *, source, passages, allowed_channels, limits, validation_issues=None):
    """Keep independently valid release assertions and their supported details."""
    options = {
        "source": source, "passages": passages,
        "allowed_channels": allowed_channels, "limits": limits,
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
            differences = {field for field in finding if finding[field] != prior_finding[field]}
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

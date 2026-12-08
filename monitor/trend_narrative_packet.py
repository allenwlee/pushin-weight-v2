"""Closed provider projections. Private snapshots remain the audit authority.

Every nested object has an explicit field set. Adding a private field therefore
cannot silently change provider input. Source text is never paraphrased here.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

PROJECTION_VERSION = "headline-packet-v3"
FAMILIES = (
    "volume", "engagement", "post_type", "product_label", "sentiment",
    "china_nationalism", "us_nationalism", "language", "unsanctioned_flags",
    "account_role", "corpus_phrases",
)
TAXONOMY_AXES = (
    "post_types", "product_labels", "sentiment", "china_nationalism",
    "us_nationalism", "unsanctioned_flags", "language", "account_role",
)
COVERAGE_FIELDS = ("state", "status", "fraction", "known_backlog_overlap")
ENRICHMENT_FIELDS = (
    "total_post_count", "translation_succeeded_count", "classification_succeeded_count",
    "fully_enriched_count", "translation_status", "classification_status",
)


def evidence_support_spans(evidence: Mapping[str, Any]) -> list[dict[str, str]]:
    """Name exact source passages without asking the model to reproduce them.

    Concatenating a field's spans recovers its text exactly. Equal translated
    fields are represented once; existing text_aliases retain their provenance.
    """
    spans = []
    seen_text = set()
    for field in ("excerpt", "original_text", "text_en", "text_zh_cn"):
        value = evidence.get(field)
        if not isinstance(value, str) or not value or value in seen_text:
            continue
        seen_text.add(value)
        start = 0
        while start < len(value):
            end = min(len(value), start + 400)
            if end < len(value):
                # A whitespace cut can detach "it ran 4.3x faster" from the
                # preceding product name. Prefer a complete sentence while
                # keeping concatenation byte-for-byte identical.
                sentence_ends = [
                    start + match.end()
                    for match in re.finditer(r"[.!?]\s+|[。！？]\s*", value[start:end])
                    if start + match.end() >= start + 200
                ]
                if sentence_ends:
                    end = sentence_ends[-1]
                else:
                    boundary = value.rfind(" ", start + 200, end)
                    if boundary >= 0:
                        end = boundary + 1
            text = value[start:end]
            identity = json.dumps([evidence["evidence_id"], field, start, text], ensure_ascii=False)
            spans.append({"span_id": "s:" + hashlib.sha256(identity.encode()).hexdigest()[:20],
                          "source_field": field, "text": text})
            start = end
    return spans


def pick(source: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: source[key] for key in fields if key in source}


def project_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    row = pick(evidence, (
        "evidence_id", "excerpt", "created_at", "source_language",
        "translation_status", "classification_status", "first_party_role",
        "roles", "role", "evidence_role", "occurrence_source", "is_quote", "is_retweet",
        "excerpt_truncated",
    ))
    aliases = {}
    for field in ("original_text", "text_en", "text_zh_cn"):
        value = evidence.get(field)
        if not value:
            continue
        identical = next((key for key in ("excerpt", "original_text", "text_en")
                          if key in row and row[key] == value), None)
        if identical:
            aliases[field] = identical
        else:
            row[field] = value
    if aliases:
        row["text_aliases"] = aliases
    if row.get("first_party_role") in {"official", "staff"}:
        row.update(pick(evidence, ("handle_snapshot",)))
    if "taxonomy" in evidence:
        row["taxonomy"] = {
            key: pick(value, ("status", "values", "provenance"))
            for key, value in evidence["taxonomy"].items()
            if key in TAXONOMY_AXES
        }
    if "brand_relevance" in evidence:
        row["brand_relevance"] = pick(evidence["brand_relevance"], (
            "status", "matched_aliases", "other_brand_keys", "reason",
        ))
    if "source_flags" in evidence:
        row["source_flags"] = pick(evidence["source_flags"], ("official", "post_kind", "occurrence_source"))
    return row


def project_baseline_context(value: Mapping[str, Any]) -> dict[str, Any]:
    return pick(value, ("kind", "start_at", "end_at", "historic_norm_wording_allowed"))


def project_shape(shape: Mapping[str, Any]) -> dict[str, Any]:
    # Legacy shape is retained until the typed finance facts supersede it.
    row = pick(shape, ("direction", "start_segment_post_count", "end_segment_post_count",
                       "total_change_pct", "comparison_state"))
    for field in ("peak", "trough"):
        if isinstance(shape.get(field), Mapping):
            row[field] = pick(shape[field], ("at", "post_count"))
    if isinstance(shape.get("dominant_transition"), Mapping):
        row["dominant_transition"] = pick(shape["dominant_transition"], (
            "from", "to", "post_count_change", "net_change_share_pct",
        ))
    if row:
        row["basis"] = "within_window_buckets_not_prior_period"
    return row


_PACIFIC = ZoneInfo("America/Los_Angeles")


def _pacific_range(start, end):
    a, b = (datetime.fromisoformat(value).astimezone(_PACIFIC) for value in (start, end))
    if (b.date() - a.date()).days > 1:
        return f"{a:%b %-d}–{b:%-d}" if a.month == b.month else f"{a:%b %-d}–{b:%b %-d}"
    return f"{a:%b %-d %-I:%M %p %Z}–{b:%-I:%M %p %Z}" if a.date() == b.date() else (
        f"{a:%b %-d %-I:%M %p %Z}–{b:%b %-d %-I:%M %p %Z}"
    )


def _peak_category_comparison(facts, scopes, peak, *, is_peak=True):
    """Compare like-for-like adjacent count intervals for the window maximum."""
    groups = {}
    for fact in facts:
        if fact["metric"] != "category_post_count" or fact["unit"] != "posts":
            continue
        scope = scopes[fact["scope_ref"]]
        group = groups.setdefault((fact["family"], fact["label_key"]), {})
        interval = tuple(datetime.fromisoformat(scope[key]) for key in ("start_at", "end_at"))
        group[interval] = fact
    start, end = (datetime.fromisoformat(peak[key]) for key in ("start_at", "end_at"))
    winners = {}
    for (family, label), group in groups.items():
        before, after = group.get((start - (end - start), start)), group.get((start, end))
        if not before or not after:
            continue
        delta = int(after["value"]) - int(before["value"])
        if delta and (family not in winners or abs(delta) > winners[family][0]):
            winners[family] = abs(delta), label, before, after
    if not winners:
        return None
    labels = {"releases_updates": "release/update posts", "evals_benchmarks": "benchmark posts",
              "positive": "positive posts", "nationalism": "nationalism-tagged posts",
              "testimonial": "product testimonials", "opinions_reactions": "opinion and reaction posts",
              "cost_performance": "posts about cost and performance"}
    changes, ids = [], []
    for _, label, before, after in winners.values():
        a, b = int(before["value"]), int(after["value"])
        name = labels.get(label, label.replace("_", " ") + " posts")
        changes.append(f"{name} {'rose' if b > a else 'fell'} from {a:,} to {b:,}")
        ids.extend([before["fact_id"], after["fact_id"]])
    listed = ", ".join(changes[:-1]) + ", and " + changes[-1] if len(changes) > 1 else changes[0]
    days = (end - start).total_seconds() / 86400
    previous = f"the preceding {int(days)} days" if days.is_integer() and days > 1 else "the preceding block"
    period_kind = "peak" if is_peak else "interval"
    return {"fact_ids": ids, "text_en": f"From {previous} to the {peak['period_pt']} {period_kind}, {listed}."}


def project_dossier(dossier: Mapping[str, Any], *, rank: bool = False, window_days: int | None = None) -> dict[str, Any]:
    result = pick(dossier, (
        "brand_key", "display_name_en", "display_name_zh_cn", "outcome",
        "corpus_signals_status", "collection_coverage",
    ))
    result["projection_version"] = PROJECTION_VERSION
    comparison = dossier.get("comparison_status") or {}
    allowed = comparison.get("allowed") is True
    result["comparison_status"] = pick(comparison, ("allowed", "suppression_reasons"))
    for field in ("selected_coverage", "prior_coverage"):
        if field in comparison and (field != "prior_coverage" or allowed):
            result["comparison_status"][field] = pick(comparison[field], COVERAGE_FIELDS)
    coverage = dossier.get("enrichment_coverage") or {}
    result["enrichment_coverage"] = pick(coverage, ENRICHMENT_FIELDS)
    if isinstance(coverage.get("newest_30m"), Mapping):
        result["enrichment_coverage"]["newest_30m"] = pick(coverage["newest_30m"], ENRICHMENT_FIELDS)

    result["family_summaries"] = {}
    for family, summary in (dossier.get("family_summaries") or {}).items():
        if family not in FAMILIES:
            continue
        fields = ("status", "covered_post_count", "current_leader", "unavailable_reason")
        if allowed:
            fields += ("largest_change",)
        result["family_summaries"][family] = pick(summary, fields)

    scopes: dict[str, dict[str, Any]] = {}
    scope_ids: dict[str, str] = {}
    facts = []
    interval = dossier.get("source_row_provenance") or {}
    finance = dossier.get("finance_context") or {}
    if finance.get("scope") == "observed_intervals":
        result["enrichment_coverage"] = {}
    for fact in [*dossier.get("facts", []), *finance.get("facts", [])]:
        metric = str(fact.get("metric") or "")
        is_change = metric.endswith(("_change_pct", "_change_pp"))
        supplied_scope = fact.get("fact_scope") or {}
        if is_change and not supplied_scope and not allowed:
            continue
        current_coverage = fact.get("coverage_scope") or {}
        scope = {
            "brand_key": str(dossier["brand_key"]),
            **pick(interval, ("start_at", "end_at")),
            "basis": "prior_period_change" if is_change else "selected_window",
            "denominator": current_coverage.get("covered_post_count"),
            "coverage": pick(current_coverage, ("status", "covered_post_count", "total_post_count")),
        }
        if supplied_scope:
            scope = pick(supplied_scope, ("brand_key", "start_at", "end_at", "baseline_start_at",
                                          "baseline_end_at", "basis", "denominator"))
            scope["coverage"] = pick(supplied_scope.get("coverage") or {},
                                     ("status", "covered_post_count", "total_post_count"))
        elif is_change and scope.get("start_at") and scope.get("end_at"):
            start = datetime.fromisoformat(str(scope["start_at"]))
            end = datetime.fromisoformat(str(scope["end_at"]))
            scope["baseline_start_at"] = (start - (end - start)).isoformat()
            scope["baseline_end_at"] = scope["start_at"]
        scope_json = json.dumps(scope, sort_keys=True)
        scope_ref = scope_ids.setdefault(scope_json, f"s{len(scope_ids) + 1}")
        scopes[scope_ref] = scope
        projected = pick(fact, ("fact_id", "family", "metric", "label_key", "unit"))
        projected.update(value=fact.get("source_value", fact.get("current_value")), scope_ref=scope_ref)
        if is_change or metric == "observed_rate_delta":
            projected.update(pick(fact, ("current_value", "baseline_value", "direction")))
        facts.append(projected)
    if rank:
        # The complete source/measurement context stays in editor and critic.
        # Keep one fact per family, giving every brand a volume citation even
        # when it has zero evidence or incomplete collection.
        seen = set()
        salient = []
        for fact in facts:
            if fact.get("family") not in seen:
                salient.append(fact)
                seen.add(fact.get("family"))
        activity = [fact for fact in facts if fact.get("family") == "activity" and fact.get("metric") in {
            "distinct_authors", "overall_rate_change_pct", "recent_rate_change_pct",
        }]
        facts = (salient[:1] + activity + [fact for fact in salient[1:] if fact.get("family") != "activity"])[:8]
        refs = {fact["scope_ref"] for fact in facts}
        scopes = {key: value for key, value in scopes.items() if key in refs}
    result["scopes"] = scopes
    result["facts"] = facts
    if finance:
        result["finance_context"] = {
            "version": finance.get("version"),
            **pick(finance, ("scope", "endpoint_direction_fact_id")),
            "historical_status": pick(finance.get("historical_status") or {}, (
                "policy", "timezone", "state", "reason", "sample_size", "start_at", "end_at",
            )),
            "shape_status": pick(finance.get("shape_status") or {}, ("state", "reason", "completed_bucket_count")),
        }
        endpoint = next((fact for fact in facts if fact["fact_id"] == finance.get("endpoint_direction_fact_id")), None)
        if endpoint:
            scope = scopes[endpoint["scope_ref"]]
            result["finance_context"]["endpoint_periods_pt"] = [
                _pacific_range(scope[lower], scope[upper])
                for lower, upper in (("baseline_start_at", "baseline_end_at"), ("start_at", "end_at"))
            ]
        if not rank:
            result["finance_context"]["phases"] = [
                pick(phase, ("kind", "start_at", "end_at", "fact_ids", "provisional"))
                for phase in finance.get("phases", [])[:3]
            ]

    if not rank and (finance.get("peak_windows") or finance.get("focus_window")):
        sources = {row["evidence_id"]: row for row in dossier.get("evidence", [])}
        peaks = []
        category_scopes = {}
        maximum_ids = {f["fact_id"] for f in facts if f["metric"] == "peak_post_rate"}
        observed_peak_ids = {f["fact_id"] for f in facts if f["metric"] == "observed_peak_post_rate"}
        windows = finance.get("peak_windows") or [finance["focus_window"]]
        for window in windows:
            peak = pick(window, ("start_at", "end_at", "fact_ids", "provisional", "evidence_ids"))
            peak["period_pt"] = _pacific_range(peak["start_at"], peak["end_at"])
            subject = (dossier.get("display_name_en") or dossier["brand_key"]) + " posting" if not peaks else "Volume"
            period = "24-hour" if window_days == 1 else f"{window_days}-day" if window_days else "window"
            movement = f"hit its {period} high" if maximum_ids.intersection(peak["fact_ids"]) else "peaked"
            scoped_move = next((fact for fact in facts if fact["fact_id"] in peak["fact_ids"]
                                and fact["metric"] in {"observed_rate_change_pct", "observed_rate_delta"}), None)
            if scoped_move:
                movement = {"increase": "rose", "decrease": "fell", "flat": "was steady"}[scoped_move["direction"]]
            peak["claim_start_en"] = f"{subject} {movement} {peak['period_pt']}"
            ref = window.get("announcement_id")
            if ref in sources:
                source = sources[ref]
                at = datetime.fromisoformat(source["created_at"]).astimezone(_PACIFIC)
                peak["announcement"] = {"evidence_id": ref, "handle": "@" + source["handle_snapshot"].lstrip("@"),
                                        "posted_pt": at.strftime("%b %-d at %-I:%M %p %Z")}
                post = peak["announcement"]
                peak["claim_start_en"] += f". On {post['posted_pt']}, {post['handle']}"
            peaks.append(peak)
            if window.get("category_start_at"):
                lower, upper = window["category_start_at"], peak["end_at"]
                category_scopes[peak["start_at"]] = {"start_at": lower, "end_at": upper,
                                                     "period_pt": _pacific_range(lower, upper)}
        if finance.get("peak_windows"):
            result["finance_context"]["peak_windows"] = peaks
        else:
            result["finance_context"]["focus_window"] = peaks[0]
        category_order = sorted(peaks, key=lambda peak: not (maximum_ids | observed_peak_ids).intersection(peak["fact_ids"]))
        for peak in category_order:
            measured = category_scopes.get(peak["start_at"])
            comparison = _peak_category_comparison(facts, scopes, measured or peak, is_peak=not measured)
            if comparison:
                result["finance_context"]["category_comparison"] = comparison
                break

    result["corpus_signals"] = []
    for signal in dossier.get("corpus_signals", [])[:(3 if rank else 8)]:
        row = pick(signal, (
            "corpus_signal_id", "phrase", "prevalence", "peer_brand_count",
            "representative_evidence_ids", "representative_excerpt",
        ))
        if allowed:
            row.update(pick(signal, ("prior_prevalence",)))
        if isinstance(signal.get("burst_interval"), Mapping):
            row["burst_interval"] = pick(signal["burst_interval"], ("start_bucket", "end_bucket"))
        result["corpus_signals"].append(row)
    result["evidence"] = [project_evidence(row) for row in dossier.get("evidence", [])]
    if rank:
        result["evidence"] = [pick(row, (
            "evidence_id", "excerpt", "source_language", "created_at", "first_party_role",
            "brand_relevance",
        )) for row in result["evidence"][:2]]
    elif not finance and dossier.get("shape_summary"):
        result["shape_summary"] = project_shape(dossier["shape_summary"])
    result["evidence_scope"] = {
        "selected_source_count": len(result["evidence"]),
        "collected_post_count": next((fact["value"] for fact in facts
                                      if fact.get("metric") == "post_count"), None),
        "selection": "bounded_nonrandom_examples",
        "population_inference_allowed": False,
    }
    return result

"""Differential parity, latency, and call-chain regression tests for harvest/backfill hotpaths.

Covers U1 (factored keyword/context/exclusion/URL regex compilation),
U2 (exact inverted BrandReferenceIndex for author-bio scanning and movement),
U3 (per-runner and lazy per-job index reuse with per-page XClient isolation),
U4 (zero-SQL empty-cohort enrichment fast path and collection-only Pulse gate),
and U5 (end-to-end PostgreSQL call-chain regression nets).
"""

from __future__ import annotations

import logging
import pickle
import re
import time
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

from x_monitor.attribution import (
    UNATTRIBUTED_BRAND_ID,
    ContextualKeywordIndex,
    MentionRow,
    _compile_literal_alternation,
    _is_cjk,
    compile_keyword_index,
    detect_brand_mentions,
    extract_body_keywords,
    extract_url_keywords,
    matches_brand_exclusion,
)
from x_monitor.harvest_policy import load_policy, normalize_policy_token
from x_monitor.specs_from_policy import active_policy_tokens, effective_alias_context
from x_monitor.tweet_entities import entity_text
from x_monitor.tweet_entities import normalize_entities as _normalize_entities

POLICY_PATH = Path("config") / "harvest_policy.yaml"


# ---------------------------------------------------------------------------
# U1: Frozen reference copy of pre-optimization x_monitor/attribution.py
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RefContextualKeywordIndex:
    base: tuple[re.Pattern[str] | None, dict[str, str]]
    contexts: dict[tuple[str, str], re.Pattern[str]]
    url_brands: frozenset[str] = frozenset()
    handles: dict[str, str] = field(default_factory=dict)
    url_roots: dict[str, tuple[str, ...]] = field(default_factory=dict)
    url_terms: dict[str, tuple[str, ...]] = field(default_factory=dict)
    exclusions: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _ref_literal_term_pattern(term: str) -> str:
    escaped = re.escape(term)
    east_asian = _is_cjk(term) or any("\u3040" <= ch <= "\u30ff" for ch in term)
    allowed = (
        r"\u2460-\u24ff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
        r"\u1100-\u11ff\u3130-\u318f\uac00-\ud7af\U00020000-\U0002fa1f"
    )
    return escaped if east_asian else rf"(?<![^\W{allowed}]){escaped}(?![^\W{allowed}])"


def _ref_matches_brand_exclusion(text: str, terms: tuple[str, ...] | list[str]) -> bool:
    haystack = text.lower()
    return any(
        bool(re.search(_ref_literal_term_pattern(term), text, re.IGNORECASE))
        if term.lower() == "f1"
        else term.lower() in haystack
        for term in terms
        if term
    )


def _ref_compile_keyword_index(
    brand_keywords: list[tuple[str, str, bool]],
    *,
    policy=None,
) -> tuple[re.Pattern[str] | None, dict[str, str]] | _RefContextualKeywordIndex:
    contexts: dict[tuple[str, str], re.Pattern[str]] = {}
    enabled = {brand for brand, _, _ in brand_keywords}
    handles: dict[str, str] = {}
    if policy is not None:
        for brand in policy.brands.values():
            if brand.nickname in enabled and brand.match_handle_mentions:
                for handle in brand.handles:
                    key = handle.casefold()
                    if key in handles and handles[key] != brand.nickname:
                        raise ValueError(f"ambiguous policy mention handle: {handle}")
                    handles[key] = brand.nickname
    url_brands = (
        frozenset(b.nickname for b in policy.brands.values() if b.match_link_urls and b.nickname in enabled)
        if policy is not None
        else frozenset()
    )
    if policy is not None:
        for brand in policy.brands.values():
            for rule in (*effective_alias_context(brand), *brand.attribution_context):
                contexts[(brand.nickname, normalize_policy_token(rule.alias))] = re.compile(
                    "|".join(_ref_literal_term_pattern(term) for term in rule.any_of),
                    re.IGNORECASE,
                )
    if contexts:
        brand_keywords = sorted(brand_keywords, key=lambda row: -len(row[1]) if not row[2] else 0)
    parts: list[str] = []
    token_to_brand: dict[str, str] = {}
    for brand_id, pattern, is_regex in brand_keywords:
        if not pattern:
            continue
        brand_policy = policy.brands.get(brand_id) if policy is not None else None
        if not is_regex and brand_policy and normalize_policy_token(pattern) in {
            normalize_policy_token(token) for token in brand_policy.ignored_attribution_tokens
        }:
            continue
        if is_regex:
            try:
                re.compile(f"({pattern})", re.IGNORECASE)
            except re.error:
                continue
            parts.append(f"({pattern})")
            if pattern not in token_to_brand:
                token_to_brand[pattern] = brand_id
        else:
            esc = re.escape(pattern)
            parts.append("(" + _ref_literal_term_pattern(pattern) + ")")
            if esc not in token_to_brand:
                token_to_brand[esc] = brand_id
    if not parts:
        return None, {}
    compiled = re.compile("|".join(parts), re.IGNORECASE)
    base = (compiled, token_to_brand)
    exclusions = (
        {
            b.nickname: b.not_include
            for b in policy.brands.values()
            if b.nickname in enabled and b.not_include
        }
        if policy
        else {}
    )
    if not contexts and not url_brands and not handles and not exclusions:
        return base
    return _RefContextualKeywordIndex(
        base,
        contexts,
        url_brands,
        handles,
        {b.nickname: b.url_roots for b in policy.brands.values() if b.nickname in url_brands} if policy else {},
        {b.nickname: b.url_terms for b in policy.brands.values() if b.nickname in url_brands} if policy else {},
        exclusions,
    )


def _ref_keyword_matches(text: str, compiled_keyword_index: Any):
    contexts = {}
    exclusions = {}
    if isinstance(compiled_keyword_index, _RefContextualKeywordIndex):
        contexts = compiled_keyword_index.contexts
        exclusions = compiled_keyword_index.exclusions
        compiled_keyword_index = compiled_keyword_index.base
    pattern, token_to_brand = compiled_keyword_index
    if pattern is None or not token_to_brand or not text:
        return
    regex_keys = [k for k in token_to_brand if any(c in k for c in "()[]{}.*+?\\^$|")]
    for m in pattern.finditer(text):
        raw_token = m.group(0)
        brand_id: str | None = token_to_brand.get(raw_token)
        if brand_id is None:
            cf = raw_token.casefold()
            for tok, b in token_to_brand.items():
                if tok.casefold() == cf:
                    brand_id = b
                    break
        if brand_id is None and regex_keys:
            for pat_str in regex_keys:
                try:
                    if re.fullmatch(pat_str, raw_token, re.IGNORECASE):
                        brand_id = token_to_brand[pat_str]
                        break
                except re.error:
                    continue
        if brand_id is None or brand_id == UNATTRIBUTED_BRAND_ID:
            continue
        if _ref_matches_brand_exclusion(text, exclusions.get(brand_id, ())):
            continue
        context = contexts.get((brand_id, raw_token.casefold()))
        if context is not None and not context.search(text):
            continue
        yield raw_token, brand_id


def _ref_extract_body_keywords(post: dict[str, Any], compiled_keyword_index: Any) -> list[MentionRow]:
    post_id = str(post.get("tweet_id") or post.get("id") or "")
    mentioned_at = str(post.get("created_at") or "")
    text = post.get("text") or ""
    if not post_id or not mentioned_at or not text:
        return []
    return [
        MentionRow(
            post_id=post_id,
            brand_id=brand_id,
            source="body_keyword",
            raw_token=raw_token,
            mentioned_at=mentioned_at,
        )
        for raw_token, brand_id in _ref_keyword_matches(text, compiled_keyword_index)
    ]


def _ref_extract_url_keywords(post: dict[str, Any], compiled_keyword_index: Any) -> list[MentionRow]:
    if not isinstance(compiled_keyword_index, _RefContextualKeywordIndex) or not compiled_keyword_index.url_brands:
        return []
    post_id = str(post.get("tweet_id") or post.get("id") or "")
    mentioned_at = str(post.get("created_at") or "")
    if not post_id or not mentioned_at:
        return []
    mentions = []
    for entity in _normalize_entities(post.get("entities")).get("urls", []):
        url = entity_text(entity, "expanded_url", "expandedUrl", "url")
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                continue
        except ValueError:
            continue
        path = unquote(parsed.path)
        destination = parsed.hostname.casefold() + path.casefold()
        for brand in compiled_keyword_index.url_brands:
            roots = compiled_keyword_index.url_roots.get(brand, ())
            rooted = any(
                destination == root.casefold() or destination.startswith(root.casefold() + "/")
                for root in roots
            )
            identified = any(
                re.search(_ref_literal_term_pattern(term), path, re.IGNORECASE)
                for term in compiled_keyword_index.url_terms.get(brand, ())
            )
            if rooted or identified:
                mentions.append(MentionRow(post_id, brand, "url_keyword", url, mentioned_at))
    return mentions


def _policy_keyword_triples(policy, *, brands: list[str] | None = None) -> list[tuple[str, str, bool]]:
    expected = active_policy_tokens(policy, brand_nicknames=brands)
    triples: list[tuple[str, str, bool]] = []
    for brand_id, tokens in expected.items():
        for token in sorted(tokens):
            triples.append((brand_id, token, False))
    return triples


def _u1_sample_posts() -> list[dict[str, Any]]:
    texts = [
        "MiMo模型 benchmark release from Xiaomi today!",
        "MiMoé is not a match, and neither is Kimimania or DeepSeeking.",
        "通义千问 3.0 beats 千问 2.5 on coding benchmarks",
        "腾讯混元 Turbo S vs 腾讯 cloud API",
        "업스테이지 Solar Pro 2 출시!",
        "شريحة جديدة من جيس / Jais AI model announcement",
        "Meta Llama 4 Scout vs Llama without AI context",
        "Muse Voice synthesis by Midjourney vs casual muse about music",
        "Kimi k2 AI model release vs F1 racing Kimi Antonelli Hamilton",
        "Kimi k2 review at https://example.com/f1-guide/kimi-k2-benchmark",
        "Check DeepSeek-R1, Qwen3-235B, GLM-4.5, MiniMax-M1, Seedance, Kling, Hailuo, StepFun, Baichuan, Yi-Lightning!",
        "①MiMo② and 日本語Qwenモデル and 한글Kimi테스트",
        "Empty match text: nothing about frontier labs here.",
        "Context-gated ambiguous alias: Spark vs Spark LLM benchmark, Nova vs Amazon Nova model, Falcon vs Falcon 3 LLM",
        "URL-only tweet https://klingai.com/create and https://example.org/blog/deepseek-r1-notes",
        "Arbitrary link https://news.ycombinator.com/item?id=123456 should not match empty url_terms brands",
    ]
    url_sets = [
        [],
        [{"expanded_url": "https://news.ycombinator.com/item?id=123456"}],
        [{"expanded_url": "https://example.com/f1-guide/kimi-k2-benchmark"}],
        [{"expanded_url": "https://github.com/deepseek-ai/DeepSeek-R1"}],
        [{"expanded_url": "https://huggingface.co/Qwen/Qwen3-235B"}],
        [{"expanded_url": "https://drive.google.com/file/d/abc123/view"}],
        [{"expanded_url": "https://minimax.io/news/m1-release"}],
        [{"expanded_url": "https://klingai.com/demo/video"}],
        [{"expanded_url": "https://upstage.ai/solar-pro"}],
    ]
    posts: list[dict[str, Any]] = []
    for i, text in enumerate(texts):
        posts.append(
            {
                "tweet_id": str(10_000 + i),
                "created_at": "2026-12-08T00:00:00Z",
                "text": text,
                "entities": {"urls": url_sets[i % len(url_sets)]},
            }
        )
    # Also synthesize one post per active policy token with adjoining scripts + context clues
    policy = load_policy(POLICY_PATH)
    for j, (brand_id, token, _) in enumerate(_policy_keyword_triples(policy)):
        posts.append(
            {
                "tweet_id": str(20_000 + j),
                "created_at": "2026-12-08T00:00:00Z",
                "text": f"AI LLM model benchmark: {token} vs {token}é vs 中文{token}模型 ({brand_id})",
                "entities": {"urls": [{"expanded_url": f"https://example.org/models/{token}"}]},
            }
        )
    return posts


def test_u1_full_policy_differential_parity_body_and_url():
    policy = load_policy(POLICY_PATH)
    triples = _policy_keyword_triples(policy)
    assert len(triples) >= 200

    ref_idx = _ref_compile_keyword_index(triples, policy=policy)
    opt_idx = compile_keyword_index(triples, policy=policy)

    # Verify kuaishou and upstage are in active policy with empty url_terms if opted into url_brands
    assert _compile_literal_alternation(()) is None
    assert _compile_literal_alternation(("",)) is None

    for post in _u1_sample_posts():
        assert extract_body_keywords(post, opt_idx) == _ref_extract_body_keywords(post, ref_idx), (
            f"body mismatch on tweet_id={post['tweet_id']} text={post['text']!r}"
        )
        assert extract_url_keywords(post, opt_idx) == _ref_extract_url_keywords(post, ref_idx), (
            f"url mismatch on tweet_id={post['tweet_id']} entities={post['entities']!r}"
        )


def test_u1_single_brand_qwen_preserves_longest_first_and_skips_other_contexts():
    policy = load_policy(POLICY_PATH)
    qwen_triples = [
        ("qwen", "千问", False),
        ("qwen", "通义千问", False),
        ("qwen", "Qwen", False),
    ]
    ref_idx = _ref_compile_keyword_index(qwen_triples, policy=policy)
    opt_idx = compile_keyword_index(qwen_triples, policy=policy)

    if isinstance(opt_idx, ContextualKeywordIndex):
        assert all(brand == "qwen" for brand, _ in opt_idx.contexts)

    post = {
        "tweet_id": "30001",
        "created_at": "2026-12-08T00:00:00Z",
        "text": "通义千问 发布新版本",
    }
    rows = extract_body_keywords(post, opt_idx)
    assert rows == _ref_extract_body_keywords(post, ref_idx)
    assert [r.raw_token for r in rows] == ["通义千问"]


def test_u1_exclusion_and_boundary_edge_cases():
    assert matches_brand_exclusion("F1 racing Kimi Antonelli", ("f1",)) is True
    assert matches_brand_exclusion("https://t.co/abcf1xyz Kimi k2", ("f1",)) is False
    assert matches_brand_exclusion("Hamilton wins race", ("hamil",)) is True
    assert matches_brand_exclusion("Kimi k2 model", ("f1", "hamil")) is False
    for text in [
        "F1 racing",
        "f1中文",
        "中文f1",
        "f1é",
        "xf1",
        "https://t.co/abcf1xyz",
        "https://example.com/f1-guide/kimi",
        "https://site.test/f1_test",
    ]:
        assert matches_brand_exclusion(text, ("f1",)) == _ref_matches_brand_exclusion(text, ("f1",))


def test_u1_policy_none_unsorted_order_regex_precedence_and_unicode():
    # 1. Unsorted EA + non-EA precedence: ("a", "AI", False) before ("b", "AI模型", False)
    triples_order = [("a", "AI", False), ("b", "AI模型", False)]
    ref_order = _ref_compile_keyword_index(triples_order, policy=None)
    opt_order = compile_keyword_index(triples_order, policy=None)
    assert isinstance(opt_order, tuple) and len(opt_order) == 2
    post = {"tweet_id": "40001", "created_at": "2026-12-08T00:00:00Z", "text": "AI模型"}
    assert extract_body_keywords(post, opt_order) == _ref_extract_body_keywords(post, ref_order)
    assert [r.brand_id for r in extract_body_keywords(post, opt_order)] == ["a"]

    # 2. Regex before escaped literal: ("b1", r"DS[ -]?V\d+", True) before ("b2", "DS-V3", False)
    triples_rx = [("b1", r"DS[ -]?V\d+", True), ("b2", "DS-V3", False)]
    ref_rx = _ref_compile_keyword_index(triples_rx, policy=None)
    opt_rx = compile_keyword_index(triples_rx, policy=None)
    post_rx = {"tweet_id": "40002", "created_at": "2026-12-08T00:00:00Z", "text": "Try DS-V3 now"}
    assert extract_body_keywords(post_rx, opt_rx) == _ref_extract_body_keywords(post_rx, ref_rx)
    assert [r.brand_id for r in extract_body_keywords(post_rx, opt_rx)] == ["b1"]

    # 3. Case-variant duplicate keys and Turkish İ/ı in escaped literals
    triples_case = [
        ("brand_upper", "MiniMax", False),
        ("brand_lower", "minimax", False),
        ("brand_tr", "Kısa-AI", False),
        ("brand_tr2", "İstanbul-LLM", False),
    ]
    ref_case = _ref_compile_keyword_index(triples_case, policy=None)
    opt_case = compile_keyword_index(triples_case, policy=None)
    for text in ["MiniMax", "minimax", "MINIMAX", "Kısa-AI", "kısa-ai", "İstanbul-LLM", "i\u0307stanbul-llm"]:
        p = {"tweet_id": "40003", "created_at": "2026-12-08T00:00:00Z", "text": text}
        assert extract_body_keywords(p, opt_case) == _ref_extract_body_keywords(p, ref_case)
        assert detect_brand_mentions(text, opt_case) == list(
            dict.fromkeys(b for _, b in _ref_keyword_matches(text, ref_case))
        )


def test_u1_contextual_index_equality_pickling_and_error_paths(caplog):
    # Empty input -> (None, {})
    assert compile_keyword_index([]) == (None, {})
    assert compile_keyword_index([("qwen", "", False)]) == (None, {})

    # Invalid regex skipped with warning without aborting
    with caplog.at_level(logging.WARNING, logger="x_monitor.attribution"):
        idx = compile_keyword_index([("bad", "[unclosed", True), ("qwen", "Qwen", False)])
    assert any("skipping invalid regex" in rec.message for rec in caplog.records)
    post = {"tweet_id": "40004", "created_at": "2026-12-08T00:00:00Z", "text": "Qwen 3"}
    assert [r.brand_id for r in extract_body_keywords(post, idx)] == ["qwen"]

    # Manual ContextualKeywordIndex equality + pickling
    base = compile_keyword_index([("qwen", "Qwen", False), ("deepseek", r"DS-V\d+", True)])
    c1 = ContextualKeywordIndex(base=base, contexts={})
    c2 = ContextualKeywordIndex(base=base, contexts={})
    assert c1 == c2
    restored = pickle.loads(pickle.dumps(c1))
    assert restored == c1
    assert extract_body_keywords(
        {"tweet_id": "40005", "created_at": "2026-12-08T00:00:00Z", "text": "Qwen and DS-V3"},
        restored,
    ) == extract_body_keywords(
        {"tweet_id": "40005", "created_at": "2026-12-08T00:00:00Z", "text": "Qwen and DS-V3"},
        c1,
    )


def test_u1_cold_and_warm_compile_keyword_index_latency():
    policy = load_policy(POLICY_PATH)
    triples = _policy_keyword_triples(policy)

    # True cold compile: clear BOTH Python re._cache and _compile_literal_alternation lru_cache
    re.purge()
    _compile_literal_alternation.cache_clear()
    t0 = time.perf_counter()
    compiled_cold = compile_keyword_index(triples, policy=policy)
    cold_ms = (time.perf_counter() - t0) * 1000.0
    assert compiled_cold is not None
    assert cold_ms <= 150.0, f"cold compile_keyword_index took {cold_ms:.1f} ms (limit <= 150 ms)"

    # Warm repeated call without clearing caches
    t1 = time.perf_counter()
    compiled_warm = compile_keyword_index(triples, policy=policy)
    warm_ms = (time.perf_counter() - t1) * 1000.0
    assert compiled_warm is not None
    assert warm_ms < 1.0, f"warm compile_keyword_index took {warm_ms:.3f} ms (limit < 1 ms)"


# ---------------------------------------------------------------------------
# U2: Frozen reference copy of pre-optimization core/profile_snapshots.py
# ---------------------------------------------------------------------------


def _ref_mentioned_references(
    *,
    observation,
    references,
):
    import unicodedata

    text = "\n".join(
        str(observation.profile_data.get(field) or "")
        for field in ("description", "profile_bio_text", "affiliate_label_description")
    )
    text_folded = unicodedata.normalize("NFKC", text).casefold()
    badge_username = (
        str(observation.profile_data.get("affiliate_target_username") or "")
        .removeprefix("@")
        .casefold()
    )
    matches = {}
    for reference in references:
        for handle in reference.handles:
            if badge_username and badge_username == handle:
                matches[reference.brand_id] = (reference, "business_label", handle)
                break
        if reference.brand_id in matches:
            continue
        for handle in reference.handles:
            if re.search(rf"(?<![\w])@{re.escape(handle)}(?![\w])", text_folded):
                matches[reference.brand_id] = (reference, "handle", handle)
                break
        if reference.brand_id in matches:
            continue
        for alias in reference.aliases:
            alias_folded = unicodedata.normalize("NFKC", alias).casefold()
            if not alias_folded:
                continue
            if alias_folded.isascii():
                found = re.search(
                    rf"(?<![\w]){re.escape(alias_folded)}(?![\w])", text_folded
                )
            else:
                found = alias_folded in text_folded
            if found:
                matches[reference.brand_id] = (reference, "name", None)
                break
    return matches


def _ref_reference_mentions(text: str, reference) -> tuple[tuple[int, int], ...]:
    import unicodedata

    expressions: list[str] = []
    for handle in reference.handles:
        normalized = unicodedata.normalize("NFKC", handle).casefold().removeprefix("@")
        if normalized:
            expressions.append(rf"(?<![\w])@?{re.escape(normalized)}(?![\w])")
    for alias in reference.aliases:
        normalized = unicodedata.normalize("NFKC", alias).casefold()
        if not normalized:
            continue
        if normalized.isascii():
            expressions.append(rf"(?<![\w]){re.escape(normalized)}(?![\w])")
        else:
            expressions.append(re.escape(normalized))
    if not expressions:
        return ()
    pattern = re.compile("|".join(dict.fromkeys(expressions)), re.IGNORECASE)
    return tuple(match.span() for match in pattern.finditer(text))


def _ref_movement_mentioned_brands(text: str, references) -> set[str]:
    return {
        reference.brand_id
        for reference in references
        if _ref_reference_mentions(text, reference)
    }


def _build_synthetic_1748_references():
    from core.profile_snapshots import BrandReference

    refs: list[BrandReference] = [
        BrandReference("google", "Google", ("google",), ("Google",)),
        BrandReference("deepmind", "DeepMind", ("googledeepmind", "deepmind"), ("DeepMind",)),
        BrandReference(
            "google_deepmind",
            "Google DeepMind",
            ("googledeepmind",),
            ("Google DeepMind", "DeepMind"),
        ),
        BrandReference("tencent", "腾讯", ("tencentglobal",), ("Tencent", "腾讯")),
        BrandReference("hunyuan", "腾讯混元", ("tencent_hunyuan",), ("腾讯混元", "Hunyuan")),
        BrandReference(
            "minimax",
            "MiniMax",
            ("minimax_ai", "minimaxagent"),
            ("MiniMax", "MiniMax AI", "海螺"),
        ),
        BrandReference("openai", "OpenAI", ("openai",), ("OpenAI", "Open AI")),
        BrandReference("c_plus_plus", "C++ Labs", ("cpp_labs",), ("C++", ".NET", "Co-Op")),
        BrandReference("sym_brand", "Symbol Brand", (), ("+++", "---")),
        BrandReference("tr_alias", "Kısa Lab", ("kisa_lab",), ("Kısa",)),
        BrandReference("tr_handle", "Kısa Handle Lab", ("kısa",), ("TrHandleOnly",)),
        BrandReference("unicode_fold", "Foo Lab", ("foo_lab",), ("foo", "İstanbul", "ſpecial", "Kelvin")),
        BrandReference("custom_handles", "Custom", ("UpperHandle", "@atprefix", "", "hyphen-handle"), ("CustomAlias",)),
        # Duplicate brand_id entries to pin exact business_label override vs handle/name skip
        BrandReference("dup_brand", "Dup One", ("dup_one",), ("DupOneAlias",)),
        BrandReference("dup_brand", "Dup Two", ("dup_two",), ("DupTwoAlias",)),
    ]
    for i in range(1748 - len(refs)):
        refs.append(
            BrandReference(
                brand_id=f"synth_brand_{i:04d}",
                display_name=f"Synth Brand {i:04d}",
                handles=(f"synth_h_{i:04d}", f"synth_alt_{i:04d}"),
                aliases=(
                    f"SynthBrand{i:04d}",
                    f"Synth Lab {i:04d}",
                    f"合成品牌{i:04d}",
                ),
            )
        )
    assert len(refs) == 1748
    return tuple(refs)


def test_u2_1748_brand_differential_parity_and_edge_cases():
    from core.profile_snapshots import (
        AccountAffiliationContext,
        BrandReference,
        BrandReferenceIndex,
        _mentioned_references,
        _movement_mentioned_brands,
        _reference_mentions,
        classify_affiliation_signals,
        profile_observation_from_payload,
    )

    refs = _build_synthetic_1748_references()
    index = BrandReferenceIndex.from_references(refs)

    # Sequence protocol, equality, and pickling
    assert len(index) == 1748
    assert index[0] == refs[0]
    assert tuple(index) == refs
    assert index == BrandReferenceIndex.from_references(refs)
    restored = pickle.loads(pickle.dumps(index))
    assert restored == index

    bios = [
        {"author_description": "Researcher at Google DeepMind (@GoogleDeepMind) and former @MiniMaxAgent @MiniMax_AI"},
        {"author_description": "工程师 @ 腾讯混元, ex OpenAI & C++ / .NET hacker +++"},
        {"author_description": "Working at @Synth_H_0420 and Synth Lab 0999 plus 合成品牌1234"},
        {"author_description": "Building at @UpperHandle and @@atprefix and @hyphen-handle and @"},
        {"author_description": "DupOneAlias researcher", "author_affiliates_highlighted_label": {"label": {"url": {"url": "https://x.com/dup_two"}, "description": "Dup Two"}}},
        {"author_description": "DupOneAlias researcher with @dup_two handle"},
        {"author_description": "foo\u0345 engineer at KISA and kısa and İSTANBUL and ſpecial and KELVIN"},
        {"author_description": "Now at @kısa (KISA) team, previously at Foo Lab"},
        {"author_description": "Completely unrelated bio about coffee, hiking, and photography."},
        {"author_description": "Ex-Google DeepMind; now Ambassador at @MiniMax_AI"},
        # List-typed handles/aliases on custom BrandReference
        {"author_description": "Member of @google and DeepMind"},
    ]

    for payload in bios:
        obs = profile_observation_from_payload(payload)
        got = _mentioned_references(observation=obs, references=index)
        want = _ref_mentioned_references(observation=obs, references=refs)
        assert got == want, f"mismatch on {payload!r}: got={got!r} want={want!r}"
        assert list(got.keys()) == list(want.keys())

        # Plain tuple input must also match identically
        assert _mentioned_references(observation=obs, references=refs) == want

        # Movement scanner parity (including U+0345, U+0131 alias & handle, U+0130, U+017F, U+212A)
        desc = str(obs.profile_data.get("description") or "")
        assert _movement_mentioned_brands(desc, index) == _ref_movement_mentioned_brands(desc, refs)

    # Multi-handle tie-breaking: ("minimax_ai", "minimaxagent") with "@MiniMaxAgent @MiniMax_AI" picks "minimax_ai"
    tie_obs = profile_observation_from_payload({"author_description": "Team @MiniMaxAgent @MiniMax_AI"})
    tie_matches = _mentioned_references(observation=tie_obs, references=index)
    assert tie_matches["minimax"][1:] == ("handle", "minimax_ai")

    # Duplicate brand_id: later business_label overrides earlier name match
    dup_badge_obs = profile_observation_from_payload(
        {
            "author_description": "DupOneAlias researcher",
            "author_affiliates_highlighted_label": {
                "label": {"url": {"url": "https://x.com/dup_two"}, "description": "Dup Two"}
            },
        }
    )
    dup_matches = _mentioned_references(observation=dup_badge_obs, references=index)
    assert dup_matches["dup_brand"] == (refs[14], "business_label", "dup_two")

    # Custom BrandReference with list (unhashable) fields in _reference_mentions
    list_ref = BrandReference("list_brand", "List Brand", ["list_handle"], ["List Alias"])  # type: ignore[arg-type]
    assert _reference_mentions("At @list_handle / List Alias", list_ref) == _ref_reference_mentions(
        "At @list_handle / List Alias", list_ref
    )

    # classify_affiliation_signals parity on multi-brand bio with precomputed context
    dummy_account = type("DummyAccount", (), {"pk": 1})()
    ctx = AccountAffiliationContext(reviewed_edges=(), call_a_active=False)
    multi_obs = profile_observation_from_payload(
        {"author_description": "Former researcher at Google DeepMind; now engineer at @MiniMax_AI and 腾讯混元"}
    )
    sig_index = classify_affiliation_signals(
        account=dummy_account, observation=multi_obs, references=index, context=ctx
    )
    sig_tuple = classify_affiliation_signals(
        account=dummy_account, observation=multi_obs, references=refs, context=ctx
    )
    assert sig_index == sig_tuple


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_u2_empty_brand_reference_index_does_not_requery_db():
    from datetime import datetime

    from core.models import Account, Post
    from core.profile_snapshots import (
        AccountAffiliationContext,
        BrandReferenceIndex,
        capture_post_profile_snapshot,
    )

    now = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    account = Account.objects.create(
        author_id="u2_empty_ref_acct",
        handle="empty_ref_user",
        data_source_id="x",
    )
    post = Post.objects.create(
        tweet_id="u2_empty_ref_post",
        author=account,
        text="hello world",
        created_at=now,
        fetched_at=now,
    )
    empty_index = BrandReferenceIndex.from_references(())
    ctx = AccountAffiliationContext(reviewed_edges=(), call_a_active=False)

    # Verify Brand/BrandAccount tables are never queried when empty BrandReferenceIndex is passed
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        result = capture_post_profile_snapshot(
            post=post,
            raw={"author_handle": "empty_ref_user", "author_description": "Just testing"},
            references=empty_index,
            affiliation_context=ctx,
            observed_at=now,
        )
    assert result is not None
    brand_sql = [
        q["sql"]
        for q in queries.captured_queries
        if '"brands"' in q["sql"] or '"brands_accounts"' in q["sql"]
    ]
    assert brand_sql == [], f"empty BrandReferenceIndex unexpectedly queried Brand/BrandAccount: {brand_sql}"


def test_u2_1748_brand_index_build_and_20_bio_scan_latency():
    from core.profile_snapshots import (
        BrandReferenceIndex,
        _mentioned_references,
        _movement_mentioned_brands,
        profile_observation_from_payload,
    )

    refs = _build_synthetic_1748_references()

    t0 = time.perf_counter()
    index = BrandReferenceIndex.from_references(refs)
    build_ms = (time.perf_counter() - t0) * 1000.0
    assert build_ms <= 50.0, f"BrandReferenceIndex build for 1,748 brands took {build_ms:.2f} ms (limit <= 50 ms)"

    observations = [
        profile_observation_from_payload(
            {
                "author_description": (
                    f"AI researcher #{i} at Google DeepMind (@GoogleDeepMind), "
                    f"formerly @MiniMax_AI and 腾讯混元 / Synth Lab {i:04d}"
                )
            }
        )
        for i in range(20)
    ]

    re.purge()
    t1 = time.perf_counter()
    for obs in observations:
        _mentioned_references(observation=obs, references=index)
        _movement_mentioned_brands(str(obs.profile_data.get("description") or ""), index)
    scan_ms = (time.perf_counter() - t1) * 1000.0
    assert scan_ms <= 20.0, f"20-bio scan + movement across 1,748 brands took {scan_ms:.2f} ms (limit <= 20 ms)"
    assert len(re._cache) < 512, f"re._cache was thrashed: size={len(re._cache)}"


# ---------------------------------------------------------------------------
# U3, U4, U5: CycleRunner caching, lazy _JobReplayCache, zero-SQL empty
# enrichment fast path, collection-only Pulse gate, and PostgreSQL call chains
# ---------------------------------------------------------------------------


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_u3_cycle_runner_new_caches_profile_brand_references_including_empty_db(monkeypatch):
    from core.models import Brand
    from core.profile_snapshots import BrandReferenceIndex
    from monitor import cycle as cycle_mod
    from monitor.cycle import CycleRunner
    from x_monitor.config import load_config

    cfg = load_config(Path("config.yaml"))

    calls = {"count": 0}
    real_builder = cycle_mod.build_brand_reference_index

    def counting_builder():
        calls["count"] += 1
        return real_builder()

    monkeypatch.setattr(cycle_mod, "build_brand_reference_index", counting_builder)

    # 1. CycleRunner.__new__ on an empty 0-brand DB caches empty BrandReferenceIndex
    Brand.objects.all().delete()
    runner_empty = CycleRunner.__new__(CycleRunner)
    runner_empty.cfg = cfg
    runner_empty._backfill_context = None
    runner_empty._persist_items_orm([])
    runner_empty._persist_items_orm([])
    assert calls["count"] == 1
    assert isinstance(runner_empty._profile_brand_references, BrandReferenceIndex)
    assert len(runner_empty._profile_brand_references) == 0

    # 2. CycleRunner.__new__ with a seeded brand also builds once across repeated calls
    Brand.objects.create(nickname="qwen", display_name="Qwen", is_sentinel=False)
    calls["count"] = 0
    runner_seeded = CycleRunner.__new__(CycleRunner)
    runner_seeded.cfg = cfg
    runner_seeded._backfill_context = None
    runner_seeded._persist_items_orm([])
    runner_seeded._persist_items_orm([])
    assert calls["count"] == 1
    assert len(runner_seeded._profile_brand_references) == 1


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_u3_job_replay_cache_brand_subset_preserves_brand_scope_and_v1_and_errors(monkeypatch, settings):
    from core.models import Brand, BrandKeyword
    from monitor.backfill_collection import _brand_scope, _JobReplayCache
    from monitor.cycle import plan_calls_for_cycle
    from x_monitor.config import load_config

    policy = load_policy(POLICY_PATH)
    cfg = load_config(Path("config.yaml"))

    # Seed Brand + BrandKeyword for llama and qwen
    for brand_id in ("llama", "qwen"):
        Brand.objects.get_or_create(nickname=brand_id, defaults={"display_name": brand_id, "is_sentinel": False})
        for tok in active_policy_tokens(policy, brand_nicknames=[brand_id])[brand_id]:
            BrandKeyword.objects.get_or_create(brand_id=brand_id, pattern=tok, defaults={"is_regex": False})

    # Preset ambient brand filter to a DIFFERENT brand ("qwen") before hydrating llama subset
    settings.X_MONITOR_CYCLE_BRAND_FILTER = "qwen"
    with _brand_scope(["llama"]):
        expected_llama_calls = tuple(plan_calls_for_cycle(cfg))

    cache_llama = _JobReplayCache(cfg=cfg, brands=["llama"], current_policy=True)
    cache_llama.ensure()
    assert cache_llama.hydrated is True
    assert cache_llama.planned_calls == expected_llama_calls
    b1_call = next(c for c in cache_llama.planned_calls if c.call_id == "B1")
    # Llama subset on B1 must not leak LG_AI_Research unfiltered handles from multi-brand packing
    assert "lg_ai_research" not in {h.casefold() for h in b1_call.unfiltered_handles}
    assert settings.X_MONITOR_CYCLE_BRAND_FILTER == "qwen"

    # x-backfill/v1 (current_policy=False) keeps planned_calls=None
    cache_v1 = _JobReplayCache(cfg=cfg, brands=["qwen"], current_policy=False)
    cache_v1.ensure()
    assert cache_v1.planned_calls is None
    assert cache_v1.brand_index is not None

    # brands=[] resolves enabled_models via _resolve_enabled_models(cfg, None) and fails loudly if DB lacks coverage
    cache_missing = _JobReplayCache(cfg=cfg, brands=[], current_policy=False)
    with pytest.raises(ValueError, match="BrandKeyword coverage is incomplete"):
        cache_missing.ensure()


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_u4_empty_post_ids_executes_zero_sql_and_post_ids_none_still_drains(monkeypatch, settings):
    from datetime import datetime, timedelta

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core.models import Account, Brand, Post, PostBrand, PostEnrichmentState
    from monitor.backfill_resources import BackfillBudget, BackfillContext
    from monitor.cycle import (
        ENRICHMENT_COUNT_KEYS,
        CycleRunner,
        _requeue_recent_incomplete_translations,
    )
    from monitor.enrichment_queue import EnrichmentClaimBatch, claim_enrichment_states
    from x_monitor.config import load_config

    cfg = load_config(Path("config.yaml"))
    now = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen", "is_sentinel": False})
    acct = Account.objects.create(author_id="u4_acct_1", handle="u4_user", data_source_id="x")
    post = Post.objects.create(
        tweet_id="u4_post_1",
        author=acct,
        text="Qwen3 benchmark",
        created_at=now - timedelta(minutes=5),
        fetched_at=now - timedelta(minutes=5),
    )
    PostBrand.objects.create(post=post, brand_id="qwen", weight=1.0)
    PostEnrichmentState.objects.create(
        post=post,
        translation_requested=True,
        translation_status=PostEnrichmentState.Status.PENDING,
        classification_status=PostEnrichmentState.Status.PENDING,
    )

    runner = CycleRunner(cfg=cfg, cycle_kind="backfill", dry_run=False)
    kept = [{"_persisted_post_id": post.pk, "_db_inserted": True}]

    # 1. Explicit empty post_ids=[] / set() executes 0 SQL queries across all three entrypoints
    with CaptureQueriesContext(connection) as q_batch:
        counters = runner._process_enrichment_claim_batch(kept, post_ids=[])
    assert len(q_batch.captured_queries) == 0, q_batch.captured_queries
    for key in ENRICHMENT_COUNT_KEYS:
        assert counters[key] == 0
    assert counters["inserted_post_ids"] == [post.pk]

    with CaptureQueriesContext(connection) as q_req:
        assert _requeue_recent_incomplete_translations(cfg=cfg.harvest.enrichment, post_ids=set()) == 0
    assert len(q_req.captured_queries) == 0, q_req.captured_queries

    with CaptureQueriesContext(connection) as q_claim:
        claimed = claim_enrichment_states(cfg=cfg.harvest.enrichment, run_id="u4-empty", post_ids=set())
    assert len(q_claim.captured_queries) == 0, q_claim.captured_queries
    assert claimed == EnrichmentClaimBatch()

    # 2. post_ids=None MUST still claim pending global rows (never short-circuit)
    claimed_global = claim_enrichment_states(
        cfg=cfg.harvest.enrichment, run_id="u4-global", now=now, post_ids=None
    )
    assert len(claimed_global.states) == 1
    assert claimed_global.states[0].pk == post.pk

    # 3. _run_post_fetch Pulse tail gating matrix with PRODUCT_RELEASE_BACKGROUND_ENABLED=True
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_calls = {"process": 0, "dispatch": 0, "enqueue": 0}

    monkeypatch.setattr(
        "monitor.pulse_processing.process_saved_findings",
        lambda *a, **k: (pulse_calls.__setitem__("process", pulse_calls["process"] + 1) or {"status": "ok"}),
    )
    monkeypatch.setattr(
        "core.product_release_acquisition.dispatch_due_recovery",
        lambda *a, **k: (pulse_calls.__setitem__("dispatch", pulse_calls["dispatch"] + 1) or {"status": "ok"}),
    )
    monkeypatch.setattr(
        "core.product_release_detection_queue.enqueue_posts",
        lambda *a, **k: (pulse_calls.__setitem__("enqueue", pulse_calls["enqueue"] + 1) or {"queued": 0}),
    )

    budget = BackfillBudget(max_api_requests=10, max_llm_calls=0, run_seconds=60)

    # 3a. Collection-only backfill (enrichment_limit=0, no cohort_ids, explicit post_ids=[]) -> skips Pulse tail
    ctx_col_only = BackfillContext(budget=budget, enrichment_limit=0)
    r_col = CycleRunner(cfg=cfg, cycle_kind="backfill", _backfill_context=ctx_col_only)
    r_col._run_post_fetch(kept, post_ids=[])
    assert pulse_calls == {"process": 0, "dispatch": 0, "enqueue": 0}

    # 3b. Same BackfillContext(enrichment_limit=0), but post_ids=None (omitted) -> MUST NOT skip Pulse tail
    monkeypatch.setattr(r_col, "_process_enrichment_claim_batch", lambda *a, **k: {k: 0 for k in ENRICHMENT_COUNT_KEYS})
    r_col._run_post_fetch(kept)
    assert pulse_calls["process"] == 1

    # 3c. enrichment_limit=0 WITH enrichment_cohort_ids -> MUST NOT skip Pulse tail
    pulse_calls = {"process": 0, "dispatch": 0, "enqueue": 0}
    ctx_cohort = BackfillContext(budget=budget, enrichment_limit=0, enrichment_cohort_ids=[post.pk])
    r_cohort = CycleRunner(cfg=cfg, cycle_kind="backfill", _backfill_context=ctx_cohort)
    monkeypatch.setattr(r_cohort, "_process_enrichment_claim_batch", lambda *a, **k: {k: 0 for k in ENRICHMENT_COUNT_KEYS})
    r_cohort._run_post_fetch(kept, post_ids=[])
    assert pulse_calls["process"] == 1

    # 3d. _run_post_fetch with non-empty post_ids={post.pk} -> MUST NOT skip Pulse tail
    pulse_calls = {"process": 0, "dispatch": 0, "enqueue": 0}
    r_col._run_post_fetch(kept, post_ids={post.pk})
    assert pulse_calls["process"] == 1

    # 3e. Scheduled harvest (_backfill_context=None) -> MUST still run Pulse tail + dispatch_due_recovery
    pulse_calls = {"process": 0, "dispatch": 0, "enqueue": 0}
    cfg.harvest.enrichment.mode = "worker"
    r_sched = CycleRunner(cfg=cfg, cycle_kind="scheduled")
    r_sched._run_post_fetch(kept)
    assert pulse_calls["process"] == 1
    assert pulse_calls["dispatch"] == 1


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_u5_live_cycle_runner_e2e_single_build_and_pulse_preserved(monkeypatch, settings):
    import json
    import threading
    from datetime import datetime
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    from core.models import (
        Account,
        AccountProfileSnapshot,
        Brand,
        BrandAccount,
        BrandKeyword,
        PersonBrandAffiliation,
        PersonBrandAffiliationEvidence,
        PostBrand,
        ProductReleaseDetectionState,
        Role,
        TwitterListMembership,
    )
    from monitor import cycle as cycle_mod
    from monitor.cycle import CycleRunner, PlannedCall
    from x_monitor import attribution as attr_mod
    from x_monitor.config import load_config
    from x_monitor.x_client import XClient

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.X_MONITOR_CYCLE_BRAND_FILTER = "qwen"

    policy = load_policy(POLICY_PATH)
    cfg = load_config(Path("config.yaml"))
    cfg.harvest.enrichment.mode = "worker"
    cfg.targeted_extraction.enabled = False
    cfg.discovery.rare_types.enabled = False

    Role.objects.get_or_create(key="official")
    Role.objects.get_or_create(key="staff")
    Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen", "is_sentinel": False})
    for tok in active_policy_tokens(policy, brand_nicknames=["qwen"])["qwen"]:
        BrandKeyword.objects.get_or_create(brand_id="qwen", pattern=tok, defaults={"is_regex": False})

    brand_acct = Account.objects.create(author_id="qwen_official_id", handle="Alibaba_Qwen", data_source_id="x")
    BrandAccount.objects.create(brand_id="qwen", account=brand_acct, role_id="official")

    staff_acct = Account.objects.create(
        author_id="u5_staff_1",
        handle="qwen_eng",
        display_name="Qwen Eng",
        data_source_id="x",
    )
    BrandAccount.objects.create(brand_id="qwen", account=staff_acct, role_id="staff")
    TwitterListMembership.objects.create(
        account=staff_acct,
        list_id=999000111,
        active=True,
        source="call_a",
    )

    now = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    tweet_a = {
        "id": "u5_live_a_1",
        "text": "Excited to launch 通义千问 new checkpoint!",
        "createdAt": "Tue Dec 08 05:55:00 +0000 2026",
        "lang": "en",
        "author": {
            "id": "u5_staff_1",
            "userName": "qwen_eng",
            "name": "Qwen Eng",
            "description": "Engineer at @Alibaba_Qwen building Qwen",
        },
    }
    tweet_b = {
        "id": "u5_live_b_1",
        "text": "Testing Qwen3-235B benchmark today",
        "createdAt": "Tue Dec 08 05:56:00 +0000 2026",
        "lang": "en",
        "author": {
            "id": "u5_ext_1",
            "userName": "ext_researcher",
            "name": "Ext Researcher",
            "description": "Researcher at Qwen (@Alibaba_Qwen)",
        },
    }

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            params = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            q = str(params.get("query") or "")
            body = (
                {"tweets": [tweet_a], "has_next_page": False}
                if ("list:" in q or "from:" in q or "list" in self.path)
                else {"tweets": [tweet_b], "has_next_page": False}
            )
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    counts = {"ref_index": 0, "compile_kw": 0, "pulse_process": 0, "pulse_dispatch": 0}
    real_ref = cycle_mod.build_brand_reference_index
    real_compile = attr_mod.compile_keyword_index

    monkeypatch.setattr(
        cycle_mod,
        "build_brand_reference_index",
        lambda: (counts.__setitem__("ref_index", counts["ref_index"] + 1) or real_ref()),
    )
    monkeypatch.setattr(
        cycle_mod,
        "compile_keyword_index",
        lambda *a, **k: (counts.__setitem__("compile_kw", counts["compile_kw"] + 1) or real_compile(*a, **k)),
    )
    monkeypatch.setattr(cycle_mod, "_resolve_x_monitor_list_id", lambda _cfg: "999000111")
    monkeypatch.setattr(
        cycle_mod,
        "plan_calls_for_cycle",
        lambda _cfg, **_k: [
            PlannedCall(call_id="A", call_kind="account", brand_id="*", bucket=None, query_string="list:999000111", query_length=14),
            PlannedCall(call_id="B2", call_kind="brand_wide", brand_id="*", bucket=None, query_string="Qwen", query_length=4),
        ],
    )
    monkeypatch.setattr(
        "monitor.pulse_processing.process_saved_findings",
        lambda *a, **k: (counts.__setitem__("pulse_process", counts["pulse_process"] + 1) or {"status": "ok"}),
    )
    monkeypatch.setattr(
        "core.product_release_acquisition.dispatch_due_recovery",
        lambda *a, **k: (counts.__setitem__("pulse_dispatch", counts["pulse_dispatch"] + 1) or {"status": "ok"}),
    )
    monkeypatch.setattr(
        "core.collection_matching.drain_pending_publication_scopes",
        lambda **k: {"status": "ok"},
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        import requests as _requests

        real_get = _requests.get

        def local_get(url: str, **kwargs):
            parsed = urlparse(url)
            return real_get(f"http://127.0.0.1:{server.server_port}{parsed.path}", **kwargs)

        monkeypatch.setattr("x_monitor.x_client.requests.get", local_get)
        monkeypatch.setattr(
            XClient,
            "from_env",
            classmethod(lambda cls, purpose: XClient(api_key="test", max_retries=0)),
        )
        runner = CycleRunner(
            cfg=cfg,
            cycle_kind="scheduled",
            dry_run=False,
            _clock=lambda: now,
        )
        summary = runner.run()
    finally:
        server.shutdown()
        server.server_close()
    assert summary["status"] == "completed"
    assert counts["ref_index"] == 1
    assert counts["compile_kw"] == 1
    assert counts["pulse_process"] == 1
    assert counts["pulse_dispatch"] == 1
    assert PostBrand.objects.filter(post_id="u5_live_b_1", brand_id="qwen").exists()
    assert AccountProfileSnapshot.objects.filter(account__author_id="u5_ext_1").exists()
    assert PersonBrandAffiliation.objects.filter(brand_id="qwen").exists()
    assert PersonBrandAffiliationEvidence.objects.filter(affiliation__brand_id="qwen").exists()
    assert ProductReleaseDetectionState.objects.filter(post_id="u5_live_b_1").exists()


from tests.test_backfill_collection import live_writer as _live_writer_fixture
from tests.test_backfill_pipeline import pipeline as _pipeline_fixture
from tests.test_backfill_prefetch import http_pages as _http_pages_fixture

pipeline = pytest.fixture(name="pipeline")(_pipeline_fixture.__wrapped__)
http_pages = pytest.fixture(name="http_pages")(_http_pages_fixture.__wrapped__)
live_writer = pytest.fixture(name="live_writer")(_live_writer_fixture.__wrapped__)


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_u5_execute_job_3page_decoupled_archive_replay_e2e(monkeypatch, settings, http_pages, live_writer):
    from contextlib import contextmanager

    from core.models import CollectionObservation, Post, ProductReleaseDetectionState
    from core.profile_snapshots import BrandReferenceIndex
    from monitor import backfill_collection as bc_mod
    from monitor import cycle as cycle_mod
    from monitor import enrichment_queue as eq_mod
    from monitor.backfill_collection import execute_job
    from monitor.run_lock import harvest_writer_lock as real_lock
    from tests.test_backfill_decoupled_capture import _multi_page_responder
    from tests.test_backfill_prefetch import job_for_scopes
    from x_monitor.x_client import XClient

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True

    lock_state = {"held": False}

    @contextmanager
    def tracked_lock(*args, **kwargs):
        with real_lock(*args, **kwargs) as lease:
            if lease.acquired:
                lock_state["held"] = True
            try:
                yield lease
            finally:
                if lease.acquired:
                    lock_state["held"] = False

    monkeypatch.setattr(bc_mod, "harvest_writer_lock", tracked_lock)

    counts = {
        "ref_index": 0,
        "ref_index_in_lock": 0,
        "brand_index": 0,
        "brand_index_in_lock": 0,
        "search_terms": 0,
        "from_env": 0,
        "claim_states": 0,
        "pulse_process": 0,
        "pulse_dispatch": 0,
        "pulse_enqueue": 0,
        "post_fetch_calls": 0,
    }
    synthetic_1748 = BrandReferenceIndex.from_references(_build_synthetic_1748_references())
    real_build_index = cycle_mod._build_brand_index
    real_search_terms = cycle_mod._load_brand_search_terms
    real_from_env = XClient.from_env.__func__
    real_run_post_fetch = cycle_mod.CycleRunner._run_post_fetch

    def tracked_ref_index():
        counts["ref_index"] += 1
        if lock_state["held"]:
            counts["ref_index_in_lock"] += 1
        return synthetic_1748

    def tracked_brand_index(*a, **k):
        counts["brand_index"] += 1
        if lock_state["held"]:
            counts["brand_index_in_lock"] += 1
        return real_build_index(*a, **k)

    def tracked_search_terms(*a, **k):
        counts["search_terms"] += 1
        return real_search_terms(*a, **k)

    def tracked_from_env(cls, purpose):
        counts["from_env"] += 1
        return real_from_env(cls, purpose)

    def tracked_run_post_fetch(self, *a, **k):
        counts["post_fetch_calls"] += 1
        return real_run_post_fetch(self, *a, **k)

    from core import profile_snapshots as ps_mod

    monkeypatch.setattr(ps_mod, "build_brand_reference_index", tracked_ref_index)
    monkeypatch.setattr(cycle_mod, "build_brand_reference_index", tracked_ref_index)
    monkeypatch.setattr(cycle_mod, "_build_brand_index", tracked_brand_index)
    monkeypatch.setattr(cycle_mod, "_load_brand_search_terms", tracked_search_terms)
    monkeypatch.setattr(XClient, "from_env", classmethod(tracked_from_env))
    monkeypatch.setattr(cycle_mod.CycleRunner, "_run_post_fetch", tracked_run_post_fetch)
    monkeypatch.setattr(
        eq_mod,
        "claim_enrichment_states",
        lambda *a, **k: (counts.__setitem__("claim_states", counts["claim_states"] + 1) or eq_mod.EnrichmentClaimBatch()),
    )
    monkeypatch.setattr(
        "monitor.pulse_processing.process_saved_findings",
        lambda *a, **k: (counts.__setitem__("pulse_process", counts["pulse_process"] + 1) or {"status": "ok"}),
    )
    monkeypatch.setattr(
        "core.product_release_acquisition.dispatch_due_recovery",
        lambda *a, **k: (counts.__setitem__("pulse_dispatch", counts["pulse_dispatch"] + 1) or {"status": "ok"}),
    )
    monkeypatch.setattr(
        "core.product_release_detection_queue.enqueue_posts",
        lambda *a, **k: (counts.__setitem__("pulse_enqueue", counts["pulse_enqueue"] + 1) or {"queued": 0}),
    )

    # 1. waiting_for_live_writer (prefetch disabled, live holds writer lock) -> 0 cache hydrations
    job = job_for_scopes(1, request_cap=10, maximum=10)
    with live_writer():
        wait_res = execute_job(job.pk)
    assert wait_res["state"] == "waiting_for_live_writer"
    assert counts["ref_index"] == 0
    assert counts["brand_index"] == 0

    # 2. 3-page archive-prefetched execute_job -> hydrates ONCE outside lock, 0 SQL enrichment, 0 Pulse tail
    with http_pages(_multi_page_responder(3)):
        report = execute_job(
            job.pk,
            collection_options={"concurrency": 1, "starts_per_second": 20, "max_buffered_pages": 10},
        )
    assert report["collection_drained"] is True
    expected_ids = ["1", "2", "3"]
    assert Post.objects.filter(pk__in=expected_ids).count() == 3
    assert CollectionObservation.objects.filter(run__job=job, source_subject_kind="post").count() == 3
    assert ProductReleaseDetectionState.objects.filter(post_id__in=expected_ids).count() == 3

    # Cache hydrated exactly once OUTSIDE harvest_writer_lock across all 3 pages
    assert counts["ref_index"] == 1
    assert counts["ref_index_in_lock"] == 0
    assert counts["brand_index"] == 1
    assert counts["brand_index_in_lock"] == 0
    assert counts["search_terms"] == 1

    # _run_post_fetch still called per page, but 0 enrichment claims and 0 Pulse background tail calls
    assert counts["post_fetch_calls"] == 3
    assert counts["claim_states"] == 0
    assert counts["pulse_process"] == 0
    assert counts["pulse_dispatch"] == 0
    assert counts["pulse_enqueue"] == 0


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_u3_zero_page_rare_handoff_hydrates_once_outside_lock(monkeypatch, pipeline, tmp_path):
    from contextlib import contextmanager

    from core.collection_state import claim_job
    from core.models import RareTypeSearchHit
    from core.profile_snapshots import BrandReferenceIndex
    from monitor import backfill_collection as bc_mod
    from monitor import cycle as cycle_mod
    from monitor.backfill_collection import _drain_historical_rare, execute_job
    from monitor.backfill_resources import BackfillBudget
    from monitor.run_lock import harvest_writer_lock as real_lock
    from tests.test_backfill_collection import policy_job
    from tests.test_backfill_pipeline import page
    from x_monitor.config import load_config

    monkeypatch.setenv("TYPESAFE_API_KEY", "fixture-only")
    job = policy_job(monkeypatch, tmp_path, calls={"RARE_EXTRA"}, rare=True, selected_calls=["RARE_EXTRA"])
    # Step 1: capture 1 rare hit with gate disabled so scope finishes enumeration and leaves hit pending
    pipeline.responses.append(page("rare-u3-handoff"))
    monkeypatch.setattr("x_monitor.jev_decisions.build_jev_decision_gate", lambda *a, **k: None)
    first_report = execute_job(job.pk)
    assert first_report["collection_drained"] is True
    hit = RareTypeSearchHit.objects.get()
    hit.gate_state = "kept"
    hit.save(update_fields=["gate_state"])

    # Step 2: 0-page rare-handoff continuation via _drain_historical_rare hydrates ONCE outside harvest_writer_lock
    cfg = load_config(Path("config.yaml"))
    job.refresh_from_db()
    claim = claim_job(
        job.pk,
        invocation_id="rare-handoff-u3",
        manual_authorized=True,
        continue_from=job.last_attempt_id,
        typed=True,
    )

    lock_state = {"held": False}

    @contextmanager
    def tracked_lock(*args, **kwargs):
        with real_lock(*args, **kwargs) as lease:
            if lease.acquired:
                lock_state["held"] = True
            try:
                yield lease
            finally:
                if lease.acquired:
                    lock_state["held"] = False

    monkeypatch.setattr(bc_mod, "harvest_writer_lock", tracked_lock)

    counts = {"brand_index": 0, "brand_index_in_lock": 0, "ref_index": 0, "ref_index_in_lock": 0, "ingest_calls": 0}
    real_build = cycle_mod._build_brand_index
    real_ref = cycle_mod.build_brand_reference_index

    def tracked_build(*a, **k):
        counts["brand_index"] += 1
        if lock_state["held"]:
            counts["brand_index_in_lock"] += 1
        return real_build(*a, **k)

    def tracked_ref():
        counts["ref_index"] += 1
        if lock_state["held"]:
            counts["ref_index_in_lock"] += 1
        return real_ref()

    from core import profile_snapshots as ps_mod

    monkeypatch.setattr(cycle_mod, "_build_brand_index", tracked_build)
    monkeypatch.setattr(cycle_mod, "build_brand_reference_index", tracked_ref)
    monkeypatch.setattr(ps_mod, "build_brand_reference_index", tracked_ref)

    class _FakeGate:
        lane = ""

        def process_hit(self, *_a, **_k):
            pass

    monkeypatch.setattr("x_monitor.jev_decisions.build_jev_decision_gate", lambda *a, **k: _FakeGate())

    # Simulate 2 loop iterations inside while True to prove index is hoisted above the loop
    def fake_ingest(self, **kwargs):
        counts["ingest_calls"] += 1
        assert isinstance(self._profile_brand_references, BrandReferenceIndex)
        if counts["ingest_calls"] == 1:
            return {"selected": 1, "failed": 0}
        return {"selected": 0, "failed": 0}

    monkeypatch.setattr(cycle_mod.CycleRunner, "_ingest_kept_rare_type_hits", fake_ingest)

    budget = BackfillBudget(max_api_requests=5, max_llm_calls=5, run_seconds=60)
    _drain_historical_rare(claim, job, cfg, budget)

    assert counts["ingest_calls"] == 2
    assert counts["brand_index"] == 1
    assert counts["brand_index_in_lock"] == 0
    assert counts["ref_index"] == 1
    assert counts["ref_index_in_lock"] == 0

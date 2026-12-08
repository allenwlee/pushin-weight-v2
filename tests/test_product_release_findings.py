"""Source-bound transport cases shared by either initial classifier implementation."""

from copy import deepcopy

import pytest


def parse(value, *, passages=None, channels=("api", "weights")):
    from core.product_release_findings import FindingLimits, parse_release_findings

    return parse_release_findings(
        value, source={"kind": "post", "id": "source-1"},
        passages=passages or {"body": "Qwen4 weights are available today. Qwen4 API arrives next month."},
        allowed_channels=channels,
        limits=FindingLimits(max_findings=4, max_assertions=8, max_text_chars=1000),
    )


def envelope():
    return {
        "schema": "pulse-release-findings-v1",
        "findings": [{
            "observed_name": "Qwen4", "version": None, "variant": None,
            "novelty": "new_release", "category": "model-llm",
            "assertions": [{
                "claim_kind": "availability", "assertion_text": "Qwen4 weights available",
                "source_excerpt": "Qwen4 weights are available today.", "source_locator": "body",
                "access_channel": "weights",
                "effective": {"precision": "day", "value": "2026-11-17", "timezone": "Asia/Tokyo"},
            }],
        }],
    }


def test_successful_empty_is_distinct_from_missing_malformed_or_old_output():
    assert parse({"schema": "pulse-release-findings-v1", "findings": []}) == ()
    for value in (None, {}, {"findings": []}, {"schema": "old", "findings": []}):
        with pytest.raises(ValueError):
            parse(value)


def test_primary_post_links_preserve_paths_and_reject_ambiguous_or_unseen_expansions():
    from core.product_release_findings import source_reference_links

    post = "Direct (http://tools.example/driver). Patch https://t.co/fix, media https://t.co/photo. Also https://t.co/tie"
    def entry(token, target):
        return {"url": f"https://t.co/{token}", "expanded_url": target}

    entities = {
        "urls": [entry("fix", "https://github.com/studio/driver/pull/419?view=files"),
                 entry("unseen", "https://tools.example/unseen"), entry("tie", "https://tools.example/one"),
                 entry("tie", "https://tools.example/two")],
        "media": [entry("photo", "https://x.com/someone/status/42/photo/1")],
    }
    assert list(source_reference_links(post, entities).items()) == [
        ("http://tools.example/driver", "http://tools.example/driver"),
        ("https://t.co/fix", "https://github.com/studio/driver/pull/419?view=files"),
    ]


def test_reference_passage_must_contain_one_whole_link_and_the_offering_name_in_its_prose():
    from core.product_release_findings import (
        source_reference_links,
        source_reference_supported,
    )

    first = "Atlas の新しい資料を公開しました。https://t.co/short"
    second = "Beta の資料。https://t.co/shorter"
    text = first + "\n" + second
    links = source_reference_links(text, {"urls": [
        {"url": "https://t.co/short", "expanded_url": "https://tools.example/Atlas.pdf"},
        {"url": "https://t.co/shorter", "expanded_url": "https://tools.example/Beta.pdf"},
    ]})
    def supported(name, role, excerpt):
        return source_reference_supported(name, {"role": role, "url": links["https://t.co/short"],
                                         "source_locator": "post", "source_excerpt": excerpt}, text, links)

    assert supported("Atlas", "publication", first)
    assert not supported("Beta", "publication", first)
    assert not supported("Atlas", "project", first)
    assert not supported("Atlas", "publication", text)
    assert not supported("Beta", "publication", second[:-2])  # clipped to the other link's token


def test_typed_destination_rejects_featured_sibling_and_mismatched_change_number():
    from core.product_release_findings import source_reference_supported

    def supported(name, role, text, destination):
        links = {"https://t.co/ref": destination}
        ref = {"role": role, "url": destination, "source_locator": "post", "source_excerpt": text}
        return source_reference_supported(name, ref, text, links)

    text = "Delta を追加しました。Gamma でも利用可能です。 https://t.co/ref"
    assert supported("Delta", "access", text, "https://service.example/providers/delta")
    assert not supported("Gamma", "access", text, "https://service.example/providers/delta")
    fix = "Atlas の修正 #822 が入りました。 https://t.co/ref"
    assert supported("Atlas", "change", fix, "https://github.com/org/code/pull/822")
    assert not supported("Atlas", "change", fix, "https://github.com/org/code/pull/821")
    assert not supported("Atlas", "project", fix, "https://github.com/org/code/pull/822")


def test_grouped_changes_preserve_exact_subjects_and_adjacent_plans_without_joining_names():
    from core.product_release_findings import FindingLimits, expand_release_subjects

    source = "本週の変更\n1 Harbor: Cedar と Elm が利用可能になりました。\n2 Atlas の旧 Premium プラン: 料金は 10 → 15。"
    text = {"post": source}
    value = envelope()
    first = value["findings"][0]
    first.pop("observed_name")
    first.update(subjects=["Cedar", "Elm"], source_item="post#1", version="imagined")
    fact = first["assertions"][0]
    fact.update(source_locator="post#1", source_excerpt=None)
    first["relationship_evidence"] = [
        {"relationship_kind": "available_on", "related_name": "Harbor",
         "source_excerpt": None, "source_locator": "post#1"},
    ]
    plan = deepcopy(first)
    plan.update(subjects=["Premium"], source_item="post#2", version="old")
    plan["assertions"][0].update(source_locator="post", source_excerpt=None)
    del plan["relationship_evidence"]
    value["findings"].append(plan)
    packet = expand_release_subjects(value, text, FindingLimits(4, 8, 1000))
    rows = {f["observed_name"]: f for f in parse(packet, passages=text)}
    assert set(rows) == {"Cedar", "Elm", "Premium"}
    assert all(row["version"] is None for row in rows.values())
    for name in ("Cedar", "Elm"):
        relation, = rows[name]["relationship_evidence"]
        assert (relation["source_locator"], relation["source_excerpt"], relation["related_name"]) == (
            "post", source.splitlines()[1], "Harbor",
        )
        assert rows[name]["assertions"][0]["assertion_text"] == source.splitlines()[1]
    assert rows["Premium"]["assertions"][0]["source_excerpt"] == source.splitlines()[2]


def test_directed_relationship_cannot_cross_items_or_use_a_partial_endpoint():
    from core.product_release_findings import relationship_is_source_supported

    text = "• Atlas now runs Green.\n• Good now hosts Gold."
    def supported(name, related, excerpt, kind="runs"):
        return relationship_is_source_supported(name, {"relationship_kind": kind, "related_name": related,
                                               "source_excerpt": excerpt, "source_locator": "post"}, text)

    assert supported("Atlas", "Green", text.splitlines()[0])
    assert not supported("Atlas", "Gold", text)
    assert not supported("Go", "Gold", text.splitlines()[1])
    assert not supported("Atlas", "Atlas", text.splitlines()[0])
    assert not supported("Atlas", "Green", text.splitlines()[0], kind="new_version")


def test_compact_actions_keep_noncontiguous_brand_and_plan_separate_and_bind_the_item_heading():
    from core.product_release_findings import FindingLimits, expand_release_subjects

    source = "1 Orion 來年以前的舊 Pro Pass：漲價。\n2 Vega 新的 Gold 方案移除 Studio. Lab。"
    limits = FindingLimits(4, 8, 1000)
    value = {"schema": "pulse-release-findings-v1", "findings": [
        {"subjects": [{"name": "Orion Pro Pass", "scope": "Orion"}], "source_item": "post#0", "change_kind": "terms",
         "assertion_text": "Orion increased the price of Pro Pass", "counterpart": None, "category": "other"},
        {"subjects": [{"name": "Gold", "scope": "Vega"}], "source_item": "post#1", "change_kind": "removal",
         "counterpart": {"name": "Studio.Lab", "scope": None}, "assertion_text": "Removed Studio. Lab from Gold."},
    ]}
    passages = {"post": source}
    packet = expand_release_subjects(value, passages, limits)
    rows = parse(packet, passages=passages)
    assert [r["observed_name"] for r in rows] == ["Pro Pass", "Gold"]
    assert rows[1]["relationship_evidence"][0]["source_excerpt"] == source.splitlines()[1]
    assert rows[1]["relationship_evidence"][0]["related_name"] == "Studio. Lab"


def test_original_line_break_can_be_recovered_without_inventing_a_quotation():
    from core.product_release_findings import FindingLimits, expand_release_subjects

    source = "Relay's policy now permits offline access.\n\nPrevious terms required a connection."
    value = envelope()
    raw = value["findings"][0]
    raw.pop("observed_name")
    raw.update(source_item="post", subjects=["Relay"], change_kind="terms")
    raw["assertions"][0].update(source_locator="post", source_excerpt=source.replace("\n\n", " "))
    limits, passages = FindingLimits(4, 8, 1000), {"post": source}
    packet = expand_release_subjects(value, passages, limits)
    assert parse(packet, passages=passages)[0]["assertions"][0]["source_excerpt"] == source
    raw["assertions"][0]["source_excerpt"] = "Relay's policy now permits all external use."
    with pytest.raises(ValueError):
        parse(expand_release_subjects(value, passages, limits), passages=passages)


@pytest.mark.parametrize("kind", ["new_version", "finetune", "adapter", "quantized", "merge"])
def test_lineage_preserves_reported_names_without_assigning_canonical_identity(kind):
    value = envelope()
    excerpt = "Qwen4 weights are available today. Qwen4 is a successor to Qwen3."
    relation = {"relationship_kind": kind, "parent_observed_name": "Qwen3",
                "source_locator": "body", "source_excerpt": excerpt}
    value["findings"][0]["lineage_evidence"] = [relation]
    finding = parse(value, passages={"body": excerpt})[0]
    assert finding["lineage_evidence"] == [relation]
    assert finding["brand_id"] is None


@pytest.mark.parametrize("mutation", [
    lambda relation: relation.update(source_locator="invented"),
    lambda relation: relation.update(source_excerpt="Qwen4 is an invented successor to Qwen3."),
    lambda relation: relation.update(parent_observed_name="Invented parent"),
    lambda relation: relation.update(source_excerpt="Qwen3 was released earlier."),
    lambda relation: relation.update(relationship_kind="same_family"),
    lambda relation: relation.update(parent_product_key="invented"),
])
def test_lineage_rejects_invented_or_unbound_evidence(mutation):
    value = envelope()
    excerpt = "Qwen4 weights are available today. Qwen4 replaces Qwen3. Qwen3 was released earlier."
    relation = {"relationship_kind": "new_version", "parent_observed_name": "Qwen3",
                "source_locator": "body", "source_excerpt": excerpt}
    mutation(relation)
    value["findings"][0]["lineage_evidence"] = [relation]
    with pytest.raises(ValueError):
        parse(value, passages={"body": excerpt})


def test_lineage_empty_and_limits_are_explicit():
    value = envelope()
    value["findings"][0]["lineage_evidence"] = []
    assert parse(value)[0]["lineage_evidence"] == []
    for invalid in (None, {}, [None] * 9):
        value["findings"][0]["lineage_evidence"] = invalid
        with pytest.raises(ValueError, match="lineage_limit"):
            parse(value)


@pytest.mark.parametrize("issuer", [
    {"relation": "source_author", "source_locator": "body", "source_excerpt": "Qwen4 weights are available today.", "observed_name": None},
    {"relation": "source_author", "source_locator": "post", "source_excerpt": "Invented issuer quote", "observed_name": None},
    {"relation": "attributed_party", "source_locator": "post", "source_excerpt": "Qwen4 weights are available today.", "observed_name": "Invented Company"},
    {"relation": "attributed_party", "source_locator": "post", "source_excerpt": "Qwen4 weights are available today.", "observed_name": None},
])
def test_issuer_cannot_transfer_context_authorship_or_invent_names(issuer):
    value = envelope()
    value["findings"][0]["issuer_evidence"] = issuer
    passages = {"post": "Qwen4 weights are available today.", "body": "Qwen4 weights are available today."}
    with pytest.raises(ValueError, match="issuer_"):
        parse(value, passages=passages)


def test_channels_and_dates_remain_per_assertion_and_replay_key_is_stable():
    value = envelope()
    value["findings"][0]["assertions"].append({
        "claim_kind": "availability", "assertion_text": "Qwen4 API next month",
        "source_excerpt": "Qwen4 API arrives next month.", "source_locator": "body",
        "access_channel": "api",
        "effective": {"precision": "month", "value": "2026-12", "timezone": None},
    })
    normalized = parse(value)[0]
    assert normalized["assertions"][0]["access_channel"] == "weights"
    assert normalized["assertions"][0]["effective_date"] == "2026-11-17"
    assert normalized["assertions"][1]["effective_month"] == 12
    assert normalized["assertions"][1]["effective_date"] is None
    assert normalized["brand_id"] is None
    assert parse(deepcopy(value)) == (normalized,)
    value["findings"][0]["assertions"].reverse()
    assert parse(value)[0]["finding_key"] == normalized["finding_key"]


def test_unnamed_release_preserves_evidence_without_creating_identity():
    value = envelope()
    finding = value["findings"][0]
    finding.update(observed_name=None, category=None, novelty="unresolved")
    finding["assertions"][0].update(
        claim_kind="announcement", assertion_text="Unnamed model announced",
        source_excerpt="Our new model is out.", access_channel=None,
        effective={"precision": "unknown", "value": None, "timezone": None},
    )
    result = parse(value, passages={"body": "Our new model is out."})[0]
    assert result["observed_name"] is None
    assert result["category"] is None
    assert result["brand_id"] is None
    assert len(result["finding_key"]) == 64


@pytest.mark.parametrize("mutation", [
    lambda f: f.update(category="llm-model"),
    lambda f: f.update(product_key="invented"),
    lambda f: f.update(observed_name="Invented Product"),
    lambda f: f["assertions"][0].update(source_excerpt="invented quote"),
    lambda f: f["assertions"][0].update(source_locator="unseen_url"),
    lambda f: f["assertions"][0].update(access_channel="new_seed"),
    lambda f: f["assertions"][0].update(effective={"precision": "day", "value": "2026-02-31", "timezone": None}),
    lambda f: f["assertions"][0].update(effective={"precision": "unknown", "value": "2026-11-17", "timezone": None}),
])
def test_invalid_or_unbacked_output_is_not_silently_accepted(mutation):
    value = envelope()
    mutation(value["findings"][0])
    with pytest.raises(ValueError):
        parse(value)


def test_two_products_and_duplicate_offerings_do_not_share_an_array_position_identity():
    value = envelope()
    other = deepcopy(value["findings"][0])
    other["observed_name"] = "XYZ"
    other["assertions"][0]["source_excerpt"] = "XYZ is available."
    value["findings"].append(other)
    passages = {"body": "Qwen4 weights are available today. XYZ is available."}
    first = parse(value, passages=passages)
    value["findings"].reverse()
    assert parse(value, passages=passages)[0]["finding_key"] == first[1]["finding_key"]
    value["findings"].append(deepcopy(other))
    with pytest.raises(ValueError, match="duplicate"):
        parse(value, passages=passages)


def test_candidate_channels_require_explicit_vocabulary_and_never_imply_novelty():
    value = envelope()
    value["findings"][0]["novelty"] = "availability_update"
    value["findings"][0]["assertions"][0]["access_channel"] = "hosted_app"
    with pytest.raises(ValueError):
        parse(value)
    result = parse(value, channels=("api", "weights", "hosted_app"))[0]
    assert result["novelty"] == "availability_update"
    assert result["assertions"][0]["access_channel"] == "hosted_app"


def test_limits_fail_explicitly_without_truncating_findings():
    value = envelope()
    value["findings"] *= 5
    with pytest.raises(ValueError, match="limit"):
        parse(value)

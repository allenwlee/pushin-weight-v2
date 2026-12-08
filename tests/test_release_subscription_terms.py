from copy import deepcopy

import pytest

from core.linked_release_reports import quoted_platform_updates
from core.product_release_findings import finding_identity
from x_monitor.compressed_classifier import RELEASE_LIMITS
from x_monitor.release_subscription_terms import (
    apply_details,
    detail_request,
    prepare_details,
)


def published(name, source, summary):
    facts = (
        {
            "claim_kind": "availability",
            "source_locator": "post",
            "source_excerpt": source,
            "assertion_text": summary,
        },
    )
    result = {
        "observed_name": name,
        "version": None,
        "variant": None,
        "category": "other",
        "novelty": "availability_update",
        "assertions": facts,
    }
    result["finding_key"] = finding_identity(
        {"kind": "post", "id": "2202001"},
        observed_name=name,
        version=None,
        variant=None,
        assertions=facts,
    )
    return result


def test_missing_limit_belongs_to_selected_tier_only_after_independent_confirmation():
    item = "• Our Alto Plan added Scale for $200, removing the five-hour limit on Note 4 and 8."
    summary = "Alto Plan added Scale for $200."
    finding = published("Scale", item, summary)
    original = deepcopy(finding)
    updates, questions = prepare_details(
        {"terms": {}}, {"post": item}, [finding], RELEASE_LIMITS
    )
    assert questions and set(questions) == set(updates)
    assert apply_details(
        "2202001", [finding], updates, {"t0_statement": {"p_yes": 0.48}}, RELEASE_LIMITS
    ) == (original,)
    (got,) = apply_details(
        "2202001", [finding], updates, {"t0_statement": {"p_yes": 0.85}}, RELEASE_LIMITS
    )
    assert finding == original and [a["assertion_text"] for a in got["assertions"]] == [
        summary,
        item,
    ]
    assert got["finding_key"] == original["finding_key"]
    model = {**finding, "category": "model-llm"}
    assert detail_request({"post": item}, [model], 1000) is None


def test_exclusive_subscription_rules_never_cross_an_unrelated_list_or_paragraph():
    intro = "Studio Code subscriptions are charged at 0.5 overnight."
    rules = "· Only inside Studio Code\n· Gold Plan and Token Plan qualify; credit packs are excluded."
    mixed = intro + "\n\n" + rules + "\n\nAnother product offers lower pricing."
    subject = published("Studio Code", intro, intro)
    updates, questions = prepare_details({}, {"post": mixed}, [subject], RELEASE_LIMITS)
    assert len(questions) == 1 and next(iter(updates.values()))["quote"] == rules
    assert not prepare_details(
        {},
        {"post": mixed.replace("Studio Code\n· Gold", "Studio Code\n\n· Gold")},
        [subject],
        RELEASE_LIMITS,
    )[0]


def test_quoted_named_integration_identifies_the_recipient_and_supports_no_future_or_same_name_guess():
    quote = "Atlas announced today that its software group has integrated a document indexing tool into Meridian's existing Archive Search Engine (ASE) platform."
    ctx = [{"provenance": "stored_quote", "text": quote}]

    def proposed(t, src="stored_quote"):
        return quoted_platform_updates(
            {"context_0": t}, [{"provenance": src, "text": t}], [], 1
        )

    result = quoted_platform_updates({"context_0": quote}, ctx, [], 1)
    assert [event["observed_name"] for event in result] == [
        "Archive Search Engine (ASE) platform"
    ]
    assert (
        result[0]["assertions"][0]["source_excerpt"] == quote
        and result[0]["assertions"][0]["effective"]["precision"] == "unknown"
    )
    assert not proposed(quote, "local_parent")
    assert not proposed(quote.replace("(ASE)", "(ALG)"))
    assert not proposed(quote.replace("has integrated", "plans to integrate"))


def test_revised_tier_and_older_terms_have_independent_subjects_and_entitlements():
    name = "Alder 旧版套餐"
    quote = "3 Alder 旧版套餐：改版后 49 块的 Go 档取消 Cedar Code，99 档保留，旧会员保留原有条件。"
    older = published(name, quote, quote)
    proposals = {"terms": {"t0": {"edition": "Go", "removed": "Cedar Code"}}}
    updates, _ = prepare_details(proposals, {"post": quote}, [older], RELEASE_LIMITS)
    assert set(updates) == {"t0_changed_tier", "t0_tier_removal"}
    accept = {"t0_changed_tier": {"p_yes": 0.9}, "t0_tier_removal": {"p_yes": 0.5}}
    actual = apply_details("2202001", [older], updates, accept, RELEASE_LIMITS)
    assert actual[0] == older and len(actual) == 2
    current = actual[1]
    assert (
        current["observed_name"],
        current["variant"],
        current.get("relationship_evidence"),
    ) == ("Alder", "Go", None)
    accept["t0_tier_removal"] = {"p_yes": 0.91}
    current = apply_details("2202001", [older], updates, accept, RELEASE_LIMITS)[1]
    assert [
        (e["relationship_kind"], e["related_name"])
        for e in current["relationship_evidence"]
    ] == [("removes_access_to", "Cedar Code")]
    accept["t0_changed_tier"] = {"p_yes": 0.45}
    assert apply_details("2202001", [older], updates, accept, RELEASE_LIMITS) == (
        older,
    )


def test_named_provider_and_subscription_edition_require_same_statement_and_separate_decisions():
    name = "Coding Plan"
    quote = "2 Amber 4 月以前的老 Coding Plan：29 块按次计费"
    current = published(name, quote, quote)
    updates, _ = prepare_details({}, {"post": quote}, [current], RELEASE_LIMITS)
    got = apply_details(
        "2202001", [current], updates, {"t0_issuer": {"p_yes": 0.8}}, RELEASE_LIMITS
    )[0]
    assert got["issuer_evidence"] == {
        "relation": "attributed_party",
        "observed_name": "Amber",
        "source_excerpt": quote,
        "source_locator": "post",
    }
    other = quote.replace("Amber 4 月以前的老", "Amber compares Acorn's")
    subject = published(name, other, other)
    assert not prepare_details({}, {"post": other}, [subject], RELEASE_LIMITS)[0]
    edition = "• Elm kredi değişti. Plus'ta aylık sınır 50 → 20."
    subject = published("Elm", edition, edition)
    changes, _ = prepare_details({}, {"post": edition}, [subject], RELEASE_LIMITS)
    got = apply_details(
        "2202001", [subject], changes, {"t0_variant": {"p_yes": 0.88}}, RELEASE_LIMITS
    )[0]
    assert got["variant"] == "Plus"


def test_documentation_and_archive_words_do_not_trigger_commercial_terms_in_chinese():
    text = "Amber 采用同一份文档搭建 12 种组件。"
    assert detail_request({"post": text}, [published("Amber", text, text)], 1000) is None


def test_exclusive_offer_uses_its_published_calendar_day_and_named_zone():
    from datetime import UTC, datetime

    from core.release_reporting_windows import source_offer_start

    intro = "Cedar Code 用户专属活动：北京时间 23:00 至次日 09:00 半价"
    start = "活动即日起开始，结束时间另行公告。"
    text = intro + "\n· 仅限 Cedar Code 里使用\n· Leaf Plan 订阅用户参加，积分包不算\n" + start
    event = published("Cedar Code", intro, intro)
    instant = datetime(2026, 12, 3, 16, 30, tzinfo=UTC)
    fact = source_offer_start(event, text, instant, RELEASE_LIMITS)
    assert (fact["effective_date"], fact["event_timezone"], fact["not_after"], fact["source_excerpt"]) == (
        "2026-12-04", "Asia/Shanghai", None, start)
    assert not source_offer_start(published("Leaf Plan", text, text), text, instant, RELEASE_LIMITS)
    for original in (text.replace("北京时间", ""), text.replace(start, "活动可能即日起开始。"),
                     text + "\nOther 用户专属活动：北京时间 10:00。", text.replace("北京时间", "北京时间 / UTC")):
        assert not source_offer_start(event, original, instant, RELEASE_LIMITS)


def test_offer_recovery_requires_one_exclusive_subject_changed_allowance_and_explicit_start():
    from core.release_reporting_windows import exclusive_offer_packet

    lead = "Acorn 用户专属活动：23:00 到次日 09:00（北京时间）订阅额度按 0.5 倍扣"
    start = "活动即日起开始，结束时间另行公告。"
    txt = lead + "\n" + start
    (f,) = exclusive_offer_packet(txt, [], RELEASE_LIMITS)["findings"]
    assert f["observed_name"] == "Acorn"
    assert [a["source_excerpt"] for a in f["assertions"]] == [lead, start]
    assert not exclusive_offer_packet(txt, [f], RELEASE_LIMITS)
    assert not exclusive_offer_packet(txt.replace("订阅额度", "故事"), [], RELEASE_LIMITS)
    assert not exclusive_offer_packet(txt.replace("即日起开始", "可能开始"), [], RELEASE_LIMITS)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_publishing_an_offer_preserves_its_sibling_with_or_without_registered_timezone(settings):
    from datetime import UTC, datetime

    from core import models
    from core.classified_product_releases import read_publication_findings
    from tests.test_pulse_product_handoff_replay import publish

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    zone = "Asia/Shanghai"
    models.TimeZone.objects.filter(pk=zone).delete()
    models.Brand.objects.get_or_create(pk="industry", defaults={"display_name": "Industry"})
    intro = "Cedar Code 用户专属活动：23:00 到次日 09:00（北京时间）订阅额度按 0.5 倍扣"
    sibling = "Leaf Plan subscriptions now include the new allowance."
    start = "活动即日起开始，结束时间另行公告。"
    for has_zone, post_id in [(False, "2120000000000571101"), (True, "2120000000000571102")]:
        if has_zone:
            models.TimeZone.objects.create(code=zone)
        post = publish({
            "post": {
                "tweet_id": post_id, "author_id": "288712", "author_handle": "StudioPress",
                "author_name": "Studio Press", "tweet_url": f"https://x.com/StudioPress/status/{post_id}",
                "created_at": datetime(2026, 12, 3, 16, 30, tzinfo=UTC),
                "text": f"{intro}\n{sibling}\n{start}", "entities": {},
            },
            "brand_ids": ["industry"], "official_links": [],
            "release_receipt": {"release_records": [
                {"model_name": name, "categories": ["other"], "source_excerpt": line,
                 "novelty": "availability_update", "claim_kind": "availability"}
                for name, line in (("Cedar Code", intro), ("Leaf Plan", sibling))
            ]},
        })
        rows = {r["finding"]["observed_name"]: r["finding"] for r in read_publication_findings(post.pk)}
        assert rows.keys() == {"Cedar Code", "Leaf Plan"}
        assert any(f["source_excerpt"] == intro for f in rows["Cedar Code"]["assertions"])
        assert any(f["source_excerpt"] == sibling for f in rows["Leaf Plan"]["assertions"])
        dated = models.EventDossierClaim.objects.filter(event_dossier_source__post=post, effective_date="2026-12-04")
        assert set(dated.values_list("event_timezone_reference_id", "source_excerpt")) == (
            {(zone, start)} if has_zone else set()
        )

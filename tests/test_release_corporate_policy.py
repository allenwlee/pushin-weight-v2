"""A company can enforce a rule or ship a product bearing its own name."""

import pytest

from core.product_release_findings import SCHEMA
from tests.test_compressed_classifier import answers, case
from x_monitor.compressed_classifier import _review_policy_actor, run_case


@pytest.mark.parametrize(
    ("text", "kind", "policy_vote", "expected"),
    [
        (
            "Orbite impose de nouvelles règles de publication aux auteurs.",
            "terms",
            True,
            (),
        ),
        (
            "Orbite impose de nouvelles règles de publication aux auteurs.",
            "terms",
            None,
            (),
        ),
        (
            "Orbite ships a policy editor. Customers can now test their rules before deployment.",
            "capability",
            False,
            ("Orbite",),
        ),
        (
            "Orbite changed its monthly fee for subscribers to 12 euros.",
            "terms",
            False,
            ("Orbite",),
        ),
        ("Orbite 推出了名为“内容政策”的审查工具。", "capability", False, ("Orbite",)),
    ],
)
def test_only_the_source_verified_subject_is_selected(
    text, kind, policy_vote, expected
):
    sample = case()
    sample["state"]["source_text"] = text
    subject = {
        "observed_name": "Orbite",
        "version": None,
        "variant": None,
        "novelty": "availability_update",
        "change_kind": kind,
        "category": "other",
        "assertions": [
            {
                "claim_kind": "availability",
                "assertion_text": text,
                "source_excerpt": text,
                "source_locator": "post",
                "access_channel": None,
                "effective": {"precision": "unknown", "timezone": None, "value": None},
            }
        ],
    }
    inspected = []

    def provider(service, request, stage):
        if stage == "extraction":
            return {
                "entities": [{"name": "Orbite", "source": "post", "evidence": text}],
                "release_findings": {"schema": SCHEMA, "findings": [subject]},
            }
        if stage == "release_coverage":
            return {"events": []}
        response = answers(
            request,
            choices={
                "release:0:category": "other",
                "release:0:change_basis": "stated_change",
                "release:0:novelty": "availability_update",
            },
        )
        key = "release:0:policy_actor_only"
        if key in request["questions"]:
            inspected.append(key)
            if policy_vote is None:
                response["answers"].pop(key)
            else:
                response["answers"][key]["noul"] = 0.9 if policy_vote else 0.1
        return response

    result = run_case(sample, provider, release_channels=("api", "weights"))
    assert inspected, (
        result.get("release_stages"),
        result.get("request_stages"),
        result.get("contract_errors"),
        result.get("extraction_errors"),
    )
    assert (
        tuple(
            f["observed_name"] for f in result["publication_result"]["release_findings"]
        )
        == expected
    )


def test_governance_cues_do_not_migrate_across_another_subjects_source_item():
    finding = {
        "observed_name": "Mirror",
        "change_kind": "launch",
        "assertions": [
            {
                "source_excerpt": "Mirror launched today.\nDifferent Company changed its content policy."
            }
        ],
    }
    assert not _review_policy_actor(finding)
    finding["assertions"][0]["source_excerpt"] = "Mirror ガイドラインを発表しました。"
    assert _review_policy_actor(finding)

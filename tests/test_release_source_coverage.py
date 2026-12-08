import pytest

from tests.test_compressed_classifier import answers, case, extraction
from x_monitor.compressed_classifier import run_case


@pytest.mark.parametrize(("mode", "expected"), [
    ("verified", {"Qwen4", "Coral Kit"}),
    ("duplicate", {"Qwen4"}),
    ("different passage", {"Qwen4"}),
    ("roadmap", {"Qwen4"}),
    ("no capacity", {"Qwen4"}),
])
def test_independent_source_coverage_preserves_previously_verified_findings(mode, expected):
    from x_monitor.attribution import LLMCallBudgetExhausted

    sample = case()
    addition = "We also released Coral Kit for the first time."
    sample["state"]["source_text"] += "\n• Faster generation.\n• Faster loading.\n• " + addition
    stages = []

    def call(provider, request, stage):
        stages.append(stage)
        if stage == "extraction":
            return extraction()
        if stage == "release_coverage":
            if mode == "no capacity":
                raise LLMCallBudgetExhausted("no capacity for optional source review")
            import json

            source_lines = json.loads(request["messages"][1]["content"])["text"]
            name = "Qwen4" if mode == "duplicate" else "Coral Kit"
            line = next(key for key, value in source_lines.items() if name in value)
            action = "was released worldwide" if mode == "different passage" else (
                "available" if mode == "duplicate" else "also released"
            )
            return {"events": [{"name": name, "name_line": line, "action_line": line,
                                "action": action, "category": "other", "issuer": None}]}
        choices = {}
        if stage == "release_coverage_validation":
            assert set(request["state"]) == {"source_passages", "release_findings"}
            assert all(key.startswith("release:") for key in request["questions"])
            choices = {"release:0:novelty": "nonrelease" if mode == "roadmap" else "new_release",
                       "release:0:change_basis": "roadmap" if mode == "roadmap" else "stated_change",
                       "release:0:category": "other"}
        return answers(request, choices=choices)

    result = run_case(sample, call, release_channels=("weights",))
    publication = result["publication_result"]
    assert publication["valid"] and publication["release_independent_valid"]
    findings = {f["observed_name"]: f for f in publication["release_findings"]}
    assert set(findings) == expected
    assert findings["Qwen4"]["assertions"][0]["access_channel"] == "weights"
    assert ("release_coverage_validation" in stages) == (mode in {"verified", "roadmap"})
    if mode == "verified":
        assert addition in findings["Coral Kit"]["assertions"][0]["source_excerpt"]


def test_grouped_proposal_rechecks_each_missing_subject_at_its_literal_sentence():
    from core.product_release_findings import expand_release_subjects
    from x_monitor.compressed_classifier import RELEASE_LIMITS

    primary = "We released Qwen4. We introduced Coral Kit. Cedar will be available next year."
    packet = extraction()["release_findings"]
    group = packet["findings"][0]
    group.pop("observed_name")
    group.update(subjects=["Qwen4", "Coral Kit", "Cedar"], source_item="post")
    group["assertions"][0].update(source_excerpt="We released Qwen4.", assertion_text="Qwen4 available")
    result = expand_release_subjects(packet, {"post": primary}, RELEASE_LIMITS)
    scoped = {f["observed_name"]: f["assertions"] for f in result["findings"]}
    assert scoped["Coral Kit"][0]["assertion_text"] == "We introduced Coral Kit."
    assert scoped["Coral Kit"][0]["access_channel"] is None
    assert scoped["Cedar"][0]["source_excerpt"] == "Cedar will be available next year."
    assert scoped["Cedar"][0]["effective"]["precision"] == "unknown"
    other = expand_release_subjects(packet, {"post": primary+" We cited Coral Kit last month."}, RELEASE_LIMITS)
    assert next(f for f in other["findings"] if f["observed_name"] == "Coral Kit")["assertions"] == []

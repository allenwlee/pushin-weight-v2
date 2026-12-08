import json
from copy import deepcopy

import pytest

from tests.test_compressed_classifier import answers, case, extraction
from x_monitor.compressed_classifier import RELEASE_LIMITS, run_case
from x_monitor.release_coverage import coverage_packet, reported_hosts

HOST = "Station Arc"
PASSAGE = "Avec Station Arc et Relay Studio, Qwen4 et Cèdre fonctionnent désormais sur les serveurs du client."
MODE = "sur les serveurs du client"


def edge(subject, excerpt=PASSAGE, host=HOST):
    return {"observed_name": subject, "novelty": "availability_update", "relationship_evidence": [
        {"relationship_kind": "available_on", "related_name": host, "source_locator": "post", "source_excerpt": excerpt},
    ]}


def test_common_host_requires_distinct_selected_sources_in_the_same_passage():
    passages = {"post": PASSAGE + "\nStation Arc supports Cèdre."}
    sources = [edge("Qwen4"), edge("Cèdre")]
    assert set(reported_hosts(passages, sources)) == {HOST}
    assert not reported_hosts(passages, sources[:1])
    assert not reported_hosts(passages, [sources[0], sources[0]])
    assert not reported_hosts(passages, [sources[0], edge("Cèdre", "Station Arc supports Cèdre.")])
    assert not reported_hosts(passages, [sources[0], edge("Cèdre", host="An unrelated host")])
    assert not reported_hosts(passages, [*sources, {"observed_name": HOST}])


@pytest.mark.parametrize(("mode", "expected_host", "expected_relation"), [
    ("newly enabled", True, True), ("role rejected", False, False), ("future", False, False),
    ("provider mislabeled as model", False, False), ("unsupported mode", False, False),
    ("companion rejected", True, False), ("featured model as companion", True, False),
])
def test_verified_host_deployment_extends_incumbents_without_transferring_their_identity(mode, expected_host, expected_relation):
    sample = case()
    sample["state"]["source_text"] += "\n" + PASSAGE
    raw = extraction()
    findings = []
    for name in ("Qwen4", "Cèdre"):
        base = deepcopy(raw["release_findings"]["findings"][0])
        base.update(edge(name))
        base["assertions"][0].update(source_excerpt=PASSAGE, assertion_text=PASSAGE)
        findings.append(base)
    raw["release_findings"]["findings"] = findings
    stages = []

    def call(provider, request, stage):
        stages.append(stage)
        if stage == "extraction":
            return raw
        if stage == "release_coverage":
            data = json.loads(request["messages"][1]["content"])
            assert data["shared_host_passages"][0]["offerings"] == ["Cèdre", "Qwen4"]
            return {"events": [], "shared_host_events": [{
                "name": HOST, "name_line": "post#1", "action_line": "post#1", "action": "fonctionnent désormais",
                "category": "other", "deployment_mode": "in an unseen location" if mode == "unsupported mode" else MODE,
                "companion": "Cèdre" if mode == "featured model as companion" else "Relay Studio",
            }]}
        choices = {}
        if stage == "release_coverage_validation":
            assert "operating environments" in request["questions"]["release:0:change_basis"]["instructions"]
            choices = {"release:0:novelty": "unresolved" if mode == "future" else "availability_update",
                       "release:0:change_basis": "other_subject" if mode == "role rejected" else "stated_change",
                       "release:0:category": "model-llm" if mode == "provider mislabeled as model" else "other"}
        result = answers(request, choices=choices)
        for key, response in result["answers"].items():
            if ":relationship:" in key:
                response["noul"] = .1 if mode == "companion rejected" and stage == "release_coverage_validation" else .9
        return result

    result = run_case(sample, call, release_channels=("api", "weights"))
    rows = {row["observed_name"]: row for row in result["publication_result"]["release_findings"]}
    assert {"Cèdre", "Qwen4"} <= set(rows)
    assert (HOST in rows) is expected_host
    assert "release_coverage" in stages
    if expected_host:
        host = rows[HOST]
        assert host["category"] == "other" and host["novelty"] == "availability_update"
        assert host["assertions"][0]["source_excerpt"] == PASSAGE
        assert bool(host.get("relationship_evidence")) is expected_relation
        if expected_relation:
            assert host["relationship_evidence"][0]["related_name"] == "Relay Studio"
            assert host["relationship_evidence"][0]["relationship_kind"] == "integrates_with"


def test_incidental_service_in_a_different_paragraph_cannot_supply_companion():
    p = {"post": PASSAGE + "\nOther Relay was benchmarked elsewhere."}
    selected = [edge("Qwen4"), edge("Cèdre")]
    response = {"events": [{"name": HOST, "name_line": "post#0", "action_line": "post#0", "action": "désormais",
                            "category": "other", "deployment_mode": MODE, "companion": "Other Relay"}]}
    packet = coverage_packet(response, p, selected, RELEASE_LIMITS, hosts=reported_hosts(p, selected))
    assert "relationship_evidence" not in packet["findings"][0]


def test_only_unique_independently_located_entities_can_be_sent_to_direction_review():
    p = {"post": PASSAGE}
    selected = [edge("Qwen4"), edge("Cèdre")]
    row = {"name": HOST, "name_line": "post#0", "action_line": "post#0", "action": "désormais",
           "category": "other", "deployment_mode": MODE}
    entities = [{"source": "post", "name": name, "evidence": excerpt} for name, excerpt in [
        ("Qwen4", "Qwen4"), ("Cèdre", "Cèdre"), ("Station", "Station Arc"), ("Relay Studio", "et Relay Studio"),
        ("Unseen", "Unseen"), ("serveurs", "serveurs for Qwen4"),
    ]]
    def packet(rows):
        output = coverage_packet({"events": [], "shared_host_events": [row]}, p, selected, RELEASE_LIMITS,
                                 hosts=reported_hosts(p, selected), entities=rows)
        return output["findings"][0].get("relationship_evidence")

    assert packet(entities)[0]["related_name"] == "Relay Studio"
    assert not packet([*entities, {"source": "post", "name": "client", "evidence": "du client"}])

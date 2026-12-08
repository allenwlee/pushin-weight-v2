import pytest

from core.linked_release_reports import linked_publication_packet
from tests.test_compressed_classifier import answers, case
from x_monitor.compressed_classifier import RELEASE_LIMITS, run_case

PAPER = 'We published our new paper "Portable Matrix Arithmetic".'
PROJECT = "We published our toolkit today. The complete toolkit is available to download."


@pytest.mark.parametrize(("text", "path", "name", "role"), [
    (PAPER, "notes/arith/blob/main/papers/new.pdf", "Portable Matrix Arithmetic", "publication"),
    (PROJECT, "notes/arith", "toolkit", "project"),
])
def test_native_link_and_authored_publication_survive_invalid_initial_extraction(text, path, name, role):
    link = "https://github.com/" + path
    body = text + " https://t.co/example"
    sample = case()
    sample["state"].update(source_text=body, release_reference_links={"https://t.co/example": link})
    stages = []

    def call(provider, req, stage):
        stages.append(stage)
        if provider == "ds":
            return {"entities": [], "release_findings": {"schema": "pulse-release-findings-v1", "findings": [{"broken": True}]}}
        choices = {"release:0:novelty": "new_release", "release:0:category": "other",
                   "release:0:change_basis": "stated_change"}
        if stage == "release_coverage_validation" and role == "publication":
            assert "document itself" in req["questions"]["release:0:novelty"]["instructions"]
        return answers(req, choices=choices, positive_keys={"release:0:reference:0:supported"})

    result = run_case(sample, call, release_channels=("weights", "source_code"))["publication_result"]
    found, = result["release_findings"]
    assert result["release_independent_valid"] and not result.get("release_unresolved")
    assert found["observed_name"] == name
    assert [(r["role"], r["url"]) for r in found["reference_evidence"]] == [(role, link)]
    assert all(f["source_excerpt"] in body for f in found["assertions"])
    assert all(f["effective_precision"] == "unknown" for f in found["assertions"])
    assert stages.count("release_coverage_validation") == 1


@pytest.mark.parametrize(("body", "urls"), [
    ('I read an old paper "Portable Matrix Arithmetic".', ["https://github.com/notes/arith/blob/main/new.pdf"]),
    (PAPER, ["https://github.com/notes/arith"]),
    (PAPER, ["https://github.com/notes/arith/blob/main/new.pdf", "https://example.com/unrelated"]),
    ("Our project is older; the complete toolkit is available to read.", ["https://github.com/notes/arith"]),
])
def test_native_citation_does_not_create_a_new_release(body, urls):
    tokens = {f"https://t.co/{i}": u for i, u in enumerate(urls)}
    assert linked_publication_packet(body+" "+" ".join(tokens), tokens, (), RELEASE_LIMITS, ("source_code",)) is None


@pytest.mark.parametrize("owned", [True, False])
def test_runnable_recipe_connects_the_executed_model_and_its_own_component(owned):
    heading = "new recipe update: elm-4.2 flash running at 25 tok/s on one device"
    attribution = "our" if owned else "a vendor's"
    part = f"• {attribution} cache patch: first-token time improved from 4 to 2 seconds"
    text = "\n\n".join([heading, "under the hood:\n" + part, "the whole recipe is open, one command to run:",
                        "https://t.co/src"])
    selected = [{"observed_name": "cache patch", "category": "other"}]
    packet = linked_publication_packet(text, {"https://t.co/src": "https://github.com/acorn/elm-recipe"},
                                       selected, RELEASE_LIMITS, ("source_code",))
    (item,) = packet["findings"]
    assert item["relationship_evidence"] == [{"relationship_kind":"runs", "related_name":"elm-4.2 flash",
                                             "source_locator":"post", "source_excerpt":heading}]
    assert (part in {a["source_excerpt"] for a in item["assertions"]}) is owned

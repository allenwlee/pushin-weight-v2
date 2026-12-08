"""Optional supplemental classifier passes degrade without discarding the paid primary result."""

import pytest

from x_monitor import compressed_classifier
from x_monitor.jev_classifier import JevPermanentError, JevRetryableError
from x_monitor.release_plan_editions import qualified_terms


def _case():
    publication = {"release_findings": [{"observed_name": "Alto Plan", "assertions": []}], "valid": True}
    return {"case_id": "2202001", "state": {}}, {"publication_result": publication, "request_stages": []}


@pytest.mark.parametrize("error", [JevRetryableError("429"), JevPermanentError("bad_request")])
def test_detail_validation_errors_keep_the_primary_findings(monkeypatch, error):
    import x_monitor.release_subscription_terms as terms

    case, result = _case()
    before = [dict(f) for f in result["publication_result"]["release_findings"]]
    monkeypatch.setattr(compressed_classifier, "_source_passages", lambda state: {"post": "Alto Plan added Scale."})
    monkeypatch.setattr(terms, "detail_request", lambda passages, findings, limit: {"model": "ds", "questions": {}})
    monkeypatch.setattr(compressed_classifier, "parse_extraction_response", lambda response: {"terms": {}})
    monkeypatch.setattr(terms, "prepare_details", lambda proposal, passages, findings, limits: ({"q1": {}}, {"q1": "?"}))
    monkeypatch.setattr(compressed_classifier, "_context_limits", lambda request: {"context_valid": True})

    def call(role, request, stage):
        if role == "jev":
            raise error
        return {}

    compressed_classifier._complete_subscription_terms(case, result, call, 512)
    assert result["publication_result"]["release_findings"] == before
    assert result["publication_result"]["valid"] is True


def test_rejected_detail_contract_keeps_the_primary_findings(monkeypatch):
    import x_monitor.release_subscription_terms as terms

    case, result = _case()
    before = [dict(f) for f in result["publication_result"]["release_findings"]]
    monkeypatch.setattr(compressed_classifier, "_source_passages", lambda state: {"post": "Alto Plan added Scale."})
    monkeypatch.setattr(terms, "detail_request", lambda passages, findings, limit: {"model": "ds", "questions": {}})
    monkeypatch.setattr(compressed_classifier, "parse_extraction_response", lambda response: {"terms": {}})
    monkeypatch.setattr(terms, "prepare_details", lambda proposal, passages, findings, limits: ({"q1": {}}, {"q1": "?"}))
    monkeypatch.setattr(compressed_classifier, "_context_limits", lambda request: {"context_valid": True})
    monkeypatch.setattr(compressed_classifier, "_decode", lambda response, verification: ({}, None))

    def apply(*args, **kwargs):
        raise ValueError("finding_name_not_supplied")

    monkeypatch.setattr(terms, "apply_details", apply)
    compressed_classifier._complete_subscription_terms(case, result, lambda role, request, stage: {"answers": {"q1": {}}}, 512)
    assert result["publication_result"]["release_findings"] == before


def test_changed_tier_requires_the_family_spelled_as_quoted():
    # The quote spells the family in lower case; the finding contract would reject a
    # republished "Alto" finding because that name is not in the cited passage.
    quote = "旧版 alto Pro 档 removed; 改版后 the Pro 档 keeps Scale."
    fields = qualified_terms("Alto legacy", quote, "post", {"removed": "Scale"})
    assert "changed_tier" not in fields
    spelled = qualified_terms("Alto legacy", quote.replace("alto", "Alto"), "post", {"removed": "Scale"})
    assert spelled.get("changed_tier") == {"family": "Alto", "edition": "Pro"}

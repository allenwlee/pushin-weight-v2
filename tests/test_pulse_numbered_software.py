"""The installation witness supplies the serial and the quoted creator supplies the software."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from core.product_release_numbered_software import (
    native_creator_evidence,
    numbered_packet,
    numbered_software,
    numbered_target,
    reviewed_numbered_context,
    same_unnumbered_creator,
    verified_numbered_project,
)
from x_monitor.compressed_classifier import RELEASE_LIMITS

NAME = "Fiche outil N°17"
SOURCE = "J’ai installé la Fiche outil N°17 de @atelier. Mon environnement est Écho."
QUOTE = "Reliez Écho à Orion pour composer une piste.\nJ’ai créé et publié cette Fiche outil pour installer cette fonction."
URL = "https://x.com/temoin/status/101"
NATIVE_QUOTE = "https://twitter.com/atelier/status/202"


def status():
    return SimpleNamespace(
        pk="101",
        text=SOURCE,
        quoted_text=QUOTE,
        tweet_url=URL,
        tweet_twitter_url=None,
        author_handle="temoin",
        native_author_id=None,
        quoted_status_id_id=None,
        quoted_author_handle=None,
        is_quote=None,
    )


def extraction():
    return {
        "entities": [
            {"source": "post", "name": NAME, "evidence": SOURCE},
            {"source": "post", "name": "Écho", "evidence": SOURCE},
            {"source": "context_0", "name": "Orion", "evidence": QUOTE},
        ]
    }


def selected():
    st = {
        "source_text": SOURCE,
        "context": [{"provenance": "stored_quote", "text": QUOTE}],
    }
    subject, packet = numbered_packet(st, extraction(), [], RELEASE_LIMITS)
    finding = reviewed_numbered_context(packet["findings"][0], "101", subject, True)
    for fact in finding["assertions"]:
        fact["source_locator"] = URL if fact["source_locator"] == "post" else None
    return subject, finding


def native_result():
    def record(status_id, user, handle, name, text):
        return {
            "rest_id": status_id,
            "core": {
                "user_results": {
                    "result": {
                        "rest_id": user,
                        "core": {"screen_name": handle, "name": name},
                    }
                }
            },
            "details": {"full_text": text},
        }

    post = record("101", "701", "temoin", "Témoin", SOURCE)
    quote = record("202", "702", "atelier", "L’Atelier", QUOTE)
    post["quoted_tweet_results"] = {"rest_id": "202", "result": quote}
    post["legacy"] = {"quoted_status_permalink": {"expanded": NATIVE_QUOTE}}
    return post


def html(*records):
    def embed(record):
        return "value:" + json.dumps(
            json.dumps(
                {
                    "data": {
                        "tweet_result_by_rest_id": {"rest_id": "101", "result": record}
                    }
                }
            )
        )

    return (
        "<html><script>" + ",".join(map(embed, records)) + "</script></html>"
    ).encode()


def test_numbered_release_keeps_each_attribution_and_requires_both_connection_roles():
    subject, finding = selected()
    assert subject.name == NAME and subject.connection == (
        "Reliez Écho à Orion pour composer une piste.",
        ("Orion", "Écho"),
    )
    assert [f["claim_kind"] for f in finding["assertions"]] == [
        "first_observed_usage",
        "source_stated_release",
        "release_context",
        "release_context",
    ]
    assert subject.serial not in finding["assertions"][1]["source_excerpt"]
    assert not same_unnumbered_creator(
        {
            "observed_name": subject.label,
            "category": "other",
            "assertions": [{"source_excerpt": SOURCE, "source_locator": "post"}],
        },
        subject,
    )
    scoped = {
        "observed_name": subject.label,
        "category": "other",
        "assertions": [{"source_excerpt": QUOTE, "source_locator": "context_0"}],
    }
    assert same_unnumbered_creator(scoped, subject)
    assert not same_unnumbered_creator({**scoped, "variant": "Basic"}, subject)
    finding["assertions"] = finding["assertions"][:2]
    assert reviewed_numbered_context(finding, "101", subject, False) == finding
    signed = native_creator_evidence(html(native_result()), status(), finding)
    assert (
        signed.creator_id,
        signed.quote_id,
        signed.quote_url,
        signed.connections,
    ) == ("702", "202", NATIVE_QUOTE, ())


@pytest.mark.parametrize(
    "change",
    [
        "extra serial",
        "quote repeats serial",
        "different generic",
        "no explicit number",
        "media locator",
        "missing witness",
        "missing release",
        "one author",
        "false original id",
        "different quote",
        "foreign quote URL",
        "conflicting duplicate",
        "uncredited creator",
    ],
)
def test_incomplete_or_contradictory_evidence_stays_unresolved(change):
    post = status()
    _, finding = selected()
    native = native_result()
    quoted = native["quoted_tweet_results"]["result"]
    others = []
    if change == "extra serial":
        post.text += " Fiche outil N°18"
    elif change == "quote repeats serial":
        post.quoted_text += " N°17"
    elif change == "different generic":
        post.quoted_text = post.quoted_text.replace("Fiche outil", "Guide")
    elif change == "no explicit number":
        finding["observed_name"] = "Fiche outil"
    elif change == "media locator":
        post.tweet_url += "/video/1"
    elif change == "missing witness":
        finding["assertions"] = finding["assertions"][1:]
    elif change == "missing release":
        finding["assertions"] = finding["assertions"][:1]
    elif change == "one author":
        quoted["core"]["user_results"]["result"]["rest_id"] = "701"
    elif change == "false original id":
        native["rest_id"] = "999"
    elif change == "different quote":
        quoted["details"]["full_text"] += " correction"
    elif change == "foreign quote URL":
        native["legacy"]["quoted_status_permalink"]["expanded"] = NATIVE_QUOTE.replace(
            "twitter.com", "elsewhere.test"
        )
    elif change == "conflicting duplicate":
        conflicting = deepcopy(native)
        conflicting["quoted_tweet_results"]["result"]["core"]["user_results"]["result"][
            "rest_id"
        ] = "703"
        others.append(conflicting)
    elif change == "uncredited creator":
        profile = quoted["core"]["user_results"]["result"]["core"]
        profile.update(screen_name="elsewhere", name="Other Builder")
        native["legacy"]["quoted_status_permalink"]["expanded"] = NATIVE_QUOTE.replace(
            "atelier", "elsewhere"
        )
    assert native_creator_evidence(html(native, *others), post, finding) is None


def test_unqualified_or_unrelated_quoted_software_and_redirects_are_skipped(
    monkeypatch,
):
    from core import release_publisher_recovery

    post = status()
    _, finding = selected()
    key = numbered_target(post, finding)
    assert key == ("numbered", URL, "")
    calls = []

    def archive(url, budget, max_requests, *, max_bytes):
        calls.append((url, max_requests, max_bytes))
        return html(native_result()), URL + "/photo/1", "text/html"

    monkeypatch.setattr(release_publisher_recovery, "_fetch_publisher_html", archive)
    assert verified_numbered_project(key, post, finding, object()) is None
    assert calls == [(URL, 1, 512 * 1024)]
    evidence = native_creator_evidence(
        html(native_result(), native_result()), post, finding
    )
    assert {v[0] for v in evidence.connections} == {"Écho", "Orion"}
    assert numbered_software(SOURCE, "Orion software does something else", NAME) is None
    assert (
        numbered_packet(
            {
                "source_text": SOURCE,
                "context": [{"provenance": "local_parent", "text": QUOTE}],
            },
            extraction(),
            [],
            RELEASE_LIMITS,
        )
        is None
    )


def test_bystander_mention_is_not_a_creator_credit():
    from core.product_release_numbered_software import _names_creator

    assert not _names_creator(
        "I tried Maya’s Tool #5 and @another said hello.",
        "Tool #5",
        "another",
        "Other Person",
    )
    assert _names_creator(
        "I installed Maya’s Tool #5 today.", "Tool #5", "maker", "Maya ✨"
    )


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("witnessed", [False, True, "retained"])
def test_saved_selection_resolves_native_creator_and_holds_distinct_endpoint_claims(
    monkeypatch, witnessed
):
    from datetime import timedelta
    from hashlib import sha256

    import httpx
    from django.utils import timezone

    from core import models
    from core.classified_product_releases import (
        persist_release_only,
        read_publication_findings,
    )
    from core.collection_budgets import invocation_budget
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_findings import SCHEMA, parse_release_findings
    from core.product_release_project_evidence import recover_source_project
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch
    from monitor.cycle import _classification_tracked_brand_catalog
    from x_monitor.attribution import _tracked_brand_catalog

    if witnessed:
        import sys

        module = sys.modules[__name__]
        monkeypatch.setattr(
            module,
            "SOURCE",
            "J’ai lancé la Fiche outil N°17 de @atelier avec Sable, qui a installé Lyre. Sable est un assistant dans Écho.",
        )
        raw = extraction()
        raw["entities"].extend(
            {"source": "post", "name": name, "evidence": SOURCE}
            for name in ("Sable", "Lyre")
        )
        monkeypatch.setattr(module, "extraction", lambda: raw)
    post = models.Post.objects.create(
        tweet_id="101",
        text=SOURCE,
        quoted_text=QUOTE,
        author_handle="temoin",
        tweet_url=URL,
        created_at=timezone.now(),
    )
    brand, _ = models.Brand.objects.get_or_create(
        pk="industry", defaults={"display_name": "Industry"}
    )
    models.PostBrand.objects.create(post=post, brand=brand)
    models.PostEnrichmentState.objects.create(
        post=post,
        classification_status="succeeded",
        claim_run_id="fixture",
        claim_expires_at=timezone.now() + timedelta(minutes=5),
    )
    context = [{"provenance": "stored_quote", "text": QUOTE}]
    subject, packet = numbered_packet(
        {"source_text": SOURCE, "context": context}, extraction(), (), RELEASE_LIMITS
    )
    (normalized,) = parse_release_findings(
        packet,
        source={"kind": "post", "id": post.pk},
        passages={"post": SOURCE, "context_0": QUOTE},
        allowed_channels=(),
        limits=RELEASE_LIMITS,
    )
    # This worker fixture starts with the independently accepted finding; change_kind belongs to voter input.
    normalized.pop("change_kind")
    roles = {"Lyre": "installed", "Écho": "environment", "Sable": "installer"}
    votes = {
        f"release:0:witness_role:{i}": {"valid": True, "assigned": roles[name]}
        for i, name in enumerate(subject.witness_entities)
    }
    finding = reviewed_numbered_context(
        normalized, post.pk, subject, approved=True, votes=votes if witnessed else None
    )
    catalog = _tracked_brand_catalog(
        [], [{"tracked_brand_catalog": _classification_tracked_brand_catalog()}]
    )
    tweet = {
        "tweet_id": post.pk,
        "text": SOURCE,
        "author_handle": post.author_handle,
        "context": context,
        "brand_ids": [brand.pk],
        "_classification_catalog_revision": catalog["revision"],
        "tracked_brand_catalog": catalog["brands"],
    }
    assert persist_release_only(
        post_id=post.pk,
        tweet=tweet,
        targeted=True,
        model="fixture",
        run_id="fixture",
        result={
            "release_only": True,
            "valid": False,
            "release_findings_version": SCHEMA,
            "release_findings": [finding],
        },
    )
    (selected,) = read_publication_findings(post.pk)
    anchor = models.EventDossierClaim.objects.get(pk=selected["anchor_claim_id"])
    dossier = anchor.event_dossier_source.event_dossier
    assert resolve_saved_release_finding(claim_id=anchor.pk)["product_id"] is None
    calls = []
    response = html(native_result())

    def fetch(url, *, max_requests, max_bytes, deadline):
        calls.append((url, max_requests, max_bytes))
        return response, url, "text/html"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch)
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: pytest.fail(str(req.url)))
    ) as client:
        if witnessed == "retained":
            # Before the new vocabulary, the authentic archived witness on this Product had no typed install edge.
            from dataclasses import replace

            from core import product_release_project_evidence as projects

            capture = projects.record_numbered_sources
            with monkeypatch.context() as prior:
                prior.setattr(
                    projects,
                    "record_numbered_sources",
                    lambda identity, native: capture(
                        identity, replace(native, witnessed_install=None)
                    ),
                )
                prior.setattr(projects, "_record_project_details", lambda *args: False)
                assert recover_release_publisher(
                    dossier,
                    client=client,
                    now=timezone.now(),
                    budget=invocation_budget(client),
                )
            assert recover_source_project(
                anchor, selected["finding"], SimpleNamespace(remaining=0)
            )
        else:
            assert recover_release_publisher(
                dossier,
                client=client,
                now=timezone.now(),
                budget=invocation_budget(client),
            )
        assert not recover_source_project(
            anchor, selected["finding"], invocation_budget(client)
        )
    assert calls == [(URL, 1, 512 * 1024)]
    product = models.Product.objects.get(
        pk=resolve_saved_release_finding(claim_id=anchor.pk)["product_id"]
    )
    assert (
        product.display_name,
        product.product_type.code,
        product.brand_id,
        product.publisher_account_id,
    ) == (NAME, "other", None, None)
    claims = dossier.sources.get(post=post).claims.filter(
        extraction_version="pulse-numbered-creator-v1"
    )
    assert claims.count() == 4
    assert set(claims.values_list("source_archive__content_sha256", flat=True)) == {
        sha256(response).hexdigest()
    }
    assert set(claims.values_list("reported_product_id", flat=True)) == {product.pk}
    usage = claims.get(claim_kind_reference__code="first_observed_usage")
    assert usage.source_locator == URL
    if witnessed is True:
        assert (usage.reported_relationship_type.code, usage.related_offering_name) == (
            "installs",
            "Lyre",
        )
    else:
        assert usage.reported_relationship_type_id is None
    all_claims = dossier.sources.get(post=post).claims
    if witnessed:
        edges = all_claims.filter(reported_relationship_type__code="installs")
        assert set(edges.values_list("related_offering_name", "source_locator")) == {
            ("Lyre", URL)
        }
        assert (
            edges.filter(
                reported_product_id=product.pk,
                source_archive_id=usage.source_archive_id,
            ).count()
            == 1
        )
    if witnessed == "retained":
        assert (
            all_claims.get(
                extraction_version="pulse-witnessed-install-v1"
            ).source_locator
            == URL
        )
    assert (
        claims.get(claim_kind_reference__code="source_stated_release").source_locator
        == NATIVE_QUOTE
    )
    assert set(
        claims.filter(
            reported_relationship_type__code="integrates_with",
            source_locator=NATIVE_QUOTE,
        ).values_list("related_offering_name", flat=True)
    ) == {"Écho", "Orion"}
    assert not models.Product.objects.filter(
        display_name__in=("Écho", "Orion")
    ).exists()
    post.refresh_from_db()
    assert post.native_author_id is None and post.quoted_status_id_id is None


@pytest.mark.parametrize(
    "roles, expected",
    [
        (("installed", "installer", "environment"), "Lyre"),
        (("installed", "installed", "environment"), None),
        (("installed", "uncertain", "environment"), None),
        (("incidental", "installer", "environment"), None),
        (("installed", "installer", None), None),
    ],
)
def test_witnessed_install_requires_a_unique_verified_source_role(roles, expected):
    from dataclasses import replace

    subject, original = selected()
    subject = replace(
        subject,
        witness_entities=("Lyre", "Sable", "Écho"),
        witness_text="J'ai mis en route Fiche outil N°17 avec Sable dans Écho, et Lyre a été installée.",
    )
    votes = {
        f"release:0:witness_role:{i}": {"valid": role is not None, "assigned": role}
        for i, role in enumerate(roles)
    }
    result = reviewed_numbered_context(
        original, "101", subject, approved=False, votes=votes
    )
    edges = result.get("relationship_evidence") or []
    assert [
        (edge["relationship_kind"], edge["related_name"], edge["source_locator"])
        for edge in edges
    ] == ([("installs", expected, "post")] if expected else [])
    assert result["assertions"] == original["assertions"]

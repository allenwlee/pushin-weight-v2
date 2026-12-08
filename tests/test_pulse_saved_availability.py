"""An upload list identifies exact model Products without dating their launch."""

import pytest

HEADER = "Currently uploading the following models to Huggingface:"
NAMES = (
    "Velqora-38M-Base",
    "Velqora-38M-Instruct",
    "Velqora-40M-Base",
    "Velqora-40M-Instruct",
)


def finding(name):
    return {
        "observed_name": name,
        "category": "model-llm",
        "novelty": "availability_update",
        "issuer_evidence": {"relation": "source_author", "source_excerpt": HEADER},
        "assertions": [{"claim_kind": "availability", "source_excerpt": HEADER}],
    }


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("item_excerpt", [False, True])
def test_publisher_upload_list_names_each_exact_model(name, item_excerpt):
    from core.product_availability_identity import names_uploaded_model

    f = finding(name)
    if item_excerpt:
        f["issuer_evidence"]["source_excerpt"] = name
        f["assertions"][0]["source_excerpt"] = name
    assert names_uploaded_model(HEADER + "\n" + "\n".join(NAMES), f)


@pytest.mark.parametrize(
    ("header", "text", "name"),
    [
        (HEADER, "Velqora-38M-Base-GGUF", "Velqora-38M-Base"),
        (
            HEADER,
            "Velqora-40M-Base\n\nTraining base:\nVelqora-38M-Base",
            "Velqora-38M-Base",
        ),
        (HEADER, "Velqora-40M-Base\nBuilt on:\nVelqora-38M-Base", "Velqora-38M-Base"),
        (
            "Not currently uploading the following models:",
            "Velqora-38M-Base",
            "Velqora-38M-Base",
        ),
        ("Tomorrow we will upload:", "Velqora-38M-Base", "Velqora-38M-Base"),
        ("Models I use:", "Velqora-38M-Base", "Velqora-38M-Base"),
    ],
)
def test_upload_evidence_cannot_leak_to_another_model_or_claim(header, text, name):
    from core.product_availability_identity import names_uploaded_model

    f = finding(name)
    f["issuer_evidence"]["source_excerpt"] = header
    f["assertions"][0]["source_excerpt"] = header
    assert not names_uploaded_model(header + "\n" + text, f)


@pytest.fixture
def velqora_evidence():
    import json
    from pathlib import Path

    from django.core.management import call_command

    from core import models
    from core.product_release_dossiers import persist_classified_release_findings
    from core.shared_vocabulary import seed_shared_vocabulary

    call_command("seed_i18n_labels", verbosity=0)
    seed_shared_vocabulary(
        catalogues=(
            "product_types",
            "affiliation_types",
            "event_kinds",
            "event_claim_kinds",
            "release_maturities",
            "release_access_channels",
            "release_availability_states",
        )
    )
    data = json.loads(
        (Path(__file__).parent / "fixtures/pulse-velqora-availability.json").read_text()
    )
    models.Brand.objects.get_or_create(nickname=data["brand"]["nickname"])
    models.Account.objects.create(**data["account"])
    models.Role.objects.get_or_create(pk="official")
    models.BrandAccount.objects.create(**data["official_link"])
    for post_data in data["posts"]:
        post = models.Post.objects.create(**post_data)
        models.PostBrand.objects.create(post=post, brand_id="mono-ai-studio")
        models.PostEnrichmentState.objects.create(
            post=post, classification_status="succeeded"
        )
    for row in data["judgments"]:
        models.PostBrandClassificationJudgment.objects.create(**row)
    models.PostBrandClassificationState.objects.create(**data["original_feed"])
    for publication in data["publications"]:
        persist_classified_release_findings(**publication)
    return [post["tweet_id"] for post in data["posts"]]


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("original_first", [True, False])
def test_saved_velqora_publications_reuse_four_products(
    velqora_evidence, original_first
):
    from core import models
    from core.product_release_detection_queue import drain_posts, enqueue_posts
    from core.pulse_readers import release_page

    original, follow_up = velqora_evidence
    order = [original, follow_up] if original_first else [follow_up, original]
    product_keys = set()
    for post in order * 2:
        enqueue_posts([post])
        result = drain_posts(post_ids=[post], classified_only=True)
        assert (
            result["processed"] == 1 and result["failed"] == result["unresolved"] == 0
        )
        keys = set(
            models.Product.objects.filter(brand_id="mono-ai-studio").values_list(
                "product_key", flat=True
            )
        )
        assert len(keys) == 4
        assert not product_keys or product_keys == keys
        product_keys = keys
    for post in order:
        edges = models.PostBrandProduct.objects.filter(post_id=post)
        assert set(edges.values_list("observed_name", flat=True)) == set(NAMES)
        assert set(edges.values_list("product__product_key", flat=True)) == product_keys
    for edge in models.PostBrandProduct.objects.filter(post_id=follow_up):
        publisher_claim = models.EventDossierClaim.objects.get(
            pk=edge.source_evidence["publisher_finding_claim_id"]
        )
        assert publisher_claim.event_dossier_source.post_id == original
    cards = [c for c in release_page()["entries"] if c["name"] in NAMES]
    assert len(cards) == 4
    from core.release_chart_handoff import resolve_release

    for card in cards:
        assert card["novelty"] == "availability_update"
        assert card["product_key"] in {str(key) for key in product_keys}
        with pytest.raises(
            ValueError, match="Release has no unique qualified P2 product and milestone"
        ):
            resolve_release(card["id"])
    assert not models.SourceSubjectMapping.objects.filter(
        subject__product_id__in=product_keys
    ).exists()


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "scenario", ["other_product_kind", "unverified_author", "changed_quote"]
)
def test_saved_upload_needs_unambiguous_compatible_evidence(velqora_evidence, scenario):
    from core import models
    from core.product_release_detection_queue import drain_posts, enqueue_posts

    _, follow_up = velqora_evidence
    if scenario == "other_product_kind":
        models.Product.objects.create(
            display_name=NAMES[0],
            brand_id="mono-ai-studio",
            product_type=models.ProductType.objects.get(code="agent"),
        )
    elif scenario == "unverified_author":
        models.BrandAccount.objects.filter(brand_id="mono-ai-studio").delete()
    else:
        models.Post.objects.filter(pk=follow_up).update(
            quoted_status_id_id=None, quoted_text="Unrelated model"
        )
    enqueue_posts([follow_up])
    result = drain_posts(post_ids=[follow_up], classified_only=True)
    assert result["processed"] == 1 and result["failed"] == 0
    assert result["unresolved"] == (1 if scenario == "other_product_kind" else 4)
    assert not models.PostBrandProduct.objects.filter(
        post_id=follow_up, observed_name=NAMES[0]
    ).exists()


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "case", ["actual", "planned", "reporter", "sibling", "after_report"]
)
def test_saved_weights_delivery_is_a_separate_pulse_date(settings, monkeypatch, case):
    from datetime import UTC, date, datetime

    import httpx
    from django.utils import timezone

    from core import models
    from core.event_dossiers import ProductReleaseInput, add_claim, attach_source
    from core.pulse_readers import _dates
    from core.release_chart_collection import collect_due_release_metrics
    from core.release_chart_handoff import resolve_release
    from core.release_provider_identity import bind_hf_publisher
    from tests.product_factory import product_type_fields
    from tests.test_event_dossiers import claim, dossier, review

    settings.BENCHMARK_COLLECTION_ENABLED = False
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    monkeypatch.setattr("core.release_catalog_discovery.CATALOGS", {})
    brand, _ = models.Brand.objects.get_or_create(nickname="moonshot_kimi")
    bind_hf_publisher(brand.pk, "moonshotai", "https://huggingface.co/moonshotai")
    model = "Kimi K3.1 Pro"
    product = models.Product.objects.create(
        brand=brand,
        display_name=model,
        **product_type_fields(models.Product, "model-llm"),
    )
    publisher = models.Account.objects.create(
        author_id="1863959670169501696", handle="Kimi_Moonshot"
    )
    reporter = models.Account.objects.create(
        author_id="2103747262266347520", handle="newsroom"
    )
    official_role, _ = models.Role.objects.get_or_create(pk="official")
    models.BrandAccount.objects.create(
        brand=brand, account=publisher, role=official_role
    )
    event = dossier("kimi-weights-launch")
    launch_day = date(2026, 10, 23)
    launch = claim(
        event,
        key="original-launch",
        effective_date=launch_day,
        effective_precision="day",
    )
    review(
        event,
        launch,
        review_state="confirmed",
        product_release=ProductReleaseInput(
            observed_name=model,
            product_key=product.product_key,
            disclosure_state="announced",
            availability_state="available",
        ),
    )
    plan = add_claim(
        launch.event_dossier_source_id,
        claim_kind="availability",
        scope_key="planned-weights",
        assertion_text="We will release the weights on Nov 4",
        source_excerpt="We will release the weights on Nov 4",
        access_channel="weights",
        effective_precision="unknown",
        extraction_version="classifier",
    )
    report = models.Post.objects.create(
        tweet_id="2119405957600116873",
        author=reporter,
        created_at=datetime(2026, 11, 8, tzinfo=UTC),
        text="Moonshot shipped Kimi K3.1 Pro's weights on Nov 4, as promised.",
    )
    report_source = attach_source(event.pk, post_id=report.pk)
    add_claim(
        report_source.pk,
        claim_kind="release_context",
        scope_key="pulse-novelty-v1:saved-new",
        assertion_text="new_release",
        source_excerpt=report.text,
        extraction_version="retained",
    )
    models.PostBrandProduct.objects.create(
        post=report,
        product=product,
        brand=brand,
        observed_name=model,
        verification_policy_version="exact-catalog-match-v1",
    )
    posted = datetime(2026, 11, 4, 16, 0, 35, tzinfo=UTC)
    line = (
        "Releasing the model weights of "
        + (model + " Turbo" if case == "sibling" else model)
        + ": https://t.co/tJXcYUeSCj"
    )
    if case == "planned":
        line = "We will be releasing the model weights of Kimi K3.1 Pro tomorrow."
    actual = models.Post.objects.create(
        tweet_id="2118010528123773297",
        author=reporter if case == "reporter" else publisher,
        author_handle="newsroom" if case == "reporter" else "Kimi_Moonshot",
        text=line + "\nWe'll keep advancing open intelligence.",
        entities={
            "urls": [
                {
                    "url": "https://t.co/tJXcYUeSCj",
                    "expanded_url": "https://huggingface.co/moonshotai/Kimi-K3.1-Pro",
                }
            ]
        },
        created_at=datetime(2026, 11, 9, tzinfo=UTC)
        if case == "after_report"
        else posted,
    )

    def respond(request):
        if request.url.path == "/api/models/moonshotai/Kimi-K3.1-Pro":
            return httpx.Response(
                200,
                json={
                    "id": "moonshotai/Kimi-K3.1-Pro",
                    "author": "moonshotai",
                    "_id": "6adc751474207f6405821817",
                    "private": False,
                    "createdAt": "2026-10-24T01:00:00Z",
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        for _ in range(2):
            result = collect_due_release_metrics(client=client, confirm_identities=True)
            assert result["selected"] == 1
    dates = models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier=event,
        claim_kind_reference__code="availability",
        release_access_channel_reference__code="weights",
    )
    assert dates.filter(pk=plan.pk, effective_precision="unknown").exists()
    delivered = dates.filter(event_dossier_source__post=actual)
    if case == "actual":
        assert list(
            delivered.values_list(
                "effective_precision", "effective_at", "source_excerpt"
            )
        ) == [("datetime", posted, line)]
        assert any(
            r["kind"] == "availability" and r["access_channel"] == "weights"
            for r in _dates([event.pk], timezone.now())[event.pk]
        )
    else:
        assert not delivered.exists()
    product.refresh_from_db()
    assert product.repo_id == ("moonshotai/Kimi-K3.1-Pro" if case == "actual" else None)
    assert resolve_release(event.pk).date == launch_day
    assert models.EventDossier.objects.count() == 1
    assert (
        report_source.claims.get(scope_key="pulse-novelty-v1:saved-new").assertion_text
        == "new_release"
    )


@pytest.mark.parametrize("weights, expected", [
    ("https://huggingface.co/tencent/Hy4", True),
    ("https://huggingface.co/AngelSlim/Hy4-GGUF", False),
    ("https://huggingface.co/OtherLab/Hy4", False),
    ("https://huggingface.co/spaces/tencent/Hy4", False),
])
def test_labeled_open_weights_link_is_distinct_from_sibling_and_demo(weights, expected):
    from types import SimpleNamespace

    from core.product_availability_identity import _weights_delivery_excerpt

    opening = "Today, we’re releasing the open weights for Hy4."
    post = SimpleNamespace(text=opening + "\nWeights: https://t.co/w\nGGUF：https://t.co/q\nBase model: https://t.co/base",
        entities={"urls": [{"url": "https://t.co/w", "expanded_url": weights},
                           {"url": "https://t.co/q", "expanded_url": "https://huggingface.co/AngelSlim/Hy4-GGUF"},
                           {"url": "https://t.co/base", "expanded_url": "https://huggingface.co/tencent/Hy4"}]})
    assert _weights_delivery_excerpt(post, "Hy4", repo_id="tencent/Hy4") == (opening if expected else None)

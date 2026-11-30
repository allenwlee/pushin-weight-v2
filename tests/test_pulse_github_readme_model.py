import base64
from datetime import date

import httpx
import pytest

from core import models
from core.product_release_acquisition import (
    execute_github_repository,
    execute_hf_name_search,
    queue_github_repository,
)
from core.product_release_pipeline import persist_source
from core.product_release_sources import stored_posts
from scripts.benchmark_download_collector.sources import Budget

README = """# RealDenseFace
  State Key Lab of CAD&amp;CG, Zhejiang University
  <a href="https://huggingface.co/spaces/LinzhouLi/RealDenseFace">Demo</a>
  <a href="https://huggingface.co/LinzhouLi/RealDenseFace"><img alt="Hugging Face Models"></a>
  <a href="https://huggingface.co/datasets/LinzhouLi/RealDenseFace-Ava256">Dataset</a>
- **2026-11-03**: Hugging Face Demo released.
- **2026-10-27**: Model weights and training data (Ava256) released on Hugging Face.
- **2026-08-12**: Inference and fitting code with pretrained models released.
- **2026-08-11**: Paper and project page released.
"""


@pytest.mark.django_db(transaction=True)
@pytest.mark.requires_postgres
def test_exact_github_readme_drives_native_hf_receipt_without_promoting_a_brand(settings):
    from core.product_release_github_readme import recover_model_link
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.DataSource.objects.get_or_create(pk="hf", defaults={"name": "HF", "source_type": "model_adoption"})
    repo = "LinzhouLi/RealDenseFace"
    post = models.Post.objects.create(tweet_id="readme-exact", text=f"We release RealDenseFace at https://github.com/{repo}")
    persist_source(stored_posts([post.pk])[0])
    lead = models.EventDossierClaim.objects.get(scope_key__startswith="github_repo_lead:")
    dossier = lead.event_dossier_source.event_dossier
    revision = "a" * 40
    def response(request):
        if request.url.path.endswith("/commits"):
            return httpx.Response(200, json=[{"sha": revision}])
        if request.url.path.endswith("/contents/README.md"):
            assert request.url.params["ref"] == revision
            return httpx.Response(200, json={"type": "file", "encoding": "base64",
                "size": len(README.encode()), "content": base64.b64encode(README.encode()).decode()})
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"id": 42, "full_name": repo, "private": False,
                "owner": {"id": 17, "login": "LinzhouLi", "type": "User"}})
        assert request.url.path == "/api/models/" + repo
        return httpx.Response(200, json={"id": repo, "author": "LinzhouLi", "private": False,
            "downloads": 0, "likes": 1, "createdAt": "2026-10-27T00:00:00Z"})

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        execute_github_repository(queue_github_repository(lead.pk).pk, client=client)
        budget = Budget(client, max_requests=2, max_seconds=30)
        assert recover_model_link(dossier, "RealDenseFace", budget)
        hf = models.CollectionJob.objects.get(source_id="hf", targets__target_role="exact_model")
        assert hf.targets.get().native_identifier == repo
        assert execute_hf_name_search(hf.pk, client=client)["outcome"] == "found"
        assert not recover_model_link(dossier, "RealDenseFace", budget)
        assert execute_hf_name_search(hf.pk, client=client)["physical_requests"] == 0

    product = models.Product.objects.get(repo_id=repo)
    assert product.downloads == 0 and product.likes == 1 and product.brand_id is None
    obs = models.CollectionObservation.objects.get(product=product, projection_kind="hf-release-exact-v1")
    assert obs.source_identifier == repo and obs.inputs.get().input_request.http_status == 200
    claims = models.EventDossierClaim.objects.filter(extraction_version="pulse-github-readme-v1")
    assert {(c.effective_date, c.release_access_channel_reference.code) for c in claims if c.effective_date} == {
        (date(2026, 11, 3), "hosted_app"), (date(2026, 10, 27), "weights"), (date(2026, 8, 12), "source_code"),
    }
    assert claims.filter(source_excerpt__contains="State Key Lab", reported_brand_id__isnull=True).exists()
    assert not models.BrandAccount.objects.exists()


@pytest.mark.parametrize("body", [
    '<a href="https://huggingface.co/spaces/LinzhouLi/RealDenseFace">Models</a>',
    '[Models](https://huggingface.co/datasets/RealDenseFace)',
    '[Base model](https://huggingface.co/Elsewhere/RealDenseFace)',
    '[Models](https://huggingface.co/Elsewhere/RealDenseFace-v2)',
    '[Models](https://huggingface.co/First/RealDenseFace) [Weights](https://huggingface.co/Second/RealDenseFace)',
])
def test_readme_rejects_demo_dataset_base_wrong_version_and_conflicting_models(body):
    from core.product_release_github_readme import readme_model
    assert readme_model(body, "RealDenseFace") is None

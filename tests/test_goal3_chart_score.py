"""Replay the three archived search results up to the ordinary worker's input.

The post and search-call fields are native captures. The same fixture includes
later findings for Goal 2. This intake control consumes only the search inputs.
The separately recorded chart comparison measures arrivals at the reader.
"""

import json
from pathlib import Path

import pytest
from django.utils import timezone

from core import models
from monitor import cycle
from monitor.enrichment_queue import scheduled_due_q

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/goal2-three-posts.json"


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_three_archived_chart_cases_enter_the_ordinary_enrichment_queue():
    packets = json.loads(FIXTURE.read_text())["posts"]
    runner = cycle.CycleRunner(cycle_kind="scheduled")
    enabled = cycle._resolve_enabled_models(runner.cfg)
    existing_brands = set(models.Brand.objects.values_list("pk", flat=True))
    models.Brand.objects.bulk_create([
        models.Brand(nickname=brand, display_name=brand)
        for brand in enabled if brand not in existing_brands
    ])
    catalog = FIXTURE.with_name("goal3-intake-keywords.jsonl")
    for row in map(json.loads, catalog.read_text().splitlines()):
        if row["brand"] not in enabled:
            continue
        if row["kind"] == "keyword":
            models.BrandKeyword.objects.get_or_create(
                brand_id=row["brand"], pattern=row["pattern"],
                defaults={"is_regex": row["regex"], "is_primary": row["primary"]},
            )
        else:
            models.BrandSearchTerm.objects.get_or_create(brand_id=row["brand"], term=row["pattern"])
    index = cycle._build_brand_index(enabled)
    terms = cycle._load_brand_search_terms()
    calls = {call.call_id: call for call in runner._plan_calls()}
    expected_targets = {
        "2127385288611946560": {"inclusionai"},
        "2127468215970271595": {"nemo_megatron", "deepseek"},
        "2127428761167470771": {"minimax"},
    }
    assert set(packets) == set(expected_targets)
    for post_id, packet in packets.items():
        intake = packet["archived_intake"]
        item = {**packet["post"], **intake["post_fields"]}
        call = calls[intake["call_id"]]
        runner._attribute_items([item], index, terms)
        discovery = runner._mark_discovery_items(call, [item])
        assert (discovery or not item.get("_unattributed")) and not cycle._excluded_by_call(item, call)
        _, inserted, updated, _, failed, *_ = runner._persist_call_page(call, [item])
        assert (inserted, updated, failed) == (1, 0, 0)
        assert item["_db_committed_at"]
        targets = models.PostBrand.objects.filter(post_id=post_id).values_list("brand_id", flat=True)
        assert set(targets) == expected_targets[post_id]
        post = models.Post.objects.get(pk=post_id)
        assert (post.native_author_id, post.lang) == (item["author_id"], item["lang"])

    queued = models.PostEnrichmentState.objects.filter(scheduled_due_q(timezone.now()), post_id__in=packets)
    assert set(queued.values_list("post_id", flat=True)) == set(packets)
    assert not models.EventDossierClaim.objects.filter(event_dossier_source__post_id__in=packets).exists()


@pytest.mark.parametrize("run_number", [1, 2])
def test_three_archived_reports_open_fresh_same_product_charts(run_number):
    """Opt-in full process replay; its private fixture holds the original provider responses."""
    import os
    import subprocess
    import sys
    from datetime import datetime, timedelta
    from uuid import uuid4

    if os.environ.get("PULSE_GOAL3_REPLAY") != "1":
        pytest.skip("Set PULSE_GOAL3_REPLAY=1 on the host with the recorded classifier responses")
    fixture = Path.home() / ".local/share/pushinweight/goal3-20261203/replay"
    run = fixture / "runs" / f"case-{run_number}-{uuid4().hex}"
    subprocess.run([sys.executable, str(fixture / "run.py"), str(run)], cwd=ROOT, check=True, timeout=1250)
    intake = json.loads((run / "intake.json").read_text())
    score = json.loads((run / "final-score.json").read_text())
    visits = [json.loads(line) for line in (run / "browser.jsonl").read_text().splitlines()]
    repos = {
        "2127385288611946560": "inclusionAI/Ming-Image-0.2-Design",
        "2127468215970271595": "jingyaogong/minimind-3",
        "2127428761167470771": "llamaindex/OCRia-nano-1",
    }
    assert set(intake) == set(score) == set(repos)
    for post, repo in repos.items():
        first, = score[post]["visible_measurements"]
        start = datetime.fromisoformat(intake[post])
        assert first["source"].casefold() == repo.casefold()
        assert any(
            visit.get("http") == 200 and visit["post"] == post and visit["event"] == first["event"]
            and visit["product"] == first["product"] and item["text"] == first["render"]
            and str(item["reading"]["value_id"]) == first["metric"]
            and item["reading"]["value"] == first["value"]
            and start <= datetime.fromisoformat(item["reading"]["observed_at"])
            <= datetime.fromisoformat(visit["seen"]) <= start + timedelta(minutes=15)
            for visit in visits for item in visit.get("readings", ())
        ), (post, repo, run)

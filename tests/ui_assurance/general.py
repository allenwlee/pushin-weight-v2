"""General's separate assurance declaration preserves the existing Pro model."""

import hashlib
import json
from pathlib import Path

from bridgewright.assurance.contracts import AssuranceDeclaration, AssuranceEvidence
from bridgewright.assurance.engine import control_model_digest

ROOT = Path(__file__).resolve().parents[2]
DECLARATION_PATH = ROOT / "tests/fixtures/ui_assurance/general-declaration.json"


def product_identity():
    paths = [
        ROOT / "core/models.py",
        ROOT / "core/materializations.py",
        ROOT / "core/migrations/0244_home_sentiment_masks.py",
        ROOT / "core/migrations/0245_home_sentiment_recent_boundary.py",
        ROOT / "core/migrations/0246_home_classification_masks.py",
        ROOT / "core/migrations/_home_classification_masks_v3.py",
        ROOT / "core/migrations/_home_sentiment_masks_v1.py",
        ROOT / "core/chart_engine.py",
        ROOT / "core/release_chart_handoff.py",
        ROOT / "core/chart_engine_view.py",
        ROOT / "core/benchmark_forecast_inputs.py",
        ROOT / "core/classification_contract.py",
        ROOT / "core/intelligence_readers.py",
        ROOT / "core/job_vocabulary.py",
        ROOT / "core/job_vocabulary_v1.py",
        ROOT / "monitor/post_artifacts.py",
        ROOT / "monitor/views.py",
        ROOT / "monitor/home_count_summary.py",
        ROOT / "monitor/home_sentiment_counts.py",
        ROOT / "monitor/filter_constants.py",
        ROOT / "monitor/management/commands/refresh_materializations.py",
        ROOT / "monitor/each_chart_facts.py",
        ROOT / "monitor/templates/monitor/home.html",
        ROOT / "monitor/templates/monitor/_cyber_quan_sprite.html",
        ROOT / "project/settings.py",
        ROOT / "project/locale_cookie.py",
        ROOT / "project/revision.py",
        ROOT / "pyproject.toml",
        ROOT / "uv.lock",
        ROOT / "monitor/general_readers.py",
        ROOT / "monitor/general_budget.py",
        ROOT / "monitor/prepared_reader_components.py",

        ROOT / "monitor/general_views.py",
        ROOT / "monitor/original_content.py",
        ROOT / "monitor/original_content_readers.py",
        ROOT / "monitor/editorial/config.py",
        ROOT / "monitor/editorial/readers.py",
        ROOT / "monitor/editorial/views.py",
        ROOT / "config/editorial.yaml",
        ROOT / "monitor/content_readers.py",
        ROOT / "monitor/content_views.py",
        ROOT / "monitor/urls.py",
        ROOT / "monitor/templates/monitor/general.html",
        ROOT / "monitor/templates/monitor/_reader_asset_recovery.html",
        ROOT / "monitor/templates/monitor/chatter.html",
        *sorted((ROOT / "monitor/templates/monitor/general").glob("*.html")),
        *sorted((ROOT / "monitor/templates/monitor/content").glob("*.html")),
        ROOT / "monitor/templates/monitor/_single_brand_chart.html",
        ROOT / "monitor/single_brand_chart.py",
        ROOT / "monitor/static/monitor/single-brand-chart.css",
        ROOT / "monitor/static/monitor/single-brand-chart.js",
        ROOT / "monitor/static/vendor/chartjs/chart.umd-4.4.0.min.js",
        ROOT / "monitor/static/monitor/general.css",
        ROOT / "monitor/static/monitor/chatter.css",
        ROOT / "monitor/static/monitor/general.js",
        ROOT / "monitor/static/monitor/content.js",
        ROOT / "locale/ja/LC_MESSAGES/django.mo",
        ROOT / "locale/zh_Hans/LC_MESSAGES/django.mo",
        ROOT / "locale/en/LC_MESSAGES/django.mo",
    ]
    digest = hashlib.sha256()
    for path in paths:
        digest.update(
            str(path.relative_to(ROOT)).encode() + b"\0" + path.read_bytes() + b"\0"
        )
    return "worktree-sha256:" + digest.hexdigest()


def load_general_declaration():
    declaration = AssuranceDeclaration.model_validate_json(DECLARATION_PATH.read_text())
    assert declaration.source_revision == product_identity(), (
        "General product source changed; refresh and review the declared identity before verification"
    )
    fixture = ROOT / declaration.fixture.path
    assert (
        hashlib.sha256(fixture.read_bytes()).hexdigest() == declaration.fixture.sha256
    )
    return declaration


def write_general_evidence(declaration, results, path):
    evidence = AssuranceEvidence.model_validate(
        {
            "schema_version": "bridgewright.assurance.evidence/v1",
            "profile": "stateful-ui-assurance/v1",
            "identity": {
                "source_revision": declaration.source_revision,
                "candidate_revision": product_identity(),
                "fixture_digest": declaration.fixture.sha256,
                "control_model_digest": control_model_digest(declaration),
                "generator": declaration.generator.label(),
                "environments": [
                    {"id": "desktop-chromium", "browser_runtime": "playwright-chromium"}
                ],
            },
            "results": results,
        }
    )
    path.write_text(json.dumps(evidence.model_dump(mode="json"), indent=2) + "\n")
    return evidence

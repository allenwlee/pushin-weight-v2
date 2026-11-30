"""Affected/full PushinWeight UI assurance gate used by fix-ui and CI."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.ui_assurance.each import (
    EVIDENCE_PATH as EACH_EVIDENCE_PATH,
)
from tests.ui_assurance.each import (
    RUNTIME_PATH as EACH_RUNTIME_PATH,
)
from tests.ui_assurance.each import (
    assess_each_runtime,
)
from tests.ui_assurance.evidence import build_evidence

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_RELATIVE_PATH = Path(".ollija/tmp/ui-assurance-evidence.json")
EVIDENCE_PATH = ROOT / EVIDENCE_RELATIVE_PATH
FOCUSED_TESTS = [
    "tests/test_general_readers.py",
    "tests/test_general_recent_index.py",
    "tests/test_general_timing.py",
    "tests/test_general_jobs_people.py",
    "tests/test_general_views.py",
    "tests/test_general_concurrency.py",
    "tests/test_general_editorial.py",
    "tests/test_chatter_page.py",
    "tests/test_chatter_page_browser.py",
    "tests/test_bridgewright_revision.py",
    "tests/test_graphics_readers.py::test_story_video_keeps_poster_without_prefetching",
    "tests/test_content_detail.py",
    "tests/test_general_browser.py",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_desktop_pulse_brand_columns_and_right_axis_after_refresh",
    "tests/test_pulse_browser.py",
    "tests/test_pulse_pipeline_browser.py",
    "tests/test_pulse_readers.py::test_historical_product_restores_latest_schema",
    "tests/test_chatter_pool_browser.py",
    "tests/test_dashboard_each.py",
    "tests/test_dashboard_each_browser.py",
    "tests/test_each_dirty_post_tracking.py",
    "tests/test_each_date_correction_race.py",
    "tests/test_each_refresh_rollback.py",
    "tests/test_each_assurance.py",
    "tests/test_each_performance_fixture.py",
    "tests/test_performance_bootstrap_browser.py",
    "tests/test_ui_assurance_contract.py",
    "tests/test_ui_assurance_evidence.py",
    "tests/test_ui_assurance_candidate_binding.py",
    "tests/test_ui_assurance_local_preview.py",
    "tests/test_ui_assurance_reference.py",
    "tests/test_ui_assurance_browser.py",
    "tests/test_performance_declarations.py",
    "tests/test_fix_ui_skill_assurance.py",
    "tests/test_cyber_quan_icon_contract.py",
    "tests/test_cyber_quan_visual_regression.py",
    "tests/test_trend_narrative_projection_fallback_names.py",
    "tests/test_feed_geography.py",
    "tests/test_views.py",
    "tests/test_home_v22_filter_pills.py",
    "tests/test_home_sentiment_counts.py",
    "tests/test_home_multibrand_sentiment.py",
    "tests/test_home_multibrand_classification.py",
    "tests/test_home_sentiment_masks.py",
    "tests/test_geolocation_access.py::test_home_sentiment_falls_back_when_old_deploy_revokes_new_views",
    "tests/staging_refresh/test_policy.py",
    "tests/staging_refresh/test_database.py::test_candidate_validation_blocks_every_unsafe_shape",
    "tests/test_feed_membership_pagination.py",
    "tests/test_home_v22_feed_row_shape.py",
    "tests/test_home_v22_browser.py::PublicTrackedBrandsBrowserTests::test_descending_windows_and_timeout_feedback_use_one_click",
    "tests/test_home_v22_browser.py::PublicTrackedBrandsBrowserTests::test_general_can_open_while_home_chart_recount_times_out",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_long_window_switches_commit_before_the_client_timeout",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_anonymous_filters_window_and_pulse_share_one_request_state",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_stage1_taxonomy_filters_round_trip_without_cross_brand_product_matches",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_multibrand_product_filter_and_brand_page_keep_brand_provenance",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_classification_states_render_without_fabricated_taxonomy",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_old_taxonomy_url_hydrates_canonical_controls_and_visible_icons",
    "tests/test_taxonomy_compatibility_surfaces.py",
    "tests/test_home_chart_pulse.py::HomeChartPulseTests::test_empty_product_labels_remain_visible_by_default_but_not_when_filtered",
    "tests/test_home_chart_pulse.py::HomeChartPulseTests::test_type_and_product_edges_require_exact_current_classified_state",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_per_brand_narratives_render_bilingually_as_semantic_cards",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_account_geography_matches_initial_and_replacement_feed_in_both_locales",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_feed_metadata_projection_has_a_bounded_query_count",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_hover_freeze_feed_range_is_half_open_and_keeps_only_brand_filter",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_hover_freeze_feed_range_rejects_invalid_or_out_of_horizon_values",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_hover_freeze_click_persists_then_restores_the_mobile_home",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_hover_freeze_zh_cn_datetime_and_restore_at_320px",
    # General-style homepage, General and /dashboard/each
    # (docs/iterations/2026-10-28-183433-general-style-bridgewright-target.md).
    "tests/test_home_chart_focus_browser.py",
    "tests/test_home_chart_style_browser.py",
    "tests/test_pro_shell_browser.py",
    "tests/test_pro_general_style_browser.py",
    "tests/test_feed_brand_logos_browser.py",
    "tests/test_feed_flags_hashed_static.py",
    "tests/test_general_style_copy.py",
    "tests/test_general_style_source_hygiene.py",
    "tests/test_general_style_regression_net.py",
    "tests/test_brand_logos.py",
    "tests/test_favicon.py",
]
FULL_ADDITIONAL_TESTS = [
    "tests/test_home_chart_pulse.py",
    "tests/test_home_v22_topbar_layout.py",
    "tests/test_ui_assurance_brand_inventory.py",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_locale_autonyms_footer_and_legacy_original_normalization",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_v24_locale_and_window_controls_keep_geometry_and_copy",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_mobile_locale_toggle_stays_inside_title_row",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_one_day_chart_uses_dual_time_axes_and_full_width",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_v24_timezone_pill_keeps_both_clocks_and_geometry",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_california_browser_compares_against_localized_beijing_time",
    "tests/test_home_v22_browser.py::HomeV22BrowserTests::test_fixture_root_route_matches_mockup_in_browser",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_polish_controls_and_rows_survive_refresh_in_all_locales_and_sizes",
    "tests/test_home_v22_browser.py::HomeV22MetadataParityBrowserTests::test_japanese_processing_language_and_hover_visuals_survive_feed_replacement",
    "tests/test_home_v22_mockup_diff.py",
]


def _run(*command: str, env_overrides: dict[str, str] | None = None) -> None:
    environment = None
    if env_overrides:
        environment = {**os.environ, **env_overrides}
    subprocess.run(command, cwd=ROOT, check=True, env=environment)


def _run_json(*command: str) -> dict[str, object]:
    completed = subprocess.run(
        command,
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"{command[1]} did not return JSON") from error
    if not isinstance(payload, dict):
        raise TypeError(f"{command[1]} returned a non-object result")
    return payload


def require_candidate_checkout(root: Path, revision: str) -> None:
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()
    if revision != head:
        raise ValueError("candidate revision must match the checkout HEAD")
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=root, check=True)


def candidate_declaration(root: Path, revision: str) -> str:
    """Bind unchanged controls to the clean commit actually being tested."""
    require_candidate_checkout(root, revision)
    data = json.loads(
        (root / "tests/fixtures/ui_assurance/declaration.json").read_text()
    )
    data["source_revision"] = revision
    path = Path(".ollija/tmp/ui-assurance-candidate-declaration.json")
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(json.dumps(data, indent=2) + "\n")
    return str(path)


def require_general_performance_requests(evidence, declaration):
    """Zero-request interactions cannot satisfy General's performance workload."""
    declared = {row["id"]: row for row in declaration["scenarios"] if row["id"].startswith("general-")}
    observed = {row["scenario_id"]: row for row in evidence.get("scenarios", [])}
    for key, scenario in declared.items():
        row = observed.get(key)
        if row is None:
            raise RuntimeError(f"Missing General performance scenario: {key}")
        requests = sum(item["requests"] for item in row.get("network_observations", [])
                       if item["path"].split("?", 1)[0] == "/general/feed/")
        # Four refreshes, four continuations and two four-panel selection changes.
        if requests < 16 * scenario["runs"]:
            raise RuntimeError(f"General performance omitted required data requests: {key}")


def _require_candidate_performance_args(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    if args.scope != "candidate":
        return
    if not args.candidate_revision:
        parser.error("--candidate-revision is required for candidate scope")
    if (
        args.performance_mode != "candidate"
        and not (args.performance_rationale or "").strip()
    ):
        parser.error(
            "baseline/not-required performance requires --performance-rationale"
        )
    performance_values = {
        "--performance-state-home": args.performance_state_home,
        "--performance-runtime": args.performance_runtime,
        "--performance-target-revision": args.performance_target_revision,
        "--performance-installed-package-commit": args.performance_installed_package_commit,
        "--performance-data-source-identity": args.performance_data_source_identity,
        "--performance-data-source-kind": args.performance_data_source_kind,
        "--performance-declaration": args.performance_declaration,
    }
    if args.performance_mode == "not-required":
        if any(performance_values.values()) or args.performance_fixture_digest:
            parser.error("not-required performance cannot include measurement inputs")
        return
    missing = [name for name, value in performance_values.items() if not value]
    if missing:
        parser.error("candidate performance gate requires: " + ", ".join(missing))
    if (
        args.performance_data_source_kind == "fixture"
        and not args.performance_fixture_digest
    ):
        parser.error("fixture performance gates require --performance-fixture-digest")
    if (
        args.performance_mode == "candidate"
        and args.performance_target_revision != args.candidate_revision
    ):
        parser.error(
            "candidate performance must measure --candidate-revision; use baseline for other code"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope", choices=("affected", "candidate"), required=True)
    parser.add_argument("--candidate-revision")
    parser.add_argument(
        "--performance-mode",
        choices=("candidate", "baseline", "not-required"),
        default="candidate",
    )
    parser.add_argument("--performance-rationale")
    parser.add_argument("--bridgewright", default="bridgewright")
    parser.add_argument(
        "--pytest-wrapper",
        help="Run tests through an exclusive shared-database wrapper (wrapper pytest ...).",
    )
    parser.add_argument("--performance-state-home")
    parser.add_argument("--performance-runtime")
    parser.add_argument("--performance-target-revision")
    parser.add_argument("--performance-installed-package-commit")
    parser.add_argument("--performance-data-source-identity")
    parser.add_argument(
        "--performance-data-source-kind", choices=("fixture", "environment")
    )
    parser.add_argument("--performance-fixture-digest")
    parser.add_argument("--performance-declaration")
    args = parser.parse_args(argv)
    _require_candidate_performance_args(args, parser)
    bound_declaration = (
        candidate_declaration(ROOT, args.candidate_revision)
        if args.scope == "candidate"
        else None
    )

    _run(args.bridgewright, "assurance-validate", "--project-root", str(ROOT))
    _run(args.bridgewright, "assurance-prescribe", "--project-root", str(ROOT))
    for command in ("assurance-validate", "assurance-prescribe"):
        _run(args.bridgewright, command, "--project-root", str(ROOT), "--declaration", "tests/fixtures/ui_assurance/general-declaration.json")
    for command in ("assurance-validate", "assurance-prescribe"):
        _run(args.bridgewright, command, "--project-root", str(ROOT), "--declaration", "tests/fixtures/ui_assurance/each-declaration.json")
    performance_declaration = (
        args.performance_declaration
        if args.scope == "candidate"
        else "tests/fixtures/performance_assurance/declaration.json"
    )
    if args.scope != "candidate" or args.performance_mode != "not-required":
        _run(
            args.bridgewright,
            "performance-validate",
            "--project-root",
            str(ROOT),
            "--declaration",
            performance_declaration,
        )
    tests = FOCUSED_TESTS + (FULL_ADDITIONAL_TESTS if args.scope == "candidate" else [])
    # The existing Django browser suites intentionally use HTTP live-server
    # URLs; isolate their test-only DEBUG setting from Bridgewright and Node.
    pytest_command = (
        [args.pytest_wrapper, "pytest"]
        if args.pytest_wrapper
        else [sys.executable, "-m", "pytest"]
    )
    EACH_RUNTIME_PATH.unlink(missing_ok=True)
    EACH_EVIDENCE_PATH.unlink(missing_ok=True)
    _run(
        *pytest_command,
        "-q",
        *tests,
        env_overrides={"DEBUG": "1", "CYBER_QUAN_CAPTURE_ONLY": ""},
    )
    _run("node", "tests/test_pw_chart_filter.js")
    _run("node", "tests/test_pw_feed_formatter.js")
    _run("node", "tests/test_pw_tz.js")
    _run("node", "tests/test_pw_each_chart.js")
    assessment = assess_each_runtime()
    assert assessment.status == "clean"
    _run(
        args.bridgewright, "assurance-assess", "--project-root", str(ROOT),
        "--declaration", "tests/fixtures/ui_assurance/each-declaration.json",
        "--evidence", str(EACH_EVIDENCE_PATH.relative_to(ROOT)),
    )

    if args.scope == "candidate":
        require_candidate_checkout(ROOT, args.candidate_revision)
        evidence = build_evidence(
            ROOT,
            candidate_revision=args.candidate_revision,
            browser_runtime="playwright-chromium",
            declaration_path=bound_declaration,
        )
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.unlink(missing_ok=True)
        EVIDENCE_PATH.write_text(
            json.dumps(evidence.model_dump(mode="json"), indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        _run(
            args.bridgewright,
            "assurance-assess",
            "--project-root",
            str(ROOT),
            "--declaration",
            bound_declaration,
            "--evidence",
            str(EVIDENCE_RELATIVE_PATH),
        )
        performance_summary = {
            "product_source_revision": args.candidate_revision,
            "performance_mode": args.performance_mode,
            "rationale": args.performance_rationale,
            "performance_target_revision": args.performance_target_revision,
        }
        if args.performance_mode == "not-required":
            print(json.dumps({**performance_summary, "performance_status": "not-run"}))
            return 0
        performance_run = _run_json(
            args.bridgewright,
            "performance-run",
            "--project-root",
            str(ROOT),
            "--state-home",
            args.performance_state_home,
            "--runtime",
            args.performance_runtime,
            "--target-revision",
            args.performance_target_revision,
            "--installed-package-commit",
            args.performance_installed_package_commit,
            "--data-source-identity",
            args.performance_data_source_identity,
            "--data-source-kind",
            args.performance_data_source_kind,
            "--declaration",
            args.performance_declaration,
            *(
                (["--fixture-digest", args.performance_fixture_digest])
                if args.performance_fixture_digest
                else []
            ),
        )
        attempt_id = performance_run.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise RuntimeError("performance-run did not return an attempt_id")
        performance_result = _run_json(
            args.bridgewright,
            "performance-result",
            "--state-home",
            args.performance_state_home,
            "--attempt-id",
            attempt_id,
        )
        if performance_result.get("attempt_id") != attempt_id:
            raise RuntimeError(
                "performance-result did not return the performance-run attempt"
            )
        if (
            args.performance_mode == "candidate"
            and performance_result.get("status") != "clean"
        ):
            raise RuntimeError("performance-result was not clean")
        if performance_result.get("status") == "clean":
            measured_revision = (
                performance_result.get("payload", {})
                .get("evidence", {})
                .get("identity", {})
                .get("target_revision")
            )
            if measured_revision != args.performance_target_revision:
                raise RuntimeError(
                    "sealed performance evidence does not match the measured revision"
                )
            require_general_performance_requests(
                performance_result["payload"]["evidence"],
                json.loads((ROOT / args.performance_declaration).read_text()),
            )

        print(
            json.dumps(
                {
                    **performance_summary,
                    "performance_status": performance_result.get("status"),
                    "performance_attempt_id": attempt_id,
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

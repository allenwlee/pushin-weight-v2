"""Ensure every URL pattern in monitor/urls.py is explicitly covered or exempted."""

from __future__ import annotations

import pytest
from django.urls import URLPattern

from monitor import urls as monitor_urls
from scripts.probes.public_surface_canary import (
    CANARY_CHECKS,
    ROUTE_COVERAGE_REGISTRY,
)


def _pattern_registry_key(pattern: URLPattern) -> str:
    return pattern.name if pattern.name else str(pattern.pattern)


def test_monitor_urls_are_bijectively_mapped_in_public_surface_registry():
    patterns = [p for p in monitor_urls.urlpatterns if isinstance(p, URLPattern)]
    url_keys = {_pattern_registry_key(p) for p in patterns}
    registry_keys = set(ROUTE_COVERAGE_REGISTRY)

    unmapped = sorted(url_keys - registry_keys)
    stale = sorted(registry_keys - url_keys)

    assert not unmapped, (
        "New monitor/urls.py route(s) missing from ROUTE_COVERAGE_REGISTRY in "
        f"scripts/probes/public_surface_canary.py: {unmapped}. "
        "Add a canary probe or an explicit documented exemption."
    )
    assert not stale, (
        "Stale route(s) in ROUTE_COVERAGE_REGISTRY no longer in monitor/urls.py: "
        f"{stale}. Remove them to keep the registry accurate."
    )


def test_every_canary_registry_entry_has_probes_and_every_exemption_has_reason():
    canary_routes = {
        key for key, entry in ROUTE_COVERAGE_REGISTRY.items() if entry.category == "canary"
    }
    for key, entry in ROUTE_COVERAGE_REGISTRY.items():
        assert entry.key == key
        assert entry.category in {"canary", "exempt"}
        assert entry.reason.strip(), f"Route {key!r} must document a non-empty reason"

    probed_routes = {check.route_name for check in CANARY_CHECKS}
    unprobed_canary = sorted(canary_routes - probed_routes)
    unknown_probe_routes = sorted(probed_routes - canary_routes)

    assert not unprobed_canary, (
        f"Routes marked category='canary' have no check in CANARY_CHECKS: {unprobed_canary}"
    )
    assert not unknown_probe_routes, (
        f"CANARY_CHECKS reference routes not marked category='canary': {unknown_probe_routes}"
    )


def test_canary_check_names_are_unique_and_cover_long_chart_windows():
    names = [c.name for c in CANARY_CHECKS]
    assert len(names) == len(set(names)), "CANARY_CHECKS must have unique check names"

    home_html_paths = {c.path for c in CANARY_CHECKS if c.route_name == "chart_html"}
    home_json_paths = {c.path for c in CANARY_CHECKS if c.route_name == "chart"}

    for window in (1, 7, 30, 365):
        assert any(f"window={window}&" in p for p in home_html_paths), (
            f"chart_html canary missing window={window}"
        )
        assert any(f"window={window}&" in p for p in home_json_paths), (
            f"chart JSON canary missing window={window}"
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.requires_postgres
def test_all_html_canary_checks_render_matching_markers(monkeypatch):
    """Render every HTML canary route via Django Client and validate with evaluate_response().

    Catches template class/ID renames (like pulse.html changing release-list) in CI
    before merge instead of waking the on-call canary after deploy.
    """
    from datetime import UTC, datetime

    from django.test import Client, override_settings

    from core.models import Brand, EventDossier, EventKind
    from scripts.probes.public_surface_canary import HttpProbeResponse, evaluate_response

    monkeypatch.setenv("EDITORIAL_PUBLIC_ENABLED", "true")

    Brand.objects.update_or_create(
        nickname="llama",
        defaults={
            "display_name": "Llama",
            "display_name_en": "Llama",
            "display_name_zh_cn": "Llama",
            "accent_color": "#0089f4",
        },
    )
    release_kind, _ = EventKind.objects.get_or_create(
        code="product_release",
        defaults={"display_name": "Product Release"},
    )
    EventDossier.objects.create(
        event_kind_reference=release_kind,
        identity_key="a" * 64,
        first_seen_at=datetime.now(UTC),
    )

    html_checks = [check for check in CANARY_CHECKS if check.kind == "html"]
    assert html_checks, "Expected at least one HTML canary check"

    with override_settings(
        ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"],
        SECURE_SSL_REDIRECT=False,
        OLLIJA_STAGING_MODE=False,
        PREPARED_READER_HOME_ENABLED=False,
        PREPARED_READER_EACH_ENABLED=False,
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        },
    ):
        for check in html_checks:
            response = Client().get(check.path, follow=True)
            final_path = response.redirect_chain[-1][0] if response.redirect_chain else check.path
            probe = HttpProbeResponse(
                status=response.status_code,
                elapsed_ms=50,
                content_type=response.headers.get("Content-Type", ""),
                final_url=f"http://127.0.0.1{final_path}",
                body=response.content.decode("utf-8", "replace"),
            )
            result = evaluate_response(check, probe)
            assert result.ok, (
                f"HTML canary check {check.name!r} ({check.path}) failed against live Django "
                f"template rendering: {result.reason}. Update either the template or CANARY_CHECKS."
            )

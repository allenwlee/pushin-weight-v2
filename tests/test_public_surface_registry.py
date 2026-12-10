"""Ensure every URL pattern in monitor/urls.py is explicitly covered or exempted."""

from __future__ import annotations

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
    each_paths = {c.path for c in CANARY_CHECKS if c.route_name == "dashboard_each_chart"}

    for window in (1, 7, 30, 365):
        assert any(f"window={window}&" in p for p in home_html_paths), (
            f"chart_html canary missing window={window}"
        )
        assert any(f"window={window}&" in p for p in home_json_paths), (
            f"chart JSON canary missing window={window}"
        )
    for window in (7, 30, 365):
        assert any(f"window={window}&" in p for p in each_paths), (
            f"dashboard_each_chart canary missing window={window}"
        )
    for tab in ("sentiment", "post_types", "product_labels"):
        assert any(f"tab={tab}&" in p for p in each_paths), (
            f"dashboard_each_chart canary missing sibling tab={tab}"
        )

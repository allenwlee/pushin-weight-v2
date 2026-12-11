"""Regression tests for Rollout 2: Launch routing (/ -> General, /market/ -> legacy home) and fail-closed Google OAuth boundary."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_public_launch_routes_accessible_without_login(client):
    """/, /general/, /pulse, /chatter/, /stories/ are publicly accessible (no redirect to login)."""
    for path in ("/", "/general/", "/pulse", "/chatter/"):
        resp = client.get(path, secure=True)
        assert resp.status_code == 200, f"Expected 200 for public route {path}, got {resp.status_code}"
        assert "/accounts/login/" not in resp.get("Location", "")

    # /stories/ must bypass login wall (404 on empty DB is fine, 302 to login is not)
    stories_resp = client.get("/stories/", secure=True)
    assert stories_resp.status_code != 302

    # / serves the same General surface as /general/ and links Pro to /market/
    assert reverse("home") == "/"
    assert reverse("general") == "/general/"
    assert reverse("market") == "/market/"
    root_html = client.get("/", secure=True).content.decode()
    assert 'href="/market/?locale=' in root_html


@pytest.mark.parametrize(
    "protected_path",
    [
        "/market/",
        "/dashboard/each",
        "/dashboard/each/chart/",
        "/feed/",
        "/chart/",
        "/chart.html",
        "/brands/qwen/",
        "/admin",
        "/admin/pulse/control",
        "/internal/",
        "/spend.html",
        "/api/v2/editorial-stories/",
        "/pulse/../market/",
    ],
)
def test_protected_routes_fail_closed_to_google_oauth_login(client, protected_path):
    """All non-public routes redirect anonymous visitors to /accounts/login/?next=..."""
    resp = client.get(protected_path, secure=True)
    assert resp.status_code == 302, f"Expected 302 for protected {protected_path}, got {resp.status_code}"
    location = resp["Location"]
    assert location.startswith("/accounts/login/"), f"Unexpected redirect {location}"
    assert "next=" in location


def test_authenticated_user_can_access_market_and_dashboard(client):
    """Logged-in users can access /market/ and /dashboard/each."""
    User = get_user_model()
    user = User.objects.create_user(username="owner", email="owner@example.com", password="pw")
    client.force_login(user)

    resp_market = client.get("/market/", secure=True)
    assert resp_market.status_code == 200

    resp_dash = client.get("/dashboard/each", secure=True)
    assert resp_dash.status_code == 200

"""Regression tests for Launch routing (/ -> General, /market/ -> public Market) and owner-email auth boundary."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_public_launch_routes_accessible_without_login(client):
    """/, /general/, /pulse, /chatter/, /market/, /feed/, /chart.html, /stories/ are publicly accessible."""
    for path in ("/", "/general/", "/pulse", "/chatter/", "/market/", "/feed/", "/chart.html"):
        resp = client.get(path, secure=True)
        assert resp.status_code == 200, f"Expected 200 for public route {path}, got {resp.status_code}"
        assert "/accounts/login/" not in resp.get("Location", "")

    # /stories/ must bypass login wall (404 on empty DB is fine, 302 to login is not)
    stories_resp = client.get("/stories/", secure=True)
    assert stories_resp.status_code != 302

    assert reverse("home") == "/"
    assert reverse("general") == "/general/"
    assert reverse("market") == "/market/"
    root_html = client.get("/", secure=True).content.decode()
    assert 'href="/market/?locale=' in root_html


@pytest.mark.parametrize(
    "protected_path",
    [
        "/dashboard/each",
        "/dashboard/each/chart/",
        "/admin",
        "/admin/pulse/control",
        "/internal/",
        "/spend.html",
        "/api/v2/editorial-stories/",
        "/pulse/../dashboard/each",
        "/general/\\..\\dashboard/each",
    ],
)
def test_owner_routes_fail_closed_for_anonymous_visitors(client, protected_path):
    """All owner-locked routes redirect anonymous visitors to /accounts/login/?next=..."""
    resp = client.get(protected_path, secure=True)
    assert resp.status_code == 302, f"Expected 302 for protected {protected_path}, got {resp.status_code}"
    location = resp["Location"]
    assert location.startswith("/accounts/login/"), f"Unexpected redirect {location}"
    assert "next=" in location


def test_non_owner_authenticated_user_gets_403_on_owner_routes(client, settings):
    """Random or bot-registered authenticated accounts are rejected with 403 Forbidden."""
    settings.OWNER_ALLOWED_EMAILS = frozenset({"allen@quantma.com"})
    User = get_user_model()
    outsider = User.objects.create_user(
        username="nxploited", email="nxploited@proton.me", password="pw"
    )
    client.force_login(outsider)

    for path in ("/dashboard/each", "/admin", "/internal/", "/spend.html"):
        resp = client.get(path, secure=True)
        assert resp.status_code == 403, f"Expected 403 for non-owner on {path}, got {resp.status_code}"


def test_owner_email_user_can_access_dashboard(client, settings):
    """Verified owner email in OWNER_ALLOWED_EMAILS can access /dashboard/each."""
    from allauth.account.models import EmailAddress

    settings.OWNER_ALLOWED_EMAILS = frozenset({"allen@quantma.com"})
    User = get_user_model()
    owner = User.objects.create_user(
        username="owner", email="allen@quantma.com", password="pw"
    )
    EmailAddress.objects.create(
        user=owner, email="allen@quantma.com", verified=True, primary=True
    )
    client.force_login(owner)

    resp_dash = client.get("/dashboard/each", secure=True)
    assert resp_dash.status_code == 200


def test_unverified_local_user_matching_owner_email_gets_403(client, settings):
    """Unverified local user matching OWNER_ALLOWED_EMAILS is rejected with 403 (Finding #5)."""
    settings.OWNER_ALLOWED_EMAILS = frozenset({"allen@quantma.com"})
    User = get_user_model()
    unverified = User.objects.create_user(
        username="spoof_owner", email="allen@quantma.com", password="pw"
    )
    client.force_login(unverified)

    for path in ("/dashboard/each", "/admin", "/admin/pulse/control", "/api/v2/editorial-stories/"):
        resp = client.get(path, secure=True)
        assert resp.status_code == 403, f"Expected 403 for unverified owner email on {path}, got {resp.status_code}"


def test_local_password_signup_is_closed(client, settings):
    """SOCIALACCOUNT_ONLY=True closes local password signup (Finding #5)."""
    assert getattr(settings, "SOCIALACCOUNT_ONLY", False) is True
    resp = client.post(
        "/accounts/signup/",
        {"email": "newowner@quantma.com", "password1": "Str0ngPass!99", "password2": "Str0ngPass!99"},
        secure=True,
    )
    assert resp.status_code in (403, 404, 302)
    User = get_user_model()
    assert not User.objects.filter(email="newowner@quantma.com").exists()


def test_google_oauth_verified_email_auto_connects_existing_user():
    """Google OAuth with a verified email matching an existing auth_user signs straight in."""
    from allauth.account.models import EmailAddress
    from allauth.socialaccount.adapter import get_adapter
    from allauth.socialaccount.models import SocialAccount, SocialLogin
    from django.test import RequestFactory

    User = get_user_model()
    existing = User.objects.create_user(
        username="yoko_existing", email="allen@quantma.com", password="pw"
    )
    req = RequestFactory().get("/accounts/google/login/callback/")
    provider = get_adapter().get_provider(req, "google")

    # Verified Google email -> resolves existing user and auto-connects
    verified_login = SocialLogin(
        provider=provider,
        user=User(email="allen@quantma.com"),
        account=SocialAccount(provider="google", uid="google-uid-12345"),
        email_addresses=[
            EmailAddress(email="allen@quantma.com", verified=True, primary=True)
        ],
    )
    verified_login.lookup()
    assert verified_login.is_existing is True
    assert verified_login.user.pk == existing.pk

    # Unverified email -> must NOT auto-connect to existing user
    unverified_login = SocialLogin(
        provider=provider,
        user=User(email="allen@quantma.com"),
        account=SocialAccount(provider="google", uid="google-uid-99999"),
        email_addresses=[
            EmailAddress(email="allen@quantma.com", verified=False, primary=True)
        ],
    )
    unverified_login.lookup()
    assert unverified_login.is_existing is False

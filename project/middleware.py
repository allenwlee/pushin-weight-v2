from __future__ import annotations

import posixpath
from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpResponseForbidden
from django.shortcuts import redirect


class LaunchAccessMiddleware:
    """Fail-closed public launch boundary with owner-email enforcement.

    Public launch surfaces (/, /general/, /pulse, /chatter/, /market/, /posts/,
    /stories/, and required public feed/chart/brand/auth/static paths) are open.
    Everything else (/dashboard/..., /admin, /internal/, /spend.html, /benchmarks/,
    /api/v2/...) requires authentication AND an email listed in
    settings.OWNER_ALLOWED_EMAILS (403 Forbidden for non-owner accounts).
    """

    _PUBLIC_EXACT = frozenset(
        {
            "/",
            "/general",
            "/general/",
            "/pulse",
            "/pulse/",
            "/chatter",
            "/chatter/",
            "/market",
            "/market/",
            "/chart.html",
            "/stories",
            "/stories/",
            "/favicon.ico",
            "/robots.txt",
        }
    )
    _PUBLIC_PREFIXES = (
        "/accounts/",
        "/static/",
        "/general/",
        "/pulse/",
        "/chatter/",
        "/market/",
        "/feed/",
        "/chart/",
        "/brands/",
        "/brand-chart/",
        "/posts/",
        "/stories/",
        "/locale/",
        "/window/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_public(self, raw_path: str) -> bool:
        if not raw_path or "\\" in raw_path or "/.." in raw_path or raw_path.endswith("/.."):
            return False
        norm = posixpath.normpath(raw_path)
        if raw_path.endswith("/") and not norm.endswith("/"):
            norm += "/"
        if norm in self._PUBLIC_EXACT:
            return True
        return norm.startswith(self._PUBLIC_PREFIXES)

    def __call__(self, request):
        if self._is_public(request.path):
            return self.get_response(request)
        if not request.user.is_authenticated:
            full_path = request.get_full_path()
            if full_path.startswith("//"):
                return redirect(settings.LOGIN_URL)
            login_url = f"{settings.LOGIN_URL}?{urlencode({'next': full_path})}"
            return redirect(login_url)
        email = (request.user.email or "").strip().casefold()
        allowed = getattr(settings, "OWNER_ALLOWED_EMAILS", frozenset())
        if not allowed or email not in allowed:
            return HttpResponseForbidden("This area is restricted to the site owner.")
        return self.get_response(request)


class StagingOwnerOnlyMiddleware:
    """Fail closed around copied data when the staging profile is active."""

    _PUBLIC_PREFIXES = ("/accounts/", "/static/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not settings.OLLIJA_STAGING_MODE:
            return self.get_response(request)
        if request.path.startswith(self._PUBLIC_PREFIXES):
            return self.get_response(request)
        if not request.user.is_authenticated:
            return redirect(settings.LOGIN_URL)

        email = (request.user.email or "").strip().casefold()
        allowed = settings.OLLIJA_STAGING_ALLOWED_EMAILS
        if not allowed or email not in allowed:
            return HttpResponseForbidden("This staging environment is owner-only.")
        return self.get_response(request)

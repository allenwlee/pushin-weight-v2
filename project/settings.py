"""Django settings for x-monitor v2.

v1 (x_monitor): local Flask + SQLite + macOS launchd (still live).
v2 (this file): Django + PostgreSQL on Render, Google OAuth, full i18n.

This file is structured so v2 additions (auth, i18n, Celery, dashboard
routes) are append-only — no early-decision lock-in.

Mirrors the pushin_weight reference shape: env-driven via django-environ,
PostgreSQL as the default database, Celery for background harvest cycles,
WhiteNoise for static in production.
"""
from __future__ import annotations

from importlib.metadata import version as distribution_version
from pathlib import Path

import environ

from core.geolocation_access import verify_serving_environment
from project.staging import validate_staging_environment

# ============================================================================
# Paths
# ============================================================================

BASE_DIR = Path(__file__).resolve().parents[1]
APP_VERSION = distribution_version("x-monitor")
PUBLIC_APP_VERSION = "1.0.0b1"

# ============================================================================
# Environment
# ============================================================================

env = environ.Env(
    DEBUG=(bool, False),
    XMONITOR_DRY_RUN=(bool, False),
    XMONITOR_LOG_JSON=(bool, False),
)

# Read .env if present (does not override real env vars)
env_file = BASE_DIR / ".env"
if env_file.exists():
    environ.Env.read_env(str(env_file))

# A serving process must not retain an owner/source credential under another
# setting, even when it would not normally use that setting for PostgreSQL.
verify_serving_environment(environ.Env.ENVIRON)

# ============================================================================
# Core
# ============================================================================

SECRET_KEY = env("DJANGO_SECRET_KEY", default="dev-only-change-in-production-xmonitor-v2")
DEBUG = env("DEBUG")
TRUST_RENDER_CLIENT_IP = env.bool("TRUST_RENDER_CLIENT_IP", default=False)
POST_TRANSLATION_DAILY_REQUEST_LIMIT = env.int("POST_TRANSLATION_DAILY_REQUEST_LIMIT", default=1000)
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["localhost", "127.0.0.1", ".onrender.com"])

USE_TZ = True
TIME_ZONE = "UTC"

# ============================================================================
# i18n / l10n
# ============================================================================

USE_I18N = True
USE_L10N = True

LANGUAGE_CODE = "zh-hans"
LANGUAGES = [
    ("en", "English"),
    ("zh-hans", "简体中文"),
    ("ja", "日本語"),
]

LOCALE_PATHS = [BASE_DIR / "locale"]

# ============================================================================
# Apps
# ============================================================================
# v2 baseline: auth/sessions/contenttypes for the User table and OAuth.
# core = models + migrations (the new source of truth for schema).
# monitor = dashboard views + harvest management command.

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",  # required by django-allauth
    "django.contrib.postgres",  # for ArrayField, JSONField, CITEXT, etc.

    # Auth (django-allauth)
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",

    # Local
    "core",
    "monitor",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "monitor.each_request_budget.EachSessionMiddleware",
    # LocaleMiddleware must be after SessionMiddleware and before
    # CommonMiddleware so it can parse the language from the session
    # or URL before the request is processed.
    "django.middleware.locale.LocaleMiddleware",
    "project.locale_cookie.CustomLocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "project.analytics.PostHogMiddleware",
    "project.middleware.StagingOwnerOnlyMiddleware",
    "project.middleware.LaunchAccessMiddleware",
    "project.revision.BridgewrightRevisionMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # django-allauth
    "allauth.account.middleware.AccountMiddleware",
]

ROOT_URLCONF = "project.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.i18n_context",
            ],
        },
    },
]

WSGI_APPLICATION = "project.wsgi.application"
ASGI_APPLICATION = "project.asgi.application"

# Analytics remains inactive unless a deployment explicitly configures it.
# Personal API keys are operator-only and never loaded by the application.
POSTHOG_ENABLED = env.bool("POSTHOG_ENABLED", default=False)
POSTHOG_PROJECT_TOKEN = env("POSTHOG_PROJECT_TOKEN", default="")
POSTHOG_REGION = env("POSTHOG_REGION", default="us")
POSTHOG_ENVIRONMENT = env("POSTHOG_ENVIRONMENT", default="")

# ============================================================================
# Database
# ============================================================================

DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default="postgres://pushinweight:pushinweight@localhost:5432/pushinweight",
    ),
}
DATABASES["default"]["ATOMIC_REQUESTS"] = False  # harvest wants explicit tx control
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True  # recover cleanly from dropped Render Postgres sockets

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ============================================================================
# Auth
# ============================================================================
# v2 baseline: Django's built-in User model. Will wire Google OAuth via
# django-allauth in U3. Login wall on all dashboard routes.

AUTH_USER_MODEL = "auth.User"

LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# A copied production database is reachable only by the explicitly configured
# owner when the staging profile is active. Production leaves this middleware
# inert. The empty allowlist deliberately fails closed.
OLLIJA_STAGING_MODE = env.bool("OLLIJA_STAGING_MODE", default=False)
OLLIJA_STAGING_ALLOWED_EMAILS = frozenset(
    email.strip().casefold()
    for email in env.list("OLLIJA_STAGING_ALLOWED_EMAILS", default=[])
    if email.strip()
)
PRODUCT_REVIEW_OWNER_EMAILS = frozenset(
    email.strip().casefold()
    for email in env.list("PRODUCT_REVIEW_OWNER_EMAILS", default=[])
    if email.strip()
)
OWNER_ALLOWED_EMAILS = frozenset(
    email.strip().casefold()
    for email in env.list("OWNER_ALLOWED_EMAILS", default=[])
    if email.strip()
) or PRODUCT_REVIEW_OWNER_EMAILS
# ============================================================================
# django-allauth — Google OAuth
# ============================================================================

SITE_ID = 1

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# allauth account settings — Google OAuth only (local password signup disabled)
SOCIALACCOUNT_ONLY = True
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]

# Google OAuth provider. The staging profile validates these as staging-owned
# values and never falls back to a production environment group.
GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID", default="")
GOOGLE_CLIENT_SECRET = env("GOOGLE_CLIENT_SECRET", default="")
validate_staging_environment(
    enabled=OLLIJA_STAGING_MODE,
    django_secret_key=SECRET_KEY,
    google_client_id=GOOGLE_CLIENT_ID,
    google_client_secret=GOOGLE_CLIENT_SECRET,
    allowed_emails=OLLIJA_STAGING_ALLOWED_EMAILS,
)

SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "APP": {
            "client_id": GOOGLE_CLIENT_ID,
            "secret": GOOGLE_CLIENT_SECRET,
        },
        "SCOPE": [
            "profile",
            "email",
        ],
        "AUTH_PARAMS": {
            "access_type": "online",
        },
    },
}
SOCIALACCOUNT_LOGIN_ON_GET = True  # one-click sign-in flow
# Google cryptographically verifies email ownership; auto-connect matching
# existing auth_user accounts instead of bouncing to /accounts/3rdparty/signup/.
SOCIALACCOUNT_EMAIL_AUTHENTICATION = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True

# Chart results are shared by web workers on the same instance. The cache is
# disposable, bounded, and separate from Celery's broker. Other Django callers
# retain the framework's default in-memory cache.
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "chartengine": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": env(
            "CHARTENGINE_CACHE_DIR", default=str(BASE_DIR / ".cache" / "chartengine")
        ),
        "TIMEOUT": 300,
        "OPTIONS": {"MAX_ENTRIES": 256},
    },
    "editorial_thumbnails": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": env(
            "EDITORIAL_THUMBNAIL_CACHE_DIR",
            default=str(BASE_DIR / ".cache" / "editorial-thumbnails"),
        ),
        "TIMEOUT": 86400,
        "OPTIONS": {"MAX_ENTRIES": 512},
    },
}

# The reader cache is independent of the headline queue and opt-in per page.
PREPARED_READER_CACHE_URL = env("PREPARED_READER_CACHE_URL", default="")
PREPARED_READER_HOME_ENABLED = env.bool("PREPARED_READER_HOME_ENABLED", default=False)
PREPARED_READER_GENERAL_ENABLED = env.bool("PREPARED_READER_GENERAL_ENABLED", default=False)
PREPARED_READER_CHATTER_ENABLED = env.bool(
    "PREPARED_READER_CHATTER_ENABLED", default=PREPARED_READER_GENERAL_ENABLED
)
PREPARED_READER_PULSE_ENABLED = env.bool(
    "PREPARED_READER_PULSE_ENABLED", default=PREPARED_READER_GENERAL_ENABLED
)
PREPARED_READER_EACH_ENABLED = env.bool(
    "PREPARED_READER_EACH_ENABLED", default=PREPARED_READER_HOME_ENABLED
)

# ============================================================================
# Celery
# ============================================================================

CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default="redis://localhost:6379/0")
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 30 * 60  # 30 min hard cap per cycle
# Exceed the headline task's 12-minute hard limit so a worker loss can safely
# redeliver the envelope after its irreversible per-window slots are visible.
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 15 * 60, "queue_order_strategy": "priority"}

# Render cron is the only production scheduler. Keep beat empty so a future
# worker cannot silently create a second 15-minute harvest scheduler.
CELERY_BEAT_SCHEDULE = {}
# Event-driven release work is opt-in. It creates no schedule or beat entry.
PRODUCT_RELEASE_BACKGROUND_ENABLED = env.bool("PRODUCT_RELEASE_BACKGROUND_ENABLED", default=False)
# Coalesce duplicate Pulse wakeups via the Celery Redis broker (fails open when unavailable).
PULSE_WAKEUP_COALESCE_ENABLED = env.bool("PULSE_WAKEUP_COALESCE_ENABLED", default=True)
# A local file store only; separate services still require a verified transport.
# An empty path reports unavailable and never implies running/stopped.
PULSE_CONTROL_DIRECTORY = env("PULSE_CONTROL_DIRECTORY", default="")
PULSE_CONTROL_R2_BUCKET = env("PULSE_CONTROL_R2_BUCKET", default="")
PULSE_CONTROL_R2_KEY = env("PULSE_CONTROL_R2_KEY", default="pulse/control-v1.json")
GRAPHICS_RECONCILER_ENABLED = env.bool("GRAPHICS_RECONCILER_ENABLED", default=False)
GRAPHICS_REQUIRE_SHARED_MEDIA = env.bool("GRAPHICS_REQUIRE_SHARED_MEDIA", default=False)
CELERY_TASK_ROUTES = {
    "monitor.tasks.advance_graphics_package": {"queue": "graphics-creation"},
    "monitor.tasks.submit_graphics_video": {"queue": "graphics-creation"},
    "monitor.tasks.poll_graphics_video": {"queue": "graphics-creation"},
    "monitor.tasks.review_graphics_package": {"queue": "graphics-review"},
    "monitor.tasks.chatter_stage": {"queue": "trend-narratives"},
    "monitor.tasks.acquire_product_release": {"queue": "trend-narratives"},
    "monitor.tasks.drain_product_release_detections": {"queue": "trend-narratives"},
    "monitor.tasks.recover_due_product_releases": {"queue": "trend-narratives"},
    "monitor.tasks.refresh_editorial": {"queue": "trend-narratives"},
    "monitor.tasks.poll_editorial_picture": {"queue": "trend-narratives"},
    "monitor.tasks.edit_content_picture": {"queue": "trend-narratives"},
    "monitor.tasks.refresh_hourly_finance_trend_summary": {"queue": "trend-narratives"},
    "monitor.tasks.refresh_trend_narratives": {
        "queue": "trend-narratives",
    },
}

# ============================================================================
# Static files
# ============================================================================

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# ============================================================================
# Production / Render deployment
# ============================================================================

CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

# Render terminates TLS at its load balancer and forwards to Gunicorn over HTTP.
# Tell Django to trust the X-Forwarded-Proto header so request.is_secure() works.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Security hardening (off in local DEBUG mode, on in production)
SECURE_SSL_REDIRECT = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

# ============================================================================
# Logging
# ============================================================================

if env("XMONITOR_LOG_JSON"):
    LOGGING = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "json": {
                "()": "structlog.stdlib.ProcessorFormatter",
                "processor": "structlog.stdlib.ProcessorFormatter.wrap_for_formatter",
            },
        },
        "handlers": {
            "console": {"class": "logging.StreamHandler", "formatter": "json"},
        },
        "root": {"handlers": ["console"], "level": "INFO"},
    }
else:
    LOGGING = {
        "version": 1,
        "disable_existing_loggers": False,
        "handlers": {
            "console": {"class": "logging.StreamHandler"},
        },
        "root": {"handlers": ["console"], "level": "INFO"},
    }

# ============================================================================
# x-monitor specific
# ============================================================================

XMONITOR_DRY_RUN = env("XMONITOR_DRY_RUN")
XMONITOR_DATA_DIR = Path(env("XMONITOR_DATA_DIR", default=str(BASE_DIR / "data")))

# x-monitor harvest pipeline — loaded from environment so Render can
# configure these without code changes.
X_MONITOR_LIST_ID = env.int("X_MONITOR_LIST_ID", default=None)

# Load x_query_specs from config.yaml for Call B (wide-net keyword search)
# and Call C (co-occurrence-constrained) queries. These are the same specs
# the v1 pipeline uses to produce ~200 posts per 15-min cycle.

# Per-call TwitterAPI fetch caps (post-2026-07-31 wiring):
# `config.yaml::search.*` is the single source of truth for the
# per-call caps. They are exposed as Django settings so `monitor/cycle.py`
# can read them at runtime, with the CLI flag --limit-per-call etc.
# overriding via `monitor/management/commands/run_cycle.py`.
# Third-party API keys
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", default="")
TWITTERAPI_IO_SCHEDULED_API_KEY = env(
    "TWITTERAPI_IO_SCHEDULED_API_KEY", default=""
)
TWITTERAPI_IO_ON_DEMAND_API_KEY = env(
    "TWITTERAPI_IO_ON_DEMAND_API_KEY", default=""
)
TWITTERAPI_BASE_URL = env("TWITTERAPI_BASE_URL", default="https://api.twitterapi.io")

# ============================================================================
# SQLite local-dev: register case_insensitive collation
# ============================================================================
if DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3":
    import sqlite3 as _sqlite3

    _orig_connect = _sqlite3.connect

    def _patched_connect(*args, **kwargs):
        conn = _orig_connect(*args, **kwargs)
        conn.create_collation(
            "case_insensitive",
            lambda a, b: (
                -1
                if (a or "").lower() < (b or "").lower()
                else 1
                if (a or "").lower() > (b or "").lower()
                else 0
            ),
        )
        return conn

    _sqlite3.connect = _patched_connect

    # Django's SQLite backend does `from sqlite3 import dbapi2 as Database`.
    # Patch that too so connections created via dbapi2 also get the collation.
    import sqlite3.dbapi2 as _dbapi2
    _dbapi2.connect = _patched_connect

# G1 collection remains an independent, opt-in worker. Local media never enters Git.
R2_ACCOUNT_ID = env("R2_ACCOUNT_ID", default="")
R2_ACCESS_KEY_ID = env("R2_ACCESS_KEY_ID", default="")
R2_SECRET_ACCESS_KEY = env("R2_SECRET_ACCESS_KEY", default="")
STAFF_MEDIA_ROOT = env("STAFF_MEDIA_ROOT", default=str(BASE_DIR / ".local" / "staff-media"))
STORAGES["staff_media"] = {
    "BACKEND": env("STAFF_MEDIA_STORAGE_BACKEND", default="django.core.files.storage.FileSystemStorage"),
    "OPTIONS": env.json("STAFF_MEDIA_STORAGE_OPTIONS", default={"location": STAFF_MEDIA_ROOT}),
}
STAFF_MEDIA_DURABLE = env.bool("STAFF_MEDIA_DURABLE", default=False)
STAFF_COLLECTION_NETWORK_ENABLED = env.bool("STAFF_COLLECTION_NETWORK_ENABLED", default=False)

# G2 consumes the same storage contract with an independent derivative namespace.
EDITORIAL_MEDIA_ROOT = env("EDITORIAL_MEDIA_ROOT", default=str(BASE_DIR / ".local" / "editorial-media"))
STORAGES["editorial_media"] = {
    "BACKEND": env("EDITORIAL_MEDIA_STORAGE_BACKEND", default="django.core.files.storage.FileSystemStorage"),
    "OPTIONS": env.json("EDITORIAL_MEDIA_STORAGE_OPTIONS", default={"location": EDITORIAL_MEDIA_ROOT}),
}
EDITORIAL_MEDIA_DURABLE = env.bool("EDITORIAL_MEDIA_DURABLE", default=False)

# Aggregate benchmark pages remain disabled until explicitly activated.
BENCHMARK_REVIEW_ENABLED = env.bool("BENCHMARK_REVIEW_ENABLED", default=False)
BENCHMARK_METRICS_ENABLED = env.bool("BENCHMARK_METRICS_ENABLED", default=False)
BENCHMARK_COLLECTION_ENABLED = env.bool("BENCHMARK_COLLECTION_ENABLED", default=False)

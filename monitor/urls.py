"""URL patterns for the Pushin' Weight dashboard (U7).

Descriptive paths without version or internal prefixes. Data endpoints
return JSON; HTML partials for htmx swaps use a .html suffix on the same
paths. Brand drill-down: /brands/<brand>/.
"""

from django.urls import path

from . import (
    benchmark_views,
    content_views,
    general_views,
    pulse_views,
    single_brand_chart,
    views,
)
from .editorial import views as editorial_views

urlpatterns = [
    path("pulse", pulse_views.pulse, name="pulse"),
    path("pulse/", pulse_views.pulse_legacy),
    path("pulse/<uuid:dossier_id>", pulse_views.detail, name="pulse_detail"),
    path("pulse/<uuid:dossier_id>/sources", pulse_views.sources, name="pulse_sources"),
    path("admin/pulse/control", pulse_views.control, name="pulse_control"),
    path("general/", general_views.general, name="general"),
    path("chatter/", general_views.chatter, name="chatter"),
    path("general/feed/", general_views.feed, name="general_feed"),
    path("general/chart/", single_brand_chart.chart, name="general_chart"),
    path("general/chart/products/", single_brand_chart.products, name="general_chart_products"),
    path("posts/<str:post_id>/", content_views.post_detail, name="post_detail"),
    path("benchmarks/<uuid:contract_id>/<slug:preset>/", benchmark_views.pulse, name="benchmark_pulse"),
    path("benchmarks/<uuid:contract_id>/<slug:preset>/series/", benchmark_views.series, name="benchmark_series"),
    path("stories/", editorial_views.archive, name="editorial_archive"),
    path("stories/<uuid:story_id>/", editorial_views.story, name="editorial_story"),
    path("stories/<uuid:story_id>/assets/<uuid:picture_id>/<str:variant>/", editorial_views.asset, name="editorial_asset"),
    path("api/v2/editorial-stories/", editorial_views.stories_api, name="editorial_stories_api"),
    # Pages
    path("", general_views.general, name="home"),
    path("market/", views.home, name="market"),
    path("dashboard/each", views.dashboard_each, name="dashboard_each"),
    path("dashboard/each/chart/", views.dashboard_each_chart_json, name="dashboard_each_chart"),
    path("api/v2/dashboard/each/headline/", views.dashboard_each_headline_json, name="dashboard_each_headline"),
    path("internal/", views.home_internal, name="home_internal"),
    path("brands/<str:brand>/", views.brand_home, name="brand_home"),
    path("admin", views.product_review, name="product_review"),
    path("admin/", views.product_review_legacy),
    path("admin/official-accounts/frozen-run", views.frozen_account_run, name="frozen_account_run"),
    path(
        "admin/products/<int:proposal_id>/",
        views.product_review_detail,
        name="product_review_detail",
    ),
    path("product-review/", views.product_review_legacy),
    path("product-review/<int:proposal_id>/", views.product_review_legacy),

    # JSON data APIs
    path("feed/", views.home_feed_json, name="feed"),
    path("chart/", views.chart_json, name="chart"),
    path("brand-chart/<str:brand>/", views.brand_chart_json, name="brand_chart"),
    path(
        "api/v2/post-synthesis-demands/",
        views.post_synthesis_demands,
        name="post_synthesis_demands",
    ),
    path("api/v2/post-translation-demands/", views.post_translation_demands, name="post_translation_demands"),

    # HTML partials (htmx swap targets)
    path("chart.html", views.chart_html, name="chart_html"),
    path(
        "brand-chart/<str:brand>.html",
        views.brand_chart_html,
        name="brand_chart_html",
    ),

    # Spend panel
    path("spend.html", views.spend_stub, name="spend_html"),

    # Locale and window cookie setters
    path("locale/<str:locale>/", views.set_locale, name="set_locale"),
    path("window/<int:days>/", views.set_window, name="set_window"),
]

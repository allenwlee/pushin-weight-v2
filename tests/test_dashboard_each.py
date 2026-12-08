"""The separate one-model dashboard counts posts and label assignments honestly."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

from core.classification_contract import (
    CONTRACT_VERSION,
    PROMPT_VERSION,
    STAGE1_TAXONOMY_V2_VERSION,
    TAXONOMY_VERSION,
)
from core.models import (
    Brand,
    Post,
    PostBrand,
    PostBrandClassificationState,
    PostBrandProductLabel,
    PostBrandSignal,
    PostTypeKey,
    ProductLabelKey,
    SentimentKey,
)
from monitor.views import _each_chart_payload
from tests.v22_support import PostgreSQLV22TestCase

pytestmark = pytest.mark.requires_postgres
NOW = datetime(2026, 9, 29, 12, tzinfo=UTC)


@override_settings(SECURE_SSL_REDIRECT=False)
class DashboardEachTests(PostgreSQLV22TestCase):
    def setUp(self):
        super().setUp()
        tracked = patch(
            "monitor.views._tracked_home_brand_nicknames",
            return_value=("each-minimax", "deepseek"),
        )
        tracked.start()
        self.addCleanup(tracked.stop)

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from tests.test_chart_harvest_coverage import record_harvest

        record_harvest(NOW, finished_at=NOW, staggered=False)
        for key in ("positive", "mixed", "neutral", "negative"):
            SentimentKey.objects.get_or_create(key=key)
        for key in ("other", "releases_updates", "opinions_reactions"):
            PostTypeKey.objects.get_or_create(key=key)
        for key in ("bug", "complaint"):
            ProductLabelKey.objects.get_or_create(key=key)
        cls.minimax = Brand.objects.create(
            nickname="each-minimax",
            display_name="MiniMax",
            display_name_en="MiniMax",
            accent_color="#4477ee",
        )
        cls.qwen = Brand.objects.create(
            nickname="each-qwen",
            display_name="Qwen",
            display_name_en="Qwen",
            accent_color="#ff8833",
        )
        cls.deepseek = Brand.objects.create(
            nickname="deepseek", display_name="DeepSeek", display_name_en="DeepSeek",
            accent_color="#10b981",
        )
        specs = (
            ("positive", ("releases_updates", "other"), ("bug", "complaint")),
            ("mixed", ("other",), ("bug",)),
            (None, (), ()),
        )
        for index, (sentiment, types, products) in enumerate(specs):
            post = Post.objects.create(
                tweet_id=f"each-post-{index}",
                created_at=NOW - timedelta(minutes=index + 1),
                lang_detected="en",
            )
            PostBrand.objects.create(post=post, brand=cls.minimax)
            for key in types:
                PostBrandSignal.objects.create(
                    post=post,
                    brand=cls.minimax,
                    post_type_id=key,
                    sentiment_id="positive",
                )
            for key in products:
                PostBrandProductLabel.objects.create(
                    post=post, brand=cls.minimax, product_label_id=key
                )
            if sentiment:
                PostBrandClassificationState.objects.create(
                    post=post,
                    brand=cls.minimax,
                    contract_version=CONTRACT_VERSION,
                    taxonomy_version=TAXONOMY_VERSION,
                    prompt_version=PROMPT_VERSION,
                    model="test",
                    input_context_fingerprint=f"{index + 1:064x}",
                    outcome="classified",
                    sentiment_id=sentiment,
                )
        other = Post.objects.create(
            tweet_id="each-other", created_at=NOW - timedelta(minutes=1)
        )
        PostBrand.objects.create(post=other, brand=cls.qwen)

    def test_sentiment_partitions_one_brand(self):
        chart = _each_chart_payload(
            self.minimax.nickname, "sentiment", 1, "en", now=NOW
        )
        self.assertEqual(sum(chart["totals"]), 3)
        self.assertEqual(sum(chart["series"]["positive"]), 1)
        self.assertEqual(sum(chart["series"]["mixed"]), 1)
        self.assertEqual(sum(chart["series"]["__unclassified__"]), 1)
        self.assertEqual(sum(sum(values) for values in chart["series"].values()), 3)
        self.assertEqual(chart["counting_unit"], "posts")
        self.assertEqual(
            [(entry["key"], entry["color"]) for entry in chart["entries"]],
            [
                ("__unclassified__", "#cbd5e1"), ("neutral", "#000000"),
                ("mixed", "#8b5cf6"), ("negative", "#ef4444"),
                ("positive", "#3b82f6"),
            ],
        )

    def _assert_grouped_route_restores_settings(self, tab, days):
        observed = []

        def inspect_group(execute, sql, params, many, context):
            if sql.lstrip().startswith("WITH facts AS"):
                with connection.cursor() as cursor:
                    cursor.execute("SHOW cursor_tuple_fraction")
                    fraction = cursor.fetchone()[0]
                    cursor.execute("SHOW enable_nestloop")
                    observed.append((float(fraction), cursor.fetchone()[0]))
            return execute(sql, params, many, context)

        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('cursor_tuple_fraction', '0.35', true)")
                cursor.execute("SHOW statement_timeout")
                statement_before = cursor.fetchone()[0]
                cursor.execute("SHOW lock_timeout")
                lock_before = cursor.fetchone()[0]
            with connection.execute_wrapper(inspect_group), patch(
                "monitor.views._dashboard_now", return_value=NOW
            ):
                response = self.client.get(
                    "/dashboard/each/chart/",
                    {"brand": self.minimax.nickname, "tab": tab,
                     "window": days, "locale": "en", "tz": "Asia/Tokyo"},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sum(response.json()["totals"]), 3)
            self.assertTrue(observed, "The production route must use grouped facts")
            # A grouped SELECT consumes its full result; the former cursor
            # planner override is obsolete. Preserve the caller's settings.
            self.assertTrue(all(value == (0.35, "on") for value in observed), observed)
            if tab == "post_types":
                self.assertEqual(sum(response.json()["series"]["other"]), 2)
                self.assertEqual(sum(response.json()["series"]["__unclassified__"]), 1)
            with connection.cursor() as cursor:
                for setting, expected in (
                    ("cursor_tuple_fraction", "0.35"), ("enable_nestloop", "on"),
                    ("statement_timeout", statement_before), ("lock_timeout", lock_before),
                ):
                    cursor.execute(f"SHOW {setting}")
                    self.assertEqual(cursor.fetchone()[0], expected)

    def test_post_type_route_groups_all_rows_and_restores_outer_transaction(self):
        for days in (1, 7, 30, 365):
            with self.subTest(days=days):
                self._assert_grouped_route_restores_settings("post_types", days)

    def test_language_and_role_routes_group_full_results(self):
        for tab in ("lang", "role"):
            with self.subTest(tab=tab):
                self._assert_grouped_route_restores_settings(tab, 30)

    def _assert_failed_group_restores_settings(self, *, route):
        observed = []

        def failed_group(execute, sql, params, many, context):
            if sql.lstrip().startswith("WITH facts AS"):
                observed.append(sql)
                raise RuntimeError("owned grouped reader failure")
            return execute(sql, params, many, context)

        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('cursor_tuple_fraction', '0.35', true)")
                cursor.execute("SHOW statement_timeout")
                statement_before = cursor.fetchone()[0]
                cursor.execute("SHOW lock_timeout")
                lock_before = cursor.fetchone()[0]
            with connection.execute_wrapper(failed_group):
                try:
                    if route:
                        self.client.get(
                            "/dashboard/each/chart/",
                            {"brand": self.minimax.nickname, "tab": "post_types", "window": 7},
                        )
                    else:
                        _each_chart_payload(
                            self.minimax.nickname, "post_types", 7, "en", now=NOW,
                        )
                except RuntimeError as error:
                    self.assertEqual(str(error), "owned grouped reader failure")
                    # Assert while the failed consumer's traceback is alive.
                    with connection.cursor() as cursor:
                        for setting, expected in (
                            ("cursor_tuple_fraction", "0.35"),
                            ("statement_timeout", statement_before), ("lock_timeout", lock_before),
                        ):
                            cursor.execute(f"SHOW {setting}")
                            self.assertEqual(cursor.fetchone()[0], expected)
                else:
                    self.fail("Expected the owned grouped-reader failure")
            self.assertEqual(len(observed), 1)

    def test_failed_post_type_route_restores_outer_settings(self):
        self._assert_failed_group_restores_settings(route=True)

    def test_post_type_consumer_error_restores_settings_while_traceback_is_alive(self):
        self._assert_failed_group_restores_settings(route=False)

    def test_deepseek_three_day_ranking_is_shared_by_other_models(self):
        for index, (kind, age) in enumerate((
            ("releases_updates", 1), ("releases_updates", 2),
            ("opinions_reactions", 1), ("opinions_reactions", 4),
        )):
            post = Post.objects.create(
                tweet_id=f"each-reference-{index}", created_at=NOW - timedelta(days=age),
                lang_detected="ja" if index < 2 else "es",
            )
            PostBrand.objects.create(post=post, brand=self.deepseek)
            PostBrandSignal.objects.create(
                post=post, brand=self.deepseek, post_type_id=kind,
                sentiment_id="neutral",
            )
            PostBrandClassificationState.objects.create(
                post=post, brand=self.deepseek, contract_version=CONTRACT_VERSION,
                taxonomy_version=TAXONOMY_VERSION, prompt_version=PROMPT_VERSION,
                model="test", input_context_fingerprint=f"{index + 20:064x}",
                outcome="classified",
            )
            PostBrandProductLabel.objects.create(
                post=post, brand=self.deepseek,
                product_label_id="bug" if index < 2 else "complaint",
            )
        for days in (1, 7):
            chart = _each_chart_payload(
                self.minimax.nickname, "post_types", days, "en", now=NOW
            )
            keys = [entry["key"] for entry in chart["entries"]]
            self.assertEqual(keys[:2], ["__unclassified__", "other"])
            self.assertLess(keys.index("releases_updates"), keys.index("opinions_reactions"))
            self.assertEqual(chart["entries"][0]["color"], "#cbd5e1")
            self.assertEqual(chart["entries"][1]["color"], "#000000")
        lang = _each_chart_payload(self.minimax.nickname, "lang", 7, "en", now=NOW)
        self.assertEqual([entry["key"] for entry in lang["entries"][:3]],
                         ["undetected", "other", "en"])
        self.assertEqual([(entry["label"], entry["color"]) for entry in lang["entries"][:2]],
                         [("Undetected", "#cbd5e1"), ("Other", "#000000")])
        self.assertLess(
            [entry["key"] for entry in lang["entries"]].index("ja"),
            [entry["key"] for entry in lang["entries"]].index("es"),
        )
        role = _each_chart_payload(self.minimax.nickname, "role", 7, "en", now=NOW)
        self.assertEqual([entry["key"] for entry in role["entries"]],
                         ["other", "official", "staff", "community"])
        product = _each_chart_payload(
            self.minimax.nickname, "product_labels", 7, "en", now=NOW
        )
        self.assertEqual([entry["key"] for entry in product["entries"][:2]],
                         ["__unclassified__", "__no_product_signal__"])
        self.assertLess(
            [entry["key"] for entry in product["entries"]].index("bug"),
            [entry["key"] for entry in product["entries"]].index("complaint"),
        )

    def test_multilabel_stack_counts_assignments(self):
        types = _each_chart_payload(
            self.minimax.nickname, "post_types", 1, "en", now=NOW
        )
        self.assertEqual(sum(types["series"]["other"]), 2)
        self.assertEqual(sum(types["series"]["releases_updates"]), 1)
        self.assertEqual(sum(types["series"]["__unclassified__"]), 1)
        self.assertEqual(sum(sum(values) for values in types["series"].values()), 4)
        self.assertEqual(types["counting_unit"], "label_assignments")
        products = _each_chart_payload(
            self.minimax.nickname, "product_labels", 1, "en", now=NOW
        )
        self.assertEqual(sum(products["series"]["bug"]), 2)
        self.assertEqual(sum(products["series"]["complaint"]), 1)
        self.assertEqual(sum(products["series"]["__unclassified__"]), 1)

    def test_combined_v2_event_does_not_become_exact_event(self):
        PostTypeKey.objects.get_or_create(key="events_opportunities")
        post = Post.objects.create(
            tweet_id="each-v2-combined", created_at=NOW - timedelta(minutes=10)
        )
        PostBrand.objects.create(post=post, brand=self.minimax)
        PostBrandSignal.objects.create(
            post=post,
            brand=self.minimax,
            post_type_id="events_opportunities",
            sentiment_id="neutral",
        )
        PostBrandClassificationState.objects.create(
            post=post,
            brand=self.minimax,
            contract_version=CONTRACT_VERSION,
            taxonomy_version=STAGE1_TAXONOMY_V2_VERSION,
            prompt_version=PROMPT_VERSION,
            model="test",
            input_context_fingerprint="4" * 64,
            outcome="classified",
            sentiment_id="neutral",
        )
        chart = _each_chart_payload(
            self.minimax.nickname, "post_types", 1, "en", now=NOW
        )
        self.assertEqual(sum(chart["series"]["events"]), 0)
        self.assertEqual(sum(chart["series"]["opportunities"]), 0)
        self.assertEqual(sum(chart["series"]["__unclassified__"]), 2)

    def test_chart_reads_beyond_feed_limit_and_across_chunks(self):
        posts = [
            Post(
                tweet_id=f"each-bulk-{index}",
                created_at=NOW - timedelta(minutes=15),
            )
            for index in range(1005)
        ]
        Post.objects.bulk_create(posts)
        PostBrand.objects.bulk_create(
            [PostBrand(post=post, brand=self.minimax) for post in posts]
        )
        with CaptureQueriesContext(connection) as queries:
            chart = _each_chart_payload(
                self.minimax.nickname, "sentiment", 1, "en", now=NOW
            )
        self.assertEqual(sum(chart["totals"]), 1008)
        self.assertEqual(sum(chart["series"]["__unclassified__"]), 1006)
        # The two data reads are health plus grouped facts, regardless of
        # whether more than a feed page or scalar-reader chunk is requested.
        data_reads = [query["sql"] for query in queries.captured_queries
                      if "FROM materialization_state WHERE dataset_key=" in query["sql"]
                      or query["sql"].lstrip().startswith("WITH facts AS")]
        self.assertEqual(len(data_reads), 2)

        PostBrandClassificationState.objects.bulk_create([
            PostBrandClassificationState(
                post=post,
                brand=self.minimax,
                contract_version=CONTRACT_VERSION,
                taxonomy_version=TAXONOMY_VERSION,
                prompt_version=PROMPT_VERSION,
                model="test",
                input_context_fingerprint="5" * 64,
                outcome="classified",
            )
            for post in posts
        ])
        PostBrandSignal.objects.bulk_create([
            PostBrandSignal(
                post=post, brand=self.minimax, post_type_id="other",
                sentiment_id="neutral",
            )
            for post in posts
        ])
        with CaptureQueriesContext(connection) as queries:
            types = _each_chart_payload(
                self.minimax.nickname, "post_types", 1, "en", now=NOW, _rank=False
            )
        self.assertEqual(sum(types["totals"]), 1008)
        self.assertEqual(sum(types["series"]["other"]), 1007)
        data_reads = [query["sql"] for query in queries.captured_queries
                      if "FROM materialization_state WHERE dataset_key=" in query["sql"]
                      or query["sql"].lstrip().startswith("WITH facts AS")]
        self.assertEqual(len(data_reads), 2)

    def test_public_route_and_endpoint_keep_home_intact(self):
        client = Client(HTTP_HOST="127.0.0.1")
        self.assertEqual(client.get("/").status_code, 200)
        with patch("monitor.views._build_home_chart_payload", side_effect=AssertionError(
            "single-brand page must not calculate an unused multi-brand chart"
        )), patch("monitor.views._each_chart_payload", side_effect=AssertionError(
            "initial page must leave chart calculation to its endpoint"
        )):
            page = client.get(
                "/dashboard/each", {"locale": "en", "brand": self.minimax.nickname}
            )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'data-pw-page="each"')
        self.assertContains(page, 'data-pw-pulse')
        self.assertContains(page, 'data-pw-pulse-entry="each-minimax"')
        self.assertNotContains(page, 'data-pw-pulse-entry="each-qwen"')
        self.assertContains(page, 'data-selected-brand="each-minimax"')
        self.assertContains(page, 'data-selected-tab="sentiment"')
        self.assertNotContains(page, 'id="each-initial-chart"')
        self.assertContains(page, 'data-pw-brand-scope="each-minimax"')
        self.assertContains(page, 'role="tablist"')
        self.assertContains(page, 'name="each-chart-mode" value="percent" data-each-mode="percent" checked')
        self.assertNotContains(page, 'class="filter-bar"')
        self.assertNotContains(page, "model-select")
        data = client.get(
            "/dashboard/each/chart/",
            {
                "locale": "en",
                "brand": self.minimax.nickname,
                "tab": "sentiment",
                "window": 7,
            },
        )
        self.assertEqual(data.status_code, 200)
        self.assertEqual(data.json()["brand"], self.minimax.nickname)
        self.assertEqual(data.json()["tab"], "sentiment")
        untracked_page = client.get(
            "/dashboard/each", {"locale": "en", "brand": self.qwen.nickname}
        )
        self.assertEqual(untracked_page.status_code, 200)
        self.assertNotContains(untracked_page, 'data-pw-pulse-entry="each-qwen"')
        self.assertNotContains(untracked_page, 'data-selected-brand="each-qwen"')
        self.assertEqual(
            client.get("/dashboard/each/chart/", {"brand": self.qwen.nickname}).status_code,
            400,
        )
        self.assertEqual(
            client.get("/dashboard/each/chart/", {"brand": "invalid"}).status_code, 400
        )

    def test_sentiment_aggregate_preserves_scalar_ownership_and_window_buckets(self):
        SentimentKey.objects.get_or_create(key="")

        def add(name, sentiments=(), *, state=None, when=NOW - timedelta(minutes=20),
                signal_brand=None, state_brand=None):
            post = Post.objects.create(tweet_id=f"each-parity-{name}", created_at=when)
            PostBrand.objects.create(post=post, brand=self.minimax)
            for kind, sentiment in zip(("other", "opinions_reactions", "releases_updates"), sentiments):
                PostBrandSignal.objects.create(
                    post=post, brand_id=signal_brand or self.minimax.pk,
                    post_type_id=kind, sentiment_id=sentiment,
                )
            if state is not None:
                values = {
                    "contract_version": CONTRACT_VERSION,
                    "taxonomy_version": TAXONOMY_VERSION,
                    "prompt_version": "historical-prompt", "model": "test",
                    "input_context_fingerprint": "7" * 64,
                    "outcome": "context_missing", "sentiment_id": None,
                }
                values.update(state)
                PostBrandClassificationState.objects.create(
                    post=post, brand_id=state_brand or self.minimax.pk, **values,
                )
            return post

        add("legacy-same", ("positive", "positive"))
        add("legacy-conflict", ("positive", "negative"))
        add("literal-sentiment-conflict", ("positive", "POSITIVE"))
        add("literal-sentiment-value", ("POSITIVE",))
        add("legacy-empty", ("", "negative"))
        add("current-owns", ("negative",), state={"sentiment_id": "positive"})
        add("null-owns", ("positive",), state={})
        add("old-contract", ("positive",), state={"contract_version": "unknown"})
        add("old-taxonomy", ("positive",), state={"taxonomy_version": "unknown"})
        add("v2-owns", ("negative",), state={
            "taxonomy_version": STAGE1_TAXONOMY_V2_VERSION, "sentiment_id": "neutral",
        })
        add("other-brand", ("positive",), signal_brand=self.qwen.pk,
            state={"sentiment_id": "negative"}, state_brand=self.qwen.pk)
        add("literal-state-key", ("negative",), state={"sentiment_id": "positive"},
            state_brand=self.minimax.pk.upper())
        add("literal-signal-key", ("positive",), signal_brand=self.minimax.pk.upper())
        add("start-included", ("positive",), when=NOW - timedelta(days=1))
        add("start-excluded", ("negative",), when=NOW - timedelta(days=1, microseconds=1))
        add("end-excluded", ("negative",), when=NOW)
        add("null-date", ("positive",), when=None)
        add("long-history", ("neutral",), when=NOW - timedelta(days=200))
        for brand in (self.minimax.pk, self.minimax.pk.upper()):
            for days in (1, 7, 30, 365):
                for timezone in ("UTC", "Asia/Tokyo", "America/Los_Angeles", "Pacific/Chatham"):
                    with self.subTest(brand=brand, days=days, timezone=timezone):
                        arguments = {"now": NOW, "bucket_timezone": timezone}
                        from tests.each_reference import reference_each_chart_payload

                        reference = reference_each_chart_payload(
                            brand, "sentiment", days, "en", **arguments,
                        )
                        actual = _each_chart_payload(brand, "sentiment", days, "en", **arguments)
                        self.assertEqual(actual, reference)

    def test_prepared_each_chart_and_feed_embed_initial_chart_and_respect_guards(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch

        from django.test import override_settings

        from monitor import views
        from monitor.prepared_reader_components import PreparedRecord

        # Seed 22 posts on the default first brand so page 1 has 20 rows + cursor.
        brands = views._build_brands_context("en", tracked_only=True)
        first_brand = Brand.objects.get(pk=brands[0]["nickname"])
        for idx in range(22):
            post = Post.objects.create(
                tweet_id=f"each-prep-{idx:02d}",
                text=f"Each post {idx}",
                created_at=NOW - timedelta(minutes=idx + 1),
            )
            PostBrand.objects.create(post=post, brand=first_brand)

        with patch.object(views, "_dashboard_now", return_value=NOW):
            chart_key, chart_data, _ = views.build_prepared_each("each-chart", "en", NOW)
            feed_key, feed_data, _ = views.build_prepared_each("each-feed", "en", NOW)
            assert chart_data["brand"] == first_brand.nickname
            assert feed_data["brand"] == first_brand.nickname
            assert len(feed_data["rows"]) == 20

            records = {
                chart_key: PreparedRecord(NOW, NOW + timedelta(minutes=30), NOW, chart_data),
                feed_key: PreparedRecord(NOW, NOW + timedelta(minutes=30), NOW, feed_data),
            }
            store = SimpleNamespace(read_many=lambda keys, at: {k: records[k] for k in keys if k in records})

            with (
                override_settings(PREPARED_READER_EACH_ENABLED=True),
                patch.object(views, "reader_store", return_value=store),
            ):
                # 1. Default 1d sentiment load embeds #each-initial-chart and serves 20 rows from Redis.
                with patch.object(views, "_feed_page_wire", side_effect=AssertionError("prepared each-feed ran live")):
                    res = self.client.get("/dashboard/each?locale=en", secure=True)
                self.assertEqual(res.status_code, 200)
                self.assertContains(res, 'id="each-initial-chart"')
                self.assertEqual(len(res.context["feed"]["rows"]), 20)
                # Page 2 continuation from prepared each-feed cursor must return rows 21-22 (never repeat page 1).
                next_cursor = res.context["feed"]["next_cursor"]
                self.assertTrue(next_cursor)
                p1_ids = {r["tweet_id"] for r in res.context["feed"]["rows"]}
                p2 = self.client.get(
                    "/feed/",
                    {
                        "brand": first_brand.nickname,
                        "cursor": next_cursor,
                        "limit": "20",
                        "window": "1",
                        "locale": "en",
                        "filters": json.dumps({"brands": [first_brand.nickname], "window": 1, "unsanctioned": "any"}),
                    },
                    secure=True,
                )
                self.assertEqual(p2.status_code, 200)
                p2_ids = {r["tweet_id"] for r in p2.json()["rows"]}
                self.assertEqual(len(p2_ids), 2)
                self.assertFalse(p1_ids & p2_ids)

                # 2. Default /dashboard/each/chart/ JSON serves from Redis without calling _each_chart_payload.
                with patch.object(views, "_each_chart_payload", side_effect=AssertionError("prepared each-chart ran live")):
                    chart_res = self.client.get(
                        "/dashboard/each/chart/",
                        {"brand": first_brand.nickname, "tab": "sentiment", "window": "1", "locale": "en"},
                        secure=True,
                    )
                self.assertEqual(chart_res.status_code, 200)
                self.assertEqual(chart_res.json()["brand"], first_brand.nickname)

                # 3. home_window=7 cookie bypasses the 1d prepared record.
                self.client.cookies["home_window"] = "7"
                res_7d = self.client.get("/dashboard/each?locale=en", secure=True)
                self.assertEqual(res_7d.status_code, 200)
                self.assertNotContains(res_7d, 'id="each-initial-chart"')
                del self.client.cookies["home_window"]

                # 4. Brand mismatch in cached data bypasses Redis cleanly.
                mismatched = PreparedRecord(
                    NOW, NOW + timedelta(minutes=30), NOW, {**chart_data, "brand": "other"},
                )
                records[chart_key] = mismatched
                res_mismatch = self.client.get("/dashboard/each?locale=en", secure=True)
                self.assertEqual(res_mismatch.status_code, 200)
                self.assertNotContains(res_mismatch, 'id="each-initial-chart"')

                # 5. Deleting a cached post triggers clean live fallback.
                Post.objects.filter(pk="each-prep-00").delete()
                res_del = self.client.get("/dashboard/each?locale=en", secure=True)
                self.assertEqual(res_del.status_code, 200)
                self.assertNotIn("each-prep-00", [r["tweet_id"] for r in res_del.context["feed"]["rows"]])

        # 6. Empty brands edge case is a clean no-op.
        with patch.object(views, "_build_brands_context", return_value=[]):
            self.assertEqual(views.build_prepared_each_locales("each-chart", ("en",), NOW), [])
            self.assertIsNone(views.build_prepared_each("each-feed", "en", NOW))
